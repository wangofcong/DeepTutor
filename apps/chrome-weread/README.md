# 发送到 DeepTutor（Chrome 扩展）

在微信读书（`weread.qq.com`）选中并**复制**一段文字，右键「发送到 DeepTutor」，
把这段文字作为一条选中片段发送到本机的 DeepTutor（仅 `localhost`/`127.0.0.1`）。

> 微信读书阅读器把正文渲染到 canvas，DOM 选区经常为空；因此本扩展以**用户复制
> （`copy` 事件）**为唯一可靠的捕获路径——与 M4 桌面桥一致。扩展只读取、从不注入
> 或篡改微信读书页面。

## 原理

```
DeepTutor 网页(已登录)           Chrome 扩展
    │  POST /api/weread/extension/tokens
    │  ──────────────────────────────► 返回一次性令牌(仅展示一次)
    │                                 
    │  选项页粘贴令牌 → POST /extension/pair（一次性、10 分钟有效）
    │  ◄────────────── 返回持久设备密钥(仅返回一次)
    │
微信读书阅读页: 复制文字 → 右键发送
    │  POST /extension/selections + X-Weread-Device-Key
    │  ──────────────────────────────► 后端按设备密钥解析账号并入库(source=extension)
```

- 配对令牌：一次性、10 分钟过期；后端只存哈希。
- 设备密钥：持久、可撤销（网页端「微信读书 → Chrome 扩展」里撤销，或登出/删除账号数据自动全部撤销）；后端只存哈希。
- 账号身份由设备密钥在后端解析，**绝不来自请求体**。
- 默认只发往 `http://127.0.0.1:*` / `http://localhost:*`；局域网后端需在选项页填入其地址，并在首次配对该地址时授权（`chrome.permissions` 运行时授权，见下）。

## 安装（开发）

1. Chrome 打开 `chrome://extensions`，开启「开发者模式」。
2. 「加载已解压的扩展程序」，选择本目录 `apps/chrome-weread/`。
3. 打开扩展的「选项页」（右击图标 → 选项）。

## 配对步骤

1. 启动 DeepTutor（后端默认 `http://127.0.0.1:8001`），并确保
   `data/user/settings/weread.json` 中 `enabled` 与 `extension_enabled` 为 `true`
   （可在设置页开启「微信读书」和「Chrome 扩展」）。
2. 在 DeepTutor 网页的「微信读书 → Chrome 扩展」面板点击「生成配对令牌」，复制令牌。
3. 在扩展选项页粘贴令牌，点「配对」。配对成功后即可使用。

## 使用

- 在微信读书阅读页**复制**选中文字（Ctrl/Cmd+C）。
- 右键「发送到 DeepTutor」，或点击工具栏图标 →「发送到 DeepTutor」。
- 发送成功后可在 DeepTutor 里继续提问/讨论。

## 局域网后端（跨机器）

DeepTutor 后端监听 `0.0.0.0:8001`，局域网内可直接访问；扩展默认只授权本机
回环地址，要用局域网后端需额外一步：

1. 选项页把「DeepTutor 地址」改成后端所在机器的地址，如
   `http://192.168.1.10:8001`（或 Tailscale 内网地址，如
   `http://100.89.230.62:8001` —— Tailscale 的 `100.x.y.z` 地址就是普通
   HTTP 主机，无需任何特殊处理）。
2. 点「配对」（或「检查状态」）时，Chrome 会弹出一次权限提示，询问是否允许
   扩展访问该地址 —— 点「允许」。只对**这一个地址**授权，且可在
   `chrome://extensions` → 该扩展 → 网站访问权限 里随时撤销。
3. 之后右键发送即走局域网直达后端。

安全说明：令牌/设备密钥仍在配对时一次性返回、后端只存哈希；「仅 localhost」
的保护在授权后只收窄到「你显式允许的地址」。请只授权可信局域网地址，不要在
不可信网络上使用。

## 开发

- `src/core.js`：纯逻辑（URL 解析、载荷构建、API 调用），无 chrome.* API，可单测。
- `src/content.js`：阅读页捕获（isolated world）。
- `src/background.js`：右键菜单、发送流程。
- `src/options.*` / `src/popup.*`：配对设置与快速发送。
- `scripts/gen_icons.py`：生成图标（仅标准库）。

测试：

```bash
node --test test/core.test.mjs
```

## 安全约束

- 不自动发送：复制只暂存在内容脚本，点击「发送」才提交。
- 仅 `weread.qq.com` 来源：`isWereadUrl` 校验 + 后端 `source_url` 前缀校验。
- 不写回、不读章节正文、不解密、不绕过 DRM：`POST /web/book/read` 永不调用，
  正文唯一来源是用户复制的选中片段（`content_mode=user_selection`）。
- 密钥/令牌只在配对时返回一次；后端日志不记录正文、令牌、设备密钥。
