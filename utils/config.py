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
def _group_map() -> dict[str, str]:
    """配置项 key → 所属 object 分组 id。

    以 `_conf_schema.json` 为唯一来源，避免在代码里再手抄一份分组表——
    手抄的版本一旦和 schema 漂移，读取就会退化成「永远读扁平 key」。
    """
    try:
        with open(_SCHEMA_PATH, encoding="utf-8") as f:
            schema = json.load(f)
    except (OSError, ValueError) as e:
        logger.warning(f"[baidu_netdisk] ⚠️ 读取配置 schema 失败（{e}），按扁平配置处理")
        return {}
    mapping: dict[str, str] = {}
    for group_id, node in schema.items():
        if not isinstance(node, dict) or node.get("type") != "object":
            continue
        items = node.get("items")
        if isinstance(items, dict):
            for key in items:
                mapping[key] = group_id
    return mapping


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


def migrate_flat_config(config: dict) -> bool:
    """把旧版扁平 key 搬进分组结构，写回后返回是否发生迁移。

    不迁移也能读（见 cfg_get），但 WebUI 的分组控件只认嵌套值——不搬的话
    界面上会显示默认值，用户改完保存就把原配置覆盖掉了。
    """
    mapping = _group_map()
    moved = False
    for key, group_id in mapping.items():
        if key not in config:
            continue
        node = config.get(group_id)
        if not isinstance(node, dict):
            node = {}
            config[group_id] = node
        if key not in node:
            node[key] = config.pop(key)
            moved = True
        else:
            # 两边都有时以分组值为准，扁平 key 属于上一版残留
            config.pop(key)
            moved = True
    return moved
