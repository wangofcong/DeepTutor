# Chrome 扩展「发送到 DeepTutor」— 设计与实现

> 所属里程碑：M5-1（`0fc4efb93`）+ 局域网/Tailscale 补充（`cf996d6c0`、`9280f8f91`）
> 源码：`apps/chrome-weread/`；后端路由：`deeptutor/api/routers/weread_extension.py`
> 本文是 M5-1 实现与设计思路的完整存档，代码即真相；本文随代码演进维护。

---

## 1. 目标与边界

**目标**：在微信读书（`weread.qq.com`）阅读页里，把**用户选中的一段文字**一键发送到
DeepTutor，变成一条「选中片段」（selection），随后可以在 DeepTutor 里针对它提问/讨论。

**硬约束**（与集成设计 §6.4 一致，所有里程碑共同遵守）：

| 约束 | 说明 |
|---|---|
| 不注入/篡改页面 | 扩展只监听、只读取，绝不往 `weread.qq.com` 页面注入脚本或修改 DOM（设计 §6.4.3）。 |
| 用户选区是唯一正文来源 | 正文唯一来源是用户复制的选中片段（`content_mode=user_selection`）。不读章节正文、不重放章节文本、不 OCR 整书。 |
| 双 ID 模型 | `web_book_id`（24 字符 URL id）只用于页面/材料标识；`api_book_id`（数字，来自 `GET /web/book/readInfo`）才用于笔记端点。扩展**不猜** `api_book_id`，由后端解析或跳过（`id_unresolved`）。 |
| 绝不调用写接口 | 不调用 `POST /web/book/read`（进度写入），不写回微信读书。 |
| 凭据最小化 | 一次性令牌/设备密钥后端只存哈希，令牌 10 分钟有效、单次使用；设备密钥可撤销。 |
| 账号身份后端注入 | `account_id` 由后端从设备密钥解析，**绝不来自请求体**。 |
| 来源强制 | `source="extension"` 由后端强制，客户端无法伪造其他来源。 |
| 日志纪律 | 后端日志不记录 cookies、headers、引用文本、令牌、设备密钥。 |

---

## 2. 总体架构

MV3 Chrome 扩展，四个入口 + 一个共享纯逻辑层：

```
┌────────────────────────── apps/chrome-weread/ ──────────────────────────┐
│                                                                          │
│  manifest.json  (MV3)                                                    │
│      │                                                                    │
│      ├── src/background.js    MV3 classic service worker                  │
│      │     · 右键菜单「发送到 DeepTutor」（仅 weread.qq.com）               │
│      │     · 收 popup 消息 → 问 content script 要最近一次捕获 → POST 后端   │
│      │     · 结果/错误用 chrome.notifications 提示                        │
│      │                                                                   │
│      ├── src/content.js       content script（isolated world，only 读）   │
│      │     · 监听 copy 事件 + mouseup 选区，缓存最后一次捕获（一次性）      │
│      │     · 收到 weread-get-capture 消息才交还，交还即清空（one-shot）    │
│      │                                                                   │
│      ├── src/popup.{html,js}  工具栏弹窗：预览捕获 → 「发送」→ 打开设置    │
│      ├── src/options.{html,js} 选项页：填后端地址 + 一次性令牌 → 配对       │
│      │     · LAN/Tailscale：运行时 chrome.permissions 按地址授权           │
│      ├── src/core.js          共享纯逻辑（UMD），三个环境复用、可 node 单测 │
│      └── icons/               16/48/128 PNG                               │
│                                                                          │
│  后端（deeptutor，8001）                                                  │
│   POST /api/weread/extension/tokens    签发一次性令牌（需登录 session）    │
│   POST /api/weread/extension/pair      令牌→持久设备密钥（返回一次）        │
│   GET  /api/weread/extension/status    校验设备密钥                       │
│   POST /api/weread/extension/selections 提交选中片段（X-Weread-Device-Key）│
│   DELETE /api/weread/extension/selections/{id} 撤销某条选中片段(owner校验) │
│   DELETE /api/weread/extension/devices 自撤销设备                         │
└──────────────────────────────────────────────────────────────────────────┘
```

**为什么把纯逻辑抽成 `core.js`**：内容脚本、service worker、popup/options 都要用同一套
URL 解析、载荷构建、API 封装。放进一个 **UMD 模块**，三个运行时用三种方式加载
（content script 作为声明脚本、service worker 用 `importScripts`、popup/options 用
`<script>` 标签），同时能被 Node 的 `node:test` 直接 `require`。`core.js` 里**不碰
`chrome.*` API、不碰 DOM**，所以所有分支都能单测，浏览器特有的部分（权限、storage、
通知）留在各入口文件里薄薄一层。

---

## 3. 核心设计思路

### 3.1 捕获路径：copy 事件，而不是 DOM 选区

微信读书阅读器把正文渲染到 **canvas**，DOM 选区经常为空；右键「复制」时 `copy` 事件的
`clipboardData` 却总是带明文文本。M4 桌面桥已证明这条路可靠。因此：

- **主路径**：`document.addEventListener("copy", ...)` 读 `clipboardData.getData("text/plain")`。
- **兜底**：`mouseup` 时若有非空 DOM 选区也记录（书架/目录页是 DOM，可选中）。
- 捕获写进 content script 里的一个**一次性缓存**；后台通过 `weread-get-capture`
  **取走即清空**——所以快捷键、自动发送、右键、弹窗四个触发源**永远不会双发**
  （第二个触发者取到空就 no-op）。
- 捕获有 **10 分钟 TTL**：过期的捕获视为空（避免久远复制被快捷键误发）。

### 3.1b 发送触发：快捷键（默认）→ 可选自动发送 → 手动

| 触发 | 默认 | 说明 |
|---|---|---|
| `Alt+S` 快捷键 | 开 | content script 监听 `keydown`（只监听、不 `preventDefault`），发 `weread-send-capture` 给后台；**选中后未复制时**先自动触发一次 `document.execCommand("copy")` 走微信读书自身的复制路径（canvas 阅读器的文字不在 DOM 选区，但页面拦截 `copy` 事件用内部选中状态填剪贴板），再发送；仅限 weread.qq.com 页面，无全局热键冲突 |
| 复制后自动发送 | 关 | 选项页开关；复制后 debounce 1.2 秒，`quote.length ≥ 15`（`MIN_AUTO_SEND_CHARS`）才发；`mouseup` 选区不触发 |
| 右键菜单 / 弹窗 | 开 | 显式手动路径，始终可用 |

- 非阅读页（取不到 `book_id`）在快捷键/自动发送模式下**静默跳过**，不弹提示。
- 「未配对 / 无捕获 / 401」类提示**60 秒限流**一次，避免连按刷屏。

### 3.2 双 ID：只解析 web_book_id，api_book_id 绝不猜

`parseBookId(url)` 从阅读页 URL 提取 24 字符的 `web_book_id`（优先正则
`/^[A-Za-z0-9]{24}$/`，兜底排除已知非 ID 段后的短 id）。数字型 `api_book_id`
**不在扩展里解析**：笔记端点需要它时由后端从设备密钥对应的账号去 `readInfo` 解析，
失败即 `id_unresolved`，绝不用 URL 里的数字去猜。扩展与后端之间只传 `web_book_id`
与 `source_url`。

### 3.3 配对流程：一次性令牌 → 持久设备密钥

```
DeepTutor 网页(已登录)                 Chrome 扩展选项页
    │  POST /extension/tokens                │
    │  ←—— 一次性令牌(仅展示一次,10min) ——→   │  粘贴令牌
    │                                       │  POST /extension/pair
    │                                       │  ←—— 设备密钥(仅返回一次)
    │                                       │  密钥存 chrome.storage.local
```

- 令牌：一次性（消费即作废）、10 分钟 TTL，签发时只能看一次。
- 设备密钥：持久、可撤销；后端与令牌都只存 **sha256 哈希**。
- 后续每次 `selections`/`status`/`devices` 请求都带 `X-Weread-Device-Key` 头，后端
  按哈希查设备 → 注入该设备绑定的 `account_id`。
- 撤销入口：选项页「取消配对」（自撤销）、DeepTutor 网页「微信读书 → Chrome 扩展」
  面板（按设备撤销/全撤销）、登出/删除账号数据时全部撤销。

### 3.4 地址授权模型：默认仅 localhost，LAN/Tailscale 需运行时授权

- 默认 `host_permissions` 只含 `http://127.0.0.1/*`、`http://localhost/*`、
  `https://weread.qq.com/*`（发请求 + 内容脚本匹配）。
- `optional_host_permissions: ["http://*/*", "https://*/*"]`：非回环地址**不默认授权**。
- 选项页在配对/检查/取消前调用 `ensureHostGranted(baseUrl)`：
  - 回环地址（`localhost`/`127.0.0.1`/`::1`，见 `isLoopbackHost`）→ 已授权，跳过；
  - 否则 `chrome.permissions.contains` 查该地址的 match pattern
    （`hostPatternForUrl` → `<scheme>://<hostname>/*`，**match pattern 不带端口**）；
  - 未授权则 `chrome.permissions.request` 弹出**精确到该 host** 的授权提示。
- 好处：Tailscale 的 `100.x.y.z` 地址就是普通 HTTP 主机，走同一条路径，**零特判**；
  授权可在 `chrome://extensions` → 该扩展 →「网站访问权限」里随时撤销；配对令牌的
  host-permission 授权与 token/device-key 双因素互补——即使令牌泄露，浏览器也不会
  自动向未授权地址发请求。

### 3.5 不注入、不主动外发、不可信数据处理

- 内容脚本运行在 **isolated world**，只 `addEventListener`，不写页面（§6.4.3）。
- 默认**需要明确动作才发送**（`Alt+S` / 右键 / 弹窗）；「复制后自动发送」是可选开关
  （默认关），且有 ≥15 字门槛 + 发送后可撤销兜底。
- 任何 `quote`/`note`/URL 都被当作**不可信数据**：`sanitizeQuote` 裁剪到 2000 字符，
  载荷构建只取所需字段；后端再做形状校验，绝不执行。
- `source` 在客户端也强制为 `"extension"`，但后端**再强制一次**——恶意客户端伪造
  其他 source 会被拒。

### 3.6 撤销：误发能真的删掉

发送成功后后台在 `chrome.storage.local` 记一条 `dtWereadLastSent`（`selection_id` +
引文摘要 + 时间），并弹无按钮通知「已发送 · 点此撤销」。撤销有两个入口，跨平台可靠：

- **通知点击**：`chrome.notifications.onClicked`（无按钮通知在桌面平台都可点击）→
  `undoLastSend()`。
- **弹窗按钮**：popup 显示「撤销最近一次发送」→ `weread-undo-send` 消息 → 同一撤销链路。

撤销调用新增的后端端点 `DELETE /api/weread/extension/selections/{id}`：设备密钥鉴权 +
`account_id` 从设备注入，与网页端 `weread.py` 的删除一致地做 owner 校验（他人/未知/
已删一律 404 `selection_not_found`，不泄露），软删除 + `refresh_material` 重建单元文本
+ M3 `on_selection_deleted` 钩子清理 KB。撤销成功/失败（404/401）都清本地
`dtWereadLastSent`，避免弹出一个已失效的「撤销」按钮。

---

## 4. 模块实现细节

### 4.1 `manifest.json`

```json
{
  "manifest_version": 3,
  "permissions": ["contextMenus", "storage", "notifications"],
  "host_permissions": ["http://127.0.0.1/*", "http://localhost/*", "https://weread.qq.com/*"],
  "optional_host_permissions": ["http://*/*", "https://*/*"],
  "background": { "service_worker": "src/background.js", "type": "classic" },
  "content_scripts": [{
    "matches": ["https://weread.qq.com/*"],
    "js": ["src/core.js", "src/content.js"],
    "run_at": "document_idle",
    "all_frames": true
  }],
  "action": { "default_popup": "src/popup.html" },
  "options_page": "src/options.html"
}
```

- **classic service worker + `importScripts`**：避免用 ES module 时 `core.js` 要单独
  列为 type module 的麻烦，`importScripts` 一条语句即加载 UMD 包。
- `notifications` 权限：发送成功/失败给系统通知，失败时兜底用 `action.setBadgeText`。
- `all_frames: true`：阅读器可能有 iframe，多 frame 都能捕获。

### 4.2 `core.js` — 纯逻辑层

| 函数 | 职责 | 关键点 |
|---|---|---|
| `isWereadUrl(url)` | `https://weread.qq.com` 校验 | 后端也会按 `source_url` 前缀再校验 |
| `parseBookId(url)` | 提取 web_book_id | 24 字符正则优先；兜底 8–32 字母数字并排除 `_NON_ID_SEGMENTS` |
| `sanitizeQuote(text)` | trim + 截断 2000 | 对齐后端 `MAX_QUOTE_CHARS` |
| `buildSelectionPayload({quote,url,chapterTitle,note})` | 组 payload | `chapter_id` 置空、`source` 写死 `"extension"` |
| `hostPatternForUrl(baseUrl)` | → `<scheme>://<hostname>/*` | 去掉端口（match pattern 语义） |
| `isLoopbackHost(hostname)` | 回环判断 | 已授权，跳过权限弹窗 |
| `sendSelection / pair / checkStatus / unpair / deleteSelection` | 后端 API 封装 | 统一 `_request`：`X-Weread-Device-Key` 头、错误带 `.status`/`.code`；`deleteSelection` 为 `DELETE /selections/{id}` |
| `MIN_AUTO_SEND_CHARS = 15` | 自动发送门槛 | 复制后自动发送只发 ≥15 字的片段 |

**错误规范**：非 2xx 时抛 `Error`，附加 `error.status`（HTTP 状态）和 `error.code`
（后端 detail 里的业务码，如 `weread_extension_unauthorized`）。选项页据此把 401
翻译成「设备密钥已失效，请重新配对」。

### 4.3 `content.js` — 捕获层 + 触发层

- 一次性缓存 `capture = { quote, url, chapterTitle, at }`，**10 分钟 TTL**（`isCaptureFresh`）。
- `copy` 事件主路径 + `mouseup` 选区兜底（`mouseup` 只更新缓存，不触发自动发送）。
- `extractChapterTitle(document)`：优先 `.renderTargetPageInfo_header_chapterTitle`，
  兜底任何含 `chapterTitle`/`chapter_title` 的 class。
- `weread-get-capture` 消息：返回捕获并**清空**（防重复发送）；
  `weread-peek-capture` 消息：只预览不清空（弹窗用它预览，实际发送时再取）。
- `keydown` 监听 `Alt+S`（无 ctrl/meta/shift）→ `weread-send-capture`；只在
  `dtWereadShortcutSend` 开启时响应，**不 `preventDefault`**、不干扰页面。
- **自动复制（选中即发）**：`Alt+S` 时若无刚复制的新内容，执行
  `document.execCommand("copy")` 触发页面自身的复制路径，150ms 后取捕获发送——
  复制失败（选中状态被清掉）则退回「请先复制」提示，行为与现状一致。
- 可选自动发送（`dtWereadAutoSend` 开关，默认关）：copy 后 debounce 1.2 秒，
  ≥`MIN_AUTO_SEND_CHARS` 且捕获未过期才发；连按复制只发最后一段。

### 4.4 `background.js` — 调度层

- `onInstalled` 注册右键菜单，`documentUrlPatterns` 限定 `weread.qq.com/*`。
- 四个触发源汇到同一 `sendActiveTab(tabId)`：`contextMenus.onClicked`、
  popup 的 `weread-popup-send`、content 的 `weread-send-capture`（用 `sender.tab.id`）。
- `sendActiveTab` 链路：取配置 → 校验 deviceKey → 问 content script 要捕获 →
  校验是微信读书页 → 解析出 `book_id` → `sendSelection` → 记录 `dtWereadLastSent`
  → 通知「已发送 · 点此撤销」。每个失败分支都给用户明确的中文提示。
- `weread-send-capture`（快捷键/自动发送）在取不到 `book_id` 时**静默跳过**；
  右键/弹窗路径才提示「无法识别书籍」。
- 提示限流：`notifyThrottled`（60 秒内同类提示只弹一次），防连按刷屏。
- `chrome.notifications.onClicked` + popup 的 `weread-undo-send` 都汇到
  `undoLastSend()`：调 `WereadCore.deleteSelection`，成功/失败都清
  `dtWereadLastSent` 与撤销通知，避免出现失效的撤销入口。
- 发送结果里的 `deduped` 字段：后端判重时通知「这段文字之前已发送过」。

### 4.5 `options.js` — 配对/授权 + 发送方式

- 三个按钮：配对、检查状态、取消配对。
- `ensureHostGranted` 用 **callback 形式** 的 `chrome.permissions.contains/request`
  （promise 包装），兼容所有 Chrome 版本，避免 `.length` 启发式。
- 取消配对：先尝试远端自撤销（`unpair`），**无论远端成败都清本地密钥**——保证扩展
  停止外发；远端撤销失败时提示可去 DeepTutor 网页撤销。
- 配对成功保存 `baseUrl/deviceKey/accountId/username` 到 `chrome.storage.local`。
- 新增发送方式开关（写 `chrome.storage.local`，content script 监听生效）：
  `dtWereadShortcutSend`（快捷键 Alt+S，默认开）、`dtWereadAutoSend`（复制后自动
  发送，默认关，附 ≥15 字/1 秒停顿说明）。

### 4.6 `popup.js` — 快速发送 + 撤销

- 打开时用 `weread-peek-capture` **预览**捕获（不清空，实际发送时后台再取，修复
  旧版「预览即清空导致点发送无内容」的问题）。
- 「发送」→ 发 `weread-popup-send` 给 background（保持单一发送路径）。
- 有 `dtWereadLastSent` 时显示「撤销最近一次发送」按钮 → `weread-undo-send`；
  撤销成功后隐藏。
- 「打开扩展设置」→ `chrome.runtime.openOptionsPage()`。

---

## 5. 数据流时序

**快捷键发送（最常用）**：

```
用户: 在微信读书阅读页选中一段文字（可先复制，也可不复制）
用户: 按 Alt+S
content.js: keydown → 有刚复制的内容？直接发；没有则 document.execCommand("copy")
            触发页面复制路径（150ms 后取）→ chrome.runtime.sendMessage({type:"weread-send-capture"})
background.js: sendActiveTab(sender.tab.id)
              → loadConfig() → deviceKey 存在?
              → chrome.tabs.sendMessage(tab, weread-get-capture)  [取走即清空]
              → isWereadUrl(capture.url)  校验
              → buildSelectionPayload() → book_id 解析（非阅读页静默跳过）
              → WereadCore.sendSelection(baseUrl, deviceKey, payload)
后端 /extension/selections: 验设备密钥 → 注入 account_id → 校验形状 →
    入库（content_mode=user_selection, source=extension）→ 返回 { selection_id, deduped }
background.js: 存 dtWereadLastSent → 通知「已发送 · 点此撤销」
```

**撤销（误发兜底）**：

```
用户: 点通知（或 popup「撤销最近一次」）
background.js: undoLastSend() → WereadCore.deleteSelection(baseUrl, deviceKey, selection_id)
后端 DELETE /extension/selections/{id}: 验设备密钥 → owner 校验 →
    软删除 → refresh_material 重建单元文本 → M3 on_selection_deleted 清 KB
background.js: 清 dtWereadLastSent → 通知「已撤销」（404/401 也清本地并提示）
```

**配对**：

```
DeepTutor 网页: 生成一次性令牌 → 复制
options.js: 填后端地址 + 令牌 → ensureHostGranted(地址)   [LAN 时弹授权]
          → WereadCore.pair(baseUrl, token) → 设备密钥(返回一次)
          → chrome.storage.local 持久化
```

---

## 6. 测试

```bash
# 纯逻辑单测（core.js 所有分支）
node --test apps/chrome-weread/test/core.test.mjs        # 20 个用例

# 后端扩展路由（26 个用例，含在 tests/weread/ 74 个里）
pytest tests/weread/test_weread_m5_extension.py
pytest tests/weread/                                     # 全量 74 个
```

`core.test.mjs` 覆盖：`isWereadUrl`、`parseBookId`（24 字符/短 id/非阅读页）、
`sanitizeQuote`（trim/截断）、`buildSelectionPayload`、`isLoopbackHost`、
`hostPatternForUrl`（去端口/非法 scheme/坏 URL）、`pair`/`sendSelection`/
`deleteSelection` 的 payload/头/错误解析、`MIN_AUTO_SEND_CHARS`。浏览器专属行为
（权限弹窗、storage、通知、keydown）不做单测，靠人工在 `chrome://extensions` 验证。

---

## 7. 打包与安装

```bash
# 打单文件包（解压后含 manifest.json 于根目录）
cd apps/chrome-weread && zip -r dist/deeptutor-weread-extension.zip manifest.json icons src
```

安装：解压 → `chrome://extensions` 开发者模式 →「加载已解压的扩展程序」→ 选解压目录。
LAN/Tailscale 后端：选项页填后端地址（如 `http://100.89.230.62:8001`），首次配对
浏览器会弹一次针对该地址的授权。

---

## 8. 威胁模型与决策记录

| 威胁 | 缓解 |
|---|---|
| 令牌被截获 | 一次性、10 分钟 TTL、只返回一次、后端只存哈希 |
| 设备密钥泄露 | 可撤销、只存哈希、401 即提示重新配对；可网页端全撤销 |
| 恶意网页诱导发送 | 右键菜单 `documentUrlPatterns` 限定 `weread.qq.com/*`；`isWereadUrl` 二次校验；内容脚本 isolated world 只读不写 |
| 后端地址被替换 | host-permission 按地址授权、可撤销；与 localhost 默认值互补 |
| 引用/URL 是脏数据 | `sanitizeQuote` 截断、payload 只取白名单字段、后端形状校验、不执行 |
| 伪造 source | 后端强制 `source="extension"`，客户端改不了 |
| 误发/连发 | 捕获 one-shot（取走即清空，四个触发源不会双发）、快捷键默认才发、自动发送可关且 ≥15 字门槛、后端按内容+账号判重（`deduped`） |
| 误发兜底 | 撤销端点 owner 校验 + 软删除；通知点击 / popup 按钮两入口；404/401 都清本地 lastSent |
| 快捷键全局冲突 | 快捷键在 weread.qq.com 页面由 content script 监听（非全局 `commands`），不抢系统热键；可选项页关闭 |
| 日志泄露 | 后端不记录 cookie/header/正文/令牌/密钥 |

**关键决策回看**：

1. **UMD core.js**——一个纯逻辑层三环境复用 + 可单测，是「浏览器 API 隔离」的最佳
   性价比：`chrome.*`/DOM 全留在入口文件，单测覆盖率高、回归成本低。
2. **copy 事件而非选区**——canvas 阅读器的现实约束，与 M4 桌面桥同一结论。
3. **host-permission 运行时授权**——用浏览器原生的最小权限模型覆盖 LAN/Tailscale，
   后端零改动，安全边界由 Chrome 兜底。
4. **web_book_id 只在客户端解析，api_book_id 只在后端解析**——各做各的、各验证各的，
   彻底规避「拿 URL 数字猜 api_book_id」的隐患。
5. **多触发源 + 撤销**——复制后用 `Alt+S`（默认开启）即时发送，自动发送为可关的可选项，
   右键/弹窗手动路径保留；撤销走后端 owner 校验的删除端点 + 通知/弹窗两入口。把「简化
   操作」和「防误发」分开满足，而不是牺牲其中一头。
