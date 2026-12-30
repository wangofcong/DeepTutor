# DeepTutor Harness 优化方向

> 依据：`docs/harness/00~11`、`docs-for-dev/HARNESS.md` 与当前核心实现
> （`app/service.py`、`turns/{request_preparer,executor,lifecycle}.py`、
> `runtime/coordination/*`、`runtime/agentic/*`、`stream_bus.py`、`orchestrator.py`）。
> 记录日期：2026-12-29。

读完文档和对应实现后，总体判断是：

> harness 的五条核心不变量（租约、fencing、粘合终态、单写者、重放）已经成型，代码也有大量真实故障修复的痕迹，**不需要推翻重来**。下一步优化的重心应从“机制正确”转向 **一致性可验证、流式规模化、长回合生命周期、可观测与多端/多租户**。

下面按优先级给出方向，并附代码/文档依据。

---

## P0：先把不变量和文档对齐（低成本、防回归）

### 1. 核实并修复“事件先落盘，再推送”的实际语义
文档把它列为核心不变量（`docs/harness/README.md:61`、`00-设计说明.md:52-53`：本地订阅者只看到“前缀已持久化”的事件）。但当前实现 `lifecycle.py:683-729` 中：

- 只有 `DONE` 或积压达到 25 条时才 `await _flush_buffered_events`；
- 其余情况只是**后台调度** `_flush_live_prefix`，然后立即 `subscriber.queue.put_nowait(payload)`。

也就是说，非 `DONE` 事件可能先被订阅者看到、后落盘；进程此时崩溃，重放会缺少尾巴，正是文档想避免的“倒带”。建议二选一：
- 修实现：推送前保证该事件所在前缀已持久化（或订阅端按 `persisted_seq` 截断）；
- 若有意放宽（为了延迟），就修改文档明确“只有 done 强持久化，普通事件最多 24 条 / 0.25s 窗口”，并补不变量测试锁死语义。

### 2. 收敛重复的重放实现
目前至少两套 replay：
- `app/service.py:281`：DB backlog + `coordinator.read_events` 实时尾巴 + done 后等租约消失 + 合成终态（文档第 09 章描述的版本）；
- `lifecycle.py:382`：内存 `execution.events` + 5 秒轮询（`_SUBSCRIPTION_POLL_SECONDS=5.0`）+ 另一套合成终态逻辑；
- `coordination/journal.py:15` 的 `TurnEventJournal` 目前生产路径几乎未用，只被测试引用。

建议抽成单一的 `TurnReplayService`，`TurnLifecycle` 只做本地执行管理，避免“修一处漏一处”和两条路径行为漂移。

### 3. 修正文档漂移，顺便建立“文档-代码契约”
几个已确认的偏差：
- 文档说 leader 巡检 60s、最坏 ~90s（`10-租约协调与故障恢复.md:72`），实际默认 `recovery_interval_seconds=10`（`runtime/coordination/settings.py:25`、`runtime_settings.py:135`）；
- 文档说“读者消失检测 = 客户端全部离开就取消能力”（`04:48`、`00:113`），实现是 `orchestrator.py:230-247`：执行器作为唯一消费者停止迭代时取消 capability task，**前端断线并不会取消回合**——后者对 PWA/移动端/远程模式其实是对的，但文档表述会误导后续开发；
- 文档未覆盖代码里已有的 mid-turn `TurnInbox`（running 回合中途插话）、编辑替换 `replace_submission`、跨进程 owner 存活探测（`owner_process_may_be_alive`）等机制。

建议把五条不变量写成可执行的契约测试，并在文档中为每条机制标注精确的源码锚点，防止继续漂移。

> 状态说明：`docs/harness/` 已按当前实现完成一轮全面修订（2026-12-29）；
> 上述条款对应的契约测试仍未补齐。

---

## P1：流式性能与存储规模化

### 4. 事件流水线端到端批处理 / 合并 ✅（2026-12-29 落地）

> **状态：已实现。** 三个子项均完成：
> - 合并：`deeptutor/services/session/turns/coalescer.py`（相邻同组 content/thinking delta 合并；语义事件原样通过并先冲刷待发布增量；30ms 窗口 + 8KB 单帧上限），接入 executor 主循环唯一消费点；
> - Redis 批量发布：`RedisCoordinator.publish_events` + `_PUBLISH_EVENTS_LUA`（一次往返分配 N 个 seq、N 次 XADD/HSET）；`MemoryCoordinator.publish_events` 单锁批量；`lifecycle._publish_live_events` 为 Python 入口（mastery 判分事件对已改用）；
> - 持久化只存合并帧：增量合并发生在 journal 之前，DB 不再见逐 token 事件。
> 遗留：Redis 批量 Lua 的集成测试需在配置了 `DEEPTUTOR_TEST_REDIS_URL` 的环境跑（`test_redis_integration.py` 新增用例）。
当前链路是：每个 provider delta → 一个 `StreamEvent` → `executor._publish_live_event` → `await coordinator.publish_event`。在 Redis 协调器下这是**每个 token 一次 Lua EVAL + XADD + HSET**（`coordination/redis.py:314`）；内存协调器也有全局 `asyncio.Lock`。DB 落盘虽然按 25 条/0.25s 批量，但**发布到协调器没有批量化**。多 worker / 远程模式下这会把 Redis RTT 直接放大到流式延迟和吞吐上。

方向：
- 在 bus/executor 边界做 16–50ms 短窗口合并 `content`/`thinking` delta（保留工具调用、阶段、终态等语义事件）；
- Redis 侧批量发布 Lua（一次分配→N 个 seq→批量 XADD/HSET），或 worker 预留 seq 段本地分配，减少每次发布往返；
- 区分“实时传输帧”（可合并、可丢）和“持久化语义事件”（不可丢），不要把每个 token 都当审计级事件。

### 5. 长回合的存储与内存上限 ✅（2026-12-29 落地 L1–L3；L4 冷归档暂缓）

> **状态：前 3 层已实现**（大输出 artifact 化 / journal 水位截断 / 回放分页）：
> - **L1 大块工具输出落盘**：`lifecycle._shrink_large_event` + `_spill_event_artifact` — TOOL_RESULT/OBSERVATION 文本 ≥16KB 时全文写入 `turn-artifacts/<turn_id>/`（公共 outputs 根），流内只留 2KB 预览 + 截断提示，引用追加到 `metadata.tool_metadata.artifacts`（复用附件卡片渲染与 executor 去重）。spill 失败时保留全文（截断绝不丢数据）。
> - **L2 journal 水位截断**：`_TurnExecution.persisted_high_seq` 水位替代全量 `persisted_events` 列表；`_trim_persisted_prefix` 在持久化成功后截掉 `execution.events` 已落库前缀；`_flush_live_prefix` 在全部落库后退出；发布触发阈值 `len(execution.events) >= 25` 不变。`StreamBus` 回合总线 `max_history=2_000`，CONTENT 文本另存 `_content_log` 供 `public_content_snapshot`（模型上下文读的是 messages 而非事件流，截断只影响 UI 重放层）。
> - **L3 回放分页 + 尾部订阅**：`lifecycle._paged_backlog`（500 条/页，无原生分页的 store 也有界）；`subscribe_turn(tail_limit=N)` 只取末尾 N 条 + live；SQLite `get_turn_events(limit)` + `get_turn_events_tail`，PocketBase `get_list(perPage=…)` + 原生 tail；`unified_ws` 解析 `tail_limit`（上限 10_000）。晚订阅者经持久化水位从 DB 补齐 journal 已截断的缺口，seq 去重合并。
> 测试：`tests/services/session/test_long_turn_caps.py`（水位截断、缺口恢复、tail 订阅、分页回退、spill/预览/引用、同回合二次 spill）。
> 遗留：事件元数据 >32KB 的 spill（改 `tool_metadata` 值形状有前端卡片渲染风险，暂缓）；L4 冷归档（DB 事件压缩/snapshot+增量）未做。
事件按 token 级增长落库；同时 `execution.events`、`StreamBus._history` 在回合内全量保留。长研究/长视频课回合会同时推高 DB 写放大、回放扫描量和进程内存。
方向：按消息/阶段做事件压缩归档或 snapshot + 增量；回放分页；对超长回合设置事件预算并对大块工具输出采用“落盘成 artifact + 引用”的模式（和 `read_source` 思路一致）。

---

## P1：长回合生命周期与产品能力对齐

### 6. 会话级并发与后台回合
租约按 session 独占（`memory.py:87`、`request_preparer.py:817-823`），一个会话同时只能有一个活跃 turn，`waiting_input` 期间同样阻塞新消息；mid-turn inbox 只在运行回合的 step boundary 生效。对产品里的长任务（deep_research、math_animator、video_lesson、audio_overview）以及移动端断连场景不够友好。

方向：
- 显式 **turn queue**：排队、合并、取消策略，区分“阻塞会话的前台回合”和“可挂起的后台回合”；
- `waiting_input` 状态可挂起/释放会话，或允许用户开启新回合/分支；
- 长任务抽象为 background job：终态通过事件+推送通知（桌面/iOS PWA/远程模式都有需求）。

> **部分落地（2026-12-29）**：完成通知链路已实现——应用内后台标签页标题闪烁 + 系统通知（`web/lib/turn-notify.ts`，挂 ChatStateAdapter 的 done 分支）；Web Push 基建（`deeptutor/services/push/` 订阅注册表 + VAPID 密钥管理，`/api/push` 路由，`web/public/sw.js`，设置页 Notifications 区块）。终态钩子在 `TurnLifecycle._transition_execution` 成功后 fire-and-forget 触发，有活跃本地订阅者（用户正在看流）时跳过。`pywebpush` 已加入 core manifest requirements。剩余方向（turn queue、waiting_input 释放会话、job 卡片）未做。

### 7. 从“失败可重试”升级为“可恢复执行”

> **部分落地（2026-12-29）**：
> - **① 幂等账本** ✅：`deeptutor/runtime/agentic/side_effect_ledger.py` — 按 `(turn_id, tool_call_id)` 在执行前 claim、执行后 settle，SQLite WAL 存于 `harness_state/tool_side_effects.db`。done 结果重放（永不重跑）；跨进程旧 claim 以 stub 结果跳过并提示模型换新 call id 重发；failed 放行重试。接入 `tool_dispatch.execute_tool_call`（新增 `turn_id` 参数）。测试 `tests/runtime/agentic/test_side_effect_ledger.py`、`tests/core/agentic/test_side_effect_dispatch_gate.py`。
> - **② round 边界 checkpoint** ✅：`deeptutor/runtime/agentic/turn_checkpoint.py` — agentic 循环每个工具轮次边界（`AgentLoopHost.after_tools`，双 scheduler 共用）落 checkpoint：completed_rounds / tool_steps / 已消耗 tool_call_ids / usage / context_digest / 完整对话快照 / 归一化 turn payload（executor 经 `context.metadata["turn_payload"]` 透出）。1MB 上限，超限依次丢弃对话与 payload、保留观察记录但标记不可续跑。轮次完成（outcome.completed）后清除；崩溃保留供恢复。`AgentLoop.run` 恢复时校验 capability + digest 后还原对话与轮次计数续跑，并发 progress 事件。测试 `tests/runtime/agentic/test_turn_checkpoint.py`、`tests/agents/loop/test_round_checkpoint.py`。
> - **③ 接管续跑** ✅（chat，本地/同部署优先）：`TurnRecoveryService.resume_hook` — 宣判 worker_lost 之前，对 queued/running（明确跳过 waiting_input）回合先冲刷 pending 事件、再调用 hook；hook 成功则跳过 failed 转移。接管实现 `deeptutor/services/session/turns/resumer.py::TurnResumer.resume_turn`：① 把 DB 中 journal 缺失的事件按原 seq 回灌 coordinator（memory 重启后 seq 从 1 重来的冲突由此消除，Redis 幂等重发布）；② 对同一 turn id 重新取会话租约（新 fencing token，旧 owner 写入从此被拒）；③ `store.reattach_turn`（protocol + sqlite + pocketbase 新增）把行绑定到新租约；④ 用 checkpoint 里的 turn payload 重建 execution（`persist_user_message=False` 防止重复落用户消息）并跑正常 executor——循环从 checkpoint 对话续跑，side-effect 账本挡住已执行调用的重放。接线在 `app/container.py` 的 leader 巡检（每个 user scope 的 workspace 恢复循环内，resume 继承正确 user/workspace context）。测试 `tests/services/session/test_turn_resume.py`（接管、seq 衔接、租约冲突、waiting_input/不可续跑能力/digest 不匹配降级、reattach、recovery 端到端）。
> - 已知边界：resume 仅对 `RESUMABLE_CAPABILITIES = frozenset({"chat"})` 生效（④ manifest 化的落点）；checkpoint 超限（巨型附件 payload）或 `_run_turn` 内非 loop 侧的阶段状态（mastery 判分等）不在续跑范围内；跨部署（DB 与 harness_state 不共享）不适用。
> - **④ capability manifest `resumable` 声明**：未做，暂以常量代替。

目前崩溃/重启/优雅停机统一走 `failed / worker_lost | server_shutdown / retryable`，用户重试等于从零重跑，已完成的阶段和工具调用全部浪费。但系统其实已经持久化了事件和私有 `model_turn`。

方向：
- capability 增加显式 `checkpoint / resume` 接口，在阶段或 agentic round 边界落 checkpoint；
- 租约可跨 worker 接管，新 owner 从最近 checkpoint 续跑，而不是无条件宣判失败；
- 为有副作用的工具（partner 发消息、MCP/CLI、exec、workspace_export、cron）建立 **幂等账本**（按 `turn_id + tool_call_id` 记录），续跑/重试时 at-most-once。当前文档里“工具失败不发 stream.error 防止 partner 重放副作用”已经说明团队意识到了风险，但还缺持久化保障。

---

## P2：架构演进与治理

### 8. 统一 Capability 运行时契约
17 个 capability 形态差异较大：只有一部分继承 `TurnCapability`，存在两套 agentic loop（chat 调度器 + TS 镜像 / 标签协议），预算、暂停、取消、完成声明大多由能力自己实现。harness 只治理了 `run()` 和 `result.completed`。
方向：manifest 升级为运行时契约——由 harness 强制执行时间/token/工具调用预算、暂停/取消语义、artifact schema、可恢复标记；子代理（`consult_subagent`）、partner、后台 MCP/CLI 统一纳入取消树和用量记账；Python/TS 两套循环用 golden trace 做语义一致测试。

### 9. 上下文与成本治理上移到 harness
已有 `context_builder` 压缩、`source_index/read_source`、prompt caching、`TurnUsage` 的 cache 命中率指标，但阈值和策略仍分散在各能力。建议 harness 统一：每回合/每阶段 token 预算与超限策略、大工具结果引用化、稳定提示前缀以提升 cache hit、预算/压缩事件流式透出给前端、用户/工作区级成本上限熔断。

### 10. 可观测性、SLO 与故障注入
目前 `TurnUsage` 只有 LLM 调用级指标；缺少 harness 级指标：准入排队时长、首事件延迟、flush 延迟、续租失败次数、recovery backlog、seq 冲突、订阅丢弃、各终止原因分布等，也没有跨入口→admission→executor→capability→provider 的 trace。

方向：
- 基于事件流派生指标 + OpenTelemetry span，按 capability/provider/worker 维度出 SLO 与告警；
- 建故障注入/混沌测试：在每个 await 点注入崩溃、Redis 失联/抖动、重复命令、断线重连、时钟偏移，用不变量断言（订阅者事件 ⊆ 持久化、每回合恰好一个终态、seq 单调、fencing 拒写）作为通过标准；
- 对流式链路做压测（事件/秒、p99 发布延迟、确认 DB 写放大）。

### 11. 多租户、远程模式与工具执行策略
`REMOTE_MODE_DESIGN.md` 和 iOS/PWA 都意味着服务端要长期托管 harness，桌面只是薄客户端。此时需要补齐：
- 命令（cancel/reply/user_input）与订阅的 turn owner / workspace / tenant 授权校验，尤其是跨 worker 场景；
- 每用户/工作区并发回合配额、公平调度、资源隔离；
- 在 `ScopedToolRegistry` 执行边界增加统一策略层（审批、速率限制、租户资源范围、审计日志），重点覆盖 exec/MCP/CLI/cron/partner/web_fetch；现有 allowlist + 敏感参数脱敏只是第一层；
- 事件与能力协议 schema 版本化（WS 已有 `PROTOCOL_VERSION`，事件协议和插件能力 SDK 还需要），保证第三方能力 SDK 演进不破坏旧客户端。

---

## 建议推进顺序

1. **短期（正确性）**：不变量 1/2/3 —— 核实并统一“先落盘再推送”、合并两套 replay、文档同步 + 契约测试。
2. **短期-中期（成本/性能）**：事件合并与批量发布、长回合存储/内存治理、补齐 harness 指标与 trace。
3. **中期（产品体验）**：turn queue / background turn、工具副作用幂等账本、可恢复 checkpoint。
4. **中长期（平台化）**：Capability 契约 v2 + 子任务取消树/记账、多租户策略与远程 worker 化、混沌测试常态化。

如果只能先做一件，建议先做 **第 1 项 + 第 2 项**：它们能立刻消除潜在的重放不一致，并把两套重放逻辑和文档漂移收敛掉；其后性能优化才有可信的语义基线做回归。
