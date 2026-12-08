# DeepTutor Harness — 回合执行机制详解

本文描述 DeepTutor 的 harness：一条用户消息如何变成一个**持久化、可恢复、可取消、可重放**的 agent 回合（turn），以及驱动它的执行引擎。

## 总览

```
CLI / WebSocket /ws / Python SDK          （三个入口，同一套契约）
        ↓  TurnRequest (pydantic, extra="forbid")
┌─────────────────────────────────────────────┐
│  TurnApplicationService (app/service.py)    │  幂等提交 / 订阅重放 / 取消 / 追问
│        ↓                                    │
│  TurnRuntimeManager (services/session/)     │  准入 → 建 row → 拉起执行
│        ↓                                    │
│  TurnEngine → ChatOrchestrator              │  路由到 Capability
│        ↓                                    │
│  Capability（chat / deep_research / ...）   │  agentic loop + 工具
└─────────────────────────────────────────────┘
        事件流：Capability → StreamBus → TurnExecutor → Coordinator → Store
```

核心设计不变量（后面反复出现）：

1. **Lease-before-row**：先从协调器拿回合租约（lease），再写回合行。因此"没有租约的活跃行 = 僵尸"，全系统据此做恢复与收割。
2. **Fencing token**：租约带单调递增的 fencing token，`transition_turn` 和 `append_events` 写入时校验，防止失去所有权的旧 owner 在恢复后继续写。
3. **Liveness 是租约，不是行状态**：`service.py:493-506` 明确注释 "Liveness is the lease, never the row's age"。
4. **DONE 不是最后一个事件**：DONE 之后还有 LLM 写的会话标题（`session_meta`），所有重放路径都要"排过 DONE 直到租约消失"。

---

## 1. 入口与持久化回合（`deeptutor/app/`）

### TurnRequest（`core/turn_request.py:141`）

三个入口共用的回合请求模型，`extra="forbid"`。关键字段：

- `client_submission_id`（:155）：浏览器生成的因果 ID，用于**幂等提交**。
- `capability`：默认 `"chat"`。
- `regenerate` / `superseded_turn_id` / `persist_user_message`：重生成语义。
- `answer_by`（:232）：交给 partner/子代理回答（`^(partner|subagent):\S.*$`）。
- `auto_route`：是否允许规则路由。
- 旧版 `config["_regenerate"]` 类键由 `_translate_legacy_runtime_config`（:249-275）迁移并告警。

### ApplicationContainer（`app/container.py`）

- 装配：`CapabilityRegistry`（builtins + entry-point 插件）→ `TurnEngine` → `StoreProvider`（SQLite 或 PocketBase session store）→ `TurnApplicationService`（:89-100）。
- 协调器后端由 `CoordinationSettings` 决定：`redis` 用 `RedisCoordinator`，否则 `MemoryCoordinator`（:106-121）。`worker_id = hostname:pid:uuid8`。
- `start()` 检查协调器健康；`recover_once()`（:162-208）在服务启动时挂到 `BackgroundLeaderSupervisor`（`api/main.py:259-268`），周期性恢复过期回合。

### TurnApplicationService（`app/service.py`）— 对外的回合 API

- **幂等提交**（:129-147）：有 `client_submission_id` 时，对 payload（去掉 session/workspace）做 sha256 摘要，`store.reserve_submission()` 预订；同一提交重复到达且旧回合未失败/取消 → 直接返回旧回合。
- **准入冲突**（:150-162）：`ActiveTurnConflict` 时先尝试返回已有提交回合，否则回收无主活跃行后重试一次。
- **订阅/重放 `subscribe_turn`**（:248-360）：两层重放 —— 先持久化 backlog `store.get_events(turn_id, last_seq)`，再接协调器 live tail（`coordinator.read_events` / `wait_for_events`）。若行已终态但没观察到 DONE（事件丢失/恢复竞争），**合成**带 `metadata.synthesized=True` 的 `error`+`done` 事件。
- **取消**（:397-452）：无租约则直接收割僵尸行（CAS 到 `failed`，`failure_code="worker_lost"`，补 `error`+`done`）；有租约则投递 `cancel` 命令。`cancel_turn_and_wait` 轮询至终态且租约消失。
- **追问**（:454-482, :597-617）：`submit_user_reply` / `submit_user_input` 要求回合存活，经协调器命令流投递（带 `command_id`，at-most-once）。
- **编辑重发 `replace_submission`**（:33-96）：取消原回合并等待 → 重新预订 → 启动替换回合。

### 回合状态机

状态：`queued / running / waiting_input`（活跃）；`completed / failed / cancelled`（终态）。全部经 CAS + fencing token 写入：

| 迁移 | 位置 |
|---|---|
| queued → running | `begin_turn` 建 row |
| running → waiting_input | `ask_user` 暂停（`executor.py:185-192`） |
| waiting_input → running | 用户回复到达（`executor.py:204-216`，`asyncio.shield`） |
| running/waiting_input → 终态 | `lifecycle.py:196-229` |

---

## 2. 准入与回合创建（`services/session/turns/request_preparer.py`）

`TurnRequestPreparer.start_turn`（:180-1000）是准入闸门，依次：

1. 管理更新期间拒收回合；解析语言偏好。
2. 校验 workspace 绑定一致性。
3. **能力路由**：`route_explicit_quiz_request`（`runtime/capability_routing.py:49-85`）——唯一的规则路由，正则匹配出题类请求（中英），confidence 0.96，把 `chat → deep_question`；仅在 `capability_routing_enabled`（默认关）或 `auto_route` 时生效，且 workspace 模式下绝不路由。
4. **模型选择**：显式 payload → 会话偏好 → 非管理员取第一个授权模型，否则硬错。
5. **工具列表**：从会话保存的 `enabled_optional_tools` 回填；与管理员白名单取交集；路由后的能力与其 manifest `tools_used` 取交集。
6. **先租约后建行**（:795-837）：`coordinator.acquire_turn()` 失败 → "Session already has an active or recovering turn"；成功后 `store.begin_turn(..., fencing_token, submission_id=...)`。
7. 创建 `_TurnExecution`（内存事件缓冲、订阅者队列、lease），发布 `SESSION` 事件，然后 `asyncio.create_task(_run_turn(...))` + `create_task(_coordinate_execution(...))`。

**重生成**（:1002-1266）：读最后一条用户消息、删除尾部 assistant 行（仅在准入通过后）、以 `regenerate=True, persist_user_message=False, superseded_turn_id=...` 重建 payload；失败回合的"重发"用 `replay_snapshot=True` 恢复持久化的 `request_snapshot`。新 payload 先过 `TurnRequest.model_validate` 校验才删旧答案。

---

## 3. 回合体执行（`services/session/turns/executor.py`）

`TurnExecutor._run_turn`（:142-1550）是持久化回合的主体：

- **构建 UnifiedContext**（:955-1071）：附件 base64 解码入库、PDF 解析带进度事件、历史图片重挂载；chat 构建 `source_inventory`/`source_index`（全文供 `read_source`），非 chat 能力折叠传统上下文块；历史经 `ContextBuilder` / `MasteryContextBuilder`；挂上 `TurnRuntimeContext`（`turn_id`、`wait_for_user_reply`、`drain_user_inputs`、workspace 路径）。
- 调 `TurnEngine.execute(context)`（见 §4），逐事件 `_publish_live_event`（SESSION 事件被抑制，DONE 扣到行终态才放行，:1074-1087）。
- **终止序列**（:1220-1307）：从终态 DONE 元数据解析结果 → flush 全部非终态事件 → CAS 转移行状态 → 最后发布 DONE → 再 flush → 非 regenerate 且成功才触发会话标题生成。
- **失败路径**：
  - `CancelledError`（:1341-1436）：租约丢失则不写任何东西（恢复服务拥有该行）；否则按 `shutdown_requested` 写 `failed`/`cancelled`，在 `asyncio.shield` 下持久化部分答案与事件。
  - 一般异常（:1437-1499）：取 `exc.error_code`（默认 `internal_error`）与 `retryable`，发 ERROR+DONE，行转 `failed`。
  - `finally`：重置 usage ContextVar、释放租约、给订阅者发 `None` 哨兵、清理 mastery 租约。

### 所有权协调循环（`lifecycle.py:231-307`）

`_coordinate_execution` 每 `max(0.25, min(10, ttl/3))` 秒续租；续租失败 → `lease_lost=True` 并取消回合任务。同时排空协调器命令：`cancel` → 取消任务；`submit_user_reply` → 本地投递（行在 `waiting_input` 而投递失败时也取消任务以产出终态流）；`user_input` → `TurnInbox`。协调器任何异常都直接停协程，避免脑裂。

### 事件持久化（`lifecycle.py:681-821`）

- 事件盖 `session_id`/`turn_id` 章；DONE 附 `usage_summary`（来自任务级 `current_usage` 收集器）与 `status`。
- 先 `coordinator.publish_event`（协调器分配单调 `seq`，冲突即错）。
- **缓冲持久化**：本地订阅者只收到"前缀已落盘"的事件 —— 每 25 条或遇 DONE 触发 flush，flush 失败以 0.25s→5s 退避重试，兜住崩溃丢失上限。

---

## 4. 引擎与路由（`deeptutor/runtime/`）

### TurnEngine（`turn_engine.py`）

`execute(context)` 进入 `interactive_memory_scope()`，惰性构造 `ChatOrchestrator` 并 yield 其事件（惰性导入避免 provider/插件导入副作用）。

### ChatOrchestrator（`orchestrator.py:64-248`）

1. 校验 KB/pageindex 选择，失败则发终态 error+DONE。
2. **能力选择**（:103-114）：`context.runtime.answer_by` 非空 → `HandoffCapability`（partner/子代理在位回答，非注册表条目）；否则 `context.active_capability or "chat"`，从 `CapabilityRegistry` 取实例，未知能力 → 终态错误。
3. 创建每回合 `StreamBus` 并 `register_bus(turn_id, bus)`。
4. 起 `_run()` 任务：装 `TurnUsage` ContextVar → `capability.run(context, bus)` → 检查 `bus.result_completion`（RESULT 事件的显式 completed 声明），为假则发 `capability_incomplete` 终态错误 → 异常时把 `error_code/retryable/partial_response` 透传进错误元数据 → `finally` 发带 `usage_summary` 的 DONE、关总线、注销。
5. 消费者停读则取消能力任务（读端消失不应让能力空转）。
6. 流结束后向全局 EventBus 发 `CAPABILITY_COMPLETE`。

---

## 5. Agentic Loop（两套循环）

### 通用循环：`deeptutor/runtime/agentic/`

供 quiz/question（`agents/question/pipeline.py:681,923`）、research（`agents/research/pipeline.py:815,1017`）、pageindex reasoning 使用。**chat 不用它**。

| 模块 | 职责 |
|---|---|
| `loop.py` | `run_agentic_loop`：LLM 流式调用 → 标签协议解析 → 工具轮 → 迭代，直到终态标签或 `max_iterations` |
| `labeled_step.py` | 单次流式补全；自动加 `include_usage`；无 `final_meta` 时缓冲输出 |
| `labels.py` | 标签分类；协议违例（缺标签/多标签/带工具无调用）→ 保留草稿 + 追加修复提示再重试 |
| `tool_dispatch.py` | 见下 |
| `tool_call_stream.py` / `tool_arg_guard.py` / `think_stream.py` | 流式工具调用增量累积 / 必填参数校验 / 内联 `<think>` 过滤 |
| `client.py` | OpenAI 兼容客户端 + Anthropic/Codex/Copilot 等 provider 适配器 + 密钥轮换 |
| `messages.py` | 回放 reasoning/thinking 块的 assistant 消息（DeepSeek/Anthropic 要求） |

**工具分发**（`tool_dispatch.py:127-360`）：

- 并行上限 `MAX_PARALLEL_TOOL_CALLS = 15`；被跳过的调用补桩 `role=tool` 消息，保证 API 配对完整。
- 同批重复调用折叠为桩结果。
- 三段式：(1) `rebinding_tools` 串行；(2) 普通调用 `asyncio.gather` 并发；(3) `PAUSE_LAST_TOOLS`（`ask_user`、`workspace_export`）最后执行并重新绑定，保证卡片展示轮末状态。
- 执行包 `asyncio.wait_for(tool_timeout)` + 超时/连接错误重试；工具异常写 `role=tool` 错误文本 + trace `call_state="error"`，**不发** `stream.error`（避免 partner 回合重放副作用工具）。

### Chat 循环：`deeptutor/agents/loop/` + `agents/chat/`

`ChatCapability.run` → `AgenticChatPipeline`（`AgenticLoopPipeline` 的空子类 —— "chat 就是基础宿主描述的那个循环"；deep_solve/ask_questions/reading 等直接构造基类改预算，mastery 继承宿主）。

`AgenticLoopPipeline.run`（`pipeline.py:397-446`）：

1. 确保 workspace 存在；`_prepare_deferred_tools` 渐进披露（deferred 工具默认不进 schema 列表，系统提示只带一行 manifest，`load_tools` 工具把完整 schema 追加进列表，循环每轮重读）。
2. `compose_enabled_tools(...)` + `ToolMountFlags`（见下）组合最终工具面。
3. 检测原生 tool-calling 能力，否则走 DSML 回退（`agents/loop/dsml_tool_calls.py`）。
4. 可选 TS 引擎：`DEEPTUTOR_CHAT_ENGINE=typescript-native` 时路由 `run_native_turn`（与 `packages/chat-engine/src/core/run-loop.ts` 对齐，由 `runtime/ts_engine/config.py` 兼容门控）。
5. 否则 `AgentLoop.run`：预算 `explorationBudget=effective_max_rounds`（默认 8 轮）、`settlementBudget`、`emptyRecoveryBudget`（reasoning-only 恢复次数）。控制流是**操作调度器**：`agents/loop/python_scheduler.py:run_loop` 驱动 `AgentLoopHost` 的操作（`call_round / dispatch_tools / resolve_pause / check_finish / finish / begin_settlement / forced_finish ...`）。

**`ask_user` 暂停/恢复**（`pipeline.py:1258-1345`）：await 执行器装的 `context.runtime.wait_for_user_reply()`，把回复文本**替换进对应的 `role=tool` 消息**并附 continue 指令；无头模式（无等待者）则把卡片摘要作为最终回复。

### ToolMountFlags（`agents/_shared/tool_composition.py`）

`ToolMountFlags`（:148-175）是每回合解析出的布尔门（`has_kb`、`has_sources`、`has_memory`、`has_exec`、`has_skills`、`has_deferred_tools`...），探测**失败即关闭**。`compose_enabled_tools`（:177-280）按序组合：

1. 用户开关 ∩ 可选白名单；
2. 条件自动挂载（flag 门控；partner 场景扣除 built-ins）;
3. 能力自有工具；
4. 常驻工具（`write_memory, learning_status, learning_update, web_fetch, github, ask_user, cron`）；
前置 `WORKSPACE_BASELINE_TOOLS`（workspace_list/read/search/present、write_note、search_notes）；`forced` 绕过一切门追加；`exclusive=True`（知识类能力）把工具面收缩为自有 + KB 共存工具 + `ask_user` 下限。

---

## 6. 流事件协议（`core/stream.py` + `runtime/stream_bus.py`）

- `StreamEventType`：`stage_start / stage_end / thinking / observation / content / tool_call / tool_result / progress / sources / result / error / session / session_meta / done / wait_for_input`。
- `StreamBus`：每回合一个，`emit` 写 `_history` + 推给订阅者队列（跨事件循环安全）；`subscribe(after_seq)` 先重放历史快照再排水直到 `None` 哨兵。
- WS 适配器（`api/routers/unified_ws.py`）：`message/start_turn` → `start_turn` + `subscribe_turn`；`resume_from` 用 `after_seq` 断线续传（替换订阅任务）；`cancel_turn` 带 `command_id` ack 幂等；`submit_user_reply` / `user_input` / `regenerate` 各有对应命令。每个订阅是独立 `asyncio.Task` 经 `safe_send` 转发。

---

## 7. 注册表（`runtime/registry/`）

- **ToolRegistry**：`load_builtins` 只注册导入廉价的描述符，实例在 `get()` 惰性创建；插件走 entry-point 组 `deeptutor.tools`（builtins 优先）；单例按插件状态文件 mtime/size 失效重建，同时保留共享 MCP 工具。
- **CapabilityRegistry**：backed by `CapabilityCatalog`；`get()` **每次新建实例**（来自 `builtin_capabilities.py` 的类路径工厂）；插件走 `deeptutor.extensions`；全部经 `contribution_enabled("capabilities", name)` 门控；`get_manifests` 合并目录项与运行时插件 manifest（stages/`tools_used`/`cli_aliases`/`request_schema`）。
- **ScopedToolRegistry**：每回合的读穿视图 —— 用户自有工具 overlay + **在 `execute` 处强制**的 Allowlist 授权（因为执行的是模型产出的任意名字，只过滤 manifest 不是安全闸）；拒绝返回 `ToolResult(success=False)`。

---

## 8. 能力结果信封（`agents/_shared/capability_result.py`）

`emit_capability_result(stream, payload, source=..., usage=...)`（:21-48）是所有能力的统一收口：

- 把 `UsageTracker.summary()`（`total_cost_usd` / tokens / calls）并入 `metadata.cost_summary`（CLI/SDK 兼容字段）；
- 读任务级 `current_usage` 收集器写 `metadata.usage_summary`（Web 页脚与 DONE 信封用的字段）；
- 发 `stream.result(payload)`。

DONE 侧由 `lifecycle.py:686-692` 与 `orchestrator.py:221` 再补一次 `usage_summary`。

---

## 9. 协调、恢复、取消

### RuntimeCoordinator 端口（`runtime/coordination/`）

`MemoryCoordinator`（进程内）与 `RedisCoordinator`（Redis streams/租约）实现同一协议：租约（acquire/renew/release/get）、事件（publish/read/wait）、命令（cancel / submit_user_reply / user_input）、leader 租约、健康检查。`TurnEventJournal` 是协调器内的事件缓冲。

### 领导者恢复（`coordination/recovery.py` + `runtime/background_leader.py`）

`BackgroundLeaderSupervisor` 抢占/续期 leader 租约，排空后台命令（cron、partner），周期执行 `recovery_callback`（= `ApplicationContainer.recover_once`）。`TurnRecoveryService.recover_once` 对每个过期回合：复查租约 → 把协调器里未落盘的事件抢救进 store → CAS 转 `failed`（`worker_lost`，`retryable=True`）→ 补发并重发终态 `error`+`done`。

### 完整故障矩阵

| 场景 | 机制 |
|---|---|
| 用户取消 | cancel 命令 → 任务取消 → CancelledError 路径持久化部分结果 |
| 进程崩溃 | 租约过期 → leader 恢复服务收割 → 前端经 `subscribe_turn` 合成终态事件 |
| 租约被抢 | fencing token 让旧 owner 的后续写全部被拒 |
| 协调器故障 | 所有权协程直接退出，避免脑裂 |
| 无租约僵尸行 | `cancel_turn` / 新提交准入时即时收割（CAS + 补终态事件） |
| 失败重试 | CLI `/regenerate`、WS `regenerate`、`replay_snapshot=True` 重放请求快照 |

### worker_process 不在回合路径上

`runtime/worker_process.py` / `isolated_worker.py` 只用于文档解析等易崩溃任务的有界子进程隔离（`worker_tasks.py:extract_document_text`），回合执行始终在进程内。
