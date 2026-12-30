# DeepTutor Harness 技能 / 工具 / 插件清单

> 本文回答一个问题:**harness 在一轮回合里,到底能挂载哪些技能、工具和插件?**
> harness 的定义与回合执行机制见 `docs/harness/00-设计说明.md`;源码行号速查见 `docs-for-dev/HARNESS.md`。
> 注意:本文讲的是 DeepTutor 自己的 agent harness,不是宿主编辑器(如 Claude Code)的技能。
> 清单为静态盘点(2026-12-29),以文中标注的"权威来源"文件为准。

---

## 总览

| 层级 | 是什么 | 谁决定挂载 | 权威来源 |
|---|---|---|---|
| 技能 Skill | SKILL.md 知识包(操作手册),按需 `read_skill` 读入 | 用户安装 + 上下文里出现技能清单 | `deeptutor/services/skill/` |
| 工具 Tool(Level 1) | 单函数工具,LLM 按需调用 | 用户开关 / 上下文门控 / 能力自有 | `deeptutor/tools/builtin/__init__.py`、`deeptutor/agents/_shared/tool_composition.py` |
| 能力 Capability(Level 2) | 多阶段管线,接管整个回合 | TurnEngine 按回合路由 | `deeptutor/runtime/bootstrap/builtin_capabilities.py` |
| 插件 / 模块 | 可选依赖组,装/卸整个功能域 | 安装期 + `module enable/disable` | `pyproject.toml [tool.deeptutor.optional-dependencies]`、`deeptutor/plugins/` |

---

## 1. 技能(Skills)

技能是"写给模型的操作手册"而不是函数:一个目录含 `SKILL.md`(YAML frontmatter + Markdown playbook)。回合开始时,可用技能的**清单**(名字 + 一句话描述)注入 `UnifiedContext` 的环境块;模型判断某个技能相关时,用 `read_skill` 工具把完整手册读进上下文,再用 `exec` 等工具按手册执行。

- 服务层:`deeptutor/services/skill/`(`service.py` 运行时、`hub.py` 技能市场、`taxonomy.py` 分类体系)
- API:`deeptutor/api/routers/skills.py`(发布/更新/导入)

### 1.1 内置技能(`deeptutor/skills/builtin/`)

| 技能 | 功能 | 依赖 |
|---|---|---|
| `pdf` | 读取/抽取文本表格、创建、合并/拆分/旋转、加水印、加密、填表、渲染成图 | sandbox: shell |
| `docx` | Word 文档读写:抽摘要、生成带标题/表格/图片/目录的报告、查找替换、修订(redline)与批注 | sandbox: shell |
| `pptx` | PPT 读写:按大纲生成幻灯片、抽取讲稿、编辑形状/表格/图表、导出 PDF/图片 | sandbox: shell |
| `xlsx` | Excel/CSV 读写:公式、样式、图表、多 sheet、清洗脏表格、从零构建 | sandbox: shell |
| `skill-creator` | 设计与编写新的 DeepTutor 技能(SKILL.md 包) | — |

### 1.2 技能市场(Hub)

`_BUILTIN_HUBS`(`hub.py`)内置两个 ClawHub 兼容市场,可按 `hub:owner/slug@version` 引用安装外部技能包:

| Hub | 说明 |
|---|---|
| `clawhub` | 默认通用技能市场 |
| `eduhub` | 教育向技能市场,发布时用 `taxonomy.py` 的双语分类体系(track / language / domains / stages / forms / audiences) |

---

## 2. 工具(Tools)— Level 1

### 2.1 用户可开关工具(`/settings/tools`,8 个)

`USER_TOGGLEABLE_TOOL_NAMES`(`deeptutor/tools/builtin/__init__.py`)是权威开关列表;CLI `--tool` 只能从这里选,且不绕过上下文门。

| 工具 | 功能 |
|---|---|
| `brainstorm` | 对一个话题做广度优先的多方案探索,每个方案带理由 |
| `web_search` | 联网搜索,返回带引用的摘要结果 |
| `paper_search` | arXiv 预印本检索,返回精简元数据 |
| `zotero_search` | 按标题检索用户配置的 Zotero 文献库 |
| `reason` | 用独立的 LLM 调用对复杂子问题做深度推理 |
| `geogebra_analysis` | 分析数学题目图片,产出 GeoGebra 命令 |
| `imagegen` | 按文字描述生成图片 |
| `videogen` | 按文字描述生成短视频 |

### 2.2 上下文门控自动挂载工具(30 个)

`CONFIGURABLE_BUILTIN_TOOL_NAMES` 是权威列表。这些工具不靠用户开关,而是由 `tool_composition.py` 的 `ToolMountFlags` 按回合上下文自动挂载(挂上了就是产品聊天输入框里"锁定"的那批):挂了知识库 → `rag`;开了沙箱 → `exec`;用户有记忆/笔记本 → 对应读写工具;配了扩展工具 → `load_tools`/`call_tool`。IM 伙伴(partners)可按伴侣逐个允许/拒绝这批工具。

| 分组 | 工具 | 功能 |
|---|---|---|
| 知识库检索 | `rag` | 从附加的知识库检索相关段落 |
| | `kb_files` | 列出某个附加知识库里存了哪些文档 |
| | `knowledge_frontier` | 总结一个知识库的主题与空白(知识边界) |
| | `read_source` | 按 id 读入某条附加源的全文 |
| | `propose_book_edit` | 对书籍(books 能力)草稿提出修订建议 |
| 深度研究 | `preprint` | 预印本推荐/检索(deep_research 文献面) |
| | `research_audit` | 研究计划的审计/查漏 |
| | `research_lit` | 研究文献列表检索(1–25 条) |
| 记忆与学习日志 | `read_memory` | 读用户持久记忆:近期学习摘要与偏好 |
| | `write_memory` | 保存用户明确表达的偏好(≤240 字) |
| | `learning_status` | 读软学习日志:使命(主题+原因+水平)等 |
| | `learning_update` | 自由格式更新软学习日志 |
| 技能 | `read_skill` | 读入一个技能的完整 SKILL.md 手册或附属文件 |
| 笔记本与收藏 | `list_notebook` | 列出用户的收藏集与其中记录 |
| | `list_favorites` | 列出收藏集内的具体记录 |
| | `write_note` | 写/编辑笔记本笔记 |
| | `save_favorite` | 保存或编辑收藏记录 |
| | `search_notes` | 全文检索用户笔记 |
| | `question_bank` | 读题库(quiz/练习内容面) |
| 网络 | `web_fetch` | 抓取指定 URL,抽取可读正文(默认截断 5 万字符) |
| | `github` | 对 GitHub PR / issue / 仓库做只读查询 |
| 沙箱 | `exec` | 在沙箱里运行完整源码或显式 shell 脚本 |
| 扩展工具(延迟挂载) | `load_tools` | 加载"扩展工具"(MCP / CLI 等延迟工具,定义见 `runtime/registry/deferred_tools.py`) |
| | `call_tool` | 在 `load_tools` 返回定义后真正调用一个扩展工具 |
| 调度与交互 | `cron` | 把一个任务排期到以后定时运行 |
| | `ask_user` | 暂停回合,向用户提 1–4 个澄清问题,等回复后恢复 |
| 掌握路径导航(只读) | `mastery_topics` | 列出学习者的 Mastery Path 主题 |
| | `mastery_sessions` | 列出某条路径下已有的学习会话 |
| | `mastery_open_session` | 递卡片让学习者重开一次已有学习会话 |
| | `mastery_new_session` | 递卡片让学习者开一条新的学习会话 |

> 这四个 `mastery_*` 导航工具是特例:它们只读图谱、递交接卡片,属于普通上下文门控内置工具;而真正"教学"用的 `mastery_*` 工具(见 2.4)是能力自有,不由这个面管理。

### 2.3 常驻工具(不受专属能力面挤掉)

**Always-on**(`_ALWAYS_ON_TOOLS`):`write_memory`、`learning_status`、`learning_update`、`web_fetch`、`github`、`ask_user`、`cron`。

**Workspace 基线**(`WORKSPACE_BASELINE_TOOLS`)——用户的共享内容面,专属知识能力激活时仍然保留:`workspace_list`、`workspace_read`、`workspace_search`、`workspace_present`(把文件以可打开的卡片呈现给用户)、`write_note`、`search_notes`。另有 `workspace_export`,需用户显式授权才能把生成文件从 `outputs/` 拷出一份。

### 2.4 能力自有工具(仅当该能力接管回合时挂载)

| 能力 | 工具 | 功能 |
|---|---|---|
| `weread` | `weread_shelf` / `weread_book_overview` / `weread_search_notes` / `weread_recent_selections` / `weread_book_kb_overview` | 微信读书书架、单书概览、笔记检索、划线精选、单书知识库概览(`deeptutor/capabilities/weread/tools.py`) |
| `mastery_path`(Guided Learning 教学) | `mastery_loop`、`mastery_assess`、`mastery_quiz`、`mastery_grade`、`mastery_record`、`mastery_profile`、`mastery_build`、`mastery_prepare_lesson`、`mastery_repair_question`、`mastery_revise`、`mastery_revision_preview`、`mastery_note_explained`、`mastery_defer_objective`、`mastery_skip_question`、`mastery_switch`、`mastery_mode`、`mastery_credit`、`mastery_path`、`mastery_paths`、`mastery_status`、`mastery_leave` | 掌握路径的教学闭环:出题、判分、记录、换模式、留堂/跳题、修订预览等(`deeptutor/capabilities/mastery/tools.py`、`record_tool.py`) |
| `deep_solve` | `solve_plan` / `solve_finish_step` / `solve_replan` | 解题计划:建计划、完成一步、重排计划(`deeptutor/capabilities/solve/tools.py`) |
| partners(IM 伴侣) | `partner_read` / `partner_memorize` / `partner_search` | 读伴侣记忆(主人共享记忆+伴侣私有)、记住关于此人的事实、按关键词检索过往对话(`deeptutor/tools/partner_memory.py`) |
| `visualize` | `submit_visualization` | 校验并把一个完整可视化提交到画布(`deeptutor/visualizers/tool.py`) |

### 2.5 挂载门控(`ToolMountFlags`)

`deeptutor/agents/_shared/tool_composition.py` 用布尔旗标描述回合上下文,决定门控工具是否出现:`has_kb` / `has_sources` / `has_book_authoring` / `has_memory` / `has_notebooks` / `has_question_bank` / `has_skills` / `has_deferred_tools` / `has_proxyable_tools` / `has_scientific_research` / `has_exec`,以及掌握路径相关旗标。专属能力可用 `exclusive` 挤掉非基线工具面。

---

## 3. 能力(Capabilities)— Level 2

多阶段管线,由 `TurnEngine → ChatOrchestrator` 按回合选择(默认 `chat`),统一通过 `emit_capability_result()` 收尾:

| 能力 | 阶段 |
|---|---|
| `chat` | exploring → responding(单 agentic 循环,默认) |
| `ask_questions` | responding(聊天循环强制走 `ask_user`) |
| `deep_solve` | responding(聊天循环 + solve 计划工具) |
| `deep_question` | ideation → generation |
| `deep_research` | rephrasing → decomposing → researching → reporting |
| `visualize` | analyzing → generating → reviewing(SVG / Chart.js / Mermaid / HTML;`render_type` 可路由到 Manim 子阶段) |
| `math_animator` | concept_analysis → concept_design → code_generation → code_retry → summary → render_output |
| `mastery_path` | responding(Guided Learning:聊天循环 + 掌握教学工具,按主题类型门控) |
| `immersive_reading` | responding(文档/时间戳锚定的阅读循环) |
| `video_lesson` | code_generation → render_check → render_output(Remotion 课程,TTS 旁白) |
| `weread` | responding(聊天循环 + 微信读书工具,需微信读书选书/选中触发) |

---

## 4. 插件 / 模块(Plugins & Modules)

### 4.1 插件框架

`deeptutor/plugins/` 是模块化的插件运行时:`manifest.py`(模块清单)、`catalog.py` / `catalog.json`(目录)、`entry_points.py`(注册入口)、`loader.py` / `registry.py`(加载与注册能力/工具)、`lifecycle.py` / `transactions.py`(启停与事务)、`distribution.py` / `environment.py`(wheel 分发与环境探测)。用 `deeptutor plugin list` 查看已注册的能力与工具,`deeptutor module list` 查看已安装/启用/就绪状态。

### 4.2 可选模块(`pyproject.toml [tool.deeptutor.optional-dependencies]`)

按用途分组:

| 组 | 模块 | 说明 |
|---|---|---|
| 核心 wheel | `server`、`web` | API 服务 / 前端资源包 |
| 功能 wheel | `solve`、`reading`、`memory`、`providers`、`questions`、`notebook`、`books`、`research`、`visualize`、`video-learning`、`video-lesson`、`audio-overview` | 深解、阅读、记忆、模型接入、题库、笔记本、书籍、深度研究、可视化、视频学习/课程、音频概览 |
| 渲染 | `renderer-manim` / `math-animator` | Manim 渲染(另需系统 LaTeX/ffmpeg) |
| 渠道 | `partners`、`tutorbot`、`matrix`、`matrix-e2e`、`codebuddy`、`claude-code` | IM 伙伴通道、Matrix(含 E2EE)、外部 agent 后端 SDK |
| 文档解析 | `parse-markitdown`、`parse-docling`、`parse-pymupdf4llm`、`parse-liteparse`、`parse`(聚合) | 四种解析后端,任选 |
| RAG | `graphrag`、`rag-lightrag`、`rag-rerank` | GraphRAG、LightRAG、重排模型 |
| 基础设施 | `edge-tts`、`guard`、`dev`、`all` | TTS、限流防护、测试/工具链、全量 |

安装方式:源码环境用 `python scripts/install_extras.py <name>`(如 `partners`、`matrix-e2e`、`math-animator`、`all`);wheel 环境用 `pip install "deeptutor[<extra>]"`。模块启停:`deeptutor module enable/disable`。
