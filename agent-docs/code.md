# 代码规范

> 本文件是 [`../AGENTS.md`](../AGENTS.md) 的细则页：技术栈与依赖、插件骨架、命名、类型、注释、日志、错误处理、并发、回复与权限，以及指令注册与配置读取的写法。
> 不在自动注入范围内，需要时用 `read` 打开。

---

## 技术栈与依赖

- **Python 3.10+**（本项目实际运行下限；模板通用口径为 3.12+，本项目按 AstrBot 实际部署环境放宽）
- **AstrBot API**：`astrbot.api.star`（Context, Star, register, StarTools）、`astrbot.api.event`（filter, AstrMessageEvent）、`astrbot.api`（logger, AstrBotConfig）
- **依赖管理**：`requirements.txt` 中声明，复杂依赖优先 **惰性 import**（在方法内 import，避免启动时强制加载）
- **禁止引入**：不引入与原功能无关的依赖；非必要不新增 `requirements.txt` 声明
- **日志库**：唯一来源是 `from astrbot.api import logger`（AstrBot 官方插件文档要求「使用 `astrbot.api` 的 logger，而不是 `logging` 模块」）。**禁止** `import logging` / `logging.getLogger(...)` / `logging.basicConfig(...)`，也禁止 `loguru` 等第三方日志库、禁止把日志库写进 `requirements.txt`。理由与分层项目的写法见下文「日志」
- AstrBot 运行时已自带的依赖（如 `aiohttp`、`certifi`）可在惰性 import 中引用，import 失败时优雅降级

## 插件骨架

最小骨架见本项目 [`../main.py`](../main.py) 的 `BaiduNetdiskPlugin`。要点：

- 入口是 `Star` 子类，用 `@register(PLUGIN_NAME, 作者, 描述, 版本)` 注册；`__init__` 收 `Context` 与 `AstrBotConfig`。
- 命令用 `@filter.command`（本项目为单入口 + 参数分派）或 `@filter.command_group` / `@xxx_group.command`（新增独立指令时）注册；管理类命令加 `@filter.permission_type(filter.PermissionType.ADMIN)`。
- `@register` 的版本参数**不是版本源**——插件版本以 `metadata.yaml` 的 `version` 为准（见 [`changelog.md`](changelog.md)）。

## 命名约定

| 元素 | 约定 |
|------|------|
| 模块级常量 | `UPPER_SNAKE`（`DEFAULT_TIMEOUT`、`MAX_CONCURRENCY`） |
| 私有方法 | `_` 前缀 + `snake_case`（`_config_int`、`_next_progress`） |
| Web API 方法 | `api_` 前缀 |
| 命令方法 | `on_` 前缀（本项目现有 `on_pan`；装饰器注册的方法名不参与 AstrBot 路由，保持与既有代码一致即可） |
| 类名 | `PascalCase`（`BaiduNetdiskPlugin`、`_DownloadGuard`） |
| 文件名 | `snake_case`（`main.py`、`_conf_schema.json`） |

## 类型与语法

- Python 3.10+ 现代联合类型写法（`dict \| None`、`list[dict]`、`tuple[str, str]`）
- 函数签名**必须完整类型注解**（参数 + 返回类型）；用 `yield` 返回结果的命令/事件处理方法标注为 `AsyncGenerator[MessageEventResult, None]`
- 禁止 `Any` 作为类型注解（除非调用方签名强制要求）
- 禁止 `# type: ignore`（无理由的类型作弊）

## 注释规范

- **注释只写 non-obvious reason**：解释「为什么这么做」，而不是「做了什么」（代码本身应自文档化）
  - 坏：`# 设置超时时间为30秒`（代码已写 `timeout = 30`）
  - 好：`# 30秒超时，因为上游API的SLA承诺P99为25秒`
- **禁止残留 intermediate attempts**：不保留被注释掉的旧代码、TODO 但未完成的方案、调试输出
- 方法级 docstring 用中文说明用途/参数/返回（仅对 `_` 开头私有方法可省略，如果用途足够明显）
- 代码分区用 `# ---- 分区名 ----` 分隔条

## 日志

- **日志来源唯一**：`from astrbot.api import logger`。**禁止** `import logging` / `logging.getLogger(...)`（含「SDK 缺失时退回标准库」这类降级分支），**禁止** `loguru` 等第三方库——它按调用位置路由到 `astrbot.plugin.<插件名>`，自建 logger 会让插件详情页的独立日志等级与筛选失效。
- **存量同样受检**：老代码、fork 带进来的代码没有豁免。上游 `tools/sync-check.sh <项目路径>` 会扫全仓 `.py`（跳过 `.git`、`__pycache__`、`venv`/`.venv`、`node_modules`、`site-packages`、`build`/`dist`），要求至少一处 `from astrbot.api import logger`，且全仓没有 `import logging` / `logging.getLogger(` / `loguru`；输出「代码」栏为 `❗日志存量` 即不合格，与版本落后无关。改到哪一段就迁哪一段，直到该栏变 ✅。
- **要脱离 AstrBot 单测的层**：留一个可注入出口（如 `core/logger.py` 的 `get_logger()`/`set_logger()`），由 `main.py` 在 `initialize()` 注入，未注入时写 stderr 兜底。这条规则靠上游 `tools/sync-check.sh` 的「代码」栏巡检守住，**不写测试**去锁。
- 统一 `logger.info/warning/error`，**必须带 `[baidu_netdisk]` 前缀**（本项目统一前缀）
- 错误信息带 emoji 前缀（`❌`、`⚠️`）
- 精确捕获异常类型（`asyncio.TimeoutError`），禁止空 `except: pass`（除非注释说明理由）
- 异常分类记录：ValueError = 非法参数，OSError = 文件/IO 错误；单规则失败不影响其它规则

## 错误处理与防御性编程

- 面对不规范的输入必须优雅 fallback（参考 `_get_safe_plugin_info` 风格）
- 外部 IO 必须 try/except 并记录日志，**不允许静默吞异常**
- 配置值防御式校验：`max(1, int(...))`、`(TypeError, ValueError)` → 默认值
- 降级链路清晰：首选方案 → 兜底方案 → 占位文本

## 并发

- 异步方法使用 `async/await`，**禁止阻塞事件循环**
- 并发限制用 `asyncio.Semaphore(MAX_CONCURRENCY)` + `asyncio.as_completed`，`finally` 中取消未完成任务
- 渲染/计算重活必须走 `asyncio.to_thread` 或子进程
- `ProcessPoolExecutor` 即用即销（`with ProcessPoolExecutor(...)`），子进程结束强制释放内存

## 回复消息

- 统一 `yield event.plain_result(...)`
- 用户可读输出用中文 + emoji 图标风格

## 权限控制

- 管理类命令加 `@filter.permission_type(filter.PermissionType.ADMIN)`

## 指令注册

本插件用**单入口 + 参数首词分派**（不是 `command_group`）：`/pan login|down|download|look|pcs|help` 由 `parts[0]` 分流，管理类子命令在分支内校验权限。

```python
@filter.command("pan", "下载百度网盘分享文件")
async def on_pan(
    self, event: AstrMessageEvent, args: GreedyStr
) -> AsyncGenerator[MessageEventResult, None]:
    parts = [p for p in str(args).split() if p]
    if not parts or parts[0] == "help":
        yield event.plain_result("帮助信息")
        return
```

若后续新增独立指令，再按 `@filter.command_group` + `@xxx_group.command` 注册。

## 事件监听

```python
@filter.event_message_type(filter.EventMessageType.ALL)
async def on_message(
    self, event: AstrMessageEvent
) -> AsyncGenerator[MessageEventResult, None]:
    # 处理全部消息（若不 yield，则标注 -> None）
    pass
```

## 命令表格式（README 中呈现）

| 命令 | 权限 | 说明 |
|------|------|------|
| `/pan help` | 全部 | 显示帮助 |
| `/pan <链接> [提取码]` | 全部 | 查看分享目录树 |
| `/pan down <序号或路径>` | 全部 | 下载文件夹或单个文件 |
| `/pan login` | 管理员 | 登录/退出 |

## 配置读取模式

```python
from .utils.config import cfg_get

# 本项目配置按 object 分组存放；cfg_get 先读分组、再回退旧版扁平 key，
# 直接用 self.config.get(key) 读不到分组内的值（会静默拿到 None）
timeout = cfg_get(self.config, "timeout_seconds", -1)
```

> 本项目不允许绕过 `cfg_get` 直接 `self.config.get("<配置项>")`——分组 schema 上线后扁平 key 只存在于旧配置文件，直读会造成「配置改了不生效」。
