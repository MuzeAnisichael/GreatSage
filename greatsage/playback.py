"""Spoken reply delivery: synthesis per sentence, issued clips, client receipts and echo references.

Runtime keeps generation, session and data-epoch identities; this module only accepts clips
and receipts that still match them, so an interrupted or switched reply cannot resume playing
or restore an echo reference.
"""
from __future__ import annotations

import asyncio
import time
import uuid
from collections import deque

from .budget import TokenCounter
from .echo import EchoGuard, decode_reference

CLIP_TTL_SECONDS = 180
STOP_RECEIPT_TTL_SECONDS = 60


class Playback:
    """Clip cache and receipt state for one Runtime."""

    def __init__(self, runtime):
        self.runtime = runtime
        self.playing = False
        self.played_texts = deque(maxlen=8)
        self.audio_cache: dict[str, tuple[float, bytes, str]] = {}
        self.playback_references: dict[str, tuple[float, bytes]] = {}
        self.playback_items: dict[str, dict] = {}
        self.playback_index = -1
        self.active_audio_id = None
        self.pending_stop = None
        self.echo = EchoGuard()

    def stop(self, started):
        """Drop every issued clip; only the newest stop command can later produce a receipt."""
        rt = self.runtime
        self.playing = False
        self.audio_cache.clear()
        self.playback_references.clear()
        self.playback_items.clear()
        self.playback_index = -1
        self.active_audio_id = None
        self.echo.clear()
        self.pending_stop = {"interrupt_id": uuid.uuid4().hex, "generation": rt.generation,
                             "session_id": rt.session_id, "data_epoch": rt.data_epoch,
                             "started": started}
        return self.pending_stop

    def prune(self, now):
        self.audio_cache = {k: v for k, v in self.audio_cache.items() if now-v[0] < CLIP_TTL_SECONDS}
        self.playback_references = {k: v for k, v in self.playback_references.items()
                                    if now-v[0] < CLIP_TTL_SECONDS}
        self.playback_items = {k: v for k, v in self.playback_items.items() if now-v["created"] < CLIP_TTL_SECONDS}
        if self.pending_stop and time.perf_counter() - self.pending_stop["started"] > STOP_RECEIPT_TTL_SECONDS:
            self.pending_stop = None

    async def speak_worker(self, queue, trace, generation, speech_end, config, source_ids=None):
        rt = self.runtime
        index = 0
        session_id = rt.session_id
        while True:
            text = await queue.get()
            if text is None:
                return True
            if generation != rt.generation:
                return False
            started = time.time()
            translation_snapshot = None
            try:
                voice_text = text
                if config.get("voice_language") != config.get("output_language"):
                    language = config["voice_language"]
                    translation = [
                        {"role": "system", "content": f"Translate the input into {language}. Output only the translation."},
                        {"role": "user", "content": text}]
                    llm = rt._provider("llm")
                    if TokenCounter(llm, rt.data_dir).count(translation) > llm.get("context_tokens", 8192) - llm.get("max_tokens", 768) - 128:
                        raise ValueError("语音翻译文本超过上下文预算，保留文字输出。")
                    translation_snapshot = await rt.snapshot_request(trace, 'voice_translation', translation, list(source_ids or []), provider=llm)
                    voice_text = ""
                    async for item in rt.providers.stream_chat(llm, translation):
                        if generation != rt.generation:
                            return False
                        voice_text += item.get("text", "")
                        if item.get('usage'):
                            await rt.emit('usage', {'component': 'llm', 'purpose': 'voice_translation', 'usage': item['usage'], 'source_ids': list(source_ids or [])}, trace)
                    rt.memory.finish_snapshot(translation_snapshot, 'completed')
                    translation_snapshot = None
                result = await rt.providers.synthesize(rt._provider("tts"), voice_text, config["voice_language"])
            except asyncio.CancelledError:
                if translation_snapshot: rt.memory.finish_snapshot(translation_snapshot, 'cancelled')
                await rt.emit('usage', {'component': 'llm' if translation_snapshot else 'tts', 'purpose': 'voice_translation' if translation_snapshot else 'speech', 'remote_usage': 'unknown_after_cancellation'}, trace)
                raise
            except Exception as exc:
                if translation_snapshot: rt.memory.finish_snapshot(translation_snapshot, 'failed')
                await rt.emit("error", {"message": str(exc), "component": "tts", "fallback": "text_only"}, trace)
                return False
            if generation != rt.generation:
                return False
            key = uuid.uuid4().hex
            self.audio_cache[key] = (time.time(), result["audio"], result["mime"])
            try:
                reference = await asyncio.to_thread(decode_reference, result["audio"], result["mime"])
                if generation != rt.generation:
                    return False
                self.playback_references[key] = (time.time(), reference)
            except (ValueError, RuntimeError):
                await rt.emit("echo_reference_unavailable", {"component": "tts"}, trace)
            if generation != rt.generation or session_id != rt.session_id:
                return False
            rt.trace_times.setdefault(trace, speech_end)
            self.playback_items[key] = {"generation": generation, "session_id": session_id,
                                        "index": index, "trace_id": trace, "text": voice_text,
                                        "source_ids": list(source_ids or []), "created": time.time(),
                                        "sequence": -1, "finished": False}
            await rt.emit("audio", {"url": f"/api/audio/{key}", "mime": result["mime"], "text": voice_text,
                                    "index": index, "audio_id": key, "generation": generation,
                                    "session_id": session_id}, trace, False)
            await rt.emit("metrics", {"component": "tts", "synthesis_ms": round((time.time()-started)*1000),
                                     "audio_ready_ms": round((time.time()-speech_end)*1000),
                                     "usage": result.get("usage", {}), "index": index}, trace)
            index += 1

    async def receipt(self, playing, *, audio_id="", generation=None, session_id="",
                       sequence=0, interrupt_id="", client_elapsed_ms=None, had_audio=False):
        """Accept only issued clips and ordered receipts; stop acknowledgements are metadata only."""
        rt = self.runtime
        if interrupt_id:
            pending = self.pending_stop
            if (playing or not pending or interrupt_id != pending["interrupt_id"]
                    or generation != rt.generation or generation != pending["generation"]
                    or session_id != rt.session_id or session_id != pending["session_id"]
                    or pending["data_epoch"] != rt.data_epoch):
                return False
            self.pending_stop = None
            await rt.emit("metrics", {"component": "playback", "session_id": session_id,
                                     "interrupt_id": interrupt_id,
                                     "interrupt_to_stop_ack_ms": round((time.perf_counter()-pending["started"])*1000),
                                     "client_stop_ms": client_elapsed_ms, "had_audio": had_audio,
                                     "measurement": "client_pause_ack_received"})
            return True
        item = self.playback_items.get(audio_id)
        if (not item or generation != rt.generation or generation != item["generation"]
                or session_id != rt.session_id or session_id != item["session_id"]
                or item["finished"] or sequence <= item["sequence"]
                or item["index"] < self.playback_index):
            return False
        item["sequence"] = sequence
        item["finished"] = not playing
        self.playback_index = item["index"]
        already_playing = self.playing and self.active_audio_id == audio_id
        self.active_audio_id = audio_id if playing else None
        text, trace_id = item["text"], item["trace_id"]
        self.playing = playing
        if playing:
            if already_playing:
                return True  # HTMLMediaElement may emit playing again after a buffering pause.
            reference = self.playback_references.pop(audio_id, None)
            self.echo.clear()
            if reference:
                self.echo.set_reference(reference[1], time.time())
            self.played_texts.append((time.time(), text))
            await rt.set_state("speaking", trace_id)
            if rt.trace_times.get(trace_id) is not None:
                first_audio_ms = round((time.time()-rt.trace_times[trace_id])*1000)
                rt.trace_times[trace_id] = None
                await rt.emit("metrics", {"component": "playback",
                                         "first_audio_ms": first_audio_ms,
                                         "client_event_to_playing_ms": client_elapsed_ms,
                                         "audio_id": audio_id, "source_ids": item["source_ids"],
                                         "measurement": "client_playing_ack_received"}, trace_id)
        else:
            self.audio_cache.pop(audio_id, None)
            self.playback_references.pop(audio_id, None)
            self.echo.clear()
            await rt.set_state("responding" if rt.reply_task and not rt.reply_task.done()
                               else "listening" if rt.listening else "idle", trace_id)
            if rt.pending_desktop and not rt.mic_speaking:
                pending, rt.pending_desktop = rt.pending_desktop, None
                await rt._consider_proactive(*pending)
        await rt.emit("playback", {"playing": playing, "text": text, "audio_id": audio_id,
                                  "generation": generation, "session_id": session_id,
                                  "index": item["index"], "sequence": sequence,
                                  "source_ids": item["source_ids"]}, trace_id)
        return True
