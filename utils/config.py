"""配置读取：兼容分组 schema（object 嵌套）与旧版扁平 key。

WebUI 会把分组 schema 的配置存成嵌套结构（`config["data"]["download_dir"]`），
而旧版本存的是扁平 key（`config["download_dir"]`）。两条路径都要能读到，
否则升级后用户已填的配置会被静默当成空值、回退默认。
"""

import functools
import json
import os

from astrbot.api import logger

from ..domain.paths import PLUGIN_DIR

_SCHEMA_PATH = os.path.join(PLUGIN_DIR, "_conf_schema.json")


@functools.lru_cache(maxsize=1)
def _schema_info() -> tuple[dict[str, str], dict[str, object]]:
    """返回 `(配置项 key → 分组 id, 配置项 key → schema 默认值)`。

    以 `_conf_schema.json` 为唯一来源，避免在代码里再手抄一份分组表——
    手抄的版本一旦和 schema 漂移，读取就会退化成「永远读扁平 key」。
    默认值同样要读出来：迁移时靠它区分「用户填的值」与「AstrBot 自动补的默认值」。
    """
    try:
        with open(_SCHEMA_PATH, encoding="utf-8") as f:
            schema = json.load(f)
    except (OSError, ValueError) as e:
        logger.warning(f"[baidu_netdisk] ⚠️ 读取配置 schema 失败（{e}），按扁平配置处理")
        return {}, {}
    mapping: dict[str, str] = {}
    defaults: dict[str, object] = {}
    for group_id, node in schema.items():
        if not isinstance(node, dict) or node.get("type") != "object":
            continue
        items = node.get("items")
        if isinstance(items, dict):
            for key, spec in items.items():
                mapping[key] = group_id
                if isinstance(spec, dict) and "default" in spec:
                    defaults[key] = spec["default"]
    return mapping, defaults


@functools.lru_cache(maxsize=1)
def _group_map() -> dict[str, str]:
    """配置项 key → 所属 object 分组 id。"""
    return _schema_info()[0]


def cfg_get(config: dict, key: str, default: object = None) -> object:
    """读配置：优先取分组内的嵌套值，回退到旧版扁平 key。

    分组 schema 上线后旧配置文件仍是扁平结构，AstrBot 不会自动迁移；
    先读分组、再读扁平，保证升级后原有配置继续生效。
    """
    if not config:
        return default
    group_id = _group_map().get(key)
    if group_id:
        group = config.get(group_id)
        if isinstance(group, dict) and key in group:
            return group[key]
    return config.get(key, default)


def cfg_set(config: dict, key: str, value: object) -> None:
    """写配置：按 schema 分组写成嵌套结构（与 WebUI 保存的形态一致）。

    设置页保存走这里，而不是直接 `config[key] = value`：分组 schema 下扁平 key
    不会被 WebUI 读取，写扁平等于改了看不见的地方。"""
    group_id = _group_map().get(key)
    if not group_id:
        config[key] = value
        return
    node = config.get(group_id)
    if not isinstance(node, dict):
        node = {}
        config[group_id] = node
    node[key] = value

def migrate_flat_config(config: dict) -> list[str]:
    """把旧版扁平 key 搬进分组结构，返回被搬迁的配置项 key 列表。

    不迁移也能读（见 cfg_get），但 WebUI 的分组控件只认嵌套值——不搬的话
    界面上会显示默认值，用户改完保存就把原配置覆盖掉了。

    「两边都有值」时不能一律以分组值为准：AstrBot 载入分组 schema 时会先把
    默认值写进嵌套结构，此时分组里的值是默认值、扁平里才是用户真正填的。
    因此只有当分组值仍等于 schema 默认值、且扁平值不同时，才用扁平值覆盖。
    """
    mapping, defaults = _schema_info()
    moved: list[str] = []
    for key, group_id in mapping.items():
        if key not in config:
            continue
        legacy = config.pop(key)
        node = config.get(group_id)
        if not isinstance(node, dict):
            node = {}
            config[group_id] = node

        if key not in node:
            node[key] = legacy
            moved.append(key)
            continue

        # 分组里已有值：只有它仍是 schema 默认值（说明是自动补的）才让旧值覆盖，
        # 否则保留分组值——那是用户在新版 WebUI 里已经改过的设置
        current = node[key]
        is_default = key in defaults and current == defaults[key]
        if is_default and legacy != current:
            node[key] = legacy
            moved.append(key)
    return moved
