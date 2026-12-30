# 06 · Agentic 循环：模型的工作循环

## 这一步在干什么

能力接管回合后，核心是让 LLM 反复"思考 → 调工具 → 看结果 → 再思考"，直到给出最终回答。DeepTutor 有**两套循环**：chat 用"操作调度器"循环（最常用），quiz/research 等用"标签协议"循环（更通用）。本章讲两套循环的机制与预算。

## 1. 先看一个完整的多轮时间线

用户问："对比一下 RAG 和微调的成本，顺便搜下最新价格。"

```
第 1 轮  LLM 输出（流式，前端看到打字）："我先查一下当前的模型定价……"
         并发起工具调用: web_search("LLM API pricing 2026")
         → 系统执行搜索 → 结果作为 role=tool 消息追加进对话

第 2 轮  LLM 看到搜索结果，输出："价格如下……接下来算总账"
         再调用: reason("估算 1000 万 token/月 的成本对比")
         → reason 工具执行（一次独立的深思考 LLM 调用）→ 结果回填

第 3 轮  LLM 综合前两轮，输出正式长回答（流式），无工具调用
         → 循环判断"没有工具调用" → 进入收尾 → 发 result 信封 → done
```

这就是 agentic 循环的全部内容：**每轮 = 一次 LLM 调用 + 可能的工具轮**，直到模型不再要工具。

注意 chat 是**单循环**：只有一个逐轮增长的对话，没有"先探索再另起一次回答"的独立 respond 阶段。每一轮的文字都按顺序作为 `content` 流给用户并留在答案里；带工具那轮的正文是"接下来我要做什么"的旁白（commentary），工具结果折叠渲染在其下；不带工具的那一轮就是收尾。第一轮就不调工具，是"无需探索"的快速路径。

## 2. chat 的循环：操作调度器

chat 能力本身几乎是空的——"chat 就是基础宿主描述的那个循环"。真正的工作循环由三个角色组成：

- **`AgentLoop`**：持有对话状态与完成/异常判定，提供宿主操作实现；
- **`python_scheduler.run_loop`**：极小的控制流，对齐 `packages/chat-engine/src/core/run-loop.ts`，只负责按序调用宿主操作；
- **`AgentLoopHost`**：一组建账操作——`call_round`（调 LLM）、`dispatch_tools`（执行工具）、`resolve_pause`（处理 ask_user 暂停）、`check_finish`（判断能否结束）、`finish` / `forced_finish`（收尾）、`begin_settlement`（进入结算阶段）、`recover_empty`、`continue_truncated`、`prepare_recovery` 等。

把控制流做得极小、把逻辑放进操作里，好处是**可对齐**：同样的操作表在 TypeScript 引擎（`packages/chat-engine`）里有一份镜像实现，两边语义保持一致。部署可用 `DEEPTUTOR_CHAT_ENGINE=typescript-native` 切到 TS 引擎（由兼容性门控把关），Python 路径仍是默认。

### 预算：防止循环失控

| 预算 | 默认 | 作用 |
|---|---|---|
| `explorationBudget`（max_rounds） | **8 轮**（`effective_max_rounds = max(配置, context.runtime.min_loop_rounds)`） | 探索轮上限；能力（如子代理咨询）可用 `min_loop_rounds` 抬高下限 |
| `settlementBudget`（`MAX_SETTLEMENT_ROUNDS`） | **3 轮** | 探索轮用尽后仍保留工具的结算阶段，处理已开始的追问/用户输入 |
| `emptyRecoveryBudget`（`MAX_REASONING_ONLY_RECOVERIES`） | **2 次** | 模型只输出隐藏思考、无正文时的重试上限，之后转强指令/强制收尾 |
| 每轮 max_tokens | **8000**（`loop_max_tokens = respond_max_tokens`） | 单循环没有 exploring/responding 之分，所有轮共用一个输出上限；配置里的 exploring 1600 仍保留但合并循环不再单独使用 |
| 温度 | 默认 0.2 | 可由能力配置覆盖（如 deep_solve 传自己的预算/温度） |

预算不是硬截断：探索轮用尽后进入 3 轮结算；结算也耗尽后走 `forced_finish`——仍然把工具 schema 带在请求里保持缓存前缀，但明确告诉模型不要再调工具，模型即使返回工具调用也不执行（最多再给一次修复轮，之后终结）。**例子**：模型在第 8 轮还在反复搜索 → 3 轮结算 → 强制收尾 → 产出"基于目前已收集信息的回答"，并注明未尽事项。

截断与空输出也有专门出口：若 `finish_reason=truncated` 或推理预算耗尽（`reasoning_budget_exhausted`），调度器走 `continue_truncated`（推理预算耗尽时还会尝试抬升预算）而不是当作自然收尾；`LLMProviderTransportError` 已产出 `partial_response` 时异常向上传播，不把半截回答当完成。`CapabilityPrerequisiteError` 也直接上抛。

## 3. 通用循环：标签协议（quiz / research 用）

`run_agentic_loop`（`deeptutor/runtime/agentic/`）是另一套更简单的通用循环，核心是**标签协议**：能力声明自己的 `LabelProtocol(allowed, terminal, intermediate, final, tool_label)`，模型每轮输出必须带一个标签：

- `terminal`：结束循环（`final_label` 记录是哪一个）；
- `intermediate`：保留标签后的正文作为 assistant 上下文，继续下一轮；
- `final` 独立于前两者决定哪些标签的正文通过 `emit_final` 发给用户——终答标签可以不流正文，中间标签也可以边展示边继续（例如 chat 的 `PAUSE` 旁白）；
- `tool_label`：唯一允许带工具调用的标签（设为 `None` 则禁用原生工具调用）。
- 宿主还提供 `validate_terminal` 可选校验：不合格的终答同样按违例修复重试。

**协议违例的修复机制**——这是这套循环的精华：

```
模型输出：没有带标签的一坨文字            ← 违例：missing_label
系统反应：
  1. 不丢弃这段文字（保住已花的 token）
  2. 把它记为一条 assistant 消息（保留草稿，修复轮仍算一轮）
  3. 追加一条 role=user 修复提示："你的输出缺少标签，请按协议重试"
  4. 下一轮模型通常会带上正确标签
```

违例不只是 `missing_label`：带工具却不能配 `tool_label`、标签里夹带工具调用等，也有对应的修复词。另一种情况"只付了思考没交作业"（`reasoning_only`：模型输出了隐藏思考但没有任何标签）会被记录并走空回收恢复；恢复用尽由宿主 `force_finalize` 收尾。

**工具调用的配套细节**：assistant 消息回填时会**保留 thinking/reasoning 块**——DeepSeek、Anthropic 等要求把推理内容随消息回放，丢掉会报错。工具批被模型截断时整批拒绝并补桩（第 07 章）；上下文窗口有 guard（`guard_context_window`）做裁剪；临时模型消息（`with_transient_model_messages`）不会污染持久历史；流式网关若迟迟不关流，有 90s 空闲超时兜底逃离；宿主实现 `before_iteration` / `on_intermediate` 钩子注入进度或追加题目队列反馈。

## 4. 原生工具调用 vs DSML 回退

循环开跑前检测 provider 是否支持原生 tool-calling：

- 支持 → 直接用 API 的工具调用格式（最可靠）；
- 不支持 → 走 DSML 回退：用约定的文本格式描述工具调用，系统解析——兼容性换可靠性，行为一致。

## 5. 两套循环怎么选

| | chat 操作调度器循环 | 标签协议循环 |
|---|---|---|
| 使用者 | chat（及其循环扩展：deep_solve、ask_questions、mastery、subagent 等） | deep_question/question 管线、deep_research 管线、pageindex 推理 |
| 结束信号 | 宿主操作判定（check_finish / settlement / forced_finish） | 模型输出终答标签或终止工具 |
| 特色 | 单循环、探索/结算/空回收预算、TS 引擎镜像 | 标签协议、违例自修复、中间标签保留、PAUSE 支持 |

两者共享同一层工具执行（下一章）与同一结果信封（第 11 章）。

## 本章小结

- 循环 = 每轮一次 LLM 调用 + 工具轮，直到模型不要工具或预算用尽；chat 是单一对话流，每轮正文都保留。
- chat：极小调度器 + 操作宿主，探索 8 轮 / 结算 3 轮 / 空回收 2 次 / 每轮 8000 tokens，TS 引擎可切换。
- 通用循环：标签协议（allowed/terminal/intermediate/final/tool_label），违例不丢弃而是自修复，截断批整批拒绝。
- 预算耗尽走 forced_finish（强制收尾），仍带工具 schema 保缓存，但不执行模型再要的工具。

下一章：循环里"工具轮"内部发生了什么——并行、去重、暂停。
