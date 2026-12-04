"""Auditable realtime orchestration. Capture never waits for model calls."""
from __future__ import annotations

import asyncio
import contextlib
import math
import re
import time
import uuid
import wave
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .audio import AudioCaptureManager, AudioChunk
from .background import BackgroundState
from .budget import request_bytes  # noqa: F401  re-exported for scripts and tests
from .correction_voice import CorrectionVoice
from .decisions import triage, default_reply
from .memory import MemoryStore
from .memory_jobs import MemoryJobs
from .playback import Playback
from .reply import Responder
from .providers import Providers
from .settings import SettingsStore
from .skills import SkillsManager
from .semantic import fingerprint
from .tasks import TaskManager
from .voice_status import audio_status, safe_error, valid_source, VOICE_ERRORS
from .voice_turns import MAX_PENDING_TURNS, activity as turn_activity, make_turn, records as turn_records, turn_id


def redact(value):
    if isinstance(value, dict):
        return {k: "[redacted]" if k.lower() in {"api_key", "authorization", "token", "password", "secret"}
                else redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, str):
        value = re.sub(r"\bsk-[\w-]{8,}", "[redacted]", value)
        return re.sub(r"Bearer\s+[^\s\"']+", "Bearer [redacted]", value, flags=re.I)
    return value


def explicit_request(text: str) -> bool:
    """Offline/default policy; runtime optionally resolves ambiguous cases semantically."""
    return default_reply(text)


class Runtime:
    def __init__(self, data_dir: Path, exclude_pid: int | None = None, providers=None):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.settings = SettingsStore(self.data_dir)
        self.memory = MemoryStore(self.data_dir)
        self.skills = SkillsManager(self.data_dir)
        self.providers = providers or Providers()
        self.capture = AudioCaptureManager()
        self.exclude_pid = exclude_pid
        self.session_id = self.memory.active_session()
        self._session_lock = asyncio.Lock()
        self._session_switching = False
        self._session_cleanup: set[asyncio.Task] = set()
        self._background_enabled = False
        self.state = "idle"
        self.listening = False
        self.subscribers: set[asyncio.Queue] = set()
        self.audio_queue = asyncio.Queue(maxsize=300)
        self.segments = {}
        self.segment_versions = {}
        self.audio_sequences = {}
        self.source_epochs = {}
        self.audio_gaps = {}
        self.continued_messages = {}
        self.voice_pipelines = {}
        self.voice_disabled = set()
        self.voice_errors = {}
        self.voice_closers: set[asyncio.Task] = set()
        self.voice_source_closers = {}
        self.voice_retries = {}
        self.voice_cutoffs = {}
        self.capture_sources = {}
        self.streaming_turns = {}
        self.pending_voice = {}
        self.voice_approvals = {}
        self.voice_completed_versions = {}
        self.partials: dict[str, asyncio.Task] = {}
        self.final_tasks: set[asyncio.Task] = set()
        self.locks: dict[str, asyncio.Lock] = {}
        self.reply_task: asyncio.Task | None = None
        self.consumer_task: asyncio.Task | None = None
        self.housekeeping_task: asyncio.Task | None = None
        self.mic_speaking = False
        self.pending_desktop = None
        self.player = Playback(self)
        self.responder = Responder(self)
        self.generated_texts = deque(maxlen=8)
        self.recent_transcripts = deque(maxlen=20)
        self.last_echo_audit = 0.0
        self.generation = 0
        self.epoch = 0
        self.data_epoch = 0
        self.capture_generation = 0
        self.trace_times: dict[str, float | None] = {}
        self.background = BackgroundState()
        self.memory_jobs = MemoryJobs(self)
        self.tasks = TaskManager(self)
        self.correction_voice = CorrectionVoice(self)

    async def start(self):
        self.memory.recover_snapshots()
        self.tasks.recover()
        self.consumer_task = asyncio.create_task(self._audio_consumer())
        self.housekeeping_task = asyncio.create_task(self._housekeeping())
        await self.emit("started", {"version": __version__, "session_id": self.session_id})
        # Restore the conversation entry point only. Background model work waits
        # for an explicit interaction in this process, not merely an app restart.

    async def close(self):
        await self.correction_voice.cancel()
        await self.set_listening(False)
        await self.interrupt("shutdown")
        await self.tasks.close()
        tasks = [self.consumer_task, self.housekeeping_task, *self.memory_jobs.tasks()]
        tasks += list(self.partials.values()) + list(self.final_tasks) + list(self._session_cleanup)
        for task in tasks:
            if task:
                task.cancel()
        await asyncio.gather(*(t for t in tasks if t), return_exceptions=True)
        await self.providers.close()
        self.memory.close()

    async def emit(self, kind, data=None, trace_id="", persist=True):
        data = redact(data or {})
        event = self.memory.add_event(kind, data, trace_id) if persist else {
            "id": uuid.uuid4().hex, "kind": kind, "data": data, "trace_id": trace_id,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds")}
        for queue in tuple(self.subscribers):
            if queue.full():
                buffered = []
                while not queue.empty():
                    buffered.append(queue.get_nowait())
                critical = {"response_delta", "response_start", "response_done", "interrupt", "audio",
                            "user_message", "observation_message", "session", "stream_reset"}
                disposable = next((index for index, item in enumerate(buffered) if item["kind"] not in critical), None)
                if disposable is not None:
                    buffered.pop(disposable)
                    for item in buffered:
                        queue.put_nowait(item)
                else:
                    # Never silently pretend a truncated response stream is whole.
                    queue.put_nowait({"id": uuid.uuid4().hex, "kind": "stream_reset", "trace_id": "",
                                      "created_at": event["created_at"],
                                      "data": {"reason": "slow_subscriber", "reload_history": True}})
            if not queue.full():
                queue.put_nowait(event)
        return event

    async def set_state(self, state, trace_id=""):
        self.state = state
        await self.emit("state", {"state": state, "listening": self.listening}, trace_id, False)

    async def snapshot_request(self, trace, purpose, messages, sources, skills=None, provider=None):
        config = self.settings.raw()
        if provider is not None:
            config['llm'] = {key: value for key, value in provider.items() if key != 'api_key'}
        id = self.memory.save_snapshot(trace, purpose, config, messages, sources, skills,
                                       retain_content=config.get('audit_content', False))
        await self.emit('request_snapshot', {'snapshot_id': id, 'purpose': purpose, 'source_ids': sources}, trace)
        return id

    def status(self):
        config = self.settings.get()
        return {"version": __version__, "state": self.state, "session_id": self.session_id,
                "listening": self.listening, "session_switching": self._session_switching,
                "background": self.background.snapshot(),
                "semantic_index": {**self.memory.vector_status(fingerprint(config["embedding"])),
                                   "enabled": config["embedding"]["enabled"]},
                "providers": {k: {"provider": config[k]["provider"], "model": config[k]["model"],
                                     "key_configured": config[k].get("key_configured", False)}
                              for k in ("llm", "asr", "tts")},
                "data_bytes": sum(p.stat().st_size for p in self.data_dir.rglob("*") if p.is_file())}

    async def set_listening(self, enabled):
        if enabled:
            if self.correction_voice.busy:
                raise ValueError("请先完成或取消语音纠正，再开启常规监听。")
            self.note_interaction()
        if enabled == self.listening:
            return self.status()
        if enabled:
            config = self.settings.raw()
            # Load framework/native modules before capture starts. Importing on
            # the first PCM chunk stalls ingestion and can create artificial gaps.
            from .voice_pipeline import SourceVoicePipeline
            if config["asr"]["provider"] == "deepgram_streaming":
                from .streaming_asr import _service_type
                _service_type()
            if config["asr"]["provider"] == "faster_whisper":
                await self.emit("model_loading", {"component": "asr", "message": "准备本地识别模型"})
                await self.providers.load_local(self._provider("asr"))
                if self.correction_voice.busy:
                    raise ValueError("麦克风已用于语音纠正，请先完成或取消录音。")
            loop = asyncio.get_running_loop()
            self.capture_generation += 1
            capture_generation = self.capture_generation
            config["exclude_process_id"] = self.exclude_pid
            self.segments.clear()
            self.voice_disabled.clear()
            self.voice_errors.clear()
            self.voice_cutoffs.clear()
            self.voice_source_closers = {source: task for source, task in self.voice_source_closers.items()
                                         if not task.done()}
            self.capture_sources.clear()
            if config.get("microphone"):
                device = config.get("microphone_device")
                self.capture_sources[f'microphone:{device if device not in (None, "") else "default"}'] = "starting"
            desktop = config.get("desktop_source")
            if desktop in ("system", "process"):
                source = "system" if desktop == "system" else f'process:{config.get("desktop_process_id")}'
                self.capture_sources[source] = "starting"
            self.capture.on_state = lambda state: loop.call_soon_threadsafe(
                lambda: asyncio.create_task(self._capture_state(state, capture_generation)))
            self.capture.start(config,
                               lambda chunk: loop.call_soon_threadsafe(self._enqueue, chunk, capture_generation, self.epoch),
                               lambda error: loop.call_soon_threadsafe(
                                   lambda: asyncio.create_task(self.emit("error", {"message": error}))))
            self.listening = True
        else:
            self.listening = False
            self.capture_generation += 1
            await asyncio.to_thread(self.capture.stop)
            await self._invalidate_audio()
        await self.emit("listening", {"enabled": enabled})
        await self.set_state("listening" if enabled else "idle")
        return self.status()

    async def _capture_state(self, state, generation):
        if generation != self.capture_generation or not self.listening:
            return
        kind, label = state.get("kind"), state.get("source")
        if kind == "source_started" and valid_source(label):
            if label.startswith("microphone:"):
                self.capture_sources.pop("microphone:default", None)
            # A stopped worker cannot restart within a capture generation.
            if self.capture_sources.get(label) != "stopped":
                self.capture_sources[label] = "running"
        elif kind in ("source_stopped", "all_sources_stopped"):
            known = set(self.capture_sources) | set(self.voice_pipelines) | set(self.voice_disabled)
            affected = [source for source in known if kind == "all_sources_stopped" or source == label
                        or (label == "microphone" and source.startswith("microphone"))]
            if not affected and valid_source(label):
                affected = [label]
            for source in affected:
                self.capture_sources[source] = "stopped"
                self.voice_errors[source] = "voice_source_stopped"
                self.voice_disabled.add(source)
                await self._retire_voice_source(source)
        await self.emit('audio_source', state)
        if generation != self.capture_generation or not self.listening:
            return
        if kind == 'all_sources_stopped':
            await self.set_listening(False)
            await self.emit('error', {'component': 'capture', 'message': '所有音源均已停止。请检查设备或目标进程，然后重新开启监听。'})

    def audio_status(self):
        return audio_status(self)

    def voice_activity(self, source):
        """Metadata only: never include recognized words or PCM in health views."""
        state = self.streaming_turns.get(source)
        if state is not None:
            return turn_activity(state)
        speaking = bool(getattr(self.segments.get(source), "active", False))
        if source.startswith("microphone"):
            speaking = speaking or self.mic_speaking
        pending = sum(getattr(task, "voice_source", None) == source and not task.done()
                      for task in self.final_tasks)
        return {"speech_phase": "speaking" if speaking else "finalizing" if pending else "idle",
                "pending_turns": pending}

    async def _voice_turn_event(self, source, version=None):
        identity = self._voice_identity(source)
        await self.emit("voice_turn", {"source": source,
            "turn_id": turn_id(identity, version if version is not None else self.segment_versions.get(source, 0)),
            **self.voice_activity(source)}, persist=False)

    def _fresh_voice_chunk(self, chunk):
        cutoff = self.voice_cutoffs.get(chunk.source)
        # Timestamp is packet wall time, not hardware sample time. Subtract the
        # duration conservatively so packets straddling the retry are dropped.
        return cutoff is None or chunk.timestamp - len(chunk.pcm) / 32000 >= cutoff

    def _drop_source_audio(self, source):
        retained = []
        while not self.audio_queue.empty():
            item = self.audio_queue.get_nowait()
            if item[1].source != source:
                retained.append(item)
        for item in retained:
            self.audio_queue.put_nowait(item)
        self.audio_sequences.pop(source, None)
        self.audio_gaps.pop(source, None)

    async def retry_voice_source(self, source):
        """Explicitly replace one failed recognizer; capture and other sources stay live.

        Retirement/cutoff precede the first asynchronous cleanup. Every later
        mutation must still own this request and capture/session scope.
        """
        if not valid_source(source):
            raise ValueError("请选择有效的音源。")
        if source in self.voice_retries:
            return self.audio_status()
        entry = next((row for row in self.audio_status()["sources"] if row["source"] == source), None)
        if not entry or entry["recovery_action"] != "retry_source":
            raise ValueError("此音源无法单独重试，请按音源状态检查识别设置或重新开启监听。")
        request = object()
        self.voice_retries[source] = request
        self.voice_cutoffs[source] = time.time()
        self._drop_source_audio(source)
        await self._retire_voice_source(source)
        identity = self._voice_identity(source)
        capture_generation, settings_version = self.capture_generation, self.settings.version()

        def owns_request():
            return (self.voice_retries.get(source) is request and self.listening
                    and self.epoch == identity.generation and self.session_id == identity.session_id
                    and self.source_epochs.get(source, 0) == identity.source_generation
                    and self.capture_generation == capture_generation
                    and self.capture_sources.get(source) == "running"
                    and self.settings.version() == settings_version)

        try:
            await self.emit("audio_source", {"kind": "recognition_retry", "source": source})
            closer = self.voice_source_closers.get(source)
            cleanup_ok = True
            if closer:
                done, _ = await asyncio.wait({closer}, timeout=10)
                cleanup_ok = bool(done) and not closer.cancelled() and not closer.exception() and closer.result()
                if owns_request() and not cleanup_ok:
                    self.voice_errors[source] = "voice_pipeline_cleanup_failed" if done else "voice_pipeline_cleanup_timeout"
            if owns_request() and cleanup_ok:
                self.voice_disabled.discard(source)
                self.voice_errors.pop(source, None)
                await self._start_voice_pipeline(source, self.settings.raw())
                if owns_request() and self._voice_current(identity):
                    # Audio captured during connection setup is not replayed either.
                    self.voice_cutoffs[source] = time.time()
                    self._drop_source_audio(source)
        except asyncio.CancelledError:
            if owns_request():
                await self._voice_failed(identity, "voice_pipeline_start_or_feed_failed")
            raise
        except Exception as exc:
            if owns_request():
                code = str(exc) if str(exc) in VOICE_ERRORS else "voice_pipeline_start_or_feed_failed"
                await self._voice_failed(identity, code)
        finally:
            if self.voice_retries.get(source) is request:
                self.voice_retries.pop(source, None)
                await self.emit("audio_source", {"kind": "recognition_retry_finished", "source": source})
        return self.audio_status()

    def _enqueue(self, chunk, capture_generation=None, epoch=None):
        if self._session_switching or not self.listening or (capture_generation is not None and capture_generation != self.capture_generation):
            return
        epoch = self.epoch if epoch is None else epoch
        if epoch != self.epoch:
            return
        if chunk.source in self.voice_disabled or chunk.source in self.voice_retries or not self._fresh_voice_chunk(chunk):
            return
        if self.audio_queue.full():
            _, dropped = self.audio_queue.get_nowait()
            self.audio_gaps[dropped.source] = self.audio_gaps.get(dropped.source, 0) + len(dropped.pcm) // 2
            self.source_epochs[dropped.source] = self.source_epochs.get(dropped.source, 0) + 1
        self.audio_queue.put_nowait((epoch, chunk))

    async def _invalidate_audio(self, *, timeout=None):
        self.epoch += 1
        self.voice_retries.clear()
        pipelines = list(self.voice_pipelines.values())
        self.voice_pipelines.clear()
        self.streaming_turns.clear()
        self.pending_voice.clear()
        self.voice_approvals.clear()
        self.voice_completed_versions.clear()
        tasks = [task for task in (*self.partials.values(), *self.final_tasks) if task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        self.partials.clear()
        self.final_tasks.clear()
        self.segments.clear()
        self.segment_versions.clear()
        self.audio_sequences.clear()
        self.audio_gaps.clear()
        self.source_epochs.clear()
        self.continued_messages.clear()
        self.mic_speaking = False
        self.pending_desktop = None
        while not self.audio_queue.empty():
            self.audio_queue.get_nowait()
        closers = [asyncio.create_task(self._close_voice_pipeline(pipeline)) for pipeline in pipelines]
        closers += [task for task in self.voice_closers if task is not asyncio.current_task()]
        if timeout is not None:
            await self._wait_session_cleanup([*tasks, *closers], timeout)
        elif tasks or closers:
            await asyncio.gather(*tasks, *closers, return_exceptions=True)

    async def _wait_session_cleanup(self, tasks, timeout=.25):
        """Keep retiring work reachable without letting slow providers block a switch."""
        tasks = {task for task in tasks if task is not asyncio.current_task()}
        for task in tasks:
            self._session_cleanup.add(task)

            def finished(done):
                self._session_cleanup.discard(done)
                if not done.cancelled():
                    done.exception()  # Cleanup failures cannot restore the old identity.

            task.add_done_callback(finished)
        if tasks:
            await asyncio.wait(tasks, timeout=timeout)

    def _provider(self, name):
        config = self.settings.provider(name)
        if not config.get("cache_dir"):
            config["cache_dir"] = str(self.data_dir / "models")
        return config

    async def _audio_consumer(self):
        while True:
            epoch, chunk = await self.audio_queue.get()
            identity = None
            try:
                if epoch != self.epoch or self._session_switching or not self.listening:
                    continue
                config = self.settings.raw()
                source = chunk.source
                if (source in self.voice_disabled or source in self.voice_retries
                        or not self._fresh_voice_chunk(chunk) or self.capture_sources.get(source) == "stopped"):
                    continue
                self.capture_sources.setdefault(source, "running")
                identity = self._voice_identity(source)
                missing = self.audio_gaps.pop(source, 0)
                sequence = getattr(chunk, 'sequence', None)
                previous = self.audio_sequences.get(source)
                if sequence is not None:
                    self.audio_sequences[source] = sequence
                    if previous is not None:
                        missing = max(missing, sequence - previous - len(chunk.pcm) // 2)
                if missing > 0:
                    streaming = config["asr"]["provider"] == "deepgram_streaming"
                    await self.emit('audio_gap', {'source': source, 'missing_ms': round(missing / 16),
                        'action': 'retry_source' if streaming else 'reset_segment'})
                    if not self._voice_current(identity):
                        continue
                    if streaming:
                        await self._voice_failed(identity, "voice_source_audio_gap")
                        continue
                    await self._retire_voice_source(source)
                    identity = self._voice_identity(source)
                pipeline = self.voice_pipelines.get(source)
                if pipeline is None:
                    pipeline = await self._start_voice_pipeline(source, config)
                if (not self._voice_current(identity) or source in self.voice_retries
                        or not self._fresh_voice_chunk(chunk)):
                    continue
                streaming_state = self.streaming_turns.get(source)
                if streaming_state and streaming_state["origin"] is None:
                    streaming_state["origin"] = chunk.timestamp - len(chunk.pcm) / 32000
                pcm = chunk.pcm
                if source.startswith("microphone"):
                    pcm = self.echo.filter(pcm, chunk.timestamp)
                    if self.echo.last_suppressed and time.time() - self.last_echo_audit > 1:
                        self.last_echo_audit = time.time()
                        await self.emit("echo_gate", {"source": source, **self.echo.last_decision})
                if not self._voice_current(identity) or not self._fresh_voice_chunk(chunk):
                    continue
                if not await pipeline.feed(AudioChunk(source, pcm, chunk.sample_rate, chunk.channels,
                                                       chunk.timestamp, chunk.sequence)):
                    await self._voice_failed(pipeline.identity, "voice_source_backpressure")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if identity is not None:
                    code = str(exc) if str(exc) in VOICE_ERRORS else "voice_pipeline_start_or_feed_failed"
                    await self._voice_failed(identity, code)

    async def _start_voice_pipeline(self, source, config):
        from .voice_pipeline import SourceVoicePipeline
        identity = self._voice_identity(source)
        stt = None
        if config["asr"]["provider"] == "deepgram_streaming":
            from .streaming_asr import create_streaming_asr
            stt = create_streaming_asr(self._provider("asr"),
                lambda code, scope=identity: self._voice_failed(scope, code))
            self.streaming_turns[source] = {"origin": None, "settled_end": -1.0,
                                            "turn": None, "pending": [], "committing": 0}
        pipeline = SourceVoicePipeline(identity, config, self._handle_segment,
            stt_processor=stt, on_transcript=self._streaming_transcript, on_error=self._voice_failed)
        if source in self.segments:  # Deterministic/replay instrumentation uses the same pipeline.
            pipeline.segmenter = self.segments[source]
        self.segments[source] = pipeline.segmenter
        self.voice_pipelines[source] = pipeline
        await pipeline.start()
        if self._voice_current(identity):
            await self.emit("audio_source", {"kind": "pipeline_started", "source": source})
        return pipeline

    def _voice_identity(self, source):
        from .voice_pipeline import VoiceIdentity
        return VoiceIdentity(source, self.session_id, self.epoch, self.source_epochs.get(source, 0))

    def _voice_current(self, identity):
        return (not self._session_switching and self.listening and identity.generation == self.epoch
                and identity.session_id == self.session_id and identity.source not in self.voice_disabled
                and identity.source_generation == self.source_epochs.get(identity.source, 0))

    async def _close_voice_pipeline(self, pipeline):
        try:
            async with asyncio.timeout(10):
                await pipeline.close()
            return True
        except asyncio.CancelledError:
            raise
        except Exception:
            await self.emit("error", {"component": "audio_pipeline", "code": "voice_pipeline_cleanup_failed",
                                     "source": pipeline.identity.source})
            return False

    async def _retire_voice_source(self, source):
        """Invalidate immediately; close outside the processor's own callback."""
        self.source_epochs[source] = self.source_epochs.get(source, 0) + 1
        self.segments.pop(source, None)
        self.streaming_turns.pop(source, None)
        self.pending_voice.pop(source, None)
        self.voice_approvals.pop(source, None)
        self.voice_completed_versions.pop(source, None)
        self.continued_messages.pop(source, None)
        partial = self.partials.pop(source, None)
        if partial:
            partial.cancel()
        for task in self.final_tasks:
            if getattr(task, "voice_source", None) == source and task is not asyncio.current_task():
                task.cancel()
        if source.startswith("microphone"):
            self.mic_speaking = False
        pipeline = self.voice_pipelines.pop(source, None)
        if pipeline:
            task = asyncio.create_task(self._close_voice_pipeline(pipeline))
            self.voice_closers.add(task)
            self.voice_source_closers[source] = task
            task.add_done_callback(self.voice_closers.discard)

    async def _voice_failed(self, identity, code):
        if not self._voice_current(identity):
            return
        source = identity.source
        self.voice_disabled.add(source)
        await self._retire_voice_source(source)
        safe_code = safe_error(code) or "voice_pipeline_failed"
        self.voice_errors[source] = safe_code
        action = next((row["recovery_action"] for row in self.audio_status()["sources"] if row["source"] == source), None)
        await self.emit("error", {"component": "audio_pipeline", "code": safe_code, "source": source,
                                 "message": "此音源已停止识别，请在音源状态中查看恢复操作。",
                                 "action": action})

    async def _handle_segment(self, identity, event):
        if not self._voice_current(identity):
            return
        source = identity.source
        streaming = source in self.streaming_turns
        if event.kind == "start":
            self.segment_versions[source] = self.segment_versions.get(source, 0) + 1
            self.voice_approvals[source] = frozenset(self.tasks.approvals)
            self.continued_messages.pop(source, None)
            if streaming:
                state = self.streaming_turns[source]
                if state["turn"] is not None:
                    if not state["turn"]["local_end"]:
                        await self._voice_failed(identity, "streaming_asr_turn_overlap")
                        return
                # Count completed turns still persisting too: slow memory work
                # cannot create an unbounded second queue of commit tasks.
                if len(turn_records(state)) + state.get("committing", 0) > MAX_PENDING_TURNS:
                    await self._voice_failed(identity, "streaming_asr_turn_queue_full")
                    return
                if state["turn"] is not None:
                    state.setdefault("pending", []).append(state["turn"])
                state["turn"] = make_turn(identity, self.segment_versions[source], state["settled_end"], event)
                state["turn"]["approval_ids"] = self.voice_approvals[source]
            if source.startswith("microphone"):
                self.mic_speaking = True
                await self.pause_background()
                await self.interrupt("microphone_speech")
            if self._voice_current(identity):
                await self.emit("speech_start", {"source": source,
                    "turn_id": turn_id(identity, self.segment_versions[source])}, persist=False)
                await self._voice_turn_event(source)
        elif streaming:
            await self._streaming_segment(identity, event)
        elif event.kind == "discard":
            if source.startswith("microphone"):
                self.mic_speaking = False
            pending = self.continued_messages.pop(source, None)
            if pending and pending[2] == self.segment_versions.get(source, 0):
                await self._route_voice_message(pending[0], pending[1], identity, self.data_epoch, pending[2])
            await self._flush_pending_voice(source)
            await self._voice_turn_event(source)
        elif event.kind == "partial":
            task = self.partials.get(source)
            if not task or task.done():
                self.partials[source] = asyncio.create_task(self._transcribe(
                    source, event.pcm, False, event.speech_end, self.segment_versions.get(source, 0),
                    epoch=identity.generation, session_id=identity.session_id))
        elif event.kind == "final":
            if source.startswith("microphone") and not event.continued:
                self.mic_speaking = False
            task = self.partials.pop(source, None)
            if task:
                task.cancel()
            task = asyncio.create_task(self._transcribe(
                source, event.pcm, True, event.speech_end, self.segment_versions.get(source, 0),
                event.continued, epoch=identity.generation, session_id=identity.session_id,
                approval_ids=self.voice_approvals.get(source, frozenset())))
            task.voice_source = source
            self.final_tasks.add(task)
            task.add_done_callback(self.final_tasks.discard)
            await self._voice_turn_event(source)

    async def _streaming_segment(self, identity, event):
        state = self.streaming_turns.get(identity.source)
        turn = state and state["turn"]
        if not turn:
            return
        if event.kind == "final":
            turn["has_segment"] = True
            turn["speech_end"] = event.speech_end
            if self.settings.raw().get("record_audio") and not turn["recording_overflow"]:
                limit = int(self.settings.raw().get("max_utterance_seconds", 20) * 32000)
                if len(turn["pcm"]) + len(event.pcm) <= limit:
                    turn["pcm"].extend(event.pcm)
                else:
                    turn["pcm"].clear()
                    turn["recording_overflow"] = True
            if event.continued:
                turn["remote_end"] = False
                return
            turn["local_end"] = True
            turn["media_end"] = event.media_end
            turn["voice_end"] = event.media_voice_end
        elif event.kind == "discard":
            # Short/noisy utterances cannot become commands through cloud recognition.
            turn["local_end"] = True
            turn["media_end"] = event.media_end
            turn["voice_end"] = event.media_voice_end
            if not turn["has_segment"]:
                turn["discard"] = True
                turn["text"].clear()
                turn["pcm"].clear()
        else:
            return
        if identity.source.startswith("microphone"):
            self.mic_speaking = False
        if not turn["timeout"]:
            task = asyncio.create_task(self._streaming_finalize_timeout(identity, turn))
            task.voice_source = identity.source
            turn["timeout"] = task
            self.final_tasks.add(task)
            task.add_done_callback(self.final_tasks.discard)
        await self._flush_streaming_turn(identity)

    async def _streaming_finalize_timeout(self, identity, turn):
        await asyncio.sleep(15)
        state = self.streaming_turns.get(identity.source)
        if self._voice_current(identity) and any(item is turn for item in turn_records(state)):
            await self._voice_failed(identity, "streaming_asr_finalize_timeout")

    async def _streaming_transcript(self, identity, text, final, timestamp, extra):
        """Cloud is_final means stable words, not authorization to end a local turn."""
        if not self._voice_current(identity):
            return
        state = self.streaming_turns.get(identity.source)
        turns = turn_records(state)
        turn = turns[0] if turns else None
        if not turn:
            return
        text = text.strip()
        if len(text) + turn["chars"] > 24000:
            await self._voice_failed(identity, "streaming_asr_turn_too_large")
            return
        endpoint = final and any(extra.get(name) is True for name in ("speech_final", "from_finalize", "finalized"))
        if text or endpoint:
            start, duration = extra.get("start"), extra.get("duration")
            if (type(start) not in (int, float) or type(duration) not in (int, float)
                    or not math.isfinite(start) or not math.isfinite(duration) or min(start, duration) < 0):
                await self._voice_failed(identity, "streaming_asr_timestamp_missing")
                return
            end = start + duration
            if end <= state["settled_end"]:
                return  # A duplicated/late interval from an already committed turn.
            # Results are ordered on one SDK connection. Never attach a result
            # crossing an unresolved local Finalize boundary to a later turn.
            boundary = turn.get("media_end")
            if boundary is not None and end > boundary + .03:
                if final:
                    await self._voice_failed(identity, "streaming_asr_segment_overlap")
                return
        if text:
            if final and start < max(turn["end_offset"], state["settled_end"]) - .03:
                await self._voice_failed(identity, "streaming_asr_segment_overlap")
                return
            if final:
                if not turn["discard"]:
                    turn["text"].append(text)
                    turn["chars"] += len(text)
                turn["end_offset"] = end
            if not final:
                await self.emit("transcript", {"text": " ".join([*turn["text"], text]),
                    "source": identity.source, "final": False, "turn_id": turn["id"]}, persist=False)
            turn["remote_end"] = endpoint
        elif endpoint:
            turn["remote_end"] = True  # An empty Finalize acknowledgement must release prior stable words.
        if final and endpoint:
            turn["remote_end"] = True
            turn["remote_end_offset"] = end
            turn["end_offset"] = max(turn["end_offset"], end)
        await self._flush_streaming_turn(identity)

    async def _flush_streaming_turn(self, identity):
        if not self._voice_current(identity):
            return
        state = self.streaming_turns.get(identity.source)
        if not state:
            return
        for turn in turn_records(state):
            boundary = turn.get("media_end")
            # Deepgram may omit a Finalize ACK when no unfinalized audio remains.
            # Stable FINAL coverage of all submitted PCM is separate proof; an
            # interim cursor or mere elapsed wall time is never sufficient.
            if turn["local_end"] and boundary is not None and turn["end_offset"] + 1e-6 >= boundary:
                turn["remote_end"] = True
                turn["remote_end_offset"] = max(turn["remote_end_offset"], turn["end_offset"])
            if not turn["local_end"] or not turn["remote_end"]:
                break
            voice_end = turn.get("voice_end")
            if voice_end is None:
                voice_end = turn["speech_end"] - (state["origin"] or 0)
            if not turn["discard"] and turn["remote_end_offset"] + 1e-6 < voice_end:
                break  # A cloud boundary before the last local speech cannot end this turn.
            if state.get("pending"):
                state["pending"].pop(0)
            else:
                state["turn"] = None
            state["settled_end"] = max(state["settled_end"], turn["end_offset"])
            if turn["timeout"] and turn["timeout"] is not asyncio.current_task():
                turn["timeout"].cancel()
            if turn["discard"] or not turn["text"]:
                continue
            previous = state.get("commit_tail")
            state["committing"] = state.get("committing", 0) + 1
            task = asyncio.create_task(self._commit_streaming_turn(identity, turn, self.data_epoch, state, previous))
            task.voice_commit_state = state
            state["commit_tail"] = task
            task.voice_source = identity.source
            self.final_tasks.add(task)
            task.add_done_callback(self.final_tasks.discard)
        await self._voice_turn_event(identity.source)
        await self._flush_pending_voice(identity.source)

    async def _commit_streaming_turn(self, identity, turn, data_epoch, state=None, previous=None):
        try:
            if previous is not None:
                await asyncio.shield(previous)
            if not self._voice_current(identity) or data_epoch != self.data_epoch:
                return
            await self.emit("metrics", {"component": "asr", "streaming": True, "final": True,
                "source": identity.source,
                "speech_end_to_stable_transcript_ms": max(0, round((time.time()-turn["speech_end"])*1000)),
                "measurement": "local_vad_end_and_remote_finalize"})
            await self._accept_transcript(identity.source, " ".join(turn["text"]), True,
                turn["speech_end"], turn["version"], False,
                pcm=bytes(turn["pcm"]) if not turn["recording_overflow"] else None,
                epoch=identity.generation, data_epoch=data_epoch, session_id=identity.session_id,
                source_epoch=identity.source_generation, trace_id=uuid.uuid4().hex,
                approval_ids=turn.get("approval_ids", frozenset()),
                extra={"streaming": True, "recording_truncated": turn["recording_overflow"]})
        except asyncio.CancelledError:
            raise
        except Exception:
            await self._voice_failed(identity, "streaming_asr_commit_failed")
        finally:
            if state is not None:
                state["committing"] -= 1
                asyncio.current_task().voice_commit_state = None
            if self._voice_current(identity) and data_epoch == self.data_epoch:
                await self._flush_pending_voice(identity.source)
                await self._voice_turn_event(identity.source)

    async def _transcribe(self, source, pcm, final, speech_end, version, continued=False, *,
                          epoch=None, session_id=None, approval_ids=frozenset()):
        epoch = self.epoch if epoch is None else epoch
        data_epoch = self.data_epoch
        session_id = session_id or self.session_id
        started = time.time()
        trace_id = uuid.uuid4().hex
        source_epoch = self.source_epochs.get(source, 0)
        invoked = False
        try:
            lock = self.locks.setdefault(source, asyncio.Lock())
            async with lock:
                if epoch != self.epoch or not self.listening or source in self.voice_disabled:
                    return
                invoked = True
                result = await self.providers.transcribe(self._provider("asr"), pcm)
                # Preserve capture order through persistence as well as ASR;
                # a slow explicit-memory check must not reorder the next final.
                await self.emit('metrics', {'component': 'asr', 'final': final, 'latency_ms': round((time.time()-started)*1000),
                                           'audio_seconds': len(pcm)/32000, 'usage': result.get('usage', {})}, trace_id,
                                persist=data_epoch == self.data_epoch)
                await self._accept_transcript(source, result.get("text", "").strip(), final, speech_end,
                    version, continued, pcm=pcm, epoch=epoch, data_epoch=data_epoch, session_id=session_id,
                    source_epoch=source_epoch, trace_id=trace_id, approval_ids=approval_ids)
        except asyncio.CancelledError:
            if invoked and data_epoch == self.data_epoch:
                await self.emit('usage', {'component': 'asr', 'final': final, 'audio_seconds': len(pcm)/32000,
                                          'remote_usage': 'unknown_after_cancellation'}, trace_id)
            raise
        except Exception as exc:
            if epoch == self.epoch:
                await self.emit("error", {"message": str(exc), "component": "asr", "source": source}, trace_id)
        finally:
            if final:
                self.final_tasks.discard(asyncio.current_task())
                if (epoch == self.epoch and data_epoch == self.data_epoch and session_id == self.session_id
                        and source_epoch == self.source_epochs.get(source, 0) and self.listening
                        and source not in self.voice_disabled):
                    await self._flush_pending_voice(source)
                    await self._voice_turn_event(source)

    async def _accept_transcript(self, source, text, final, speech_end, version, continued, *,
                                 pcm, epoch, data_epoch, session_id, source_epoch, trace_id, extra=None,
                                 approval_ids=frozenset()):
        def current():
            # A confirmed final belongs to the capture scope even when the next
            # VAD turn has begun. Only interim text follows the latest version.
            return (epoch == self.epoch and data_epoch == self.data_epoch and session_id == self.session_id
                    and self.listening and source not in self.voice_disabled
                    and source_epoch == self.source_epochs.get(source, 0))
        if not current() or not text or (not final and version != self.segment_versions.get(source, 0)):
            return
        identity = self._voice_identity(source)
        await self.emit("transcript", {"text": text, "source": source, "final": final,
            "turn_id": turn_id(identity, version)}, trace_id, persist=False)
        if not current() or not final:
            return
        now = time.time()
        normalized = re.sub(r"\W", "", text).casefold()
        own = [(t, re.sub(r"\W", "", s).casefold()) for t, s in self.played_texts]
        # A user may quote us; only desktop observations use text echo suppression.
        if not source.startswith("microphone") and len(normalized) > 5 and any(now-t < 20 and normalized in s for t, s in own):
            await self.emit("suppressed", {"reason": "assistant_audio_echo", "source": source}, trace_id)
            return
        if any(now-t < 3 and normalized == s and oldsource != source for t, s, oldsource in self.recent_transcripts):
            await self.emit("suppressed", {"reason": "duplicate_sources", "source": source}, trace_id)
            return
        self.recent_transcripts.append((now, normalized, source))
        message = self.memory.add_message("user" if source.startswith("microphone") else "observation",
            text, source, session_id, trace_id,
            {"speech_end": speech_end, "asr_model": self._provider("asr")["model"], **(extra or {})})
        await self.emit("user_message" if message["role"] == "user" else "observation_message",
                        {**message, "source_ids": [message["id"]]}, trace_id)
        if not current():
            return
        await self._remember_explicit(message)
        if not current():
            return
        if self.settings.raw().get("record_audio"):
            if pcm:
                recording = self.data_dir / "recordings" / f"{message['id']}.wav"
                recording.parent.mkdir(exist_ok=True)
                with wave.open(str(recording), "wb") as output:
                    output.setnchannels(1); output.setsampwidth(2); output.setframerate(16000)
                    output.writeframes(pcm)
                await self.emit("recording_saved", {"message_id": message["id"], "source_ids": [message["id"]]}, trace_id)
            elif extra and extra.get("recording_truncated"):
                await self.emit("recording_skipped", {"reason": "streaming_turn_exceeds_buffer",
                    "message_id": message["id"], "source_ids": [message["id"]]}, trace_id)
        if not current():
            return
        message = {**message, "_voice_approval_ids": approval_ids}
        if continued:
            segment = self.segments.get(source)
            if segment is None or segment.active:
                self.continued_messages[source] = (message, speech_end, version)
                await self.emit("decision", {"action": "observe", "reason": "speaker_continues",
                                             "source_ids": [message["id"]]}, trace_id)
                if current():
                    self._schedule_compression()
                return
        self.continued_messages.pop(source, None)
        await self._route_voice_message(message, speech_end, identity, data_epoch, version)

    def _voice_busy(self, source):
        """Do not start a reply while this source has newer unresolved speech."""
        if source.startswith("microphone") and self.mic_speaking:
            return True
        state = self.streaming_turns.get(source)
        if state is not None:
            own_commit = getattr(asyncio.current_task(), "voice_commit_state", None) is state
            return bool(turn_records(state)) or state.get("committing", 0) > int(own_commit)
        return any(getattr(task, "voice_source", None) == source and not task.done()
                   and task is not asyncio.current_task() for task in self.final_tasks)

    def _defer_voice_message(self, message, speech_end):
        context = message.get("_voice_context")
        if context is None:
            return False
        identity, data_epoch, version = context
        if not self._voice_current(identity) or data_epoch != self.data_epoch:
            return True
        source = identity.source
        if version < self.voice_completed_versions.get(source, version):
            return True
        pending = self.pending_voice.get(source)
        if pending and pending[0]["_voice_context"][2] > version:
            return True
        if self._voice_busy(source):
            self.pending_voice[source] = ({**message, "_voice_deferred": True}, speech_end)
            return True
        self.pending_voice.pop(source, None)
        return False

    async def _route_voice_message(self, message, speech_end, identity, data_epoch, version):
        # Private routing metadata never enters memory or a provider prompt.
        if not self._voice_current(identity) or data_epoch != self.data_epoch:
            return
        self.voice_completed_versions[identity.source] = max(
            version, self.voice_completed_versions.get(identity.source, version))
        message = {**message, "_voice_context": (identity, data_epoch, version)}
        if not self._defer_voice_message(message, speech_end):
            await self._route_message(message, speech_end)

    async def _flush_pending_voice(self, source):
        if source not in self.pending_voice or self._voice_busy(source):
            return
        message, speech_end = self.pending_voice.pop(source)
        if not self._defer_voice_message(message, speech_end):
            await self._route_message(message, speech_end)

    async def _route_message(self, message, speech_end):
        if self._defer_voice_message(message, speech_end):
            return
        if message["source"].startswith("microphone"):
            # A spoken approval phrase answers a pending tool call instead of starting a reply.
            # A held older turn cannot authorize a tool that became pending later.
            approvals_current = ("_voice_context" not in message
                or self.tasks.approvals <= message.get("_voice_approval_ids", frozenset()))
            if not message.get("_voice_deferred") and approvals_current and await self.tasks.handle_voice(message):
                return
            config = self.settings.raw()
            if config["mode"] == "conversation" or await self._should_reply(message, config):
                if self._defer_voice_message(message, speech_end):
                    return
                await self.submit_message(message, speech_end)
            elif config["mode"] == "proactive" and config["allow_proactive"] and triage(message['text'])['reason'] != 'silence_request':
                await self._consider_proactive(message, speech_end)
            else:
                await self.emit("decision", {"action": "observe", "reason": "listen_requires_request",
                                             "source_ids": [message["id"]]}, message["trace_id"])
                self._schedule_compression()
        else:
            await self._consider_proactive(message, speech_end)

    async def chat(self, text):
        async with self._session_lock:
            self.note_interaction()
            trace_id = uuid.uuid4().hex
            scope = (self.session_id, self.epoch, self.data_epoch)
            message = self.memory.add_message("user", text, "text", self.session_id, trace_id)
        await self.emit("user_message", {**message, "source_ids": [message["id"]]}, trace_id)
        if scope != (self.session_id, self.epoch, self.data_epoch) or self._session_switching:
            return {"id": message["id"], "trace_id": trace_id, "discarded": True}
        await self._remember_explicit(message)
        if scope != (self.session_id, self.epoch, self.data_epoch) or self._session_switching:
            return {"id": message["id"], "trace_id": trace_id, "discarded": True}
        await self.submit_message(message, time.time())
        return {"id": message["id"], "trace_id": trace_id}

    async def submit_message(self, message, speech_end):
        scope = (self.session_id, self.epoch, self.data_epoch)
        if self._session_switching or message["session_id"] != self.session_id:
            return
        await self.interrupt("new_request")
        await self.pause_background()
        if self._session_switching or scope != (self.session_id, self.epoch, self.data_epoch):
            return
        if self._defer_voice_message(message, speech_end):
            return
        self.reply_task = asyncio.create_task(self._respond(message, speech_end, False))

    # Reply decisions, context assembly and streaming answers live in reply.Responder.
    @property
    def proactive_seen(self):
        return self.responder.proactive_seen

    async def _should_reply(self, message, config):
        return await self.responder.should_reply(message, config)

    async def _remember_explicit(self, message):
        return await self.responder.remember_explicit(message)

    async def add_memory_checked(self, text, source_ids=None, trace_id=""):
        return await self.responder.add_memory_checked(text, source_ids, trace_id)

    async def _consider_proactive(self, message, speech_end):
        return await self.responder.consider_proactive(message, speech_end)

    def _build_context(self, message, config, proactive=False, semantic=None, tools=None):
        return self.responder.build_context(message, config, proactive, semantic, tools)

    async def _respond(self, message, speech_end, proactive):
        return await self.responder.respond(message, speech_end, proactive)

    async def _semantic_context(self, message, config):
        return await self.responder.semantic_context(message, config)

    async def interrupt(self, reason="user"):
        interrupt_started = time.perf_counter()
        self.generation += 1
        await self.pause_background()
        task = self.reply_task
        self.reply_task = None
        if task and task is not asyncio.current_task() and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self.trace_times.clear()
        # Only the latest stop command can produce a receipt; it cannot restore state.
        pending_stop = self.player.stop(interrupt_started)
        await self.emit("interrupt", {"reason": reason, **{key: pending_stop[key]
                        for key in ("interrupt_id", "generation", "session_id")}}, persist=False)
        await self.set_state("listening" if self.listening else "idle")

    # Spoken reply delivery lives in playback.Playback; these names stay on
    # Runtime for the API, task manager and tests.
    @property
    def playing(self):
        return self.player.playing

    @property
    def played_texts(self):
        return self.player.played_texts

    @property
    def audio_cache(self):
        return self.player.audio_cache

    @property
    def playback_references(self):
        return self.player.playback_references

    @property
    def playback_items(self):
        return self.player.playback_items

    @property
    def active_audio_id(self):
        return self.player.active_audio_id

    @property
    def pending_stop(self):
        return self.player.pending_stop

    @property
    def echo(self):
        return self.player.echo

    async def _speak_worker(self, queue, trace, generation, speech_end, config, source_ids=None):
        return await self.player.speak_worker(queue, trace, generation, speech_end, config, source_ids)

    async def playback(self, playing, *, audio_id="", generation=None, session_id="",
                       sequence=0, interrupt_id="", client_elapsed_ms=None, had_audio=False):
        return await self.player.receipt(playing, audio_id=audio_id, generation=generation,
                                         session_id=session_id, sequence=sequence, interrupt_id=interrupt_id,
                                         client_elapsed_ms=client_elapsed_ms, had_audio=had_audio)

    # Background memory maintenance lives in memory_jobs.MemoryJobs; these
    # entry points stay on Runtime for the API, tests and instance overrides.
    @property
    def compression_task(self):
        return self.memory_jobs.compression_task

    @property
    def memory_extraction_task(self):
        return self.memory_jobs.extraction_task

    @property
    def memory_extraction_epoch(self):
        return self.memory_jobs.extraction_epoch

    def _schedule_compression(self):
        self.memory_jobs.schedule()

    async def pause_background(self):
        await self.memory_jobs.pause()

    async def _background_cycle(self):
        await self.memory_jobs.cycle()

    def memory_extraction_status(self):
        return self.memory_jobs.status()

    async def request_memory_extraction(self, session_id=None):
        return await self.memory_jobs.request(session_id)

    async def extract_memories(self, session_id=None):
        return await self.memory_jobs.extract(session_id)

    async def _index_pending(self):
        await self.memory_jobs.index_pending()

    async def _compress(self):
        await self.memory_jobs.compress()

    def _foreground_busy(self):
        return (self._session_switching or self.mic_speaking or self.playing or (self.reply_task and not self.reply_task.done())
                or any(not task.done() and task is not asyncio.current_task() for task in self.final_tasks))

    def session_state(self):
        return {"active_session_id": self.session_id, "sessions": self.memory.sessions()}

    def note_interaction(self):
        """Allow configured background maintenance after an explicit user action."""
        self._background_enabled = True

    async def activate_session(self, session_id):
        async with self._session_lock:
            if not isinstance(session_id, str) or self.memory.session(session_id) is None:
                raise ValueError("会话不存在或已删除。")
            if session_id == self.session_id:
                self.note_interaction()
                return {"session_id": self.session_id}
            return await self._switch_session(session_id)

    async def reset_session(self):
        async with self._session_lock:
            return await self._switch_session(None)

    async def _switch_session(self, session_id):
        # Revoke every asynchronous identity before the first cleanup await. A
        # provider swallowing cancellation can no longer write/emit/start tools.
        self._session_switching = True
        self.epoch += 1
        self.data_epoch += 1
        self.generation += 1
        self.memory_jobs.revoke()
        reply, self.reply_task = self.reply_task, None
        if reply and reply is not asyncio.current_task() and not reply.done():
            reply.cancel()
        try:
            await self.tasks.suspend_for_session()
            await self.correction_voice.cancel()
            await self._invalidate_audio(timeout=.25)
            await self.interrupt("new_session" if session_id is None else "session_changed")
            if reply:
                await self._wait_session_cleanup([reply])
            self.recent_transcripts.clear()
            self.proactive_seen.clear()
            self.played_texts.clear()
            self.generated_texts.clear()
            target = session_id if session_id is not None else self.memory.new_session()
            self.session_id = self.memory.activate_session(target)
            self.note_interaction()
            await self.emit("session", {"session_id": self.session_id})
            return {"session_id": self.session_id}
        finally:
            self._session_switching = False

    async def before_delete(self):
        self.data_epoch += 1
        self.epoch += 1
        # Idle tasks keep no intermediate copies of text that is about to be deleted.
        await self.tasks.invalidate()
        await self.correction_voice.cancel()
        self.memory.purge_task_bodies()
        for queue in tuple(self.subscribers):
            while not queue.empty():
                queue.get_nowait()
        await self.interrupt("data_deleted")
        await self._invalidate_audio()
        self.pending_desktop = None
        self.played_texts.clear()
        self.generated_texts.clear()
        self.recent_transcripts.clear()
        self.proactive_seen.clear()
        self.trace_times.clear()

    async def _housekeeping(self):
        next_cleanup = 0
        while True:
            config = self.settings.raw()
            now = time.time()
            if now >= next_cleanup:
                self.memory.cleanup(config.get("log_retention_days", 30))
                cutoff = now - config.get("recording_retention_days", 7)*86400
                for path in (self.data_dir / "recordings").glob("*.wav"):
                    if path.stat().st_mtime < cutoff:
                        path.unlink(missing_ok=True)
                self.player.prune(now)
                next_cleanup = now + 60
            if self._background_enabled and not self._foreground_busy():
                self._schedule_compression()
            await asyncio.sleep(5)
