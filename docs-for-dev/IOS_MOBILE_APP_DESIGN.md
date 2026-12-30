# DeepTutor iOS 移动端设计方案

> 状态：**v2 轻量化方案已实施**（2026-12-28）：M1 响应式打磨 + M2 PWA 化已完成（见 §4 实施记录）。
> v1（原生移动 App，Capacitor + 全新移动 UI）已搁置，调研结论保留在附录 A。

## 1. 目标与决策

**目标**：iPhone 上以"类 App"方式使用现有 `web/` 前端，后端服务继续运行在用户本机，同一局域网。**不写新的前端工程。**

| 决策点 | 结论 |
| --- | --- |
| 形态 | 现有 `web/` 前端做响应式适配 + PWA 化；Safari"添加到主屏幕"即全屏 App |
| 技术路线 | 选项 1（Safari + PWA）先行；选项 2（Capacitor 瘦壳）为可选后续 |
| 使用场景 | 自己手机 + 自己电脑，同一局域网；不走 App Store |
| 后端改动 | 零（`deeptutor start` 前后端已绑 `0.0.0.0`） |

## 2. 架构

```
iPhone Safari（添加到主屏幕 → 全屏 PWA，有图标无地址栏）
   │  http://<电脑IP>:3782  (LAN)
   ▼
电脑: deeptutor start
   ├─ Next 前端 0.0.0.0:3782（launcher.py:1650）
   └─ FastAPI 后端 0.0.0.0:8001（launcher.py:1696，serve 默认同）
        └─ 前端 proxy.ts 代理 /api/* 与 /ws
```

- 手机 Safari 直接访问 LAN http 明文不受 ATS 限制（ATS 只约束原生 App 网络栈），现状即可连通。
- 鉴权：自用默认 `AUTH_ENABLED=false`；如需开启，Safari 里走现有登录 UI（同源 cookie，零改动）。

## 3. 工作量清单

### 3.1 响应式适配（主要工作，两选项共享）

响应式基础设施**已存在**，只是采用率低：

- `web/hooks/useDevice.ts`：断点体系 mobile(<768) / tablet(768–1023) / desktop(≥1024)，`isCompact` 表示"无第二列空间"；约定视觉分支用 CSS（`max-md:`）、状态分支（抽屉开关等）用 hook。
- `web/components/layout/AppShell.tsx:100`：手机端侧栏已是 overlay drawer（`isMobile && !drawerOpen → inert`）。
- **现状缺口**：chat 相关代码仅 3 个文件采用（AppShell、UsageFooter、inline-answers）。

待适配面（用 Linux 上浏览器 device toolbar 即可开发验证，无需真机）：

1. ChatWorkspace 与消息流（气泡宽度、代码块横向滚动、KaTeX 公式换行）
2. 输入区/composer（工具托盘、附件栏在小屏的收纳）
3. 右侧面板（`isCompact` 下改 overlay，基建已有）
4. 设置/KB 等次级页面表格布局

### 3.2 PWA 化（轻，半小时级）

- `web/public/manifest.webmanifest` + `<link rel="manifest">`
- Apple meta：`apple-mobile-web-app-capable`、`apple-mobile-web-app-status-bar-style`、`apple-touch-icon`
- 应用图标一套（180/192/512）
- 注意：iOS 手动"添加到主屏幕" + apple meta 的全屏模式对 http 明文不强制 https，需真机验证一次；若遇阻，局域网内给前端加自签 https 或改用 IP 直连的备选方案。

### 3.3 可选后续：Capacitor 瘦壳

复用全部响应式工作，壳只做：连接页（地址记忆 + 健康检查）、`Info.plist`（`NSLocalNetworkUsageDescription`、ATS `NSAllowsLocalNetworking`、麦克风）、GitHub Actions 构建 ipa。签名两条路线见附录 A §5。

## 4. 分期

| 阶段 | 内容 | 验收标准 | 状态 |
| --- | --- | --- | --- |
| **M1** | ChatWorkspace/消息流/composer 响应式适配 | 手机 Safari 竖屏完成一次流式对话，无需横向滚动 | ✅ 完成（基础已存在，补齐小屏细节与安全区） |
| **M2** | PWA manifest + 图标 → "添加到主屏幕" | 主屏图标启动即全屏 App，面板/设置页可用 | ✅ 完成 |
| **M3** | 细节打磨：次级页面、语音输入权限引导、深色模式、安全区 | 日常主力使用无碍 | 待办（真机验证） |
| **M4**（可选） | Capacitor 瘦壳 + GitHub Actions ipa | 手机安装真 App | 可选 |

### 实施记录（2026-12-28）

调研发现 `web/` 已有响应式地基（`useDevice()` 断点、`AppShell` 手机抽屉、`SessionViewerPanel` 全屏、composer 容器查询），各主页面在 390px 视口无横向溢出。本次补齐的缺口：

- **PWA 元数据**（`web/app/layout.tsx`）：`manifest: "/manifest.webmanifest"`、`appleWebApp`（capable/title/statusBarStyle=default）+ `apple-mobile-web-app-capable`（旧版 iOS fallback）、`viewportFit: "cover"` 与明暗 `themeColor`。
- **Manifest**（`web/app/manifest.ts`）：`display: standalone`、`start_url: "/chat"`、192/512 + maskable 图标。
- **图标**（`web/scripts/sync-logo-assets.mjs`）：新增 `public/brand/icon-192.png`、`icon-512.png`、`icon-maskable-512.png`（纸色底、logo 在 80% 安全区内）。
- **鉴权豁免**（`web/lib/proxy-policy.ts`）：`webmanifest` 加入静态资源正则，`/manifest.webmanifest` 免鉴权重定向（`web/tests/proxy-policy.test.ts` 已覆盖）。
- **安全区**：`AppShell` 手机顶栏 `pt/h-[calc(...+env(safe-area-inset-top))]`；`SidebarShell`/`ClassicSidebarShell` 抽屉 `max-md` 顶部/底部安全区；`ChatComposer` 底部 `pb-[calc(...+env(safe-area-inset-bottom))]`；`SessionViewerPanel` 全屏面板 `max-md` 安全区。
- **小屏细节**：`ChatWorkspace` 欢迎语响应式（`text-[24px] sm:text-[40px]`、logo 同步缩小）；聊天页横边距 `px-4 sm:px-6`；composer 横边距 `px-4 sm:px-6`。

验证：`npm run typecheck` 通过；`npm run test:node` 中 3 个失败为分支既有问题（weread/reading/i18n，与本次无关）；Playwright iPhone 13 视口巡检 10 个主页面无横向溢出，`/manifest.webmanifest` 与图标均 200。

## 5. 已知限制

- PWA 无真独立进程/推送需 iOS 16.4+ 且已安装才支持（可选增强，非目标）。
- Safari 对 LAN 自签证书体验差——若未来要 https，倾向 `deeptutor serve` 前加本地反代而非改后端。
- 响应式适配是渐进的：先保 chat 主流程，长尾页面（可视化预览、视频课等重桌面特性）在手机上可接受降级。

---

## 附录 A：已搁置的 v1 方案（原生移动 App）调研结论

> 2026-12-28 曾定稿"Capacitor + 全新移动优先 Web UI（Vite），前端打包进 App，LAN 直连后端"方案，后因用户转向轻量化搁置。以下协议调研在将来走原生路线时仍有效。

### A1. 架构（v1）

```
iPhone: 移动 App（UI 打包在 App 内，Vite+React 移动优先 UI）
   │  REST + WS 直连（Bearer token）
   ▼
电脑: deeptutor serve :8001（不需要 Node/Next）
```

### A2. WebSocket `/ws` 协议契约

- 每帧（双向）必须带 `protocol_version: "2.0"`（`deeptutor/api/contracts/turn_protocol.py:12`）；命令 schema `extra="forbid"`；正文字段是 `content`（无 `message`），KB 字段是 `knowledge_bases`（非 `kb`）。
- 命令（`turn_protocol.py:165-178`）：`start_turn`（= `TurnRequest`，`core/turn_request.py:162`）、`subscribe_turn`/`subscribe_session`/`resume_from{turn_id, seq}`（断线重放）、`cancel_turn`/`submit_user_reply`/`user_input`/`regenerate`（须带 `command_id`，回 `command_ack`）、`check_active_turn`/`unsubscribe`/`ping`。
- 事件（`turn_protocol.py:181-228`，枚举同 `core/stream.py:17-34`）：`stage_start/stage_end/thinking/observation/content/tool_call/tool_result/progress/sources/result/error/session/session_meta/wait_for_input/done` + 控制 `command_ack/active_turn_info/pong/protocol_error`；`error.metadata.turn_terminal` 与 `done` 为终态。
- 参考实现：`web/features/chat/transport/TurnRuntimeClient.ts` — 按 `seq` 严格排序，gap ≤32 缓冲、超限或 5s 重发 `resume_from`（:568）；需 ACK 命令 30s 超时（:239）；重连指数退避。

### A3. 移动端所需 REST 端点

会话 `GET/DELETE/PATCH /api/sessions`、详情 `GET /api/sessions/{id}`（`sessions.py:261,466,547`）；能力 `GET /api/sessions/capabilities`（:50）；KB `GET/POST /api/knowledge-bases`、上传 `POST /api/knowledge-bases/{kb}/upload`（`knowledge.py:2889,3678,3558`）；设置/模型 `GET /api/settings`、`GET /api/settings/presets`、`GET/PUT /api/capabilities/settings`（`capabilities_settings.py:27,34`）；**非浏览器设备登录 `POST /api/auth/device-login`**（配对码+PIN，`auth.py:1001`）；附件回取 `GET /files/attachments/...`（`attachments.py:40`）；健康 `GET /health`（`main.py:541`）。

### A4. 直连可行性

LAN 直连不被拒：CORS 只影响浏览器（`api/main.py:77-105`）；security_guard 默认关闭（`security_guard.py:75`）；auth 开启时 REST 用 Bearer、WS 用 `?token=`，均不依赖浏览器。注意 `auth.private_login_hosts` 非空时 `POST /api/auth/login` 对非私有 host 403（`auth.py:163-177`）——用 `device-login` 绕开。聊天附件无独立上传端点，base64 内联进 `start_turn.attachments`（`pending-attachments.ts:82`），大文件走 KB multipart。

### A5. v1 构建路径

GitHub Actions `macos-15` runner：`npm ci → vite build → npx cap sync ios → xcodebuild`。签名：付费账号（$99/年，Secrets 全自动 + TestFlight）或免费 Apple ID（未签名 ipa + zsign + `pymobiledevice3` USB 安装，7 天过期重签）。

### A6. v1 选型依据（为何当初选 Capacitor 而非 React Native）

数学/LaTeX/GeoGebra/Mermaid 渲染复用 `web/` 的 KaTeX/markdown 栈是决定性因素；RN 需 WebView 岛且协议层重写。
