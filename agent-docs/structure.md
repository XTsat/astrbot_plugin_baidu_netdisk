# 目录结构与架构

> 本文件是 [`../AGENTS.md`](../AGENTS.md) 的细则页：核心文件清单、标准目录树、两种架构风格与各层职责。
> 不在自动注入范围内，需要时用 `read` 打开。

---

## 核心文件清单

| 文件 | 必选 | 职责 |
|------|------|------|
| `main.py` | ✅ | 插件主体，全部后端逻辑 |
| `metadata.yaml` | ✅ | 插件元数据（字段规则见 [`metadata.md`](metadata.md)） |
| `_conf_schema.json` | ✅ | WebUI 配置 Schema（见 [`config.md`](config.md)） |
| `README.md` | ✅ | 中文文档 |
| `CHANGELOG.md` | ✅ | 变更日志 |
| `logo.png` | ✅ | 插件图标（1:1，推荐 256×256） |
| `LICENSE` | 可选 | 仅在用户明确指定许可证时创建 |
| `requirements.txt` | 可选 | 运行时依赖 |
| `.gitignore` | 可选 | Git 忽略规则 |
| `.astrbot-plugin/` | 可选 | i18n 目录（`i18n/<locale>.json`） |
| `views/` | 可选 | WebUI 视图（原生 JS + bridge，见 [`views.md`](views.md)） |
| `agent-docs/` | ✅ | **模板细则页**（随模板复制而来，不是项目文档）；项目自己的额外文档另放 `docs/` |

## 项目结构

插件以目录形式存放于 AstrBot 的 `data/plugins/` 目录下，目录名即插件名（AstrBot 4.x；`addons/` 是 3.x 旧路径，已废弃）。

```
astrbot_plugin_xxx/
├── main.py                 # 全部后端逻辑（单文件优先，复杂项目可拆分为多文件）
├── metadata.yaml           # 插件元数据
├── _conf_schema.json       # 插件配置 Schema
├── CHANGELOG.md            # 变更日志
├── README.md               # 中文文档
├── LICENSE                 # 许可证（可选，用户明确指定时才创建）
├── logo.png                # 插件图标
├── requirements.txt        # 运行时依赖
├── .gitignore
├── .astrbot-plugin/i18n/   # 可选：插件 i18n（zh-CN.json / en-US.json：metadata / config / views）
└── views/<view>/           # 可选：WebUI 可视化视图（原生 JS + bridge，零构建）
    ├── index.html          # 唯一入口（AstrBot 只认这个文件名）
    ├── app.js              # 外部 type="module" 脚本（不用内联脚本）
    ├── style.css           # 主题变量 + 组件样式
    └── assets/             # 相对路径引用的静态资源
```

## 架构倾向

AstrBot 插件有两种主流架构风格，**新建项目时二选一，全程保持一致**：

| 风格 | 适用场景 |
|---|---|
| **单文件** | 逻辑简单（< 1500 行） |
| **分层多文件** | 逻辑复杂，需模块化 |

**单文件风格**：

- 所有逻辑在 `main.py` 一个文件中，通过注释分隔条组织：`# 内部工具方法 → # Web API → # 数据持久化 → # 执行与调度 → # 聊天命令 → # 生命周期`
- 新增方法按职责放入对应分区

**分层多文件风格**：

- 依赖方向严格单向：`main.py → core → utils / domain`；`utils → domain`；`domain` 不依赖任何人
- `domain/`：数据定义层（constants、config、schemas），最底层，无内部依赖
- `utils/`：通用工具层（font、image、hash 等），禁止 import core/ 或 main
- `core/`：核心业务层（analyzer、renderer、worker），纯 Python 逻辑
- 新增常量 → 放 `domain/constants.py`，禁止散落硬编码
- 新增配置项 → 改 `_conf_schema.json`（扁平/分组保持一致）+ 代码读取（本项目统一走 `utils/config.py` 的 `cfg_get`）+ README 配置表

## 本项目结构（分层多文件，现行）

本插件逻辑已从单文件（约 3800 行）按上述规范拆分，`main.py` 现约 1450 行，只留插件入口。

```
astrbot_plugin_baidu_netdisk/
├── main.py                 # 插件入口：Star 子类、命令与 LLM 工具、生命周期
├── domain/                 # 领域层（最底层，无内部依赖）
│   ├── constants.py        # 不可变常量、用户文案、正则、单位表、host 白名单
│   ├── paths.py            # 插件目录、数据目录、派生路径、跨模块文件锁
│   └── state.py            # 运行期可变状态单例 state
├── utils/                  # 工具层（禁止 import core/ 或 main）
│   ├── size.py             # 尺寸解析与格式化
│   ├── link.py             # 分享链接与提取码解析
│   ├── fs.py               # 原子写、JSON 事务、通知/清单、目录遍历
│   ├── github.py           # GitHub release 下载与镜像
│   ├── bpcs.py             # BaiduPCS-Go 配置与登录
│   └── config.py           # 分组/扁平配置兼容读取与迁移
├── core/                   # 核心层（禁止 import main）
│   ├── concurrency.py      # 下载槽位与去重守卫
│   ├── panapi.py           # 网盘 Web API（预检、转存、目录树）
│   └── download.py         # 下载执行与本地文件核对
├── metadata.yaml           # 插件元数据
├── _conf_schema.json       # 插件配置 Schema
├── CHANGELOG.md            # 变更日志
├── README.md               # 中文文档
├── LICENSE                 # 许可证（AGPL-3.0）
├── logo.png                # 插件图标（256×256）
├── requirements.txt        # 运行时依赖（requests>=2.28）
├── AGENTS.md               # 本文件
├── agent-docs/             # AGENTS.md 的模板细则页（本目录已迁走；项目自有文档另放 docs/）
├── views/
│   └── netdisk/            # WebUI 页面：下载任务 + 我的网盘
├── docs/                   # 项目自己的文档（当前仅 research/ 调研笔记）
└── .gitignore
```

- `domain/`：最底层，无内部依赖
  - `constants.py`：不可变常量、用户文案 `_MSG_*`、正则、单位表、host 白名单
  - `paths.py`：插件目录 `PLUGIN_DIR`、数据目录、派生路径与跨模块文件锁
  - `state.py`：运行期**可变**状态单例 `state`（见下方「可变状态」）
- `utils/`：通用工具层，禁止 import `core/` 或 `main`
  - `size.py` 尺寸解析与格式化、`link.py` 分享链接解析、`fs.py` 原子写/JSON 事务/通知清单/目录遍历、`github.py` release 下载与镜像、`bpcs.py` BaiduPCS-Go 配置与登录、`config.py` 配置分组读取与迁移
- `core/`：核心业务层，可依赖 `utils/` 与 `domain/`，禁止 import `main`
  - `concurrency.py` 下载槽位与去重守卫、`panapi.py` 网盘 Web API、`download.py` 下载执行与本地文件核对
- `main.py`：只放 `BaiduNetdiskPlugin`——`@register`、`@filter` 装饰器方法、`__init__`、`terminate`。**装饰器方法必须留在 `main.py`**：AstrBot 的处理器注册依赖类体扫描，挪进 mixin 或子类有漏注册风险
- **跨文件 import 必须用相对形式（强制）**：AstrBot 以 `data.plugins.<插件名>.main` 包形式加载插件（`star_manager` 用 `__import__(path, fromlist=[...])`），因此写 `from .utils.fs import ...` / `from ..domain.state import state`。禁止裸 `import utils.fs`，也禁止把插件目录塞进 `sys.path`
- 新增常量 → 放 `domain/constants.py`，禁止散落硬编码
- 新增配置项 → 改 `_conf_schema.json` + `main.py` 的配置读取段（本项目配置项集中在 `__init__` 读取）

**可变状态（强制）**：

- 会在运行期被重新赋值的模块级状态，一律放 `domain/state.py` 的 `state` 单例，读写都走 `state.xxx`
- 禁止跨模块用 `global` 改值，也禁止在别处再定义同名模块级变量：`from x import 变量` 拿到的是 import 那一刻的快照，跨模块重新赋值不可见，会造成「改了没生效」的隐蔽 bug
- 不会被重新赋值的锁与哨兵对象可留在各自模块（`_FILE_WRITE_LOCK` 等在 `domain/paths.py`，`_SKIP_WRITE` 在 `utils/fs.py`）

**同一逻辑只能有一处实现（强制，与架构风格无关）**：跨入口复用的校验、文案、发送链路、文件读写、路径解析必须抽成模块级 helper 或类内 `_x` 方法，由各调用点复用。典型必须抽取的场景：

- 同一段用户文案出现在 ≥2 个入口 → 抽成模块级 `_MSG_*` 常量（命令路径自行加 `❌` 前缀，常量本身不带）
- 多个 LLM 工具/命令分支的「受理前奏」（黑名单 → 解析链接 → 取缓存 → 校验）→ 抽成一个受理 helper
- 多个「执行 → 成功/失败回应」骨架 → 抽成接收动作回调的 helper，成功文案由调用方传入
- 同一份单位表 / 正则 / host 白名单 → 抽成单一常量，禁止在函数内重抄一份
- **不合并「形状相似但语义不同」的代码**：例如平台判定（`_send_file` 平台优先 vs `_send_folder` 配置优先）、互补的多层校验、故意保留的双实现路径（API 优先 + 页面兜底）——合并会改变行为。判断标准是「合并后行为是否逐字等价」，不等价就保留并在注释里写明差异理由
- **多条实现路径共享的部分要抽出来，外层差异保留**：如「命令路径 yield / 后台任务 send」两种发射方式，只抽中间的解析与分类逻辑，不强行统一发射方式
- 新增 helper 必须写清 non-obvious reason（见 [`code.md`](code.md) 的「注释规范」），尤其是「为什么这里不能和某处合并」

## 本项目特有约定与偏差

> 以下是本项目相对来源模板的**已知偏差**，改文档时不得按模板默认值「纠偏」回去。

1. **分层多文件风格**：逻辑已从单文件拆为 `main.py → core → utils → domain`（见上节）。拆分只解决文件体积，不豁免「同一逻辑只能有一处实现」。`main.py` 保留全部装饰器方法，不拆 mixin；运行期可变状态集中在 `domain/state.py`，不用 `global` 跨模块改值。
2. **仅维护中文 README**：本项目**只有 `README.md`，未创建 `README_en.md`**（用户已确认）。[`readme.md`](readme.md) 中关于英文版的要求在创建英文版之前不适用；新增文档章节时只落中文版，不要凭空新建英文文件。
3. **Python 3.10+**：本项目实际运行下限为 3.10（模板通用口径是 3.12+），按 AstrBot 实际部署环境放宽，不得按模板「纠偏」成 3.12。
4. **日志前缀为 `[baidu_netdisk]`**：本项目统一使用该前缀，不是模板占位符 `[{PLUGIN_NAME}]` 的字面量。
5. **外部依赖 BaiduPCS-Go**：插件不内置该二进制，按平台自动下载（Windows / Linux / macOS，x64 / arm64），国内镜像兜底仅 Windows 版；相关行为变更必须同步 README 与 CHANGELOG。
6. **插件数据目录**：`data/plugin_data/astrbot_plugin_baidu_netdisk/`（经 `StarTools.get_data_dir()` 解析，另有旧版 AstrBot 兼容回退）。**BaiduPCS-Go 登录凭证（`pcs_config.json`）固定存放在此目录**，随 AstrBot 数据卷持久化，Docker 重建容器不丢登录态；凭证位置不受 `BAIDUPCS_GO_CONFIG_DIR` 环境变量影响，从旧版本升级时插件会自动把旧位置的凭证迁移过来。
7. **细则页在 `agent-docs/`，项目文档在 `docs/`**：`agent-docs/` 是从上游模板带走的规范细则（入口索引指向它）；`docs/research/` 是本项目的分析记录，不参与规范，也不在自动注入范围内。不要把两类文档混回同一目录。
