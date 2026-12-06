"""视图设置页的配置元数据：把 `_conf_schema.json` 翻译成表单描述与校验规则。

视图侧只负责渲染和收集，字段类型、取值范围、哪些项敏感、哪些项要重载，
全部由这里决定——新增配置项时只要写进 schema（三处同步里的第一处），
设置页自动多出一项，不用再手改前端。
"""

import functools
import json
import os

from astrbot.api import logger

from ..domain.constants import PLUGIN_DIR, _SETTINGS_MAX_TEXT_LENGTH

_SCHEMA_PATH = os.path.join(PLUGIN_DIR, "_conf_schema.json")

# 含凭证的配置项：读接口不回传原值，只回「是否已设置」与结尾几位
SECRET_KEYS = frozenset({"bduuss"})

# 纯提示项：schema 里只为在 WebUI 上显示一段说明，视图里不生成可编辑控件
_TEXT_ONLY_KEYS = frozenset({"login_hint"})

# 整数取值范围：schema 没有 min/max，统一在这里定，校验与前端提示共用一套
INT_LIMITS: dict[str, tuple[int, int | None]] = {
    "user_daily_limit": (0, None),
    "user_daily_mb": (0, None),
    "zip_max_size": (0, None),
    "send_files_threshold": (0, 1000),
    "send_list_recall_seconds": (0, 600),
    "progress_interval": (1, 3600),
    "max_file_size": (0, None),
    "timeout_seconds": (-1, None),
    "local_cleanup_hour": (-1, 23),
    "cloud_cleanup_hour": (-1, 23),
    "cloud_cleanup_days": (1, 3650),
    "ai_timeout_seconds": (5, 3600),
}

# 保存后仍需重载插件才生效的项（其余项保存即套用到运行中的实例）
RESTART_KEYS = frozenset({"bduuss"})

# 会带来安全风险的项：前端标红提示
DANGER_KEYS = frozenset({"allow_insecure_tls"})

# 网盘路径类：统一补前导 `/`、去尾部 `/`，避免拼出非法云端路径
CLOUD_PATH_KEYS = frozenset({"cloud_save_dir"})

# 本地路径类：必须是绝对路径，否则按进程工作目录解析会落到意料之外的地方
LOCAL_PATH_KEYS = frozenset({"download_dir"})


@functools.lru_cache(maxsize=1)
def _schema() -> dict:
    """读 `_conf_schema.json`；读不到就返回空 dict（设置页只显示运行信息）。"""
    try:
        with open(_SCHEMA_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        logger.warning(f"[baidu_netdisk] ⚠️ 设置页读取配置 schema 失败（{e}）")
        return {}
    return data if isinstance(data, dict) else {}


def _build_field(group_id: str, key: str, spec: dict) -> dict | None:
    """单个 schema 节点 → 表单字段描述；纯提示项返回 None。"""
    if key in _TEXT_ONLY_KEYS:
        return None
    options = [str(item) for item in (spec.get("options") or [])]
    labels = [str(item) for item in (spec.get("labels") or [])]
    node_type = str(spec.get("type") or "string")
    if spec.get("_special") == "select_provider":
        kind = "provider"
    elif key in SECRET_KEYS:
        kind = "secret"
    elif options:
        kind = "select"
    elif node_type == "bool":
        kind = "bool"
    elif node_type == "int":
        kind = "int"
    else:
        kind = "text"

    low, high = INT_LIMITS.get(key, (None, None))
    slider = spec.get("slider") if isinstance(spec.get("slider"), dict) else {}
    if slider:
        low = int(slider["min"]) if isinstance(slider.get("min"), int) else low
        high = int(slider["max"]) if isinstance(slider.get("max"), int) else high
    step = int(slider["step"]) if isinstance(slider.get("step"), int) else None

    return {
        "key": key,
        "group": group_id,
        "title": str(spec.get("description") or key),
        "hint": str(spec.get("hint") or ""),
        "type": kind,
        "options": options,
        "labels": labels,
        "default": spec.get("default"),
        "min": low,
        "max": high,
        "step": step,
        "secret": key in SECRET_KEYS,
        "restart": key in RESTART_KEYS,
        "danger": key in DANGER_KEYS,
    }


def settings_groups() -> list[dict]:
    """按 schema 的分组生成表单描述（只有元数据，当前值由调用方填）。"""
    groups: list[dict] = []
    for group_id, node in _schema().items():
        if not isinstance(node, dict) or node.get("type") != "object":
            continue
        items = node.get("items")
        if not isinstance(items, dict):
            continue
        fields = []
        for key, spec in items.items():
            if not isinstance(spec, dict):
                continue
            field = _build_field(group_id, key, spec)
            if field is not None:
                fields.append(field)
        if fields:
            groups.append({
                "id": group_id,
                "title": str(node.get("description") or group_id),
                "hint": str(node.get("hint") or ""),
                "fields": fields,
            })
    return groups


def settings_field_map() -> dict[str, dict]:
    """配置项 key → 字段描述，供保存时校验。"""
    return {field["key"]: field for group in settings_groups() for field in group["fields"]}


def coerce_setting(field: dict, raw: object) -> tuple[object, str]:
    """把视图传来的原始值按字段类型校验并转换，返回 `(值, 错误文案)`。"""
    kind = field.get("type")
    title = str(field.get("title") or field.get("key") or "")
    key = str(field.get("key") or "")

    if kind == "bool":
        if isinstance(raw, bool):
            return raw, ""
        text = str(raw).strip().lower()
        if text in ("1", "true", "on", "yes"):
            return True, ""
        if text in ("0", "false", "off", "no", ""):
            return False, ""
        return None, f"「{title}」只能填开或关"

    if kind == "int":
        text = str(raw).strip()
        if not text:
            default = field.get("default")
            return (int(default) if isinstance(default, int) else 0), ""
        try:
            value = int(text)
        except ValueError:
            return None, f"「{title}」需要填整数"
        low, high = field.get("min"), field.get("max")
        if isinstance(low, int) and value < low:
            return None, f"「{title}」不能小于 {low}"
        if isinstance(high, int) and value > high:
            return None, f"「{title}」不能大于 {high}"
        return value, ""

    if kind == "select":
        value = str(raw).strip()
        if value not in (field.get("options") or []):
            return None, f"「{title}」的取值不在可选范围内"
        return value, ""

    if kind == "provider":
        return str(raw).strip()[:128], ""

    value = str(raw).strip()
    if len(value) > _SETTINGS_MAX_TEXT_LENGTH:
        return None, f"「{title}」太长（最多 {_SETTINGS_MAX_TEXT_LENGTH} 个字符）"
    if key in CLOUD_PATH_KEYS and value:
        value = "/" + value.strip("/")
        if not value.strip("/"):
            value = ""
    if key in LOCAL_PATH_KEYS and value and not os.path.isabs(value):
        return None, f"「{title}」需要填绝对路径（如 /data/downloads）"
    return value, ""


def mask_secret(value: object) -> str:
    """凭证类配置的展示文案：只露结尾几位，完整值不回传给页面。"""
    text = str(value or "").strip()
    if not text:
        return ""
    tail = text[-4:] if len(text) >= 4 else text
    return f"已设置（结尾 {tail}）"
