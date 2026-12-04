# GreatSage 实现架构

更新于 2026-11-18。v0.9 在资料工作台上增加跨天接续简报、口述纠正和逐版本保存审批。LangChain、LangGraph、MCP、Pipecat、LangMem 与 Deep Agents 保留各自的职责。实现位置见[代码导航](code-map.md)，本轮验收边界见[v0.9 方案](v0.9-plan.md)，交付状态见[项目现状](project-status.md)。

## 1. 组成与调用关系

```mermaid
flowchart LR
    Mic[麦克风] --> Capture[Windows 音频采集]
    Desktop[系统 / 指定进程] --> Capture
    Capture --> Echo[来源区分与回声抑制措施]
    Echo --> Pipe[Pipecat 分音源管线]
    Pipe --> VAD[WebRTC VAD 与分段]
    VAD --> ASR[本地或 API 分段识别]
    Pipe --> Streaming[可选 Deepgram 流式识别]
    Streaming --> Turn[本地与远端双端点确认]
    Text[手动文字输入] --> Runtime[Runtime 回应策略]
    ASR --> Runtime
    Turn --> Runtime
    Runtime <--> Memory[SQLite 记忆与摘要]
    UI --> Sessions[显式会话切换与关联任务]
    Sessions --> Runtime
    Sessions --> Memory
    Runtime -. 空闲后台单批 .-> Extract[LangMem 结构化提取]
    Extract --> LLM
    Extract --> Validate[来源与证据复核／确认策略]
    Validate --> Memory
    Skills[本地 Skill 指令与资料] --> Runtime
    Runtime --> LLM[LangChain 流式模型适配]
    LLM --> Output[文字与分句语音输出]
    Output --> UI[控制台与桌宠]
    UI --> Runtime
    Runtime --> Events[事件与审计]
    Events --> UI
    Materials[Markdown 资料] --> Memory
    Runtime --> Tasks[LangGraph 后台任务]
    Tasks --> LLM
    Tasks -->|研究任务| Select[冻结范围内的本地词法选材]
    Select --> Research[Deep Agents 固定双角色研究]
    Research --> LLM
    Tasks --> Artifacts[纪要／待办／文档产物]
    Artifacts --> ReviewUI[引用定位／版本差异／用户纠正]
    Sessions --> Scope[本机会话日期与选定资料]
    Scope --> Brief[原句分类与简报局部修订]
    Brief --> Artifacts
    Mic --> Dictate[显式录制与独立转写]
    Dictate --> Draft[可编辑纠正草稿]
    Draft -->|用户提交| Brief
    ReviewUI --> Tasks
    Tasks --> Policy[权限层与审批]
    Policy --> Tools[工作目录内的本地工具]
    Policy --> MCP[MCP HTTP 外部工具]
    Tasks --> Inspector[本地运行监控]
    Events --> Inspector
```

Electron 管理主窗口、桌宠、托盘和本地服务生命周期；Python 服务管理音频、模型、记忆和事件。两者通过回环 HTTP 与 WebSocket 通信。采集线程不等待 ASR 或 LLM 网络请求。

**一次跨天接续。** 用户先打开已保存的项目会话。前端预览本机时间范围和记录条数，创建带 `profile=continuation` 的研究任务。后端冻结来源并选材，将原文拆成带编号的句子交给模型分类，再将选中句子的原文与引用渲染到固定栏目。用户提交纠正时，模型提出目标条目和局部替换，后端核验定位、原值与纠正来源，原子追加同一文档版本。工作台显示父子版本差异。写文件沿用研究任务的保存审批，在执行前复核版本、内容哈希及来源。[接续方案](v0.9-plan.md) · [实现](../greatsage/continuation.py)

**录音和草稿的生命周期。** 录制与常规监听互斥，独立的 `AudioCaptureManager` 只打开所选麦克风。收到第一帧才报告录制成功，用户点击停止后才调用设置中的分段 ASR。每次录音绑定会话、简报和版本，另记录数据代际及设置版本。取消、超时、切换目标或关闭编辑器会使旧响应失效。PCM 仅短时驻留内存，识别文字先交给编辑框，用户提交后才会持久化为纠正来源。[后端](../greatsage/correction_voice.py) · [编辑器](../ui/correction-voice.js)

| 文件／目录 | 责任 |
| --- | --- |
| desktop/main.cjs、preload.cjs | 窗口、托盘、受限桌面接口、本地后端启动与连接凭据 |
| ui/ | 控制台、桌宠、语音播放、状态和日志展示 |
| greatsage/server.py | 有认证的本地 HTTP／WebSocket 接口与输入校验 |
| greatsage/runtime.py | 音频任务、会话切换与消息路由；后台记忆、播放和回答分别转发到 memory_jobs、playback、reply |
| greatsage/reply.py | 旁听／主动回应判断、显式记忆与冲突检查、上下文组装、流式回答与工具请求 |
| greatsage/playback.py | 分句合成与翻译、已签发音频缓存、客户端播放／停止回执、回声参考设置与过期清理 |
| greatsage/memory_jobs.py | 空闲时摘要压缩、LangMem 提取、向量索引及其身份复核与失败标记 |
| greatsage/sessions.py、ui/session-workspace.js | 持久当前会话入口、会话元数据与显式切换；不复制会话正文 |
| greatsage/audio.py、winloopback.py | 麦克风、系统／进程回环、PCM 转换与线程队列 |
| greatsage/echo.py | 播放参考及自身声音抑制；不是完整 AEC |
| greatsage/segmentation.py | 30 ms VAD 帧、预留音频、临时快照、静音结束与最长分段 |
| greatsage/voice_pipeline.py | Pipecat 帧、分音源身份、串行处理、背压和关闭 |
| greatsage/voice_turns.py | 本地话轮记录、稳定 turn_id、有界待确认队列与活动元数据 |
| greatsage/voice_status.py / ui/voice.js | 共享音源元数据、恢复动作与首页／监控的故障处理入口 |
| greatsage/streaming_asr.py | 官方 Deepgram SDK 薄适配、单连接、显式语言与凭据、安全失败 |
| greatsage/providers.py | 流式 LLM、ASR、TTS、本地模型准备与受控错误 |
| greatsage/chat_models.py | LangChain OpenAI／Ollama 聊天适配，复用应用连接池与凭据 |
| greatsage/agent_graph.py | LangGraph 纪要／操作／研究图、SQLite 控制 checkpoint 和审批恢复 |
| greatsage/research.py | 研究来源快照、累计预算、证据复核、文档渲染及审批保存协调 |
| greatsage/source_selection.py | 用户所选范围冻结、本地词法排序、固定／排除与完整范围预算检查 |
| greatsage/delegation.py | Deep Agents 委派／Skills 薄适配；固定两个只读子角色与现有模型传输 |
| greatsage/mcp_tools.py | 官方 SDK 的显式发现、定义版本、参数校验与受控 HTTP 调用 |
| greatsage/inspector.py、ui/inspector.js | 本地状态、消息／上下文和记忆元数据检查 |
| greatsage/settings.py | 配置校验、环境变量、DPAPI 密钥与原子提交 |
| greatsage/memory.py | 持久化、检索、摘要、来源关系、修正与删除 |
| greatsage/structured_memory.py | 无模型依赖的提取持久化、候选、精确实体分组、证据与旧来源抑制 |
| greatsage/memory_extraction.py | LangMem schema／提取适配，只返回提案；复用当前模型传输与计量 |
| greatsage/skills.py | 只读技能注册、选择、版本与引用边界 |
| greatsage/semantic.py、budget.py | 版本化向量索引、混合检索与模型输入预算 |
| greatsage/decisions.py、background.py | 结构化回应策略、有限批次及失败退避 |
| greatsage/audit.py | 受控请求快照、凭据移除、导出与来源失效 |
| greatsage/materials.py（v0.3） | Markdown 导入、分块、版本、重新扫描和片段检索 |
| greatsage/artifacts.py、artifact_review.py | 产物版本与修订血缘、引用定位、有界文本差异、待办和 Markdown 导出；不做语义事实认证 |
| greatsage/workflows.py（v0.3） | 纪要抽取的提示与 JSON Schema、条目清理、合并和渲染 |
| greatsage/task_store.py | 任务／步骤／工具账本的 SQLite 持久化，复用 MemoryStore 的数据库与锁 |
| greatsage/tasks.py（v0.3） | 任务执行、模型调用重试、审批、取消与恢复协调 |
| greatsage/tools.py（v0.3） | 工具定义、效果分级、授权决策、工作目录沙箱、执行与撤销 |
| ui/work.js（v0.3） | 任务、资料、产物、审批和工具设置界面 |
| ui/memory.js、audit.js | 记忆来源、冲突、历史浏览、索引和审计控件 |
| ui/structured-memory.js | 提取设置／状态、候选确认／拒绝、实体关系和原文证据；复用记忆修改／删除 |

存储层的 `TaskStoreMixin` 从 `task_store.py` 注入 `MemoryStore`，不再经 `tasks.py` 导入任务执行依赖。`SessionsMixin` 仅增加当前会话指针和元数据查询；`StructuredMemoryMixin` 同样只依赖本地存储与哈希辅助，不为读取实体或记忆而加载 LangMem；LangMem 管理器只在真正提取时创建。`tasks.py` 保留原符号兼容入口。目录按当前职责组织，较大的 Runtime／路由拆分随对应功能迁移进行，避免无关搬迁。

## 2. 音频与实时响应

每个音源保留来源标记，转换为单声道 16 kHz PCM16，进入有界队列。用户选择麦克风和至多一个桌面音源；指定程序模式包括该程序的进程树。设备或进程重新启动后，应刷新并重新选择当前 ID。

每源使用 Pipecat `PipelineWorker`，VAD 产生开始、临时快照、最终片段和丢弃事件。原 API／本地路径仍以快照请求识别，最终片段串行保序；长语句达到上限后分段并保持“仍在说话”。选择 Deepgram 时，PCM 经官方 SDK 流式发送，先按 30 ms 切分并记录包含静音的完整 PCM 时间轴，再用转写区间匹配最早未确认话轮。稳定片段先聚合，必须本地结束，且远端端点已覆盖本地人声末尾，或稳定区间完整覆盖本地结束边界，才能逐轮串行提交。Finalize ACK 不保证返回，服务时间戳也不是声卡样本级精度；这些条件是保守判定，不是绝对精准的说话人边界。临时文字不能发起回答或工具；短噪声的本地丢弃不能被云端转写升级为命令。

前一轮等待确认时可以继续说话，每源最多保留四个较早的待确认话轮加当前轮次。已确认原文及显式记忆按原流程保存；该源仍在说话或有未完成转写时，回应触发延后并只保留最新一轮，待确认内容处理完后再按原预设判断是否回答。稳定 `turn_id` 让上一轮 final 回到原转写行；`speech_phase`／`pending_turns` 区分正在收音、等待确认与空闲，不在状态面板暴露转写正文。语音审批绑定开口时已存在的工具调用，延后的旧语音也不得批准后来出现的审批。

管线固定来源、会话与代际，有界排队并在关闭时使回调立即失效。普通分段识别丢帧后重建该源管线；流式丢帧、积压、待确认队列满、区间跨界等明确归属歧义，或本地结束后超过 15 秒仍未确认时停止该源。采集仍在运行时，显式单源重试先失效旧身份、清理旧缓冲及任务，再有界关闭并重建该源管线；只接受新的音频，不改变其他音源，不自动重连重放或换提供商。设备／进程采集停止仍要求检查来源并重新开启监听，配置错误指向设置。真实连续语音与 Deepgram 服务尚未验证这些边界，证据见 [validation-v0.5.md](validation-v0.5.md)。录音开启时额外 PCM 缓存有界；超长轮次保留文字、跳过残缺录音。

框架 tracing、RTVI、转写正文日志和环境脚本 `PIPECAT_SETUP_FILES` 均停用。Pipecat 1.13 在 Python 3.11 上使用其官方 `wait_for2` 兼容补丁。版本、许可和 SDK 默认行为见[v0.5 方案](v0.5-plan.md)。

每个 30 ms 帧都传入 VAD 更新内部状态，再应用 RMS 门限。音源带累计采样序号；丢帧会重置对应分段并拒绝此前进行中的 ASR 结果，避免拼接不连续话语。参考回声在长批次内按 20 ms 分别判断，保留独立人声帧。全部采集线程退出会回报 Runtime 并结束监听，旧代际通知不影响新采集。

麦克风开始说话时可取消回复和播放。采集启停、会话切换与数据删除使用代际标记：旧回调、旧队列项与迟到的 ASR 结果会被拒绝。删除另有数据代际，用于阻止旧回答正文再次写入或广播；普通用户打断仍保留已显示的部分回答。

自身声音处理组合使用进程排除、播放参考与桌面音源文本去重。麦克风仅采用保守的声学抑制，不按转写文字相似度判定回声，以保留用户复述、确认或纠正助手回答的机会。不同播放格式、扬声器声学路径、噪声和重叠发言会影响效果；该机制不是完整自适应声学回声消除，仍需要针对本机的真实语音验证。

## 3. 预设与输入边界

- 手动文字是直接请求；麦克风在对话预设中直接触发回应。
- 旁听明确叫名／请求走快速路径；含糊问题和转述结合短上下文与全局指令进行结构化 LLM 判断，最多 3 秒。失败保持安静，可关闭语义判断使用规则。
- 主动预设同时要求允许主动回应，并经过冷却时间、前台忙闲和模型相关性判断；5 分钟内标准化后完全相同的观察不重复触发。
- 模型返回 `[SILENT]` 时保持安静；该标记即使跨流式片段返回也不进入文字或语音输出。
- 桌面音频是 observation。全局指令、Skill 方法、历史和观察数据的优先关系由系统提示明确区分。
- 所有预设都不创建定时提醒。v0.2 没有工具执行能力；v0.3 只在用户的文字或麦克风请求中向模型提供工具，旁听和主动回应不提供（见第 9 节）。

当前判断包含启发式规则和模型输出，不能保证每次提问识别与主动插话都合适。后续应使用真实会话样本评估误触发与漏触发。

## 4. 模型适配与输出

ASR、LLM、TTS 分别选择服务与凭据，可以组成全 API、本地或混合链路。默认配置是起点，不代表提供商一定支持某个模型的全部能力；语音识别、语言模型和语音合成要分别验证。

本地 ASR 的准备操作允许下载模型；开始聆听只加载已缓存模型。Ollama 是独立运行服务。模型下载、初始化和预热不计为已经完成语音质量或实时性验收。

LLM 内容逐段送往界面，适合朗读的片段进入语音队列。TTS 失败会记录错误并继续保留文字回答；语言设置不同时可增加一次语音文本翻译调用。音频生成与客户端实际起播分别记录，打断会停止播放并清理待播缓存。

## 5. 上下文与后台工作

近期原文、有效长期记忆、历史检索、摘要和 Skill 内容在预算内组合。长期记忆包含显式记录及按策略生效的提取；pending 候选不进入回答或向量检索，生效提取携带实际原文证据。已准备且适用的 cl100k/o200k 编码计数包含消息封装估计；未知模型继续以 JSON UTF-8 字节上界预算。强制指令、主动前缀、输出容量与协议余量同时计入。

压缩与正常回答使用同一提供商适配接口，但后台压缩让出前台交互。保存摘要前重新验证来源。具体结构和删除规则见 [memory-design.md](memory-design.md)。

后台每轮至多压缩一批、提取一批、索引 4 条记录；前台说话或最终识别／回复时让出资源。失败按 5–300 秒退避，界面可重试。v0.8 重启只恢复会话入口；明确聊天、切换会话、开启监听或手动维护等交互后，才允许按既有开关调度后台维护。届时根据 SQLite 未覆盖来源／未处理提取来源／未建索引记录继续，不重放旧回答或自动恢复模型任务。嵌入有独立开关与凭据，文本按 UTF-8 切块，索引按 provider/base URL/model/chunk version 隔离。前台嵌入和本地扫描共享等待上限；扫描分批检查截止时间，超时回退词法。

### v0.6 提取与本地记忆边界

`memory_extraction_enabled` 默认关闭；开启后使用当前聊天模型与已有凭据。`memory_confirmation` 默认 `mostly`，另有 `auto` 和 `necessary`；三档规则、冲突限制及删除行为统一见 [记忆设计](memory-design.md)。手动提取也要求开关已保存启用，HTTP 只安排当前会话的一批工作，不等待模型结束。

LangMem 0.0.30 的 `create_memory_manager` 复用结构化抽取和 schema 校验；只启用插入提案、单步调用，禁用更新／删除、远端追踪及隐式模型重试。`ProviderMemoryModel` 将 schema 输出接到已有 `Providers.stream_chat`，不是业务工具执行入口：提取模块没有数据库或工具执行器，也不能自行批准候选。依赖与许可见 [third-party.md](third-party.md)。

每批最多 8 条稳定的 `user` 文字／麦克风原文，最多 24 项提案。先选择预算内的完整原文，再核对框架实际请求预算；助手、系统、工具与桌面旁听不作为提取来源，任意 metadata 不发送给模型。Runtime 在请求和提交边界复核会话、设置与取消／数据代际；存储事务再次复核原文身份、内容哈希、版本及逐字引用，和候选、依赖、结构及处理进度一并提交。前台请求、设置变更、会话切换或删除会使旧批次失效；即使提供商迟到返回也不能写入旧结果。

放不进预算的单条原文按 `budget_version` 持久标为延后，使后续短来源可以继续；延后不等于处理成功或遗忘，容量／计数方式等预算条件改变后可重试。只有合法 `MemoryFact` 或显式 `NoMemory` 输出才能完成一批，普通正文不被误当成“没有记忆”。取消使用有界等待，未退场的旧提取任务继续占位以避免无限启动替代任务；前台不等待该提供商无限收尾。

实体与关系是本地结构化记录的列表视图，按精确名称与类型归组，没有图数据库、别名合并或同名消歧。逐字引用证明摘录来自给定原文，不证明提取的事实或推理正确；具体边界与旧来源整体抑制的保守取舍见 [记忆设计](memory-design.md)。

## 6. 事件与可审计性

每次交互的 trace ID 连接输入、行为决策、上下文、模型调用、文字输出与播放。持久事件保留来源 ID、配置哈希、Skill／资源版本、模型信息、用量和各阶段耗时；临时转写和逐字 delta 主要用于实时显示，稳定原文与最终回答进入历史。

常见事件包括：

| 事件 | 用途 |
| --- | --- |
| transcript、speech_start | 临时／最终识别与语音开始 |
| user_message、observation_message | 稳定用户输入或旁听内容 |
| decision | 回应、观察或延后及可检查的原因 |
| context、usage、metrics | 实际来源、版本、用量和阶段时延 |
| response_start/delta/done | 文字流与完成／中断状态 |
| audio、playback、interrupt | 语音就绪、播放回执与打断 |
| compression_start/done、memory_updated | 压缩来源与数据变化 |
| memory_extraction（v0.6） | 提取阶段、数量与安全错误码；候选正文由记忆详情单独读取 |
| stream_reset | 慢客户端丢失连续事件后明确要求重载状态 |
| session | 当前会话已切换；前端重载对应历史并使旧详情请求失效 |
| error | 服务或管线异常及可用的降级信息 |
| task_updated、task_finished、task_deleted（v0.3） | 任务状态与步骤进度（只推送，不写日志）、结束结果、删除 |
| approval_requested、approval_resolved、approval_hint（v0.3） | 待确认操作、审批结果、语音确认的提示 |
| tool_call（v0.3） | 工具名、效果、操作对象、状态、授权决策和错误；完整参数保存在任务的工具调用记录中 |
| materials_updated、artifact_updated、artifact_export（v0.3） | 资料、产物变化与导出 |
| agent_node、mcp_updated（v0.4） | 图节点控制状态、外部工具目录变化与监控刷新 |
| research_validation（v0.7） | 角色、工具、schema 路径、校验类别、调用序号和是否进行有限格式修正；不含被拒绝的参数值 |

慢订阅者优先丢弃普通日志事件，不能维持完整文字流时发送显式重载标记，避免界面误认为缺段内容完整。审计记录系统实际输入和结果，不声称能读取模型内部思维链。

语言模型调用保存不可变请求元数据；全文快照默认关闭。开启后存入实际 messages、配置和注入 Skill 文本，移除应用凭据，单条正文最多 256 KB，超出则仅留元数据。正文可以显式查看或导出。删除/修正来源会清理对应正文，日志保留期同时清理快照；启动时将中途请求标为 interrupted_restart。API/ASR/TTS 的用量仍通过事件记录，快照不保存原始音频。不保证外部模型再次调用产生同样输出。

记忆与审计 API：`/api/memory/index`、`/api/memory/reindex`、`/api/background/retry`、`/api/tokenizer[/prepare]`、`/api/memory/conflicts`、`/api/records/{id}`、`/api/history/page`、`/api/audit/{id}` 及其显式 export 操作。v0.6 增加 `/api/memory/candidates`、`/api/memory/candidates/{id}/resolve`、`/api/memory/entities[/{id}]`、`GET/POST /api/memory/extraction`；全部复用本地认证和原有修改／删除边界。

## 7. 配置、凭据与本地接口

配置更新先验证完整合并结果，再写入原子快照。UI 输入的密钥由当前 Windows 用户 DPAPI 加密到独立版本文件，settings.json 的原子替换是提交点。公开配置只含 key_configured；provider 调用阶段才取得明文。

环境变量先查询当前进程；Windows 上缺失时只查询用户注册表中的指定变量名。手动保存的密钥优先于环境变量，清除本地覆盖值后恢复环境变量。非 Windows 不静默退回明文密钥文件。

服务仅监听 127.0.0.1。HTTP API 使用本地随机 Bearer 凭据，WebSocket 验证连接凭据和来源；Electron 不向普通网页开放任意 Node.js 或 shell 接口。首版没有远程多用户服务模式。

## 8. 扩展点与尚未完成的能力

提供商适配、音源、回应调度、记忆和桌宠分别分层。MCP HTTP、Pipecat、可选 Deepgram 原生流式 ASR、LangMem／实体列表与固定双角色研究已接入；通用并发／递归多 Agent、完整 AEC、MCP stdio／OAuth 和跨平台桌面采集尚未实现。PyInstaller 冻结后端，electron-builder 提供目录、ZIP 与 NSIS 构建。安装与发行签名的当前边界见[项目现状](project-status.md)；构建成功不能代替干净电脑验收。

## 9. v0.3 资料、任务与工具

这些模块已合入 main，并随 v0.4 alpha 交付。设计理由见 [v0.3 开发方案](v0.3-plan.md)，历史测量见 [v0.3 验证](validation-v0.3.md)。

**资料。**`materials.py` 只接受绝对路径下的 `.md` 文件或目录：

- 跳过隐藏目录和符号链接，最多进入 6 层子目录；单个文件不超过 2 MB，每次最多 500 个。
- 按标题和段落切成约 1200 字的片段。代码块内不在空行处切分，超过 2400 字时才强制切开。每个片段记录标题路径、起止行号和内容哈希。
- 重新扫描时内容有变化就提升版本号，并按删除语义处理旧片段。
- 片段进入独立的 FTS5 索引。开启语义检索后也建立向量，并作为“资料”组进入对话上下文。

**纪要任务。**`TaskManager` 用信号量保证同一时间只运行一个任务，v0.4 中由 LangGraph 驱动下列步骤。每步结果写入原 SQLite 业务表，控制 checkpoint 写入单独数据库；重启将未完成任务标为中断，用户显式继续后从未完成步骤进入：

1. **collect**：收集所选会话原文和资料片段，给每条来源分配 `S1`、`S2` 这样的标记。
2. **extract**：模型按 JSON Schema 输出摘要、要点、决定、待办和未决问题，温度为 0；超出上下文预算时分批抽取再合并。
3. **compose**：程序清理无效标记后渲染纪要和待办 Markdown。
4. **document**：可选。模型撰写文档草稿，程序把不存在的标记替换成 `[来源?]`。

每次模型调用的首字时间、总时间、用量和尝试次数写入步骤详情。服务端临时错误最多重试 2 次；客户端超时不重试。

**工具调用**。只有用户的文字或麦克风请求会向模型提供工具定义：

- 模型返回原生工具调用后，Runtime 创建一个“操作”任务，最多连续 4 轮“执行工具 → 把结果交给模型”。
- 每次调用先校验参数，再由 `tools.decide()` 结合效果分级、设置中的规则和本任务授权，得出允许、询问或拒绝。
- 需要询问时，任务进入等待状态，并发出 `approval_requested`。
- 执行在线程中进行。写入前备份原文件，删除只移到回收区，撤销前核对内容哈希。
- 调用记录按任务和调用 ID 去重，已经结束的调用不会再次执行。重启时仍在运行的调用标为“结果未知”，不会重放。

**接口**。v0.3 新增的接口全部复用本地认证：

- 资料：`/api/materials`（列表）、`/import`、`/rescan`、`/search`、`/{id}`（查看、删除）。
- 任务：`/api/tasks`（列表、新建）、`/{id}`（查看、删除）、`/{id}/cancel`、`/{id}/resume`。
- 审批与工具：`/api/approvals`、`/api/tool-calls/{id}/approve`、`/deny`、`/undo`，以及 `/api/tools`。
- 产物：`/api/artifacts`、`/{id}`（查看、修改、删除）、`/{id}/regenerate`、`/{id}/export`，以及 `/api/todos/{id}`。

## v0.4 迁移：模型与任务编排

`chat_models.py` 使用 LangChain 的 OpenAI 兼容与 Ollama 适配器，`Providers` 继续作为语音／嵌入和聊天事件的应用接口。框架不隐式上传追踪、不隐式重试，也不接管凭据配置。

v0.4 的 `agent_graph.py` 引入两张 LangGraph 图：纪要 `collect → extract → compose → document（可选）`；操作 `单个工具 → 下个工具或模型 → 后续工具或回复`。每个工具单独成为节点，循环仍限制为 4 轮。v0.7 新增下节的研究图，按需加载研究框架；简单对话继续走流式短路径。

图使用 `AsyncSqliteSaver` 同步落盘控制状态，位于运行目录的 `agent-checkpoints.sqlite3`。只存任务 ID、路由、节点和 checkpoint 元数据；异常只存类型，不存消息正文。任务数据库继续保存需要遵循来源删除规则的业务内容，以及操作是否执行过的权威账本。恢复时优先使用图的未完成节点，旧版本无 checkpoint 的任务可以从原步骤记录进入新图。删除任务同时删除它的 checkpoint。

checkpoint 不提供副作用的 exactly-once 保证。调用去重、未知结果不重放和重新授权仍由应用负责。审批使用 LangGraph `interrupt` / `Command(resume=...)`，每个工具节点最多一个中断，checkpoint 中只含调用 ID 与用户批准／拒绝的控制值。等待时释放任务执行位置；批准值绑定调用 ID 并核对本地审批记录。取消、退出和重启会使未执行授权失效，继续任务需要重新确认；删除来源前取消相关运行并清理业务上下文。

### MCP 工具与本地监控

`mcp_tools.py` 复用官方 MCP SDK 的 Streamable HTTP 协议、会话与传输清理。配置最多 4 个服务，每个最多 32 个工具；用户显式发现，单次发现／调用建立并关闭会话，不自动连接或启动服务器进程。发现结果转为应用工具定义，再经过同一参数校验、`tools.decide()`、审批和执行账本，模型不能直接访问 SDK。

MCP 工具统一归为 `external`，不信任服务端的只读提示来降低权限；每次必须点击，不支持语音或持续授权。参数采用 JSON Schema，拒绝外部 schema 引用；执行前重新获取目录并比较服务配置及完整工具描述的哈希。修改配置或停用会清除目录、撤销等待任务，使迟到发现失效。调用发出后断连记为未知，不自动重试，也不再允许该任务发出后续工具。外部服务的能力不受本地工作目录沙箱限制，批准范围应按服务和调用参数判断。

本地认证接口 `/api/mcp/servers`、`/api/mcp/servers/{id}/discover`、`/api/mcp/disconnect` 对应配置状态、显式发现和停用；不启用服务端 sampling、roots 或 elicitation。未来传输／认证扩展仍须保留相同权限边界。

`/api/inspector` 聚合最近任务图状态、请求快照元数据、记忆计数与变更事件。每个新快照记录消息顺序／角色／序列化字节数／指纹、来源类型与版本、输入／工具／schema 估算及输出预留；最多显示 256 条消息目录。正文始终由既有审计入口显式查看，不能因监控页面打开而开启归档。事件到达即递增界面请求代际，丢弃迟到刷新。v0.6 的 `entity_memory` 返回实体数量与提取状态／计数，原文与证据留在记忆详情；v0.7 的 `multi_agent` 返回 `bounded_research`，研究计划、角色进度和待确认项由任务详情展示。

选择这些框架是为了复用供应商协议、持久化编排与标准工具生态；选择薄适配而保留应用边界，是为了让现有 Windows 音频、历史数据、来源失效、权限和桌宠行为继续兼容。固定双角色研究的范围见下节；复杂规划与通用多 Agent 继续按路线图推进，不能把框架接入等同于任意任务自治。

确定性提取错误立即进入 `needs_attention`；暂时性错误最多尝试三次（含首次）后暂停。安全错误码与设置版本保存到运行目录 `memory-extraction-state.json`，同配置下重启保持暂停；手动提取、后台重试或配置更新可恢复。

## v0.7 研究：选定来源 → 固定角色核对 → 审批保存

此闭环已实现，最终 CI、构建与真实模型结果统一记录在 [validation-v0.7.md](validation-v0.7.md)，不能据此节推定版本已发布。用户通过控制台 `POST /api/tasks`（`kind=research`），或显式用户请求中的 `create_research_task` 工具创建任务。来源只包括所选会话与已导入 Markdown 片段；没有联网搜索、任意主机文件读取或子 Agent 写记忆／执行命令能力。文档中的引文会折叠空白并转义伪来源标记，属于规范化展示；逐字连续校验针对生成前的结构化 quote，不意味着渲染后的排版逐字不变。

```mermaid
flowchart TD
    Start["TaskManager.start_research → ResearchWorkflow.start"] -. "_schedule" .-> Run["TaskManager._run → AgentGraphs.run"]
    Run --> Collect["collect：ResearchWorkflow.collect"]
    Collect --> Bind["来源 ID／哈希 + research_sources 关联"]
    Collect --> Research["research：ResearchWorkflow.research"]
    subgraph Inner["临时框架状态：无内层 checkpoint／store"]
        Planner["planner：write_todos 发布计划"] --> First["task → source_researcher"]
        First --> Findings["read_source → submit_findings"]
        Findings --> Second["task → evidence_reviewer"]
        Second --> Review["独立 read_source → submit_review"]
        Review --> Confirm["planner：submit_report 仅确认子报告"]
    end
    Research -. "空 Context 新 task；直接 await" .-> Delegate["run_delegation"]
    Delegate --> Planner
    Confirm --> Validate["validate_report：来源、引文、逐项覆盖校验"]
    Validate --> Compose["compose：render_report → create_artifact"]
    Compose --> Save["save：TaskManager._call export_artifact"]
    Save -. "interrupt 等待逐次点击" .-> UI["产物审阅／批准或拒绝"]
    UI -. "resolve → Command resume" .-> Save
    Save --> Guard["线程入口 guard + 版本／内容哈希复核"]
    Guard --> Write["ToolRunner._export_artifact → _write"]
```

外层 `collect → research → compose → save` 使用原 LangGraph 检查点与任务账本。内层复用 LangChain `create_agent`、`TodoListMiddleware`，以及 Deep Agents 的 `SubAgentMiddleware`、`SkillsMiddleware` 和受限 `FilesystemMiddleware`；并非启用框架默认的全能力代理。`source_researcher` 与 `evidence_reviewer` 按顺序各运行一次，都必须读完选定原文后提交结构化报告；核对者直接收到实际整理结果，主规划器不能改写核对结论。Skills 仅作为虚拟只读快照渐进加载，不是事实来源或工具授权。两个角色使用同一当前模型，不构成独立模型的事实认证。

`ProviderDelegationModel` 复用 `Providers.stream_chat`，在每次实际请求前核对上下文及累计预算，保存角色级快照／用量／结局。自有结构工具的 canonical Pydantic schema 在 `bind_tools` 中恢复，避免 `StructuredTool` 转换丢失顶层 `additionalProperties` 等约束；返回参数先经过 JSON Schema 与严格 Pydantic 校验，再进入框架派发。来源 ID、完整原文哈希和逐字连续引文由应用再次核对；非法证据使任务失败。核对状态 `supported/uncertain/conflict/unsupported` 是模型判断，不能证明语义蕴含或事实为真。程序以 review 渲染文档，不再让模型自由改写；自由文本中的 `[S#]` 被转义，仅合法 evidence 映射能生成引用。

格式错误允许有限修正：在一次 research 尝试中，每个角色累计至多一次 JSON／schema 修正，失败请求与修正请求都计入原有请求数、token 预算、用量和时间限制。`_agenerate()` 只捕获 `_SchemaFailure`，保留原授权上下文并附本地 schema 反馈，不重放被拒绝的模型正文或参数；来源不匹配、权限／调用边界错误、取消与过期身份不走修正重试。安全诊断写入步骤 `calls[].validation` 和 `research_validation` 事件，仅含本地 schema 字段路径、校验类别等白名单元数据；失败调用的用量与结局仍保留。

| 边界 | 当前实现 |
| --- | --- |
| 来源容量 | 至多 8 段来源，共 64,000 字符，单段至多 32,000 字符；是会话消息／资料片段数，不是文件数 |
| 单次研究 | 总模型请求至多 16 次，每个角色至多 6 次；框架工具调用至多 40 次，单次超时 180 秒 |
| 同一任务跨 resume | 累计至多 24 次模型请求、160,000 个预算预留 tokens、600 秒研究 active time；预算 tokens 是输入估算加输出预留，不是实际费用或实际用量 |
| 恢复粒度 | 未完成的整个 research 阶段重新运行；两个子角色无独立 checkpoint。已完成 compose 可复用原产物，保存重新审批 |

`ResearchWorkflow.research()` 用 `asyncio.create_task(..., context=contextvars.Context())` 启动并直接 await `run_delegation`，在外层与临时研究图之间清除继承的 Pregel 上下文，避免内层被误认为外层的持久化子图；直接等待保留取消传播，研究图内部自己的角色上下文不被拆散。内层主规划器和两个子图仍均显式 `checkpointer=False, store=None`，避免默认 `None` 继承外层 SQLite 并落盘完整消息。只有外层控制信息进检查点，来源正文与研究报告归业务库的删除规则管理。`research_sources` 保留任务到来源 ID 的关联，完成后也保留到删除任务；来源修改／移除时事务清除相关中间正文与计划等可能含原文的详情。细节见 [记忆设计](memory-design.md)。研究重试保留步骤 `calls/budget`，累计请求与预留预算在出站前落盘；active time 在该轮收尾累计，不是强制杀进程前每毫秒都落盘的计时器。

保存始终要求控制台逐次点击，不能用语音、任务级授权或普通 allow 规则跳过。审批绑定 `artifact_id/version/content_hash` 与会话／设置版本／数据代际；拒绝保存仍保留可审阅产物。模型返回和写入边界还核对运行 token、当前身份及来源；`TaskManager._call` 在线程池真正开始执行后持存储锁再调用 guard，`ToolRunner` 同锁复核产物再写入，覆盖批准后排队期间发生的来源／版本变化。取消先使运行 token 失效，即使服务吞掉取消也不能提交迟到报告。显式 resume 可以在当前会话继续旧任务，但不会把研究结果自动写进当前对话。

## v0.8 工作台：会话入口、选材与连续修订

```mermaid
flowchart TD
    Launch["重启：读取 session_state 当前入口"] --> Session["显示历史；监听关闭；旧任务保持中断"]
    Pick["用户点击继续某会话"] --> Switch["Runtime.activate_session：锁定切换／撤销旧身份"]
    Switch --> Suspend["TaskManager.suspend_for_session：中断任务／撤销审批"]
    Suspend --> Entry["持久 active_session_id；刷新历史及关联任务"]
    Entry --> Request["明确选定会话／资料并提出问题"]
    Request --> Freeze["固定范围：新建时 freeze；修订默认复用快照"]
    Freeze --> Select["collect：本地词法排序＋固定／排除＋预算"]
    Select -->|"满足选材契约"| Research["research：两个只读角色核对选中原文"]
    Select -->|"来源失效／全文或固定项放不下"| Stop["可见失败；用户调整或明确更新来源"]
    Stop -->|"新任务；保留旧任务"| Freeze
    Research --> Compose["compose：新产物或 commit_revision 原子追加版本"]
    Compose --> Review["审阅来源定位、引用状态、版本血缘与差异"]
    Review -->|"用户纠正独立保存为 user 消息"| Revision["ResearchWorkflow.revise：绑定 expected_version"]
    Revision -->|"复用旧范围；显式更新才重新 freeze"| Freeze
    Review --> Approval["save：新版本／内容哈希逐次点击批准"]
    Approval --> Export["工作目录写入；旧版本或来源变化则拒绝"]
```

**会话与运行身份。**`session_state` 单行表只保存 `active_session_id`，指向原有 `sessions`；首次迁移没有指针时选择最近活动会话，无会话才新建。`SessionsMixin.sessions()` 返回时间、消息数和 active 标记，不生成标题摘要或保存正文副本。`Runtime.activate_session()` 先验证 ID，再在 `_session_lock` 内串行切换；未知 ID 不撤销当前运行。切换在首次 await 前提升回复、音频、数据和记忆提取代际，随后挂起任务、使审批／任务授权失效并有界等待清理。吞取消的旧任务仍被跟踪，同 ID 未退出前不能恢复；迟到返回必须通过运行 token 与固定身份检查。已进入执行的外部副作用仍可能为 unknown，不能因切换成功就认为它已经撤回。

`POST /api/sessions/{id}/activate` 返回当前状态及所选历史，`POST /api/sessions` 创建新会话；`GET /api/tasks?session_id=...` 和 `/api/artifacts?session_id=...` 支持关联筛选。跨会话修订的同一文档可关联多个会话，依靠生成任务的版本血缘查询。重启不自动聆听、回答或恢复任务；切换已经开启监听的会话会丢弃旧音频身份，不能补播旧队列。清空历史后建立新的有效入口，旧 ID 不可继续。

**冻结范围与自动选材。**`SourceSelection.freeze()` 在创建任务时固定明确选中的资料／会话范围，只保存消息／片段 ID、内容哈希和资料版本。后续新增消息不会悄悄扩大该范围。`select()` 复用 `memory._relevance` 的英文词和中文短语／bigram 词法评分，在范围内扫描排序；它不是嵌入检索、重排模型或语义完整性判定，也没有在此路径直接调用 FTS。资料库搜索与聊天记忆的 FTS／可选向量检索仍是各自的既有入口。

默认按问题自动执行，不增设选材审批；可在详情固定／排除来源或要求完整范围。纠正消息固定参加修订，并优先参与查询词提取。小范围最多 8 段时可全部选入；较大范围按相关性和预算选择完整片段，绝不截断一条来源来凑容量。冻结上限为 1500 条来源；每个所选会话的历史读取也有 1500 条消息上限。发送给研究角色仍最多 8 段、总计 64,000 字符、单段 32,000 字符，同时经过预选 token 预算和实际框架请求预算。固定项放不下、完整范围不能全覆盖、没有可用片段或范围已失效都会明确失败；局部选材不代表读过整个文件。来源面板最多列 100 条候选并标明显示限制，全文原文按需从存储解析，不在任务详情另存摘录库。

`reselect()` 新建关联旧任务的任务，不改写原任务。默认复用旧范围快照；只有明确开启 `update_sources` 才重新冻结当前来源。资料重扫或来源修正／删除导致旧 ID／哈希失效，不能把“继续任务”当成同意采用新内容。已选来源通过 `research_sources` 纳入删除传播，旧研究正文与可能含原文的详情清除；产物正文按既有规则保留，引用失效。

**审阅与修订。**`ArtifactsMixin.artifact_review()` 返回当前版本、生成任务、父版本、纠正来源和逐版本 lineage；`artifact_review.review_passages()` 只按 Markdown 正文行建立引用标记映射，区分 cited／uncited／invalid／unknown，显式返回 `semantic_verification=False`。资料定位含文件名、资料版本、标题及行号；会话定位含会话 ID 与时间。`bounded_diff()` 复用 `difflib.unified_diff`，限制输入／输出并报告截断；这是方便审阅的文本差异，不是语义 diff。

`ResearchWorkflow.revise()` 以最近有生成任务的血缘记录找回原范围，用户修改要求保存为独立 `user` 消息（`source=artifact_correction`），保留文档 ID／基准版本元数据。旧草稿从产物实时读取，仅作为待修改上下文，不能成为 evidence 来源；原引用标记也必须按本轮来源重建。草稿超过 12,000 字符明确拒绝，完整指令（含全局要求和草稿）超过 16,000 字符也拒绝，仍须通过实际模型请求的上下文预算；这些边界均不截断正文。新的纠正不是已认证事实，与原资料有分歧时仍需模型标注并由用户审阅。

`commit_revision()` 在同一事务内核对 `expected_version`、纠正来源及引用，向同一 artifact 追加版本，并记录 `generating_task_id/parent_version/correction_source_id`；同一任务重复提交返回自己已经提交的版本。手工编辑也支持 `expected_version`，避免旧弹窗覆盖新版本。修订默认生成 `.vN.md` 保存路径、关闭覆盖，不继承旧批准。`GET /api/artifacts/{id}/export` 是显式下载副本；研究的 `export_artifact` 则写入受控工作目录，必须重新点击批准，二者入口和副作用不同。

这些边界的定位用例见 `test_sessions.py`、`test_task_session_lifecycle.py`、`test_source_selection.py`、`test_workbench_api.py`、`test_workbench_research.py` 与产物审阅测试；执行结果以本轮验证记录为准。词法选择的召回率、修订后的结论正确率、真实模型多轮修订、真实连续语音和长期运行均不能由确定性回归推定通过。
