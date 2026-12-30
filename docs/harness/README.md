# DeepTutor Harness —— 回合执行机制详解（系列）

> 本系列回答一个问题：**一条用户消息从发出到回答完毕，系统里到底发生了什么？**
> 每一章对应 harness 的一个步骤，全部用"人话 + 具体例子"讲解。
> 需要查源码行号时，配合《docs-for-dev/HARNESS.md》（参考手册版）使用。

## 全景图

```
CLI / WebSocket /ws / Python SDK          ← 三个入口，同一套契约
        ↓  TurnRequest
┌──────────────────────────────────────────────────────┐
│ TurnApplicationService                                │ ① 幂等提交、订阅重放、取消、追问
│        ↓                                              │
│ TurnRequestPreparer（准入）                            │ ② 抢租约 → 建回合记录 → 拉起执行
│        ↓                                              │
│ TurnExecutor（回合体）                                 │ ③ 组装上下文 → 调引擎 → 逐事件落盘
│        ↓                                              │
│ TurnEngine → ChatOrchestrator                         │ ④ 路由到某个 Capability
│        ↓                                              │
│ Capability（chat / deep_research / ...）              │ ⑤ agentic 循环 + 工具
└──────────────────────────────────────────────────────┘
事件流：Capability → StreamBus → Executor（盖章/扣 done）→ 协调器（分配 seq）
        → 批量落盘数据库 + 推给订阅者（DONE 先落盘再放行）→ 前端/CLI/SDK
```

## 章节目录

| 章节 | 文件 | 讲什么 |
|---|---|---|
| 00 | [00-设计说明.md](00-设计说明.md) | **单篇设计总览**：目标、不变量、机制与取舍（想快速理解全貌，先读这篇） |
| 01 | [01-入口与请求.md](01-入口与请求.md) | 三个入口如何收敛成一个请求模型；幂等提交 |
| 02 | [02-准入与回合创建.md](02-准入与回合创建.md) | 准入闸门；"先抢租约再建记录"这条铁律 |
| 03 | [03-上下文组装.md](03-上下文组装.md) | `UnifiedContext`：交给能力的那个"背包"里装了什么 |
| 04 | [04-引擎与能力选择.md](04-引擎与能力选择.md) | TurnEngine / ChatOrchestrator 如何挑出处理者 |
| 05 | [05-工具面组装.md](05-工具面组装.md) | 每一轮给模型哪些工具；门控与安全闸 |
| 06 | [06-agentic-循环.md](06-agentic-循环.md) | chat 的单循环操作调度器；quiz/research 的标签协议循环 |
| 07 | [07-工具执行与暂停恢复.md](07-工具执行与暂停恢复.md) | 工具并行执行；`ask_user` 暂停与恢复 |
| 08 | [08-事件流与流式.md](08-事件流与流式.md) | 事件类型、StreamBus、缓冲落盘 |
| 09 | [09-持久化与重放.md](09-持久化与重放.md) | 刷新页面/断线后如何无缝回放 |
| 10 | [10-租约协调与故障恢复.md](10-租约协调与故障恢复.md) | fencing token、僵尸收割、leader 巡检、取消 |
| 11 | [11-结果信封与收尾.md](11-结果信封与收尾.md) | 成本信封、终止序列、会话标题彩蛋 |

## 回合的一生（速览）

```
queued ──→ running ──→ completed
   │          │  ↑
   │          ↓  └── 用户回答 ask_user 后恢复
   │      waiting_input
   │          │
   └──────────┴──→ failed / cancelled
```

## 核心设计不变量（每章都会用到）

1. **先租约，后记录**：回合先从协调器抢到"租约"（所有权凭证），才往数据库写记录。
   推论：*一条活跃记录如果没有租约，一定是僵尸*。故障恢复全靠这条推论。
2. **写操作带 fencing token**：租约携带单调递增的令牌，改状态、追加事件都必须带上。
   失去所有权的旧进程再写，一律被拒——数据不会被两个进程写花。
3. **活性看租约，不看记录年龄**：判断一个回合是不是活的，唯一依据是租约是否存在。
4. **DONE 先落盘，再放行**：发布 done 之前，执行器先 flush 全部普通事件、CAS 写终态，
   而 `_publish_live_event` 在把 done 交给本地订阅者之前还会同步 flush；普通事件则是
   先入协调器/内存并在每 25 条或 0.25s 后台 flush（失败退避到 5s），所以极端崩溃下
   本地直播可能丢掉最后一小段未落盘事件，重放以数据库 + 协调器尾巴拼接兜底。
5. **done 不是最后一个事件**：成功回合的 done 之后还有异步会话标题（`session_meta`）。
   重放逻辑必须"读过 done 后继续排到租约消失"（上限 30s）；标题生成只在 `status=completed`
   且非 regenerate 时触发。

## 术语表

| 术语 | 含义 |
|---|---|
| **回合（turn）** | 一次完整的问答执行。有唯一 `turn_id` 和状态机 |
| **能力（capability）** | 接管整个回合的多阶段流水线（chat、deep_research……） |
| **工具（tool）** | LLM 可单次调用的函数（web_search、rag……） |
| **租约（lease）** | 协调器颁发的回合所有权凭证，有时效，需续租 |
| **fencing token** | 租约附带的单调令牌，写入操作的"通行证" |
| **协调器（coordinator）** | 租约/事件/命令的中转站（进程内 Memory 或 Redis） |
| **StreamBus** | 每回合一条的事件总线，能力往里发，执行器往外转 |
| **StreamEvent** | 流事件：打字、思考、工具调用、进度、终态…… |
| **leader** | 后台巡检进程：负责恢复过期回合、跑定时任务 |

## 一个最小可运行的例子

```python
from deeptutor.app import DeepTutorApp, TurnRequest

app = DeepTutorApp()
_, turn = await app.start_turn(
    TurnRequest(content="用一句话解释傅里叶变换", capability="chat")
)
async for event in app.stream_turn(turn["id"]):
    print(event["type"], event.get("content", ""))
```

命令行等价物：`deeptutor run chat "用一句话解释傅里叶变换"`，或进入 REPL `deeptutor chat` 后用 `/regenerate` 重答上一题。
