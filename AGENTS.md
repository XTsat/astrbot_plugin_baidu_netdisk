# AGENTS.md — AstrBot 插件项目工作说明书

> 本文件是任何 AI 编码代理（agent）进入本项目时的**必读入口**：身份、必须遵守的硬规则、细则索引。规范正文按主题外置在 `docs/`，**动手前按索引读对应页**（不在自动注入范围内，`read` 打开）。
> 适用项目：`astrbot_plugin_baidu_netdisk`（百度网盘分享下载插件，分层多文件风格）。
>
> **模板版本**：v0.3.2（2026-12-03） —— 本行标记本文件对应的 `astrbot-plugin` 模板版本。回填项目内容时**不要改动本行**；只有从上游合并到新版本时才把它更新为合并到的版本。
> **来源**：本文件是 [agent-templates](https://github.com/XTsat/agent-templates) 的 `templates/astrbot-plugin/AGENTS.md` 副本（派生自 v0.3.2），并按本项目实际情况回填；最新版见该仓库 `main` 分支。
> 用户说「更新 AGENTS」时：拉取来源模板最新版 → 跑上游 `tools/sync-check.sh <本项目路径>` 拿缺失清单（版本号一致 ≠ 正文齐全，核对同目录 `check-anchors.txt`）→ 与本地逐节比对（**含 `docs/` 各细则页**）→ 合并（保留本项目已回填的插件名、命令前缀、目录结构与项目特有约定）→ 展示 diff 与改动清单，等用户确认后落盘，并把头部「模板版本」改为合并到的版本。**`docs/` 必须整个带走**——缺页 = 那一类规则静默失效。**禁止整文件覆盖**。

---

## 1. 项目概览

**AstrBot 插件**是基于 `astrbot.api.star` 框架的 Python 插件，以 `Star` 子类为核心，通过装饰器注册指令组、事件监听器、过滤器，在 AstrBot 运行时中加载。

本插件为百度网盘分享下载插件：一个百度账号登录后全群共享高速下载能力，支持扫码 / 账密 / BDUSS / Cookie 登录，支持目录浏览、按需转存与下载、下载后自动发送，并注册 LLM 工具供 AI 调用。

文件清单与目录树见 [`docs/structure.md`](docs/structure.md)（本项目采用**分层多文件**风格，分层回填见该页「本项目结构」）。

## 2. 目录结构与架构

两种架构风格的取舍、各层职责、新增常量与配置项的落点见 [`docs/structure.md`](docs/structure.md)。硬约束：依赖方向单向（`main.py → core → utils / domain`），`domain` 不依赖任何人。

本项目额外硬约束（**与模板默认不同的地方，不得按模板「纠偏」回去**，完整清单见 [`docs/structure.md`](docs/structure.md) 的「本项目特有约定与偏差」）：

- **跨文件 import 必须用相对形式**：`from .utils.fs import ...` / `from ..domain.state import state`；禁止裸 `import utils.fs`，禁止把插件目录塞进 `sys.path`。
- **运行期可变状态只能放 `domain/state.py` 的 `state` 单例**，读写都走 `state.xxx`；禁止跨模块用 `global` 改值。
- **装饰器方法必须留在 `main.py`**，不拆 mixin / 子类（AstrBot 处理器注册依赖类体扫描）。
- **仅维护中文 README**：本项目只有 `README.md`，未创建 `README_en.md`；双语规则在创建英文版之前不适用，新增章节只落中文版。

## 3. 技术栈与依赖

Python **3.10+**（本项目实际运行下限；模板通用口径为 3.12+，本项目按 AstrBot 实际部署环境放宽）。依赖只进 `requirements.txt`、复杂依赖惰性 import；禁止无关依赖，禁止把日志库写进 `requirements.txt`。细则见 [`docs/code.md`](docs/code.md)。

## 4. 核心代码规范

硬规则（不可让步，细则见 [`docs/code.md`](docs/code.md)）：

- **日志唯一来源** `from astrbot.api import logger`：禁止 `import logging` / `logging.getLogger(...)`（含「SDK 缺失时退回标准库」这类降级分支），禁止 `loguru` 等第三方日志库；日志必须带 `[baidu_netdisk]` 前缀（本项目统一前缀，非模板占位）。
- **类型**：函数签名全量注解；禁止 `Any`；禁止 `# type: ignore`。
- **并发**：禁止阻塞事件循环；渲染/计算重活走 `asyncio.to_thread` 或子进程。
- **错误**：外部 IO 必须 try/except 并记录日志；禁止静默吞异常、禁止空 `except: pass`。
- **同一逻辑只能有一处实现**：跨入口复用的校验、文案、发送链路、文件读写、路径解析必须抽成模块级 helper 或类内 `_x` 方法；但**不合并「形状相似而语义不同」的代码**（判断标准：合并后行为是否逐字等价）。

命名、类型细节、注释、错误处理与降级、并发写法、回复消息、权限、指令注册示例、配置读取模式：见 [`docs/code.md`](docs/code.md)；PR 描述另见 [`docs/notes.md`](docs/notes.md)。

## 5. 配置与数据文件

- `metadata.yaml` 的字段、`category` 市场分类、改动后的同步动作：见 [`docs/metadata.md`](docs/metadata.md)。
- `_conf_schema.json` 的字段格式、分组与折叠、默认值：见 [`docs/config.md`](docs/config.md)。
- **schema 顶层就是「key → 节点」**：顶层 key 要么是配置项本身（扁平），要么是分组的 `object` 节点（本项目为分组结构，见 [`docs/config.md`](docs/config.md)）；禁止 `fields`/`schemaVersion` 之类自造外壳——套错外壳 = 一个配置项都不生成，也不报错。
- **用户数据只能落插件数据目录** `astrbot/data/plugin_data/<插件名>/`（`StarTools.get_data_dir()`）；**禁止写进插件自身目录**——更新/重装会覆盖插件目录，数据直接丢。
- 新增或修改配置项必须**三处同步**：`_conf_schema.json` + 代码读取 + README 配置表。
- 依赖新版才有的字段或能力时，必须在 `metadata.yaml` 的 `astrbot_version` 写下限——旧版对未知字段**静默忽略**，填了不生效且不报错。

## 6. 指令注册与命令清单

指令组 / 子命令 / 事件监听的注册示例、README 命令表格式：见 [`docs/code.md`](docs/code.md)。硬约束：**管理类命令必须加** `@filter.permission_type(filter.PermissionType.ADMIN)`。

本项目为单入口指令 `/pan`，子命令由参数首词分派（`login` / `down` / `download` / `look` / `pcs` / `help`）；命令表见 [`README.md`](README.md)。

## 7. 文档维护规范（强制）

**未同步 `README.md` 与 `CHANGELOG.md` = 任务未完成。** 细则按主题外置，动手前读对应页：

| 你要做的事 | 先读 |
|---|---|
| 写 / 改 `CHANGELOG.md`（流程、写作视角、版本号时机） | [`docs/changelog.md`](docs/changelog.md) |
| CHANGELOG 分组格式、加粗、破坏性标记、老版本折叠 | [`docs/changelog-format.md`](docs/changelog-format.md) |
| 写 / 改 `README.md`（写作视角、表头与四大板块、双语） | [`docs/readme.md`](docs/readme.md) |
| 写 / 改 `metadata.yaml`（`category` 分类等） | [`docs/metadata.md`](docs/metadata.md) |
| 写 / 改 `_conf_schema.json`（字段、分组折叠） | [`docs/config.md`](docs/config.md) |
| 写 / 改 `views/`（bridge、沙箱、配色、i18n） | [`docs/views.md`](docs/views.md) |
| 写代码（命名、日志、并发、指令、配置读取） | [`docs/code.md`](docs/code.md) |
| 定目录结构、分层、新文件放哪 | [`docs/structure.md`](docs/structure.md) |
| 写 PR 描述 | [`docs/notes.md`](docs/notes.md) |
| 提交信息（type / scope / subject / 正文 / 粒度）、版本号与验证 | [`docs/commit.md`](docs/commit.md) |
| 收尾自查（每次改动 / 提交前 / 按需） | [`docs/checklist.md`](docs/checklist.md) |

**多会话并行**：改 `CHANGELOG.md` / `README.md` 这类共享文件前必须先读取当前内容，只做定位式追加，**严禁整文件覆盖**（会盖掉他人条目）。完整协议见 [`docs/changelog.md`](docs/changelog.md) 的「多会话并行开发」节——**该文件缺失时本句只是残缺提醒，协议本身失效**（上表任一文件缺失同理，`docs/` 须整个带走）。

## 8. 提交与发布流程

- **提交前必须先向用户展示**：待提交文件清单 + `git diff --stat` + **2–3 个候选提交标题**（注明侧重并标出推荐项），用户选定后才 commit。
- **只有用户明确要求时才 commit**；**禁止自动推送**：commit 后停手汇报，不得顺势 push；推送须复述用户本轮原话、展示待推提交（hash + 标题）与目标分支/tag，取得本轮确认后才推；授权一次性，不延续（确认 commit ≠ 授权 push）。
- **版本号只在准备发布时递增**：日常提交不碰 `metadata.yaml` 的 `version`；一次发版汇总多个提交后才确认版本号，并把 README 徽章、`@register` 等辅助位置同步到同一新号。
- 提交信息的内容标准（各 type 用法、scope、subject 长度、正文与 footer、提交粒度、正反例）、SemVer 档位与提交前验证命令见 [`docs/commit.md`](docs/commit.md)。

## 9. 最终检查清单

三档清单（每次改动完成时 / 提交前 / 按需）见 [`docs/checklist.md`](docs/checklist.md)。每次收尾至少自查三条：日志来源只有 `astrbot.api`、README 与 CHANGELOG 已同步、本地导入无报错。

> **本项目本地导入自检**：插件用相对 import，不能用 `python -c "import main"`。在插件目录的**上一级**执行（把 AstrBot 的 `data/plugins` 视为包根）：
>
> ```bash
> cd .. && python -c "import astrbot_plugin_baidu_netdisk.main"
> ```
>
> 目录名即包名，Python 3 命名空间包无需 `__init__.py` 也能导入。
