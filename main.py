"""
AstrBot Plugin: Baidu Netdisk Share Downloader
Download files from Baidu Netdisk share links using BaiduPCS-Go,
then send via AstrBot's platform adapters.
"""

import asyncio
import base64
import hashlib
import json as _json
import os
import queue
import re
import requests as _req
import shutil
import threading
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageEventResult, filter
from astrbot.api.message_components import File, Image, Plain
from astrbot.api.star import Context, Star, register
from astrbot.core.star.filter.command import GreedyStr

try:
    from astrbot.api.web import error_response, json_response, request
except ImportError:  # 旧版 AstrBot 没有插件 Web API：视图不会注册，这里只做导入兜底
    request = None

    def json_response(data: object) -> object:
        return data

    def error_response(message: str, status_code: int = 400) -> object:
        return {"error": message}

from .core.concurrency import _DownloadGuard, _DuplicateDownloadError, _get_download_semaphore, _release_download_slot
from .core.download import DownloadControl, _config_bool, _config_int, download_from_cloud, _get_local_file_size, _next_progress, _zip_files
from .core.flash import upload_via_flash
from .core.settings import RESTART_KEYS, coerce_setting, mask_secret, settings_field_map, settings_groups
from .core.panapi import create_cloud_folder, delete_cloud_items, get_account_quota, get_account_vip, list_my_disk, list_share_content, rename_cloud_item, _list_share_tree_api, _share_switch_lock, _transfer_via_api
from .domain.constants import _BPCS_EXE_NAME, _BROWSER_UA, DEFAULT_CLOUD_SAVE_DIR, DEFAULT_USER_DIR_MODE, FLASH_TASK_LIMIT_MB, _VIEW_ACCOUNT_TTL_SECONDS, _INTERRUPT_POLL_SECONDS, _MAX_CONCURRENT_DOWNLOADS, _MSG_BAD_LINK, _MSG_BLACKLISTED, _MSG_BUSY, _MSG_LINK_SWITCHED, _MSG_NEED_LIST, _PICK_CATALOG_LIMIT, _PICK_MAX_ITEMS, _PICK_TIMEOUT_SECONDS, _RECALL_TIMEOUT, _SEL_NUM_RE, _SEND_FAILED, _SEND_FILES_THRESHOLD_DEFAULT, _SEND_LIST_RECALL_DEFAULT, _SEND_OK, _SEND_TIMEOUT, _USER_LOCK_MAX_ENTRIES, USER_DIR_MODES, VIEW_TEMP_CLEANUP_MODES, _ZIP_MAX_MB_DEFAULT
from .domain.paths import _GITHUB_PROXY_FILE, PLUGIN_DATA_DIR
from .domain.state import state
from .utils.config import cfg_get, cfg_set, migrate_flat_config
from .utils.bpcs import _first_bpcs_user, _init_bpcs, _load_bpcs_config, login_bduss_bpcs, login_bpcs, login_cookies_bpcs, logout_bpcs, _run_bpcs
from .utils.fs import _cleanup_local_dir, _cloud_dirs_drop, _cloud_dirs_load, _cloud_dirs_record, _expected_lookup, _is_inside_download_dir, _notice_queue, _notice_take, _path_in_bucket, _recent_files, _schedule_local_cleanup, _start_daily_worker, _usage_add, _usage_get, _usage_reset, _usage_today, _user_bucket
from .utils.github import _auto_download_bpcs, _digest_note, _download_github_exe, _ensure_bpcs_exe, _set_github_proxy
from .utils.link import parse_share_link
from .utils.size import _format_size

try:
    from astrbot.api.event import MessageChain
except ImportError:  # 兼容旧版 AstrBot
    from astrbot.core.message.message_event_result import MessageChain


class _QuotaExceededError(Exception):
    """用户当日下载配额用尽（次数或流量）。"""


def _parse_user_ids(raw: object) -> set[str]:
    """把「逗号 / 空格 / 中文逗号」分隔的 ID 串解析成集合（黑名单、白名单、插件管理员共用）。"""
    return {part.strip() for part in re.split(r"[,，\s]+", str(raw or "").strip()) if part.strip()}


def _event_call_action(event: AstrMessageEvent) -> Callable[..., Awaitable[object]] | None:
    """取协议端的原始 API 入口（aiocqhttp 的 call_action）；拿不到时返回 None。

    AstrBot 的 event.send 不会把 message_id 交回来，而撤回只能靠 id，所以发要撤回的消息时
    改走协议端原始接口。非 OneBot 平台（QQ 官方等）没有这个入口，退回通用发送、不撤回。"""
    bot = getattr(event, "bot", None)
    call_action = getattr(bot, "call_action", None) or getattr(
        getattr(bot, "api", None), "call_action", None)
    return call_action if callable(call_action) else None


def _message_id_from(resp: object) -> str:
    """从协议端返回里取出消息 id；取不到返回空串。

    形状不统一（``{"message_id": 123}``、再套一层 ``data``、或直接给对象），逐个试；
    负数也是合法 id（NapCat 给自己发出的消息就是负数），不能按正负号筛掉。"""
    holders = [resp, resp.get("data")] if isinstance(resp, dict) else [getattr(resp, "data", None)]
    for holder in holders:
        if not isinstance(holder, dict):
            continue
        for key in ("message_id", "msg_id"):
            value = holder.get(key)
            if isinstance(value, bool):
                continue
            if isinstance(value, int):
                return str(value)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def _is_send_timeout_error(err: BaseException) -> bool:
    """发送异常是否只是「平台等太久」，而不是真的没发出去。

    OneBot 适配器的 API 等待上限是 180 秒（写死在 AstrBot 适配器里，插件改不了），而 1GB
    级文件上传常常更久：超时只说明框架不再等这次调用，NapCat 侧通常仍在继续上传，文件最终
    照样到达。把它当失败报给用户，用户会以为没收到而重发，同一份大文件要再传一遍。"""
    if isinstance(err, asyncio.TimeoutError | TimeoutError):
        return True
    text = str(err).lower()
    return "timeout" in text or "timed out" in text or "超时" in text


@register(
    "astrbot_plugin_baidu_netdisk",
    "XTsat",
    "百度网盘分享文件自动下载发送",
    "2.3.1",
    "https://github.com/XTsat/astrbot_plugin_baidu_netdisk",
)
class BaiduNetdiskPlugin(Star):

    _SHARE_CACHE_MAX_USERS = 50  # 分享缓存最多保留多少个用户，避免长期运行后无限增长

    def __init__(self, context: Context, config: AstrBotConfig = None) -> None:
        super().__init__(context)
        self.config = config or {}
        # 旧版扁平配置搬进分组结构：不搬的话 WebUI 分组控件显示默认值，
        # 用户改任一项保存就会把原有配置整片覆盖。失败不影响启动（读取层仍有扁平回退）
        try:
            migrated = migrate_flat_config(self.config)
            if migrated:
                save = getattr(self.config, "save_config", None)
                if callable(save):
                    save()
                logger.info(f"[baidu_netdisk] 已将旧版扁平配置迁移到分组结构：{', '.join(migrated)}")
        except Exception as e:
            logger.warning(f"[baidu_netdisk] ⚠️ 配置迁移失败（{e}），继续按兼容模式读取")

        # 分享缓存：按用户分桶，谁看谁的链接互不覆盖（多人查看不同链接时不会串台）
        self._share_cache = {}
        # 下载去重锁：dl_key -> 发起用户，同时用于判断「该用户是否有下载进行中」
        self._active_downloads = {}
        # 下载状态查询：dl_key -> {uid, label, phase, started, fname, total}，/pan status 读取
        self._download_status: dict[str, dict] = {}
        # 下载任务控制（暂停/继续/取消）：dl_key -> DownloadControl
        self._download_controls: dict[str, DownloadControl] = {}
        # 视图「最近下载」扫描结果缓存：(monotonic, files)，避免每次轮询都遍历下载目录
        self._view_recent_cache: tuple[float, list] | None = None
        # 视图触发的后台任务最近一次错误（下载/分享解析失败时展示给页面）
        self._view_last_error: str = ""
        # 会员状态缓存：(monotonic, data)，避免每次页面轮询都请求百度接口
        self._view_vip_cache: tuple[float, dict] | None = None
        # 网盘容量缓存：(monotonic, data)
        self._view_quota_cache: tuple[float, dict] | None = None
        # 登录态 / 账号 / 会员 / 容量的合并缓存：(monotonic, data)，页面 2 秒一轮询
        self._view_account_cache: tuple[float, dict] | None = None
        # 视图扫码登录：捕获 _qrlogin_flow 的消息与二维码文件
        self._view_qr_event: object | None = None
        self._view_qr_running: bool = False
        self._view_qr_started: float = 0.0
        # 用户级串行锁：同一用户的两个下载任务不能同时跑（共用同一个转存目录，
        # 并发时会把对方的文件算进本次结果、也会互相踩转存目录）
        self._user_locks = {}
        # 后台任务引用：LLM 工具把耗时的转存/下载 detach 出去执行（工具超时只有 120 秒），
        # 必须持有引用，否则任务可能在跑的过程中被 GC 回收
        self._background_tasks: set[asyncio.Task] = set()
        # `/pan send` 列表消息：会话 → 消息 id / 到点撤回的定时任务（列表里有全部文件名，
        # 用户选完序号或超时就该消失）
        self._send_list_msgs: dict[str, str] = {}
        self._send_list_timers: dict[str, asyncio.Task] = {}
        # 「协议端给不出消息 id」只提示一次，否则每次列列表都刷一行
        self._recall_unavailable_logged = False
        # 已受理但还没被事件循环调度的任务键：同一轮里重复的工具调用要能立刻被拦住
        self._pending_jobs: set[str] = set()
        # 已受理（工具返回「已开始」）但下载还没登记的窗口内，占住这些用户不能被切换链接：
        # 否则缓存被换掉，后台任务只能回「链接已切换」，用户先看到「已开始」再看到失败
        self._switch_claims: set[str] = set()

        # 目录、名单、配额、清理策略等全部配置派生值：集中在一处套用（设置页保存后也走它）
        self._apply_runtime_config()

        self._register_view_apis()

        threading.Thread(target=_init_bpcs, daemon=True).start()

        # 可选：配置了 BDUSS 则启动时自动登录
        bduss_val = str(cfg_get(self.config, "bduuss", "")).strip()
        if bduss_val:
            threading.Thread(target=self._auto_login_bduss, args=(bduss_val,), daemon=True).start()

    # ---- 运行时配置 ----

    def _apply_runtime_config(self, changed: set[str] | None = None) -> list[str]:
        """把当前配置套用到运行中的实例：启动与设置页保存后共用这一处。

        `changed` 是本次改动的配置项（启动时为 None）；返回仍需重载插件才生效的 key。
        每条配置项只在这里读一次，别处一律读 self._xxx / state.xxx，避免同一个值
        在两处各自解析、改了一处另一处还是旧的。"""
        needs_reload = sorted({key for key in (changed or ()) if key in RESTART_KEYS})

        # 1) 下载目录：有任务在跑时不让改，否则进行中的下载会落到旧目录
        target = self._resolve_download_dir()
        dir_changed = bool(target) and target != (state.download_dir or "")
        if dir_changed and "download_dir" in (changed or ()) and self._active_downloads:
            logger.warning("[baidu_netdisk] ⚠️ 有下载任务进行中，下载目录改动推迟到重载插件后生效")
            needs_reload.append("download_dir")
        else:
            if dir_changed:
                state.download_dir = target
                self._view_recent_cache = None
                logger.info(f"[baidu_netdisk] download dir: {state.download_dir}")
            # 目录变了、或本进程还没同步过（工具是下载完才装好的）就同步一次给下载工具
            if dir_changed or not getattr(self, "_bpcs_savedir_synced", False):
                self._bpcs_savedir_synced = self._sync_bpcs_savedir()

        # 2) 网盘转存目录：只影响之后的转存，已存在的隔离目录不动
        cloud_dir = str(cfg_get(self.config, "cloud_save_dir", "")).strip().rstrip("/")
        if not cloud_dir:
            cloud_dir = DEFAULT_CLOUD_SAVE_DIR
        elif not cloud_dir.startswith("/"):
            cloud_dir = "/" + cloud_dir
        if cloud_dir != (state.cloud_save_dir or ""):
            state.cloud_save_dir = cloud_dir
            logger.info(f"[baidu_netdisk] cloud save dir: {state.cloud_save_dir}")

        # 3) 用户隔离子目录命名：默认哈希（网盘目录里看不到 QQ 号），raw 直接用发送者 ID
        user_dir_mode = str(cfg_get(self.config, "user_dir_mode", DEFAULT_USER_DIR_MODE) or "").strip().lower()
        if user_dir_mode not in USER_DIR_MODES:
            if user_dir_mode:
                logger.warning(f"[baidu_netdisk] ⚠️ 非法的 user_dir_mode ({user_dir_mode})，回退默认 {DEFAULT_USER_DIR_MODE}")
            user_dir_mode = DEFAULT_USER_DIR_MODE
        state.user_dir_mode = user_dir_mode

        # 4) 黑名单 / 白名单 / 插件管理员（按发送者 ID 匹配，所有平台通用）
        self._blacklist = _parse_user_ids(cfg_get(self.config, "blacklist", ""))
        self._whitelist = _parse_user_ids(cfg_get(self.config, "whitelist", ""))
        self._plugin_admins = _parse_user_ids(cfg_get(self.config, "plugin_admins", ""))

        # 5) 每用户每日配额：0 = 不限制
        self._user_daily_limit = _config_int(self.config, "user_daily_limit", 0, minimum=0)
        self._user_daily_mb = _config_int(self.config, "user_daily_mb", 0, minimum=0)

        # 6) 分享下载临时目录的清理策略
        view_cleanup = str(cfg_get(self.config, "view_temp_cleanup_mode", "after") or "after").strip().lower()
        self._view_temp_cleanup_mode = view_cleanup if view_cleanup in VIEW_TEMP_CLEANUP_MODES else "after"

        # 7) 清理开关：下载后删网盘文件 / 发送后删本地文件
        state.auto_delete_cloud = _config_bool(self.config, "auto_delete_cloud", True)
        self._cleanup_after_send = _config_bool(self.config, "cleanup_after_send", False)

        # 8) 进度报告与下载超时
        self._progress_enabled = _config_bool(self.config, "progress_enabled", False)
        self._progress_interval = _config_int(self.config, "progress_interval", 30, minimum=1)
        state.download_timeout_seconds = _config_int(self.config, "timeout_seconds", -1, minimum=-1)

        # 9) 定时清理：小时数写进 state，线程每轮重读，所以改完时间不用重载插件
        _schedule_local_cleanup(_config_int(self.config, "local_cleanup_hour", 3, minimum=-1, maximum=23))
        self._cloud_cleanup_days = _config_int(self.config, "cloud_cleanup_days", 7, minimum=1)
        self._schedule_cloud_cleanup(
            _config_int(self.config, "cloud_cleanup_hour", -1, minimum=-1, maximum=23),
            self._cloud_cleanup_days,
        )

        # 10) QQ 闪传兜底：独立开关 + 用哪个已连接的 QQ(OneBot) 机器人上传
        self._flash_enabled = _config_bool(self.config, "flash_transfer_enabled", False)
        self._flash_platform_id = str(cfg_get(self.config, "flash_qq_platform_id", "") or "").strip()

        return sorted(set(needs_reload))

    def _resolve_download_dir(self) -> str:
        """配置里的下载目录（留空 = 插件数据目录下的 downloads/），建不出来回退默认。"""
        custom_dir = str(cfg_get(self.config, "download_dir", "")).strip()
        target = os.path.abspath(custom_dir) if custom_dir else os.path.join(PLUGIN_DATA_DIR, "downloads")
        try:
            os.makedirs(target, exist_ok=True)
        except OSError as e:
            logger.warning(f"[baidu_netdisk] ⚠️ 配置的下载目录 ({target}) 不可用 ({e})，回退到默认路径")
            target = os.path.join(PLUGIN_DATA_DIR, "downloads")
            try:
                os.makedirs(target, exist_ok=True)
            except OSError as fallback_err:
                logger.error(f"[baidu_netdisk] ❌ 默认下载目录也不可用 ({fallback_err})")
        return target

    def _sync_bpcs_savedir(self) -> bool:
        """把下载目录同步给 BaiduPCS-Go；工具还没装时留给首次安装后的流程。

        返回是否已同步（工具没装时返回 False，下次套用配置时再试）。"""
        if not state.download_dir:
            return False
        if not _ensure_bpcs_exe():
            logger.warning(f"[baidu_netdisk] ⚠️ {_BPCS_EXE_NAME} 不可用，首次登录时会自动下载，配置将在下载后生效")
            return False
        _run_bpcs(["config", "set", "-savedir", state.download_dir], timeout=15)
        return True

    async def _save_plugin_config(self) -> bool:
        """把 self.config 落盘；当前 AstrBot 没有保存接口时返回 False。"""
        save_async = getattr(self.config, "save_config_async", None)
        if callable(save_async):
            try:
                return bool(await save_async())
            except Exception as e:
                logger.error(f"[baidu_netdisk] ❌ 保存插件配置失败: {e}")
                return False
        save = getattr(self.config, "save_config", None)
        if not callable(save):
            return False
        try:
            await asyncio.to_thread(save)  # 同步实现要写盘，别卡事件循环
            return True
        except Exception as e:
            logger.error(f"[baidu_netdisk] ❌ 保存插件配置失败: {e}")
            return False

    # ---- WebUI 视图接口 ----

    def _register_view_apis(self) -> None:
        """注册视图用的 Web API（路由必须带插件名前缀）。旧版 AstrBot 没有该能力时只记日志。"""
        register_api = getattr(self.context, "register_web_api", None)
        if not callable(register_api):
            logger.warning("[baidu_netdisk] ⚠️ 当前 AstrBot 不支持插件 Web API，视图页面不可用")
            return
        base = "/astrbot_plugin_baidu_netdisk"
        register_api(f"{base}/overview", self.api_view_overview, ["GET"], "百度网盘视图：概览与下载任务")
        register_api(f"{base}/cloud", self.api_view_cloud, ["GET"], "百度网盘视图：我的网盘文件")
        register_api(f"{base}/action", self.api_view_action, ["POST"], "百度网盘视图：网盘与本地文件操作")
        register_api(f"{base}/settings", self.api_view_settings, ["GET"], "百度网盘视图：读取插件设置")
        register_api(f"{base}/settings/save", self.api_view_settings_save, ["POST"], "百度网盘视图：保存插件设置")

    @staticmethod
    def _normalize_view_path(raw: object) -> str | None:
        """视图传来的网盘路径规范化；含 `..`、反斜杠等越界写法返回 None。"""
        text = str(raw or "/").strip()
        if "\\" in text:
            return None
        if not text.startswith("/"):
            text = "/" + text
        parts = [seg for seg in text.split("/") if seg and seg != "."]
        if any(seg == ".." for seg in parts):
            return None
        return "/" + "/".join(parts) if parts else "/"

    async def _view_account_state(self) -> dict:
        """登录态 / 账号 / 会员 / 容量：页面每 2 秒轮询一次，合并缓存几秒。

        每轮都去读 pcs_config.json 并把会员、容量接口各打一遍是纯浪费（前两者
        自己还有更长的缓存），这里给登录态本身也加一层短 TTL，登录/退出时失效。"""
        now = time.monotonic()
        cached = self._view_account_cache
        if cached is not None and now - cached[0] < _VIEW_ACCOUNT_TTL_SECONDS:
            return cached[1]
        tool_ready = _ensure_bpcs_exe()
        login = bool(_init_bpcs()) if tool_ready else False
        account = ""
        vip: dict = {}
        quota: dict = {}
        if login:
            user = _first_bpcs_user(_load_bpcs_config(quiet=True) or {})
            account = str(user.get("name") or user.get("uid") or "")
            vip_cache = self._view_vip_cache
            if vip_cache is not None and now - vip_cache[0] < 300:
                vip = vip_cache[1]
            else:
                vip = await asyncio.to_thread(get_account_vip)
                self._view_vip_cache = (now, vip)
            quota_cache = self._view_quota_cache
            if quota_cache is not None and now - quota_cache[0] < 60:
                quota = quota_cache[1]
            else:
                quota = await asyncio.to_thread(get_account_quota)
                self._view_quota_cache = (now, quota)
        data = {"login": login, "account": account, "account_vip": vip,
                "quota": quota, "tool_ready": tool_ready}
        self._view_account_cache = (now, data)
        return data

    async def api_view_overview(self) -> object:
        """视图概览：登录/工具状态、进行中任务、最近下载文件。"""
        if request is None:
            return error_response("当前 AstrBot 不支持插件 Web API")
        active = []
        for _key, info in sorted(self._download_status.items(),
                                 key=lambda kv: kv[1].get("started", 0.0)):
            started = float(info.get("started") or 0.0)
            current, total, speed = self._download_entry_progress(info)
            percent = round(min(current / total * 100.0, 100.0), 1) if total > 0 and current > 0 else 0.0
            eta = int((total - current) / speed) if total > 0 and current < total and speed > 0 else 0
            active.append({
                "key": _key,
                "uid": str(info.get("uid") or ""),
                "label": str(info.get("label") or "下载任务"),
                "phase": str(info.get("phase") or "下载中"),
                "elapsed": max(0, int(time.monotonic() - started)) if started else 0,
                "percent": percent,
                "current": current,
                "total": total,
                "speed": round(speed, 1),
                "speed_ready": "last_speed" in info,
                "eta": eta,
            })
        now = time.monotonic()
        cache = self._view_recent_cache
        if cache is not None and now - cache[0] < 10:
            recent = cache[1]
        else:
            recent = await asyncio.to_thread(_recent_files, state.download_dir or "", 50)
            self._view_recent_cache = (now, recent)
        active_names = {str(info.get("fname") or "") for info in self._download_status.values()
                        if info.get("fname")}
        active_dirs = [str(info.get("dir") or "") for info in self._download_status.values()
                       if info.get("dir")]
        for item in recent:
            item_path = str(item.get("path") or "")
            item["active"] = (
                str(item.get("name") or "") in active_names
                or any(d and item_path.startswith(d.rstrip("/") + os.sep) for d in active_dirs)
            )
            meta = _expected_lookup(item_path)
            expected = int(meta.get("expected") or 0)
            item["expected"] = expected
            item["incomplete"] = bool(expected > 0 and int(item.get("size") or 0) < expected * 0.995
                                      and not item["active"])
            item["can_resume"] = bool(item["incomplete"] and meta.get("resume"))
            resume = meta.get("resume") or {}
            surl = str(resume.get("surl") or "")
            pwd = str(resume.get("pwd") or "")
            item["share_url"] = (f"https://pan.baidu.com/s/{surl}"
                                 + (f"?pwd={pwd}" if pwd else "")) if surl else ""
        account = await self._view_account_state()
        return json_response({
            "login": account["login"],
            "account": account["account"],
            "account_vip": account["account_vip"],
            "quota": account["quota"],
            "tool_ready": account["tool_ready"],
            "download_dir": state.download_dir or "",
            "cloud_dir": state.cloud_save_dir or "",
            "active": active,
            "recent": recent,
            "last_error": self._view_last_error,
            "counts": {
                "active": len(active),
                "recent": len(recent),
                "recent_bytes": sum(int(item.get("size") or 0) for item in recent),
            },
        })

    async def api_view_cloud(self) -> object:
        """视图：浏览当前登录账号自己的网盘目录（只读）。"""
        if request is None:
            return error_response("当前 AstrBot 不支持插件 Web API")
        raw = request.query.get("path") or "/"
        path = self._normalize_view_path(raw)
        if path is None:
            return error_response("目录路径不合法")
        result = await asyncio.to_thread(list_my_disk, path)
        if "error" in result:
            return error_response(str(result["error"]))
        return json_response(result)

    def _settings_providers(self) -> list[dict]:
        """配置项 ai_provider_id 的下拉数据：当前可用的对话模型。"""
        get_all = getattr(self.context, "get_all_providers", None)
        providers: list[dict] = []
        for provider in (get_all() if callable(get_all) else []) or []:
            cfg = getattr(provider, "provider_config", None)
            cfg = cfg if isinstance(cfg, dict) else {}
            provider_id = str(cfg.get("id", "") or "").strip()
            if not provider_id:
                continue
            model = str(getattr(provider, "model_name", "") or "").strip()
            providers.append({"id": provider_id,
                              "label": f"{provider_id}（{model}）" if model else provider_id})
        return providers

    async def api_view_settings(self) -> object:
        """视图设置页：按分组给出配置项、当前值、可选模型与今日用量。

        登录态、账号、下载目录这些页面上别处（顶部徽章、左栏页脚）已经有了，
        这里不再重复下发一遍。

        字段类型、取值范围、敏感项与需重载项全部来自 `_conf_schema.json`
        （见 core/settings.py），新增配置项不用再改前端。"""
        if request is None:
            return error_response("当前 AstrBot 不支持插件 Web API")
        groups = []
        for group in settings_groups():
            fields = []
            for field in group["fields"]:
                item = dict(field)
                raw = cfg_get(self.config, str(field["key"]), field.get("default"))
                if field["type"] == "secret":
                    # 凭证类只回「是否已设置」，原值不出页面
                    item["value"] = ""
                    item["is_set"] = bool(str(raw or "").strip())
                    item["preview"] = mask_secret(raw)
                else:
                    item["value"] = raw if raw is not None else field.get("default")
                fields.append(item)
            groups.append({**group, "fields": fields})
        usage = await asyncio.to_thread(_usage_today)
        rows = [{"uid": uid, "count": row["count"], "bytes": row["bytes"]}
                for uid, row in usage.items()]
        rows.sort(key=lambda item: (-item["count"], -item["bytes"], item["uid"]))
        return json_response({
            "groups": groups,
            "providers": self._settings_providers(),
            "usage": {
                "day": time.strftime("%Y-%m-%d"),
                "rows": rows[:50],
                "total": len(rows),
                "count_limit": self._user_daily_limit,
                "mb_limit": self._user_daily_mb,
            },
        })

    async def api_view_settings_save(self) -> object:
        """视图设置页保存：校验 → 写进分组配置 → 落盘 → 立刻套用到运行中的实例。"""
        if request is None:
            return error_response("当前 AstrBot 不支持插件 Web API")
        try:
            body = await request.json(default={})
        except Exception as e:
            return error_response(f"请求格式不正确：{e}")
        values = body.get("values") if isinstance(body, dict) else None
        if not isinstance(values, dict) or not values:
            return error_response("没有需要保存的配置项")

        fields = settings_field_map()
        cleaned: dict[str, object] = {}
        errors: list[str] = []
        for key, raw in values.items():
            field = fields.get(str(key))
            if field is None:
                errors.append(f"未知配置项：{key}")
                continue
            value, err = coerce_setting(field, raw)
            if err:
                errors.append(err)
                continue
            cleaned[str(key)] = value
        if errors:
            return error_response("；".join(errors))
        if not cleaned:
            return error_response("没有需要保存的配置项")

        previous = {key: cfg_get(self.config, key, "") for key in cleaned}
        for key, value in cleaned.items():
            cfg_set(self.config, key, value)
        if not await self._save_plugin_config():
            # 落盘失败就把内存里的值退回：否则页面看着改成功了，重启又变回来
            for key, value in previous.items():
                cfg_set(self.config, key, value)
            return error_response("保存失败：当前 AstrBot 没提供配置保存接口，请到插件设置页修改")

        needs_reload = self._apply_runtime_config(set(cleaned))
        # 面板是单管理员，记「谁改的」没意义；记改动项即可，排查时能对上配置差异
        logger.info(f"[baidu_netdisk] 视图保存配置：{', '.join(sorted(cleaned))}")
        message = f"已保存 {len(cleaned)} 项配置"
        if needs_reload:
            titles = [str(fields[key]["title"]) for key in needs_reload if key in fields]
            message += f"；{'、'.join(titles) or '部分配置'}需重载插件后生效"
        return json_response({"ok": True, "changed": sorted(cleaned),
                              "needs_reload": needs_reload, "message": message})

    @staticmethod
    def _clean_view_name(raw: object) -> str:
        """重命名/新建用的名字：拒绝空、路径分隔符、控制字符与过长名称。"""
        name = str(raw or "").strip()
        if not name or name in (".", "..") or len(name) > 255:
            return ""
        if "/" in name or "\\" in name or any(ord(ch) < 32 for ch in name):
            return ""
        return name

    @staticmethod
    def _local_action_path(raw: object) -> str:
        path = str(raw or "").strip()
        if not path or not _is_inside_download_dir(path) or not os.path.isfile(path):
            return ""
        return path

    def _start_view_download(self, path: str) -> str:
        """从视图发起「下载自己网盘文件」的后台任务；返回错误文案，成功为空串。"""
        key = f"view:download:{path}"
        if key in self._active_downloads or key in self._pending_jobs:
            return "该文件已经在下载中"
        self._spawn_background_job(self._job_view_download(path), key, "webui", path)
        return ""

    async def _job_view_download(self, path: str) -> None:
        """视图触发的下载：只落本地、不发送；完成后出现在「最近下载」，可用 /pan send 重发。"""
        dl_key = f"view:download:{path}"
        try:
            guard, _queued = await self._begin_download("webui", dl_key, path)
        except _DuplicateDownloadError:
            logger.warning(f"[baidu_netdisk] ⚠️ 视图下载重复: {path}")
            return
        except _QuotaExceededError as e:
            logger.warning(f"[baidu_netdisk] ⚠️ 视图下载超出配额: {e}")
            self._view_last_error = str(e)
            return
        dl_future: asyncio.Future | None = None
        try:
            if not _ensure_bpcs_exe():
                install_err = await self._ensure_bpcs_ready()
                if install_err:
                    logger.error(f"[baidu_netdisk] ❌ 视图下载前自动安装失败: {install_err}")
                    self._view_last_error = install_err
                    return
            self._set_download_phase(dl_key, "下载中")
            prog_q = queue.Queue()
            dl_future = guard.start(
                download_from_cloud, path, self._get_max_mb(), prog_q, "", "", True, False,
                {"kind": "cloud", "path": path}, self._download_controls.get(dl_key), uid)
            info = None
            while not dl_future.done():
                info, _text = _next_progress(prog_q, info)
                if info:
                    self._note_download_progress(dl_key, info)
                await self._interruptible_sleep(dl_future, 1)
            result = await dl_future
            if "error" in result:
                logger.error(f"[baidu_netdisk] ❌ 视图下载失败: {result['error']}")
                self._view_last_error = str(result["error"])
            else:
                logger.info(f"[baidu_netdisk] 视图下载完成: {path} -> {result.get('path')}")
                self._view_last_error = ""
                self._view_recent_cache = None
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"[baidu_netdisk] ❌ 视图下载任务异常: {e}")
            self._view_last_error = f"下载任务异常：{e}"
        finally:
            if dl_future is None:
                guard.abandon()
            elif not dl_future.done():
                logger.warning(f"[baidu_netdisk] ⚠️ 视图下载任务被取消，下载仍在继续: {path}")

    @staticmethod
    def _selection_size_bytes(items: list, path: str, is_dir: bool) -> int:
        """估算选中项的总字节数：文件取自身大小，文件夹累加其下所有文件（来自目录树）。"""
        if not is_dir:
            item = next((it for it in items if it.get("path") == path), None)
            try:
                return int(str(item.get("size") or 0)) if item else 0
            except (TypeError, ValueError):
                return 0
        prefix = f"{path.rstrip('/')}/"
        total = 0
        for it in items:
            if it.get("is_dir"):
                continue
            if not str(it.get("path") or "").startswith(prefix):
                continue
            try:
                total += int(str(it.get("size") or 0))
            except (TypeError, ValueError):
                continue
        return total

    def _start_view_share_item_download(self, surl: str, pwd: str, path: str, total: int = 0) -> str:
        key = f"view:share-item:{surl}:{path}"
        if key in self._active_downloads or key in self._pending_jobs:
            return "该内容正在下载中"
        self._spawn_background_job(
            self._job_view_share_item_download(surl, pwd, path, total), key, "webui", path)
        return ""

    async def _job_view_share_item_download(self, surl: str, pwd: str, path: str,
                                            total: int = 0) -> None:
        """视图里下载分享中的某一项：按 fs_id 精准转存到独立临时目录后下载（不发聊天消息）。"""
        uid = "webui"
        dl_key = f"view:share-item:{surl}:{path}"
        cloud_dir = ""
        try:
            if not _ensure_bpcs_exe():
                install_err = await self._ensure_bpcs_ready()
                if install_err:
                    logger.error(f"[baidu_netdisk] ❌ 视图分享项下载前自动安装失败: {install_err}")
                    self._view_last_error = install_err
                    return
            cached = self._cache_get(uid)
            if cached.get("surl") != surl:
                # 插件重载 / 缓存被淘汰后，续下按钮仍要能工作：按记录里的链接重新解析一次
                relisted = await asyncio.to_thread(self._transfer_and_list, surl, pwd, uid)
                if "error" in relisted:
                    self._view_last_error = str(relisted["error"])
                    return
                cached = self._cache_get(uid)
            item = next((it for it in cached.get("items") or [] if it.get("path") == path), None)
            if not item:
                self._view_last_error = f"分享中找不到「{path}」，请重新解析"
                return
            # 同一分享项固定用同一个临时目录：重复下载不再每次都新建 view-xxxx；
            # 转存前先清掉旧目录，避免里面留着上一次的转存副本。
            digest = hashlib.sha1(f"{surl}|{path}".encode("utf-8")).hexdigest()[:8]
            cloud_dir = f"{self._cloud_dir_for(uid)}/view-{digest}"
            if self._view_temp_cleanup_mode != "keep":
                # 立即/定时模式复用旧目录前先清空，避免重复转存出同名副本；保留模式不动旧内容
                try:
                    await asyncio.to_thread(delete_cloud_items, [cloud_dir])
                except Exception as e:
                    logger.warning(f"[baidu_netdisk] ⚠️ 清理旧临时目录失败 {cloud_dir}: {e}")
            tr = await asyncio.to_thread(_transfer_via_api, surl, pwd, cloud_dir,
                                         [str(item.get("fs_id") or "")])
            if "error" in tr:
                logger.error(f"[baidu_netdisk] ❌ 视图分享项转存失败: {tr['error']}")
                self._view_last_error = str(tr["error"])
                return
            if self._view_temp_cleanup_mode != "keep":
                _cloud_dirs_record(cloud_dir)
            try:
                guard, _queued = await self._begin_download(uid, dl_key, path)
            except _DuplicateDownloadError:
                logger.warning(f"[baidu_netdisk] ⚠️ 视图分享项下载重复: {path}")
                return
            except _QuotaExceededError as e:
                logger.warning(f"[baidu_netdisk] ⚠️ 视图分享项超出配额: {e}")
                self._view_last_error = str(e)
                return
            dl_future: asyncio.Future | None = None
            try:
                self._set_download_phase(dl_key, "下载中")
                prog_q = queue.Queue()
                dl_future = guard.start(
                    download_from_cloud, str(item.get("name") or ""), self._get_max_mb(), prog_q,
                    cloud_dir, "", False, True,
                    {"kind": "share", "surl": surl, "pwd": pwd, "path": path, "total": total},
                    self._download_controls.get(dl_key), uid)
                info = None
                while not dl_future.done():
                    info, _text = _next_progress(prog_q, info)
                    if info:
                        self._note_download_progress(dl_key, info)
                        if total > 0:
                            # 目录树给出的总大小：文件夹下载也能算出百分比
                            self._download_status.get(dl_key, {})["total"] = total
                    await self._interruptible_sleep(dl_future, 1)
                result = await dl_future
                if "error" in result:
                    logger.error(f"[baidu_netdisk] ❌ 视图分享项下载失败: {result['error']}")
                    self._view_last_error = str(result["error"])
                else:
                    logger.info(f"[baidu_netdisk] 视图分享项下载完成: {path} -> {result.get('path')}")
                    self._view_last_error = ""
                    self._view_recent_cache = None
            finally:
                if dl_future is None:
                    guard.abandon()
                elif not dl_future.done():
                    logger.warning(f"[baidu_netdisk] ⚠️ 视图分享项下载任务被取消: {path}")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"[baidu_netdisk] ❌ 视图分享项下载任务异常: {e}")
            self._view_last_error = f"分享项下载任务异常：{e}"
        finally:
            if cloud_dir and self._view_temp_cleanup_mode == "after":
                # 仅「下载后立即删除」模式才在结束时删除；定时/保留模式交给定时清理或手动清理
                try:
                    await asyncio.to_thread(delete_cloud_items, [cloud_dir])
                    _cloud_dirs_drop([cloud_dir])
                except Exception as e:
                    logger.warning(f"[baidu_netdisk] ⚠️ 清理临时目录失败 {cloud_dir}: {e}")

    async def _job_view_qr_login(self, capture: object) -> None:
        """后台跑现有扫码登录流程，把消息收进 capture，供视图轮询显示。"""
        try:
            async for _ in self._qrlogin_flow(capture):
                pass
        except Exception as e:
            logger.error(f"[baidu_netdisk] ❌ 视图扫码登录异常: {e}")
            capture.messages.append(f"❌ 扫码登录异常：{e}")
        finally:
            self._view_qr_running = False

    async def _view_login_qr_start(self) -> object:
        if _init_bpcs():
            return json_response({"ok": True, "logged_in": True})
        if not self._view_qr_running:
            class _Capture:
                def __init__(self) -> None:
                    self.messages: list[str] = []
                    self.qr_ready = False

                def plain_result(self, text: object) -> object:
                    self.messages.append(str(text))
                    return text

                def chain_result(self, chain: object) -> object:
                    self.qr_ready = True
                    return chain

            capture = _Capture()
            self._view_qr_event = capture
            self._view_qr_running = True
            self._view_qr_started = time.time()
            self._spawn_background_job(self._job_view_qr_login(capture))
        qr_path = os.path.join(PLUGIN_DATA_DIR, "qr_login.png")
        for _ in range(60):
            if os.path.exists(qr_path) and os.path.getmtime(qr_path) >= self._view_qr_started - 2:
                break
            await asyncio.sleep(0.1)
        if not os.path.exists(qr_path):
            capture = self._view_qr_event
            last = capture.messages[-1] if capture is not None and getattr(capture, "messages", None) else ""
            return error_response(last or "二维码生成失败，请稍后重试")
        try:
            with open(qr_path, "rb") as f:
                encoded = base64.b64encode(f.read()).decode("ascii")
        except OSError as e:
            return error_response(f"读取二维码失败：{e}")
        return json_response({"ok": True, "qr": f"data:image/png;base64,{encoded}",
                              "message": "请用百度网盘 APP 扫码登录（3 分钟内有效）"})

    async def _view_login_qr_poll(self) -> object:
        if _init_bpcs():
            self._view_account_cache = None  # 刚登录：下轮概览重新读账号与容量
            return json_response({"state": "done"})
        capture = self._view_qr_event
        messages = list(getattr(capture, "messages", []) or []) if capture is not None else []
        last = messages[-1] if messages else ""
        if any("已扫码" in item for item in messages):
            return json_response({"state": "scanned", "message": last or "已扫码，请在手机上确认"})
        if self._view_qr_running:
            return json_response({"state": "waiting", "message": last or "等待扫码…"})
        return json_response({"state": "expired", "message": last or "二维码已失效，请重新获取"})

    async def api_view_action(self) -> object:
        """视图写操作：网盘下载 / 删除 / 重命名 / 新建文件夹，以及本地文件删除 / 重命名。"""
        if request is None:
            return error_response("当前 AstrBot 不支持插件 Web API")
        try:
            body = await request.json(default={})
        except Exception as e:
            return error_response(f"请求格式不正确：{e}")
        if not isinstance(body, dict):
            return error_response("请求格式不正确")
        op = str(body.get("op") or "").strip().lower()
        raw_path = body.get("path") or "/"
        name = self._clean_view_name(body.get("name"))

        if op in ("task_pause", "task_resume", "task_cancel"):
            key = str(body.get("key") or "")
            control = self._download_controls.get(key)
            if control is None:
                return error_response("任务不在当前插件实例中（可能已结束或插件已重载）")
            if op == "task_pause":
                err = control.pause()
                phase = "已暂停"
            elif op == "task_resume":
                err = control.resume()
                phase = "下载中"
            else:
                err = control.cancel()
                phase = "已取消"
            if err:
                return error_response(err)
            entry = self._download_status.get(key)
            if entry is not None:
                entry["phase"] = phase
            return json_response({"ok": True, "phase": phase})

        if op == "login_qr":
            return await self._view_login_qr_start()
        if op == "login_qr_poll":
            return await self._view_login_qr_poll()
        if op == "login_logout":
            if not _init_bpcs():
                return json_response({"ok": True, "message": "当前未登录"})
            result = await asyncio.to_thread(logout_bpcs)
            if "error" in result:
                return error_response(str(result["error"]))
            self._view_vip_cache = None
            self._view_quota_cache = None
            self._view_account_cache = None
            return json_response({"ok": True, "message": "已退出登录"})

        if op == "usage_reset":
            uid = str(body.get("uid") or "").strip()
            if not uid:
                return error_response("缺少要重置的用户 ID")
            _usage_reset(uid)
            logger.info(f"[baidu_netdisk] 视图重置今日用量: {uid}")
            return json_response({"ok": True, "message": f"已重置 {uid} 的今日用量"})

        if op == "resume_download":
            local = str(body.get("path") or "").strip()
            meta = _expected_lookup(local)
            resume = meta.get("resume") or {}
            kind = str(resume.get("kind") or "")
            if kind == "cloud":
                err = self._start_view_download(str(resume.get("path") or ""))
            elif kind in ("share", "chat"):
                path = str(resume.get("path") or "")
                if not path:
                    return error_response("整包分享请在聊天里用 /pan resume 继续")
                err = self._start_view_share_item_download(
                    str(resume.get("surl") or ""), str(resume.get("pwd") or ""),
                    path, int(meta.get("expected") or 0))
            else:
                return error_response("这个文件没有可用的续下信息，请在聊天里重新发起下载")
            if err:
                return error_response(err)
            return json_response({"ok": True, "message": "已重新开始下载，完成后会出现在「最近下载」"})

        if op == "share_parse":
            self._view_last_error = ""
            link = str(body.get("link") or "").strip()
            pwd = str(body.get("pwd") or "").strip()
            surl, pwd = self._normalize_link(link, pwd)
            if not surl:
                return error_response("无法识别百度网盘分享链接")
            if not _init_bpcs():
                return error_response("百度网盘未登录：请先在聊天里完成 /pan login")
            if not _ensure_bpcs_exe():
                install_err = await self._ensure_bpcs_ready()
                if install_err:
                    return error_response(install_err)
            # 解析是只读的目录列举，直接在请求里完成：页面拿到结果就能勾选，无需轮询
            listed = await asyncio.to_thread(self._transfer_and_list, surl, pwd, "webui")
            if "error" in listed:
                self._view_last_error = str(listed["error"])
                return error_response(str(listed["error"]))
            items = [
                {"path": str(it.get("path") or ""), "name": str(it.get("name") or ""),
                 "is_dir": bool(it.get("is_dir")), "size": str(it.get("size") or "0"),
                 "num": int(it.get("num") or 0)}
                for it in (listed.get("items") or [])
                if it.get("path")
            ]
            self._view_last_error = ""
            return json_response({"surl": surl, "items": items})

        if op == "share_download":
            # 解析结果已缓存在 webui 用户名下：按用户选中的序号/路径下载其中一项
            self._view_last_error = ""
            selection = str(body.get("path") or "").strip()
            if not selection:
                return error_response("请先选择要下载的文件或文件夹")
            cached = self._cache_get("webui")
            if not cached.get("surl"):
                return error_response("请先解析分享链接")
            if not _init_bpcs():
                return error_response("百度网盘未登录：请先在聊天里完成 /pan login")
            target, sel_err = self._resolve_tree_selection(cached, selection)
            if sel_err or not target:
                return error_response(sel_err or "选择无效，请重新解析分享")
            item = next((it for it in cached.get("items") or [] if it.get("path") == target), None)
            if not item:
                return error_response("分享中找不到该内容，请重新解析")
            total = self._selection_size_bytes(cached.get("items") or [], target, bool(item.get("is_dir")))
            err = self._start_view_share_item_download(
                cached["surl"], cached["pwd"], target, total)
            if err:
                return error_response(err)
            return json_response({"ok": True, "message": f"已开始下载「{target}」，完成后会出现在「最近下载」"})

        if op.startswith("cloud_"):
            path = self._normalize_view_path(raw_path)
            if path is None:
                return error_response("路径不合法")
            if path == "/" and op in ("cloud_download", "cloud_delete", "cloud_rename"):
                return error_response("不能对根目录执行该操作")
            if op == "cloud_download":
                self._view_last_error = ""
                if not _init_bpcs():
                    return error_response("百度网盘未登录：请先在聊天里完成 /pan login 再下载")
                err = self._start_view_download(path)
                if err:
                    return error_response(err)
                return json_response({"ok": True, "message": "已开始下载，完成后会出现在「最近下载」，可用 /pan send 发送"})
            if op in ("cloud_delete", "cloud_rename", "cloud_mkdir"):
                if op == "cloud_delete":
                    result = await asyncio.to_thread(delete_cloud_items, [path])
                elif op == "cloud_rename":
                    if not name:
                        return error_response("新名称不合法")
                    result = await asyncio.to_thread(rename_cloud_item, path, str(body.get("fs_id") or ""), name)
                else:
                    if not name:
                        return error_response("文件夹名不合法")
                    result = await asyncio.to_thread(create_cloud_folder, path, name)
                if "error" in result:
                    return error_response(str(result["error"]))
                return json_response({"ok": True})
            return error_response("未知操作")
        if op == "local_delete":
            local = self._local_action_path(raw_path)
            if not local:
                return error_response("文件不存在或不在下载目录内")
            try:
                os.remove(local)
            except OSError as e:
                return error_response(f"删除失败：{e}")
            self._view_recent_cache = None
            return json_response({"ok": True})
        if op == "local_rename":
            local = self._local_action_path(raw_path)
            if not local:
                return error_response("文件不存在或不在下载目录内")
            if not name:
                return error_response("新名称不合法")
            target = os.path.join(os.path.dirname(local), name)
            if not _is_inside_download_dir(target):
                return error_response("目标路径不合法")
            if os.path.exists(target):
                return error_response("同名文件已存在")
            try:
                os.rename(local, target)
            except OSError as e:
                return error_response(f"重命名失败：{e}")
            self._view_recent_cache = None
            return json_response({"ok": True, "path": target})
        return error_response("未知操作")

    def _auto_login_bduss(self, bduss: str) -> None:
        time.sleep(2)  # 等待 _init_bpcs 先跑完
        result = login_bduss_bpcs(bduss, "", self._allow_insecure_tls())
        if "error" in result:
            logger.warning(f"[baidu_netdisk] ⚠️ bduuss 配置自动登录失败: {result['error']}")
        else:
            logger.info("[baidu_netdisk] bduuss 配置自动登录成功")

    def _cloud_dir_for(self, user_id: str) -> str:
        """该用户的网盘转存目录：<cloud_save_dir>/<用户隔离子目录>。
        按用户隔离后，下载完成的自动删除只会删掉自己的转存内容。"""
        base = (state.cloud_save_dir or DEFAULT_CLOUD_SAVE_DIR).rstrip("/")
        return f"{base}/{_user_bucket(user_id)}"

    def _cache_get(self, user_id: str) -> dict:
        """读取该用户的分享缓存（不写入，避免只读操作撑大缓存）。"""
        return self._share_cache.get(user_id) or {"surl": "", "pwd": "", "tree": "", "items": []}

    def _cache_put(self, user_id: str, surl: str, pwd: str, tree: str, items: list) -> None:
        """写入该用户的分享缓存；缓存按使用者数量封顶，超出的淘汰最早写入的那个。"""
        self._share_cache.pop(user_id, None)  # 先删再插，保持字典顺序=最近使用
        self._share_cache[user_id] = {"surl": surl, "pwd": pwd, "tree": tree, "items": items}
        while len(self._share_cache) > self._SHARE_CACHE_MAX_USERS:
            self._share_cache.pop(next(iter(self._share_cache)), None)

    @staticmethod
    def _resolve_tree_selection(cached: dict, raw: str) -> tuple[str, str]:
        """把「目录树序号」或「完整路径」解析为该分享中的路径，返回 (路径, 错误文案)。

        序号来自目录树每项前面的数字（items 的 num 字段）：/pan look 重发的是同一份
        缓存文本，因此序号在缓存被刷新前保持不变。纯数字也可能是目录/文件名（如 2025），
        序号没命中时按路径继续解析——不命中序号不代表一定是路径，所以这里要两种都试。"""
        sel = (raw or "").strip().strip("/")
        if not sel:
            return "", "缺少序号或路径（可先 /pan <链接> 查看目录）"
        m = _SEL_NUM_RE.match(sel)
        if not m:
            return sel, ""
        num = int(m.group(1))
        items = cached.get("items") or []
        for it in items:
            if it.get("num") == num:
                return str(it.get("path") or ""), ""
        if any(it.get("path") == sel for it in items):
            return sel, ""
        return "", f"目录中没有序号 {num}，请先 /pan look 查看目录后用序号下载"

    def _user_has_active_download(self, user_id: str) -> bool:
        """该用户是否有下载在途（含已受理但尚未登记下载的窗口，见 _switch_claims）。"""
        return user_id in self._active_downloads.values() or user_id in self._switch_claims

    def _user_download_lock(self, user_id: str) -> asyncio.Lock:
        """该用户的下载串行锁：同一用户的两个下载任务排队执行。

        转存目录与本地 bucket 都按用户划分，同一用户的两个任务并发跑会把彼此下载的
        文件算进本次结果、也会争抢同一个转存目录。字典做空闲清理，避免按用户数无限增长。"""
        lock = self._user_locks.get(user_id)
        if lock is None:
            if len(self._user_locks) >= _USER_LOCK_MAX_ENTRIES:
                for key in [k for k, v in self._user_locks.items() if not v.locked() and k != user_id]:
                    del self._user_locks[key]
            lock = asyncio.Lock()
            self._user_locks[user_id] = lock
        return lock

    # ---- LLM 工具受理 ----
    def _resolve_tool_link(self, event: AstrMessageEvent, link: str, pwd: str,
                           require_link: bool = False) -> tuple[str, str, str, str, dict]:
        """LLM 工具共用的链接受理：解析链接 → 取缓存 → 判能否切换链接。

        返回 `(surl, pwd, uid, 错误文案, 缓存快照)`；错误文案非空时调用方直接返回它。

        **不含黑名单判定**：各工具的黑名单门与各自的参数校验有固定先后（如
        pan_download_dir 要先拒绝黑名单用户、再报缺参数），抽进来会打乱这个顺序。

        require_link=True（pan_list）不接受缓存回退，必须显式给出链接。
        link 为空时把受理当刻的缓存快照带出去，后台任务按它比对而不是重读缓存：
        受理与执行之间用户可能已查看别的链接，重读会按新分享里的同名文件转存下载。"""
        surl = ""
        if link:
            surl, pwd = self._normalize_link(link, pwd)
            if not surl:
                return "", pwd, "", _MSG_BAD_LINK, {}
        uid = event.get_sender_id()
        cached = self._cache_get(uid)
        if require_link:
            # 目录树查询不接受缓存回退：没给链接就是用户漏传参数
            if not surl:
                return "", pwd, uid, _MSG_BAD_LINK, cached
        else:
            if not surl and not cached["surl"]:
                return "", pwd, uid, _MSG_NEED_LIST, cached
            if not surl:
                pwd = cached["pwd"]
        if surl:
            # 纯字典查询、零阻塞：留在工具内同步判一次，否则用户会先看到「已受理」、
            # 紧接着又收到「当前有下载任务进行中」（检查只在后台任务里做就会这样自相矛盾）
            blocked = self._check_switch_allowed(surl, uid)
            if blocked:
                return "", pwd, uid, blocked, cached
        return surl, pwd, uid, "", cached

    def _quota_error(self, uid: str) -> str:
        """检查用户当天配额；超限返回提示文案，未超限返回空串。"""
        if self._user_daily_limit <= 0 and self._user_daily_mb <= 0:
            return ""
        usage = _usage_get(uid)
        if self._user_daily_limit > 0 and usage["count"] >= self._user_daily_limit:
            return (f"今日下载次数已达上限（{self._user_daily_limit} 次），"
                    "请明天再试或联系管理员调整配额")
        if self._user_daily_mb > 0 and usage["bytes"] >= self._user_daily_mb * 1024 * 1024:
            return (f"今日下载流量已达上限（{self._user_daily_mb} MB），"
                    "请明天再试或联系管理员调整配额")
        return ""

    async def _begin_download(self, uid: str, dl_key: str, label: str = "") -> tuple[_DownloadGuard, bool]:
        """占住该用户的串行锁与全局下载通道，并登记去重键；返回 (守卫, 本次是否排队)。

        label 是 /pan status 显示的任务名；后台任务受理时已登记过同键状态时复用该条，
        保留原 started，让「已用时」从受理那一刻算起。
        锁与通道都要活到 worker 真正结束，所以释放交给 _DownloadGuard（见其类注释）；
        同一去重键已有在途任务时抛 _DuplicateDownloadError。"""
        if dl_key in self._active_downloads:
            raise _DuplicateDownloadError()
        quota_err = self._quota_error(uid)
        if quota_err:
            raise _QuotaExceededError(quota_err)
        self._active_downloads[dl_key] = uid
        self._download_controls[dl_key] = DownloadControl()
        lock = self._user_download_lock(uid)
        sem = _get_download_semaphore()
        queued = state.active_download_slots >= _MAX_CONCURRENT_DOWNLOADS
        state.active_download_slots += 1
        entry = self._download_status.get(dl_key)
        if entry is None:
            self._download_status[dl_key] = {
                "uid": uid,
                "label": label or "下载任务",
                "phase": "排队中",
                "started": time.monotonic(),
                "fname": "",
                "total": 0,
            }
        else:
            # 后台任务在受理时已登记过（保留 started，让「已用时」从受理算起）
            entry["uid"] = uid
            entry["phase"] = "排队中"
            if label:
                entry["label"] = label
        got_lock = got_sem = False
        try:
            await lock.acquire()
            got_lock = True
            await sem.acquire()
            got_sem = True
        except BaseException:
            # 排队期间被取消：worker 还没启动，这里必须立刻归还，否则计数与通道永久泄漏
            self._active_downloads.pop(dl_key, None)
            self._download_status.pop(dl_key, None)
            self._download_controls.pop(dl_key, None)
            state.active_download_slots -= 1
            if got_sem:
                sem.release()
            if got_lock:
                lock.release()
            raise
        _usage_add(uid, count=1)
        entry = self._download_status.get(dl_key)
        if entry is not None:
            entry["phase"] = "转存中"
        released = False

        def _release() -> None:
            nonlocal released
            if released:
                return  # 幂等：abandon 与 worker 结束回调都可能在取消路径上被触发
            released = True
            self._active_downloads.pop(dl_key, None)
            self._download_status.pop(dl_key, None)
            self._download_controls.pop(dl_key, None)
            _release_download_slot(sem)
            lock.release()

        return _DownloadGuard(_release), queued

    def _transfer_and_list(self, surl: str, pwd: str, user_id: str) -> dict:
        """线程安全的"切换分享链接"：API 直连列出分享目录树并更新该用户的缓存。
        列目录不转存、也不删暂存目录（下载改为按需精准转存单个文件/文件夹，
        下载完成后由 auto_delete_cloud 清理），多用户查看不同链接互不影响。"""
        with _share_switch_lock:
            result = list_share_content(surl, pwd)
            if "error" not in result:
                self._cache_put(user_id, surl, pwd, result.get("text", ""), result.get("items", []))
        return result

    def _ensure_transferred_sync(self, cloud_path: str, user_id: str, expected_surl: str = "") -> dict:
        """把选中的分享内容（单个文件/文件夹）按 fs_id 精准转存到该用户的暂存目录。
        只转存所需项，避免整包转存撑爆网盘空间（大分享整包动辄上 TB）。
        expected_surl: 调用方校验过的分享链接；用于发现「校验之后、使用之前」缓存被
        并发的查看其他链接覆盖的情况（缓存写入与下载启动之间存在 await）。
        返回 {"name": 转存后的文件/文件夹名, "is_dir": 是否为文件夹} 或 {"error": ...}。"""
        entry = self._cache_get(user_id)
        surl, pwd = entry["surl"], entry["pwd"]
        if not surl:
            return {"error": _MSG_NEED_LIST}
        if expected_surl and surl != expected_surl:
            # 缓存已经属于另一个分享：此时按 basename 兜底会命中另一个分享的同名文件，
            # 结果就是把别人分享的文件转存并发给用户。宁可报错让用户重来。
            logger.warning(f"[baidu_netdisk] ⚠️ 分享缓存已被覆盖({expected_surl} -> {surl})，放弃本次转存")
            return {"error": _MSG_LINK_SWITCHED}
        items = entry["items"] or []
        target = next((it for it in items if it.get("path") == cloud_path), None)
        if not target and items:
            # 路径没命中（树被截断/缓存过期）：重新拉取目录树再找。查询用的是入口读到的局部
            # surl，所以结果一定属于本次分享；但**不要回读缓存**——刷新期间并发的「查看其他
            # 链接」可能已把缓存换成另一个分享，回读会把那份分享里的同名项当成目标
            refreshed = _list_share_tree_api(surl, pwd)
            if "error" not in refreshed:
                refreshed_items = refreshed.get("items") or []
                current = self._cache_get(user_id)
                if expected_surl and current["surl"] != expected_surl:
                    logger.warning(f"[baidu_netdisk] ⚠️ 刷新目录期间分享缓存被覆盖"
                                   f"({expected_surl} -> {current['surl']})，放弃本次转存")
                    return {"error": _MSG_LINK_SWITCHED}
                if current["surl"] == surl:
                    # 只在缓存仍属于本次分享时写回，免得把用户刚查看的新链接覆盖回旧的
                    self._cache_put(user_id, surl, pwd, refreshed.get("text", ""), refreshed_items)
                items = refreshed_items
                target = next((it for it in items if it.get("path") == cloud_path), None)
        if not target:
            base = cloud_path.strip("/").split("/")[-1]
            target = next((it for it in items if it.get("name") == base), None)
        if not target:
            return {"error": f"分享中找不到「{cloud_path}」，请先 /pan <链接> 查看目录"}
        r = _transfer_via_api(surl, pwd, self._cloud_dir_for(user_id),
                              fs_ids=[target["fs_id"]])
        if "error" in r:
            return r
        return {"name": target["name"], "is_dir": bool(target.get("is_dir"))}

    def _check_switch_allowed(self, surl: str, user_id: str) -> str:
        """切换到新链接前检查该用户是否有下载正在进行（避免缓存被覆盖导致路径串台）。"""
        if surl and self._cache_get(user_id)["surl"] != surl \
                and self._user_has_active_download(user_id):
            return "⏳ 当前有下载任务进行中，请稍后再查看其他链接"
        return ""

    @staticmethod
    def _normalize_link(link: str, pwd: str) -> tuple:
        """把用户输入规范化为 (surl, pwd)。支持：
        完整链接(含?pwd=)、链接+空格提取码、整段中文分享文案（"链接:xxx 提取码:xxx"）、
        裸surl、裸surl + 提取码(空格分隔或"提取码:"前缀)。文本中显式标注的提取码优先。"""
        text = (link or "").strip()
        surl, text_pwd = parse_share_link(text)
        if not text_pwd:
            # 链接/裸surl 之后空格分隔的纯提取码（如 "链接 052x"）
            seg = text.split(None, 1)
            rest = seg[1].strip() if len(seg) > 1 else ""
            if rest:
                first = rest.split()[0]
                if re.fullmatch(r'[A-Za-z0-9]{4,6}', first):
                    text_pwd = first
        if surl:
            return surl, (text_pwd or pwd)
        # 没有可识别的链接：按裸 surl 处理（取第一段，去掉查询串）
        seg = text.split(None, 1)
        first = seg[0] if seg else ""
        if "?" in first:  # 裸 surl 带查询串，如 1abc?pwd=052x
            first = first.split("?", 1)[0]
        if re.fullmatch(r'[A-Za-z0-9_-]{4,}', first):
            return first, (text_pwd or pwd)
        return "", (text_pwd or pwd)

    @staticmethod
    async def _interruptible_sleep(fut: asyncio.Future, seconds: int) -> None:
        """分段休眠，长间隔下也能及时感知下载完成。"""
        for _ in range(max(1, int(seconds))):
            if fut.done():
                return
            await asyncio.sleep(1)

    async def _notify_user(self, event: AstrMessageEvent, text: str) -> bool:
        """把后台任务的结果发给用户；失败时重试一次并落盘 + 记日志。

        AI 工具早已返回「已受理」，此后用户能否拿到文件/结果全看这一次发送：失败就静默
        丢弃的话，用户既拿不到文件也拿不到失败原因。重试之外再落盘一份，用户下次交互补发。"""
        for attempt in (1, 2):
            try:
                await event.send(event.plain_result(text))
                return True
            except Exception as e:
                if attempt == 2:
                    logger.error(f"[baidu_netdisk] ❌ 后台结果发送失败（用户可能收不到）: {text}")
                    logger.error(f"[baidu_netdisk] ❌ 发送异常: {e}")
                    try:
                        _notice_queue(event.get_sender_id(), text)
                    except Exception as queue_exc:
                        # 落盘失败不能反过来把投递流程打挂：日志里已经留了结果文本
                        logger.error(f"[baidu_netdisk] ❌ 记录待补发结果失败: {queue_exc}")
                else:
                    await asyncio.sleep(2)
        return False

    async def _deliver_download_result(self, event: AstrMessageEvent, dl: dict,
                                       share_url: str, label: str) -> None:
        """把下载好的文件/文件夹发给用户；AI 工具任务与「命令被中断」的补发共用。"""
        if dl.get("is_dir"):
            # notify=False：这里是唯一一次发送，_send_folder 内部再发一次就是重复
            text = await self._send_folder(event, dl, share_url, label=label, notify=False)
            await self._notify_user(event, text)
        else:
            result = await self._send_file(event, dl, share_url)
            if result == _SEND_OK:
                self._remove_local_after_send(dl)
                await self._notify_user(event, f"✅ 「{label}」下载并发送完成")
            elif result == _SEND_TIMEOUT:
                # 超时只说明框架不再等这次调用：_send_file 已回过「还在上传」的说明，
                # 这里再报失败就是自相矛盾（文件通常随后就到）
                logger.info(f"[baidu_netdisk] ⏳ 「{label}」上传超时，按仍在送达处理")
            else:
                await self._notify_user(
                    event, f"📁 「{label}」已下载完成但发送失败（可用 /pan send 重新发送）")

    def _schedule_interrupt_delivery(self, event: AstrMessageEvent, guard: "_DownloadGuard",
                                     consumed: dict, share_url: str, label: str) -> None:
        """「命令被中断」的补发入口（定时器回调，不是协程）：确认命令没接手才建补发任务。

        future 完成时兜底回调可能比命令协程先被调度，那一刻命令还活着；所以先等一拍
        （见调用处），到这里命令要么已经置位、要么已经被取消。"""
        if consumed.get("by_command"):
            return
        self._spawn_background_job(
            self._deliver_after_interrupt(event, guard, share_url, label))

    async def _deliver_after_interrupt(self, event: AstrMessageEvent, guard: "_DownloadGuard",
                                       share_url: str, label: str) -> None:
        """命令被中断后补发下载结果（是否该补发已由 _schedule_interrupt_delivery 判定）。

        结果取自 guard 而不是 future：future 可能已被调用方的取消连带取消。worker 还在跑时
        就等着——它自身受下载超时约束，不会永远不结束。"""
        while guard.outcome() is None:
            await asyncio.sleep(_INTERRUPT_POLL_SECONDS)
        ok, payload = guard.outcome()
        if not ok:
            await self._notify_user(event, f"❌ 下载任务异常: {payload}")
            return
        if not isinstance(payload, dict):
            await self._notify_user(event, "❌ 下载任务异常：结果格式不正确")
            return
        if "error" in payload:
            await self._notify_user(event, f"❌ {payload['error']}")
            return
        await self._deliver_download_result(event, payload, share_url, label)

    def _spawn_background_job(self, coro: Coroutine[object, object, None], dl_key: str = "",
                              claim_uid: str = "", label: str = "") -> None:
        """把耗时的转存/下载/发送丢进独立任务执行，并持有引用避免被 GC。

        LLM 工具的调用栈受框架 tool_call_timeout（默认 120 秒）约束，而一次转存加下载
        动辄几分钟到几小时：留在工具调用栈上必然被 wait_for 掐断，掐断时下载线程还在跑。
        独立任务不会被工具的取消连带取消，结果由任务自己直接发给用户。
        dl_key: 非空时登记「待执行」并在任务结束时注销——新建任务要等事件循环下一次调度才
        会跑到 _begin_download，同一轮对话里的第二次工具调用必须能立刻看到它，否则会重复受理。
        claim_uid: 非空时在任务生命周期内占住该用户的「切链窗口」：受理之后、下载登记之前
        用户若查看了别的链接，缓存就被换掉，任务只能报错（先是「已受理」再是「链接已切换」）。
        label: /pan status 显示的任务名（文件夹路径或「全部文件」），受理即登记。"""
        if dl_key:
            self._pending_jobs.add(dl_key)
            if claim_uid:
                # 受理即登记，避免「已开始」之后、_begin_download 之前的窗口里 /pan status 查不到
                self._download_status[dl_key] = {
                    "uid": claim_uid,
                    "label": label or "处理中",
                    "phase": "处理中",
                    "started": time.monotonic(),
                    "fname": "",
                    "total": 0,
                }
        if claim_uid:
            self._switch_claims.add(claim_uid)
        try:
            task = asyncio.create_task(coro)
        except BaseException:
            # 任务没建起来就注销，否则这些键会永远占着，之后同样的请求全被当成「正在下载中」
            if dl_key:
                self._pending_jobs.discard(dl_key)
                self._download_status.pop(dl_key, None)
            if claim_uid:
                self._switch_claims.discard(claim_uid)
            raise
        self._background_tasks.add(task)

        def _on_done(t: asyncio.Task) -> None:
            self._background_tasks.discard(t)
            if dl_key:
                self._pending_jobs.discard(dl_key)
                self._download_status.pop(dl_key, None)
            if claim_uid:
                self._switch_claims.discard(claim_uid)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    logger.error(f"[baidu_netdisk] ❌ 后台任务异常: {exc}")

        task.add_done_callback(_on_done)

    async def _watch_download_progress(self, event: AstrMessageEvent, dl_future: asyncio.Future,
                                       prog_q: "queue.Queue", dl_key: str) -> None:
        """后台任务里转发下载进度与错误消息，直到下载任务结束。

        只有开启「下载时显示进度和速度」时才往会话发文本；无论是否开启都更新
        _download_status，保证默认配置下 /pan status 也能按本地文件大小算百分比。"""
        file_info = None
        # 下载线程刚启动时可能还没把 _info（文件名/大小）放进队列：先等 1 秒再进循环，
        # 否则要等一个上报间隔（默认 30 秒）才拿到，/pan status 的百分比会空半天
        await self._interruptible_sleep(dl_future, 1)
        while not dl_future.done():
            file_info, text = _next_progress(prog_q, file_info)
            if file_info:
                self._note_download_progress(dl_key, file_info)
            if text is not None and self._progress_enabled:
                await event.send(event.plain_result(text))
            if file_info and not dl_future.done():
                fname, total = file_info[0], file_info[1]
                current = _get_local_file_size(fname)
                if current > 0 and total > 0 and self._progress_enabled:
                    pct = min(current / total * 100, 99.9)
                    await event.send(event.plain_result(f"⏬ 下载中: {pct:.1f}%"))
            await self._interruptible_sleep(dl_future, self._progress_interval)

    def _set_download_phase(self, dl_key: str, phase: str) -> None:
        """更新 /pan status 显示的阶段；任务已被回收时静默忽略。"""
        entry = self._download_status.get(dl_key)
        if entry is not None:
            entry["phase"] = phase

    @staticmethod
    def _format_duration(seconds: float) -> str:
        total = max(0, int(seconds))
        if total >= 3600:
            return f"{total // 3600}h{total % 3600 // 60}m"
        if total >= 60:
            return f"{total // 60}m{total % 60}s"
        return f"{total}s"

    @staticmethod
    def _local_dir_size(path: str) -> int:
        """统计目录下已下载的字节数（文件夹下载的进度用）。"""
        if not path or not os.path.isdir(path):
            return 0
        total = 0
        for cur, _dirs, names in os.walk(path):
            for name in names:
                if name.endswith(".BaiduPCS-Go-downloading"):
                    continue  # 下载中的临时文件不计入，避免进度虚高
                try:
                    total += os.path.getsize(os.path.join(cur, name))
                except OSError:
                    continue
        return total

    def _download_entry_progress(self, info: dict) -> tuple[int, int, float]:
        """返回 (已下载字节, 总字节, 速度字节/秒)：单文件按文件大小，文件夹按目录累计。

        速度用两次采样的差值估算（每次状态查询/页面轮询各采一次），不使用阻塞式测速。"""
        total = int(info.get("total") or 0)
        local = str(info.get("local") or "")
        fname = str(info.get("fname") or "")
        dir_path = str(info.get("dir") or "")
        current = 0
        if local and os.path.isfile(local):
            try:
                current = os.path.getsize(local)
            except OSError:
                current = 0
        elif dir_path:
            base = int(info.get("dir_base") or 0)
            current = max(0, self._local_dir_size(dir_path) - base)
        elif fname:
            current = _get_local_file_size(fname)
        now = time.monotonic()
        speed = float(info.get("last_speed") or 0.0)
        sample = info.get("progress_sample")
        if (isinstance(sample, tuple) and len(sample) == 2 and now - float(sample[0]) >= 1.0
                and current >= int(sample[1])):
            delta = current - int(sample[1])
            if delta > 0:
                speed = delta / (now - float(sample[0]))
                info["last_speed"] = speed
            # 这一轮没有增长时保留上一次速度，避免界面在「速度 / 测速中」之间来回闪
            info["progress_sample"] = (now, current)
        elif not isinstance(sample, tuple):
            info["progress_sample"] = (now, current)
        return current, total, speed

    def _note_download_progress(self, dl_key: str, file_info: tuple) -> None:
        """记录下载文件名 / 目录与总大小，供状态查询实时按本地文件大小算百分比。

        文件夹没有单文件大小：file_info 带本地目录与基线体积，用目录增长量估算。"""
        entry = self._download_status.get(dl_key)
        if entry is None or not file_info:
            return
        entry["fname"] = file_info[0]
        entry["total"] = file_info[1]
        if len(file_info) >= 4:
            entry["dir"] = file_info[2]
            entry["dir_base"] = file_info[3]
        if len(file_info) >= 5:
            entry["local"] = file_info[4]

    def _render_download_status(self, uid: str = "", show_all: bool = False) -> str:
        """拼出下载状态文本（show_all=True 时为全部用户，仅管理员命令/工具调用）。"""
        if show_all:
            items = sorted(self._download_status.items(),
                           key=lambda kv: kv[1].get("started", 0.0))
        else:
            items = sorted(
                ((k, v) for k, v in self._download_status.items() if v.get("uid") == uid),
                key=lambda kv: kv[1].get("started", 0.0),
            )
        if not items:
            if show_all:
                return "📭 当前没有任何进行中的下载或转存任务。"
            return "📭 当前没有进行中的下载或转存任务。\n💡 发起后可随时用 /pan status 查看进度；单文件有百分比，文件夹只显示阶段与耗时。"
        lines = [f"📥 进行中的任务（{len(items)} 个）："]
        for idx, (_key, info) in enumerate(items, 1):
            elapsed = max(0, int(time.monotonic() - float(info.get("started") or 0.0)))
            if elapsed >= 3600:
                used = f"{elapsed // 3600}h{elapsed % 3600 // 60}m"
            elif elapsed >= 60:
                used = f"{elapsed // 60}m{elapsed % 60}s"
            else:
                used = f"{elapsed}s"
            label = info.get("label") or "下载任务"
            if show_all:
                label = f"[{info.get('uid') or '?'}] {label}"
            seg = [f"{idx}. {label}",
                   f"{info.get('phase') or '下载中'}", f"已用时 {used}"]
            if info.get("phase") in ("下载中", "已暂停"):
                current, total, speed = self._download_entry_progress(info)
                if total > 0 and current > 0:
                    pct = min(current / total * 100, 100.0)
                    speed_txt = f" · {_format_size(str(speed))}/s" if speed > 0 else ""
                    eta_txt = ""
                    if speed > 0 and current < total:
                        eta_txt = f" · 剩余 {self._format_duration((total - current) / speed)}"
                    seg.append(f"{pct:.1f}%（{_format_size(str(current))} / {_format_size(str(total))}{speed_txt}{eta_txt}）")
                elif current > 0:
                    seg.append(f"已下载 {_format_size(str(current))}")
                else:
                    seg.append("正在获取文件大小…")
            elif info.get("dir"):
                seg.append(f"已下载 {_format_size(str(self._local_dir_size(str(info['dir']))))}")
            lines.append(" · ".join(seg))
        lines.append("💡 百分比按本地文件大小 / 云端文件大小估算；文件夹按目录增长量估算，速度是两次采样的平均值。")
        return "\n".join(lines)

    # ---- AI 挑选（/pan pick） ----

    async def _get_ai_provider(self) -> object | None:
        """取当前会话的对话模型：新版异步取法优先，旧版同步取法回退（见 agent-docs/llm.md）。"""
        getter = getattr(self.context, "get_using_provider_async", None)
        if callable(getter):
            return await getter()
        getter = getattr(self.context, "get_using_provider", None)
        return getter() if callable(getter) else None

    async def _resolve_ai_provider(self) -> object | None:
        """按配置项 ai_provider_id 取模型；未配置或找不到时回退当前会话模型。"""
        provider_id = str(cfg_get(self.config, "ai_provider_id", "") or "").strip()
        if provider_id:
            get_all = getattr(self.context, "get_all_providers", None)
            for provider in (get_all() if callable(get_all) else []) or []:
                cfg = getattr(provider, "provider_config", None)
                cfg = cfg if isinstance(cfg, dict) else {}
                if str(cfg.get("id", "")) == provider_id:
                    return provider
            logger.warning(f"[baidu_netdisk] ⚠️ 找不到配置的模型 {provider_id}，改用当前会话模型")
        return await self._get_ai_provider()

    @staticmethod
    def _parse_pick_nums(text: str, valid: set[int]) -> list[int] | None:
        """从模型输出里解析编号数组；无法解析返回 None，空数组返回 []。

        容忍 ```json 围栏与前后解释文字，但只接受编号数组（或 {"nums": [...]}），
        不在候选范围内的编号直接丢弃。"""
        raw = (text or "").strip()
        if raw.startswith("```"):
            raw = raw.strip("`").strip()
            if raw[:4].lower() == "json":
                raw = raw[4:].strip()
        payload: object = None
        try:
            payload = _json.loads(raw)
        except ValueError:
            start, end = raw.find("["), raw.rfind("]")
            if start < 0 or end <= start:
                return None
            try:
                payload = _json.loads(raw[start:end + 1])
            except ValueError:
                return None
        if isinstance(payload, dict):
            payload = payload.get("nums") or payload.get("items")
        if not isinstance(payload, list):
            return None
        nums: list[int] = []
        for value in payload:
            if isinstance(value, bool):
                continue
            if isinstance(value, int) or (isinstance(value, str) and value.strip().isdigit()):
                num = int(value)
                if num in valid and num not in nums:
                    nums.append(num)
        return nums

    async def _pick_with_ai(self, uid: str, query: str) -> tuple[list[int], str]:
        """让模型按描述从当前目录树里挑编号，返回 (编号列表, 错误文案)。

        独立问答：contexts=[] 不写入用户聊天历史；失败一律显式返回错误，不静默当成空结果。"""
        cached_before = self._cache_get(uid)
        items = [it for it in (cached_before.get("items") or [])
                 if int(it.get("num") or 0) > 0][:_PICK_CATALOG_LIMIT]
        if not items:
            if cached_before.get("surl"):
                return [], "当前目录没有可挑选的项；请重新 /pan <链接> 查看目录"
            return [], "请先使用 /pan <链接> [密码] 查看目录，再用 /pan pick 挑选"
        provider = await self._resolve_ai_provider()
        text_chat = getattr(provider, "text_chat", None) if provider is not None else None
        if not callable(text_chat):
            return [], ("❌ 当前没有可用的大模型：请先在 AstrBot 配置对话模型，"
                        "或在插件配置「AI 挑选使用的模型」中指定")
        catalog = "\n".join(
            f"{it['num']}. {it['path']}" + (
                "（文件夹）" if it.get("is_dir") else f"（{_format_size(str(it.get('size') or 0))}）")
            for it in items
        )
        prompt = (f"用户需求：{query}\n\n可选项目（编号. 路径（类型/大小））：\n{catalog}\n\n"
                  f"只返回要下载的编号 JSON 数组，例如 [3, 7]；没有匹配项返回 []；最多 {_PICK_MAX_ITEMS} 项。")
        timeout = _config_int(self.config, "ai_timeout_seconds", _PICK_TIMEOUT_SECONDS, minimum=5)
        try:
            response = await asyncio.wait_for(
                text_chat(prompt=prompt,
                          system_prompt="你是百度网盘目录挑选器。只输出 JSON 编号数组，不要 Markdown、不要解释；只能使用给定编号。",
                          contexts=[]),
                timeout=float(timeout),
            )
        except asyncio.TimeoutError:
            logger.error(f"[baidu_netdisk] ❌ AI 挑选超时（>{timeout}s）")
            return [], f"❌ AI 挑选超时（超过 {timeout} 秒），请稍后重试"
        except Exception as e:
            logger.error(f"[baidu_netdisk] ❌ AI 挑选失败: {e}")
            return [], f"❌ AI 挑选失败：{e}"
        if self._cache_get(uid).get("surl", "") != cached_before.get("surl", ""):
            # 模型调用期间用户查看了别的链接：编号对应的目录已经变了，按旧编号下载会拿错项
            return [], "目录已切换，请重新 /pan <链接> 查看后再挑选"
        text = str(getattr(response, "completion_text", "") or "")
        nums = self._parse_pick_nums(text, {int(it["num"]) for it in items})
        if nums is None:
            logger.warning(f"[baidu_netdisk] ⚠️ AI 挑选返回无法解析: {text[:200]}")
            return [], "❌ 模型返回的内容无法识别，请换个说法或稍后重试"
        if not nums:
            return [], f"没有找到与「{query}」匹配的项目；可先用 /pan look 看一眼目录"
        return nums[:_PICK_MAX_ITEMS], ""

    def _spawn_picked_downloads(self, event: AstrMessageEvent, uid: str,
                                nums: list[int]) -> tuple[list[str], int]:
        """把挑选出的编号转成后台下载任务；返回 (已受理的路径, 因已在下载而跳过的数量)。"""
        cached = self._cache_get(uid)
        accepted: list[str] = []
        skipped = 0
        for num in nums:
            path, sel_err = self._resolve_tree_selection(cached, str(num))
            if sel_err or not path:
                continue
            dl_key = f"tool:pan_pick:{uid}:{cached['surl']}:{path}"
            if dl_key in self._active_downloads or dl_key in self._pending_jobs:
                skipped += 1
                continue
            self._spawn_background_job(self._job_download_and_send(
                event, uid, dl_key, path, "", cached["pwd"], cached["surl"]), dl_key, uid, path)
            accepted.append(path)
        return accepted, skipped

    def _local_files_for_user(self, uid: str, admin: bool, limit: int = 20,
                              include_partial: bool = False) -> list[dict]:
        """本地最近下载文件：普通用户只看到自己 bucket 下的，管理员看全部。"""
        bucket = "" if admin else _user_bucket(uid)
        files = _recent_files(state.download_dir or "", limit, bucket=bucket)
        if not include_partial:
            files = [f for f in files if not f.get("partial")]  # 重发只允许完整文件
        if not admin and bucket:
            # 双保险：即使目录结构异常，也只保留落在自己 bucket 里的文件
            files = [f for f in files if _path_in_bucket(os.path.dirname(f["path"]), bucket)]
        return files

    def _resume_candidates(self, uid: str, admin: bool, limit: int = 20) -> list[dict]:
        """未完成的本地文件（实际大小小于下载前登记的云端大小）。"""
        out = []
        for item in self._local_files_for_user(uid, admin, limit, include_partial=True):
            meta = _expected_lookup(str(item.get("path") or ""))
            expected = int(meta.get("expected") or 0)
            if expected > 0 and int(item.get("size") or 0) < expected * 0.995:
                out.append({"file": item, "meta": meta})
        return out

    def _render_resume_list(self, items: list[dict], admin: bool) -> str:
        if not items:
            return "📭 没有检测到未完成的下载。"
        lines = ["📥 未完成的下载（用 /pan resume <序号> 继续）："]
        for idx, entry in enumerate(items, 1):
            item = entry["file"]
            meta = entry.get("meta") or {}
            expected = int(meta.get("expected") or 0)
            lines.append(f"{idx}. {item['name']}  （{_format_size(str(item.get('size') or 0))}"
                         f" / {_format_size(str(expected))}）")
        return "\n".join(lines)

    def _render_local_files(self, files: list[dict], admin: bool) -> str:
        if not files:
            return "📭 本地还没有可重发的文件。"
        lines = ["📂 最近下载（用 /pan send <序号> 直接重新发送）："]
        for idx, item in enumerate(files, 1):
            when = time.strftime("%m-%d %H:%M", time.localtime(float(item.get("mtime") or 0)))
            lines.append(f"{idx}. {item['name']}  （{_format_size(str(item.get('size') or 0))} · {when}）")
        if admin:
            lines.append("💡 你是管理员，列表包含所有用户的文件。")
        return "\n".join(lines)

    def _get_send_list_recall_seconds(self) -> int:
        """`/pan send` 列表消息发出后多少秒自动撤回（0 = 不撤回）。"""
        return _config_int(self.config, "send_list_recall_seconds",
                           _SEND_LIST_RECALL_DEFAULT, minimum=0)

    async def _send_tracked_text(self, event: AstrMessageEvent, text: str) -> str:
        """发一条纯文本并尽量拿到它的消息 id；拿不到返回空串（这次不撤回）。

        走协议端原始接口是为了拿到 message_id——event.send 不返回它，没有 id 就撤不回。
        接口不可用或调用失败时退回通用发送：拿不到 id 只是撤回不生效，列表本身不能丢
        （协议端偶尔发出去了却报错，此时会多出一条同样的列表，比用户拿不到列表好）。
        """
        call_action = _event_call_action(event)
        if callable(call_action):
            payload = [{"type": "text", "data": {"text": text}}]
            group_id = str(event.get_group_id() or "")
            user_id = str(event.get_sender_id() or "")
            try:
                if group_id.isdigit():
                    resp = await asyncio.wait_for(
                        call_action("send_group_msg", group_id=int(group_id), message=payload),
                        timeout=_RECALL_TIMEOUT)
                elif user_id.isdigit():
                    resp = await asyncio.wait_for(
                        call_action("send_private_msg", user_id=int(user_id), message=payload),
                        timeout=_RECALL_TIMEOUT)
                else:
                    raise ValueError("缺少可用的会话 ID")
                return _message_id_from(resp)
            except Exception as e:
                logger.warning(f"[baidu_netdisk] ⚠️ 直接发送失败，改用通用发送（本次不撤回）: {e}")
        await event.send(MessageChain(chain=[Plain(text)]))
        return ""

    async def _delete_message(self, call_action: Callable[..., Awaitable[object]],
                              message_id: str) -> None:
        """撤回自己发出的一条消息；失败只记日志（可能已被手动撤回、或已超过平台撤回时限）。"""
        try:
            await asyncio.wait_for(call_action("delete_msg", message_id=int(message_id)),
                                   timeout=_RECALL_TIMEOUT)
        except Exception as e:
            logger.warning(f"[baidu_netdisk] ⚠️ 撤回消息失败（消息 {message_id}）: {e}")

    def _arm_send_list_recall(self, event: AstrMessageEvent, message_id: str) -> None:
        """记下刚发出的列表消息，到点自动撤回（0 秒 = 不撤回）。

        列表里是全部文件名，用户选完序号就没用了，留在群里只是刷屏。QQ 里非群主/管理员的
        机器人只能撤回自己 2 分钟内的消息，默认值因此小于 120 秒（见 _SEND_LIST_RECALL_DEFAULT）。"""
        key = event.unified_msg_origin
        self._forget_send_list(key)  # 上一份列表还没到点：先收掉，避免两个定时器抢同一条
        if not message_id:
            if not self._recall_unavailable_logged and self._get_send_list_recall_seconds() > 0:
                self._recall_unavailable_logged = True
                logger.warning("[baidu_netdisk] ⚠️ 认不出 /pan send 列表的消息 ID"
                               "（协议端不提供撤回能力），列表不会自动撤回")
            return
        delay = self._get_send_list_recall_seconds()
        if delay <= 0:
            return
        call_action = _event_call_action(event)
        if not callable(call_action):
            return
        self._send_list_msgs[key] = message_id
        task = asyncio.create_task(self._send_list_recall_later(call_action, key, message_id, delay))

        def _forget(t: asyncio.Task) -> None:
            # 只清自己这一条：后面又发了一份列表时，新定时器不能被旧任务的收尾顺手删掉
            if self._send_list_timers.get(key) is t:
                self._send_list_timers.pop(key, None)

        self._send_list_timers[key] = task
        task.add_done_callback(_forget)

    async def _send_list_recall_later(self, call_action: Callable[..., Awaitable[object]],
                                      key: str, message_id: str, delay: int) -> None:
        """到点撤回列表（后台跑，不占着命令）。"""
        try:
            await asyncio.sleep(delay)
            await self._delete_message(call_action, message_id)
        except asyncio.CancelledError:
            raise
        finally:
            if self._send_list_msgs.get(key) == message_id:
                self._send_list_msgs.pop(key, None)

    def _forget_send_list(self, key: str) -> None:
        """丢掉该会话上一次列表的定时撤回（不动已经发出去的消息）。"""
        task = self._send_list_timers.pop(key, None)
        if task is not None:
            task.cancel()
        self._send_list_msgs.pop(key, None)

    def _recall_send_list(self, event: AstrMessageEvent) -> None:
        """用户已经用序号选了文件：立刻撤回上一次的列表（后台删，不堵住发送）。"""
        key = event.unified_msg_origin
        message_id = self._send_list_msgs.pop(key, "")
        task = self._send_list_timers.pop(key, None)
        if task is not None:
            task.cancel()
        call_action = _event_call_action(event)
        if message_id and callable(call_action):
            self._spawn_background_job(self._delete_message(call_action, message_id))

    async def _send_local_dispatch(self, event: AstrMessageEvent, parts: list[str],
                                   uid: str) -> AsyncGenerator[MessageEventResult, None]:
        """本地文件重发：不带序号列出最近下载，带序号直接发送（不重新转存/下载）。"""
        admin = self._is_plugin_admin(event)
        files = self._local_files_for_user(uid, admin)
        if len(parts) < 2:
            text = self._render_local_files(files, admin)
            self._arm_send_list_recall(event, await self._send_tracked_text(event, text))
            return
        raw = parts[1].strip()
        if not raw.isdigit():
            yield event.plain_result("用法: /pan send [序号]；不带序号先查看本地最近下载的文件")
            return
        index = int(raw)
        if index < 1 or index > len(files):
            yield event.plain_result(f"❌ 序号超出范围（当前列表 {len(files)} 项），发送 /pan send 查看最新列表")
            return
        target = files[index - 1]
        path = str(target.get("path") or "")
        if not _is_inside_download_dir(path) or not os.path.isfile(path):
            yield event.plain_result("❌ 文件已不存在或不在下载目录内，无法重发")
            return
        dl = {"path": path, "name": str(target.get("name") or ""), "size": int(target.get("size") or 0)}
        self._recall_send_list(event)  # 序号已经用上，列表没用了
        yield event.plain_result(f"⏳ 正在重新发送：{dl['name']} ...")
        result = await self._send_file(event, dl, "")
        if result == _SEND_OK:
            yield event.plain_result(f"✅ 已重新发送：{dl['name']}")
        elif result == _SEND_FAILED:
            # 不贴本地绝对路径：群里的其他人不需要知道服务器装在哪，文件名足够定位
            yield event.plain_result(f"📁 发送未成功，文件仍在本地：{dl['name']}（可用 /pan send 重新发送）")
        # 超时（_SEND_TIMEOUT）不额外发消息：_send_file 已经回过「还在上传、稍后送达」的说明，
        # 再补一句「未发送成功」会让用户重发，同一份大文件又要传一遍

    def _is_plugin_admin(self, event: AstrMessageEvent) -> bool:
        """机器人管理员，或配置在「插件管理员」里的用户。

        插件管理员只放宽本插件的管理类命令（/pan login、/pan pcs），不改变 AstrBot 的权限体系。"""
        if event.is_admin():
            return True
        return event.get_sender_id() in self._plugin_admins

    def _is_blacklisted(self, event: AstrMessageEvent) -> bool:
        """黑名单优先；白名单非空时只允许名单内用户（插件管理员不受白名单限制）。"""
        sid = str(event.get_sender_id() or "")
        if not sid:
            return False
        if sid in self._blacklist:
            return True
        if self._whitelist and sid not in self._whitelist:
            return not self._is_plugin_admin(event)
        return False

    def _get_max_mb(self) -> int:
        # 0 = 不限制（与 _conf_schema.json 的默认值一致）。official 模式原生硬限 200MB；
        # 但打开闪传兜底后大文件可以改走 QQ 闪传，此时不再按 200MB 拦截下载
        cap = _config_int(self.config, "max_file_size", 0, minimum=0)
        if self._get_send_mode() == "official" and not getattr(self, "_flash_enabled", False):
            cap = min(cap, FLASH_TASK_LIMIT_MB) if cap > 0 else FLASH_TASK_LIMIT_MB
        return cap

    def _get_send_mode(self) -> str:
        return str(cfg_get(self.config, "send_mode", "onebot")).strip().lower()

    def _allow_insecure_tls(self) -> bool:
        """是否允许工具下载时在证书校验失败后退回不校验模式（默认关，见配置项 allow_insecure_tls）。"""
        return _config_bool(self.config, "allow_insecure_tls", False)

    async def _ensure_bpcs_ready(self) -> str:
        """确保 BaiduPCS-Go 可用：缺失时自动下载，成功返回空串、失败返回给用户看的文案。

        下载来源固定（GitHub 官方 release + 已知加速镜像），失败后进入冷却期，
        因此普通用户触发也只会下载一次、不会反复拉取。调用方应在调用前先 yield 进度提示。"""
        if _ensure_bpcs_exe():
            return ""
        if await asyncio.to_thread(_auto_download_bpcs, self._allow_insecure_tls()):
            return ""
        return (f"❌ {_BPCS_EXE_NAME} 自动下载失败：{state.auto_dl_last_error or '未知原因'}。\n"
                "💡 稍后重试即可；管理员也可执行 /pan pcs 立即重试，或 /pan pcs <加速镜像地址> 换源下载。")

    def _login_state_text(self, show_account: bool) -> str:
        """登录状态文案；show_account=False 时只说已/未登录，不暴露账号标识。"""
        if not _ensure_bpcs_exe():
            return f"{_BPCS_EXE_NAME} 未安装或不可用；首次登录 / 下载时会自动安装"
        if not _init_bpcs():
            return "百度网盘当前未登录；管理员可用 /pan login qr 扫码登录"
        if not show_account:
            return "百度网盘已登录"
        user = _first_bpcs_user(_load_bpcs_config(quiet=True) or {})
        uid = str(user.get("uid") or "")
        name = str(user.get("name") or "")
        return f"百度网盘已登录（uid={uid or '未知'}，账号名={name or '未知'}）"

    async def _job_login_flow(self, event: AstrMessageEvent, parts: list[str]) -> None:
        """后台执行登录流程（扫码等可能持续较久），把流程消息直接发给用户。"""
        try:
            async for result in self._login_dispatch(event, parts):
                await event.send(result)
        except Exception as e:
            logger.error(f"[baidu_netdisk] ❌ 登录流程异常: {e}")
            await self._notify_user(event, f"❌ 登录流程异常: {e}")

    async def _job_bpcs_update(self, event: AstrMessageEvent) -> None:
        """后台安装/更新 BaiduPCS-Go（/pan pcs 与 AI 工具共用）。"""
        state.auto_dl_failed = False  # 手动更新即重试，清掉自动下载失败冷却
        await self._notify_user(event, "⏳ 正在下载/更新 BaiduPCS-Go...")
        result = await asyncio.to_thread(_download_github_exe, None, 3, True,
                                         self._allow_insecure_tls())
        if "ok" in result:
            via = f"（via 加速镜像 {result['via']}）" if result.get("via") else ""
            await self._notify_user(event, f"✅ BaiduPCS-Go 下载成功{via}！" + _digest_note(result))
        else:
            await self._notify_user(event, f"❌ BaiduPCS-Go 下载失败: {result.get('error', '未知错误')}")

    def _remove_local_after_send(self, dl: dict) -> None:
        """发送成功后按配置删除本地单文件副本（文件夹不处理，避免破坏打包/清单）。"""
        if not getattr(self, "_cleanup_after_send", False) or dl.get("is_dir"):
            return
        path = str(dl.get("path") or "")
        if not path:
            return
        try:
            os.remove(path)
            logger.info(f"[baidu_netdisk] 已按配置删除本地文件: {path}")
        except OSError as e:
            logger.warning(f"[baidu_netdisk] ⚠️ 删除本地文件失败 {path}: {e}")

    def _cleanup_view_temp_dirs(self) -> int:
        """扫描转存目录下残留的 view-* 临时目录并删除（历史版本每次下载都会新建一个）。"""
        base = str(state.cloud_save_dir or "").rstrip("/")
        if not base:
            return 0
        top = list_my_disk(base)
        if "error" in top:
            logger.warning(f"[baidu_netdisk] ⚠️ 扫描临时目录失败: {top['error']}")
            return 0
        candidates: list[str] = []
        for item in top.get("items") or []:
            if not item.get("is_dir"):
                continue
            name = str(item.get("name") or "")
            if name.startswith("view-"):
                candidates.append(str(item.get("path") or ""))
                continue
            sub = list_my_disk(str(item.get("path") or ""))
            if "error" in sub:
                continue
            for child in sub.get("items") or []:
                if child.get("is_dir") and str(child.get("name") or "").startswith("view-"):
                    candidates.append(str(child.get("path") or ""))
        removed = 0
        for path in [p for p in candidates if p]:
            result = delete_cloud_items([path])
            if "error" not in result:
                removed += 1
            else:
                logger.warning(f"[baidu_netdisk] ⚠️ 删除临时目录失败 {path}: {result['error']}")
        if removed:
            logger.info(f"[baidu_netdisk] 已清理 {removed} 个 view-* 临时目录")
        return removed

    def _cleanup_cloud(self, days: int = 0) -> int:
        """删除插件登记过的网盘转存/临时目录；days>0 时只删超过这么多天的。"""
        dirs = _cloud_dirs_load()
        now = time.time()
        removed = 0
        for path, ts in list(dirs.items()):
            if days > 0 and now - float(ts or 0) < days * 86400:
                continue
            result = delete_cloud_items([path])
            if "error" in result:
                message = str(result["error"])
                if "不存在" in message or "not found" in message.lower() or "errno=2" in message:
                    _cloud_dirs_drop([path])
                    continue
                logger.warning(f"[baidu_netdisk] ⚠️ 清理网盘目录失败 {path}: {message}")
                continue
            _cloud_dirs_drop([path])
            removed += 1
        if removed:
            logger.info(f"[baidu_netdisk] 网盘清理: 删除 {removed} 个插件临时目录")
        return removed

    def _schedule_cloud_cleanup(self, hour: int, days: int) -> None:
        """每天定时清理插件在网盘里创建的临时目录（hour<0 关闭）。

        小时数与保留天数写进 state，线程每轮重读：设置页改完这两项不用重载插件。"""
        state.cloud_cleanup_hour = hour
        state.cloud_cleanup_days = days
        if hour < 0 or hour > 23:
            logger.info("[baidu_netdisk] cloud auto-cleanup disabled")
        if state.cloud_cleanup_thread_started:
            return
        state.cloud_cleanup_thread_started = True
        _start_daily_worker("baidupan-cloud-cleanup",
                            lambda: state.cloud_cleanup_hour,
                            lambda: self._cleanup_cloud(state.cloud_cleanup_days))

    def _get_zip_max_mb(self) -> int:
        """文件夹打包 zip 的体积上限（MB），0 = 不限制。"""
        return _config_int(self.config, "zip_max_size", _ZIP_MAX_MB_DEFAULT, minimum=0)

    def _get_send_files_threshold(self) -> int:
        """文件夹内文件数 ≤ 此值时逐个发送（原始文件更易命中秒传），0 = 总是打包。"""
        return _config_int(self.config, "send_files_threshold", _SEND_FILES_THRESHOLD_DEFAULT, minimum=0)

    def _is_official_target(self, event: AstrMessageEvent) -> bool:
        """事件是否来自 QQ 官方机器人平台（该平台大文件只能回退成链接）。"""
        platform = getattr(event.platform_meta, "name", "") if event.platform_meta else ""
        return "qq_official" in platform

    async def _send_notice(self, event: AstrMessageEvent, text: str) -> None:
        """回发一条纯文本提示；提示本身发不出去时只记日志，不打断发送流程（否则用户完全没反馈）。"""
        try:
            await event.send(MessageChain(chain=[Plain(text)]))
        except Exception as e:
            logger.warning(f"[baidu_netdisk] ⚠️ 发送提示失败: {e}；内容: {text}")

    async def _try_adapter_send(self, event: AstrMessageEvent, file_path: str, name: str,
                                tag: str) -> str:
        """经当前平台的适配器直接发文件，返回三态；不发送任何降级文案（统一由 _send_file 处理）。

        平台等待超时单独成一态：只说明「还在上传、稍后送达」，既不报失败、也不让调用方
        再补一句「未发送成功」——大文件多半随后就送到，报失败会诱导用户重发而把同一份
        大文件再传一遍（判据见 _is_send_timeout_error）。tag 只用于日志，保留排查线索。"""
        try:
            await event.send(MessageChain(chain=[File(name=name, file=file_path)]))
            logger.info(f"[baidu_netdisk] {tag}: direct send success")
            return _SEND_OK
        except Exception as e:
            if _is_send_timeout_error(e):
                logger.warning(f"[baidu_netdisk] ⏳ {tag}（平台等待超时，文件可能仍在送达）: {e}")
                return _SEND_TIMEOUT
            logger.warning(f"[baidu_netdisk] ⚠️ {tag} 失败: {e}")
            return _SEND_FAILED

    def _send_timeout_text(self, name: str, share_url: str) -> str:
        text = (f"⏳ 文件 {name} 上传中：平台单次等待上限（约 3 分钟）已到，"
                "文件通常仍在继续上传并会稍后送达（不是发送失败，请勿重复发送）")
        if share_url:
            text = f"{text}，若长时间未收到，也可自行下载: {share_url}"
        return text

    def _flash_needed(self, platform: str, official: bool) -> bool:
        """原生发不出去时是否值得改走 QQ 闪传。

        闪传把文件上传给「另一个 QQ 客户端」，链接再发回当前会话。当前会话已经是
        OneBot(napcat/SnowLuma) 的 QQ 时没有跨平台可言：同一个 QQ 机器人自己发文件
        本来就会走闪传，再开一个闪传任务只是把同一份文件重传一遍，所以直接跳过、
        保持原有发送与降级行为。official 与闪传机器人不是同一个号，仍算跨号，照常兜底。"""
        if not self._flash_enabled:
            return False
        if official:
            return True
        return not str(platform or "").startswith("aiocqhttp")

    async def _send_file(self, event: AstrMessageEvent, dl: dict, share_url: str = "") -> str:
        """发送单个文件：所有平台都先走原生发送，发不出去且闪传开关打开时改用 QQ 闪传链接。

        返回 _SEND_OK / _SEND_TIMEOUT / _SEND_FAILED。official（QQ 官方）超 200MB 无法
        原生发送时直接尝试闪传；闪传也失败才回到「文件发送失败 + 原分享链接」的旧降级文案。"""
        file_path = dl["path"]
        file_size = int(dl.get("size") or 0)
        size_mb = file_size / (1024 * 1024)
        name = dl["name"]
        logger.info(f"[baidu_netdisk] _send_file: name={name}, size={size_mb:.1f}MB, "
                    f"share_url={share_url[:50] if share_url else 'None'}")

        platform = getattr(event.platform_meta, "name", "") if event.platform_meta else ""
        official = self._is_official_target(event) or self._get_send_mode() == "official"
        tag = f"send file[{platform or 'unknown'}]"
        logger.info(f"[baidu_netdisk] _send_file: platform={platform}, official={official}, "
                    f"flash={'on' if self._flash_enabled else 'off'}, "
                    f"flash_fallback={self._flash_needed(platform, official)}")

        result = _SEND_FAILED
        if official and size_mb > FLASH_TASK_LIMIT_MB:
            # QQ 官方 API 硬限 200MB，原生发不出去——直接留给下面的闪传兜底
            logger.info(f"[baidu_netdisk] _send_file: official 文件超过 {FLASH_TASK_LIMIT_MB}MB，跳过原生发送")
        else:
            result = await self._try_adapter_send(event, file_path, name, tag)
            if result == _SEND_OK:
                return _SEND_OK
            if result == _SEND_TIMEOUT:
                await self._send_notice(event, self._send_timeout_text(name, share_url))
                return _SEND_TIMEOUT

        # 原生发不出去（含 official 大文件）：闪传开关打开且确有跨平台需求时，先试 QQ 闪传分享链接
        if self._flash_needed(platform, official) and await self._try_flash_send(event, dl):
            return _SEND_OK

        if official and size_mb > FLASH_TASK_LIMIT_MB:
            msg, sep = "⚠️ 文件超过200MB，QQ官方API暂不支持大文件上传", "，"
        else:
            msg = f"⚠️ 文件 {size_mb:.1f}MB 发送失败"
            sep = "。" if platform == "aiocqhttp" else "，"
        if share_url:
            msg = f"{msg}{sep}请自行下载: {share_url}"
        await self._send_notice(event, msg)
        return _SEND_FAILED

    async def _try_flash_send(self, event: AstrMessageEvent, dl: dict) -> bool:
        """用配置的 QQ 机器人把文件上传为闪传并发送分享链接；成功返回 True。

        闪传链接由 QQ 侧生成（形如 https://qfile.qq.com/q/xxxx），发到当前平台即可；
        任何一步失败都只记日志并返回 False，由调用方回退到原分享链接/本地清单。"""
        name = str(dl.get("name") or "")
        path = str(dl.get("path") or "")
        logger.info(f"[baidu_netdisk] flash: 尝试闪传 name={name}, "
                    f"platform={self._flash_platform_id or 'auto'}")
        result = await upload_via_flash(self.context, self._flash_platform_id, [path], name)
        error = str(result.get("error") or "")
        if error:
            logger.warning(f"[baidu_netdisk] ⚠️ 闪传失败，退回原发送方式: {error}")
            return False
        url = str(result.get("url") or "").strip()
        if not url:
            logger.warning("[baidu_netdisk] ⚠️ 闪传成功但没有分享链接，退回原发送方式")
            return False
        size_text = _format_size(str(int(dl.get("size") or 0)))
        await self._send_notice(event, f"📎 {name}（{size_text}）已通过 QQ 闪传上传，下载链接：{url}")
        return True

    async def _send_folder(self, event: AstrMessageEvent, dl: dict, share_url: str = "",
                           label: str = "", notify: bool = True) -> str:
        """文件夹下载完成后的发送策略（QQ 等平台不能直接发送文件夹）：
        文件数 ≤ 阈值（默认 3，可配置）时逐个发送；否则打包 zip 当单文件发送；
        打包失败或体积超限时降级为「文件清单 + 本地保存提示」。
        notify=False 时降级文本不在内部发送，由调用方负责发给用户（命令路径下
        调用方会 yield 返回值，内部再发一次就是重复发送）。"""
        files = dl.get("files") or []
        count = len(files)
        folder_name = dl.get("name") or "未命名"
        subject = label or f"文件夹 '{folder_name}'"
        total_bytes = sum(int(f.get("size") or 0) for f in files)

        # 文件少时逐个发送：原始文件更易命中 QQ 秒传（本地 zip 包哈希唯一，必然完整上传一遍）
        threshold = self._get_send_files_threshold()
        if 0 < count <= threshold:
            sent = 0
            pending = 0
            for fd in files:
                result = await self._send_file(event, fd, share_url)
                if result == _SEND_OK:
                    sent += 1
                elif result == _SEND_TIMEOUT:
                    pending += 1
            if sent == count:
                return f"✅ {subject} 下载完成，共 {count} 个文件已全部发送"
            # 超时的文件多半还在上传，不能算失败：只说已发出、稍后送达
            if sent + pending == count:
                return (f"⏳ {subject} 下载完成，共 {count} 个文件已发出"
                        f"（其中 {pending} 个上传耗时较长，稍后会送达）")
            if sent > 0:
                rest = "其余发送失败" if not pending else f"{pending} 个上传耗时较长、稍后可能送达，其余发送失败"
                return (f"✅ {subject} 下载完成，共 {count} 个文件，"
                        f"已发送 {sent} 个（{rest}），可用 /pan send 重新发送")

        # 打包 zip 前先判断体积，避免压缩完才发现发不动（白占磁盘/耗时）
        platform = getattr(event.platform_meta, "name", "") if event.platform_meta else ""
        is_official = "qq_official" in platform or self._get_send_mode() == "official"
        size_text = _format_size(str(total_bytes))
        # 闪传开关打开时不提前拦截：照常打包，交给 _send_file 在 official 超限时走闪传
        if (
            is_official
            and total_bytes > FLASH_TASK_LIMIT_MB * 1024 * 1024
            and not self._flash_enabled
        ):
            return await self._folder_fallback(
                event, dl, f"⚠️ 文件夹约 {size_text}，超过 QQ 官方 {FLASH_TASK_LIMIT_MB}MB 限制，未打包发送", subject, notify)
        zip_max_mb = self._get_zip_max_mb()
        if zip_max_mb > 0 and total_bytes > zip_max_mb * 1024 * 1024:
            return await self._folder_fallback(
                event, dl, f"⚠️ 文件夹约 {size_text}，超过打包上限 {zip_max_mb}MB（配置 zip_max_size），未打包发送", subject, notify)
        # 打包需临时占用等量磁盘（zip 与原始文件并存），空间不足直接降级，避免压到一半失败
        try:
            free = shutil.disk_usage(PLUGIN_DATA_DIR).free
            if free < total_bytes * 1.05:
                return await self._folder_fallback(
                    event, dl,
                    f"⚠️ 打包需约 {_format_size(str(total_bytes))} 临时空间，当前可用 {_format_size(str(free))}，空间不足未打包",
                    subject, notify)
        except Exception as e:
            logger.warning(f"[baidu_netdisk] ⚠️ _send_folder: 磁盘空间检查失败: {e}")

        safe_name = re.sub(r'[\\/:*?"<>|]+', "_", folder_name).strip() or "folder"
        zip_name = f"{safe_name}.zip"
        zip_path = os.path.join(PLUGIN_DATA_DIR, "zips", f"{safe_name}_{uuid.uuid4().hex[:8]}.zip")
        z = await asyncio.to_thread(_zip_files, files, zip_path, folder_name)
        if "error" in z:
            return await self._folder_fallback(event, dl, f"⚠️ 打包失败（{z['error']}），未发送", subject, notify)
        logger.info(f"[baidu_netdisk] _send_folder: 打包完成 name={zip_name}, size={z['size']}, "
                    f"stored={z.get('stored')}, deflated={z.get('deflated')}")
        # 磁盘上用带随机后缀的唯一名（避免同名文件夹并发打包互相覆盖），发给用户时用干净名
        z_send = dict(z, name=zip_name)
        sent_result = _SEND_FAILED
        try:
            sent_result = await self._send_file(event, z_send, share_url)
        finally:
            # zip 是临时产物：发送结束后即清理（成功已送达 / 失败也发不动），避免堆积占盘
            try:
                os.remove(z["path"])
            except OSError:
                pass  # 临时 zip 可能已被上一轮清理删除
        if sent_result == _SEND_OK:
            return f"✅ {subject} 下载完成，已打包为 {zip_name} 发送（共 {count} 个文件）"
        if sent_result == _SEND_TIMEOUT:
            return (f"⏳ {subject} 下载完成，已打包为 {zip_name} 发出，"
                    f"上传耗时较长，稍后会送达（共 {count} 个文件）")
        return await self._folder_fallback(event, dl, "⚠️ zip 发送失败，未发送", subject, notify)

    async def _folder_fallback(self, event: AstrMessageEvent, dl: dict, extra: str = "",
                               label: str = "", notify: bool = True) -> str:
        """文件夹无法直接发送时的降级输出：报完成 + 本地保存提示 + 文件清单。

        notify=False 只返回文本、不发送：命令路径的调用方会 yield 这段文本，
        内部再发一次就会让用户收到两遍。"""
        files = dl.get("files") or []
        subject = label or f"文件夹 '{dl.get('name') or '未命名'}'"
        lines = [f"✅ {subject} 下载完成，共 {len(files)} 个文件"]
        if extra:
            lines.append(extra)
        # 只给「存在哪里」的概念，不贴服务器绝对路径：群里其他人不该看到部署目录
        lines.append("📁 已保存到本地下载目录（可在网盘页「最近下载」查看）")
        lines.append("📋 可用 /pan down <路径> 挑选下载，文件清单（最多显示 20 个）：")
        for fd in files[:20]:
            lines.append(f"• {fd.get('name')}（{_format_size(str(fd.get('size') or 0))}）")
        if len(files) > 20:
            lines.append(f"… 另有 {len(files) - 20} 个文件未显示")
        text = "\n".join(lines)
        if notify:
            await event.send(event.plain_result(text))
        return text

    @filter.llm_tool(name="pan_list")
    async def pan_list(self, event: AstrMessageEvent, link: str, pwd: str = "") -> str:
        """查看百度网盘分享链接的目录结构。用户说"查一下这个百度网盘链接"、"看看里面有什么文件"时调用。
        特大分享（TB级）也能正常查看（只读目录，不转存、不占网盘空间）。
        超大目录树最多展示3层/约300项，超出部分会在末尾提示；下载更深层的内容时把已知路径传给下载工具即可。

        Args:
            link(string): 百度网盘分享链接，如 https://pan.baidu.com/s/1abc123（也可直接传用户发来的整段分享文案，会自动识别链接与提取码）
            pwd(string): 提取码（可选）
        """
        if self._is_blacklisted(event):
            return _MSG_BLACKLISTED

        surl, pwd, uid, err, _ = self._resolve_tool_link(event, link, pwd, require_link=True)
        if err:
            return err

        result = await asyncio.to_thread(self._transfer_and_list, surl, pwd, uid)
        if "error" in result:
            return result["error"]
        return (f"{result['text']}\n\n"
                f"（环境信息：网盘转存目录为 {self._cloud_dir_for(uid)}，本地下载目录为 {state.download_dir}，"
                f"后续转存/下载结果都在这两个目录下。目录树每项前面的数字是序号，"
                f"下载/转存时可直接把序号传给 pan_download_dir / pan_transfer）")

    @filter.llm_tool(name="pan_download_dir")
    async def pan_download_dir(self, event: AstrMessageEvent, folder_path: str, link: str = "", pwd: str = "") -> str:
        """下载百度网盘分享中的文件夹或单个文件。用户说"下载第3个"、"下载xxx文件夹"、"下载xxx里面的xxx文件夹"、"下载xxx这个文件"时调用。
        folder_path 可以传目录树每项前面的序号（如 "3"），也可以传与 pan_list 返回的目录树中显示的路径完全一致的路径（从分享根目录第一层开始，如 "初中资料/2025万唯"），不要自创或省略层级。如果还没查看过目录树，先调用 pan_list。
        工具只转存选中项（需要网盘剩余空间大于该项大小）然后下载。若返回"空间不足"等错误，如实告诉用户原因，并建议挑选更小的文件/文件夹分批下载。
        本工具只负责受理，调用后立即返回「已开始」：插件在后台转存并下载，完成（或失败）后会把结果与文件直接发给用户。
        因此不要重复调用本工具，也不要自己编造下载结果或本地路径；若后台回报「空间不足」等错误，如实转告用户并建议挑选更小的文件/文件夹分批下载。

        Args:
            folder_path(string): 目录树每项前面的序号（如 "3"）或目录树中显示的文件夹/文件路径（如 "初中资料" 或 "初中资料/2025万唯"）
            link(string): 百度网盘分享链接（可选，如未查看过目录则需提供；也可传整段分享文案，会自动识别链接与提取码）
            pwd(string): 提取码（可选）
        """
        if self._is_blacklisted(event):
            return _MSG_BLACKLISTED

        if not folder_path.strip():
            return "缺少 folder_path 参数（目录树中显示的序号或路径）"

        surl, pwd, uid, err, cached = self._resolve_tool_link(event, link, pwd)
        if err:
            return err

        # 传了链接时序号属于「还没列出来」的新分享，不能按旧缓存解析；
        # 交给后台任务在列目录之后再解析（见 _job_download_and_send）
        if not link:
            folder_path, sel_err = self._resolve_tree_selection(cached, folder_path)
            if sel_err:
                return sel_err

        dl_key = f"tool:pan_download_dir:{uid}:{surl or cached['surl']}:{folder_path}"
        if dl_key in self._active_downloads or dl_key in self._pending_jobs:
            logger.warning(f"[baidu_netdisk] ⚠️ pan_download_dir: duplicate blocked: {dl_key}")
            return _MSG_BUSY
        # 转存加下载动辄几分钟以上，远超框架默认 120 秒的工具超时：
        # 交给后台任务执行，结果由它自己发给用户（详见 _spawn_background_job）
        self._spawn_background_job(self._job_download_and_send(
            event, uid, dl_key, folder_path, surl, pwd, cached["surl"] if not surl else "",
            switch_checked=True), dl_key, uid, folder_path or "全部文件")
        return (f"已受理「{folder_path}」的下载，正在后台转存并下载，完成后会把文件直接发到这里"
                f"（若前面已有下载任务，会先排队）。请告知用户已开始，不要重复调用本工具。")

    @filter.llm_tool(name="pan_download_all")
    async def pan_download_all(self, event: AstrMessageEvent, link: str = "", pwd: str = "") -> str:
        """下载百度网盘分享中的所有文件。用户说"全部下载"、"下载所有文件"、"都下载"时调用。
        注意：需要网盘剩余空间大于分享总大小；特大分享（TB级）会转存失败并返回空间不足提示，此时应引导用户改用 pan_download_dir 挑选需要的文件夹或文件分批下载。
        本工具只负责受理，调用后立即返回「已开始」：插件在后台转存并下载，完成（或失败）后把结果与文件直接发给用户。
        因此不要重复调用本工具，也不要自己编造下载结果或本地路径；若后台回报「空间不足」，如实转告用户并建议改用 pan_download_dir 分批下载。

        Args:
            link(string): 百度网盘分享链接（可选，如未查看过目录则需提供；也可传整段分享文案，会自动识别链接与提取码）
            pwd(string): 提取码（可选）
        """
        if self._is_blacklisted(event):
            return _MSG_BLACKLISTED

        surl, pwd, uid, err, cached = self._resolve_tool_link(event, link, pwd)
        if err:
            return err

        dl_key = f"tool:pan_download_all:{uid}"
        if dl_key in self._active_downloads or dl_key in self._pending_jobs:
            logger.warning(f"[baidu_netdisk] ⚠️ pan_download_all: duplicate blocked: {dl_key}")
            return _MSG_BUSY
        # 与 pan_download_dir 同样的理由：实际工作在后台任务里跑，避免被工具超时掐断
        self._spawn_background_job(self._job_download_and_send(
            event, uid, dl_key, "", surl, pwd, cached["surl"] if not surl else "",
            switch_checked=True), dl_key, uid, "全部文件")
        return ("已受理「下载全部文件」，正在后台转存并下载，完成后会把文件直接发到这里"
                "（若前面已有下载任务，会先排队）。请告知用户已开始，不要重复调用本工具。")

    @filter.llm_tool(name="pan_transfer")
    async def pan_transfer(self, event: AstrMessageEvent, link: str = "", pwd: str = "", path: str = "") -> str:
        """把百度网盘分享中的文件或文件夹转存到自己的网盘（不下载到本地）。用户说"转存一下"、"存到我的网盘"、"先转存"时调用。
        path 传目录树每项前面的序号（如 "3"）或 pan_list 目录树中显示的路径则只转存该项（需要网盘剩余空间大于该项大小）；不传 path 则转存分享根目录的全部内容（特大分享会因空间不足失败）。
        本工具只负责受理，调用后立即返回「已开始」：插件在后台完成转存，并把转存结果（含完整网盘路径）直接发给用户。
        因此不要重复调用本工具，也不要自己编造转存结果或网盘路径。

        Args:
            link(string): 百度网盘分享链接（可选，如未查看过目录则需提供；也可传整段分享文案，会自动识别链接与提取码）
            pwd(string): 提取码（可选）
            path(string): 要转存的文件夹或文件在目录树中的序号或路径（可选，不传则转存全部）
        """
        if self._is_blacklisted(event):
            return _MSG_BLACKLISTED

        surl, pwd, uid, err, cached = self._resolve_tool_link(event, link, pwd)
        if err:
            return err

        if path and not link:
            # 序号按受理时的缓存解析；传了链接则交给后台任务列目录后再解析（理由同 pan_download_dir）
            path, sel_err = self._resolve_tree_selection(cached, path)
            if sel_err:
                return sel_err

        # 大分享转存同样可能超过工具超时：交给后台任务，结果由它自己发给用户
        transfer_key = f"tool:pan_transfer:{uid}:{surl or cached['surl']}:{path}"
        if transfer_key in self._pending_jobs:
            logger.warning(f"[baidu_netdisk] ⚠️ pan_transfer: duplicate blocked: {transfer_key}")
            return "⏳ 该转存正在进行中，请稍候..."
        self._spawn_background_job(self._job_transfer(
            event, uid, path, surl, pwd, cached["surl"] if not surl else "",
            switch_checked=True), transfer_key, uid, path or "全部文件")
        target = f"「{path}」" if path else "分享全部内容"
        return (f"已受理{target}的转存，完成后会把转存结果直接发给用户。"
                "请告知用户已开始，不要重复调用本工具，也不要自己编造转存结果。")

    @filter.llm_tool(name="pan_pick")
    async def pan_pick(self, event: AstrMessageEvent, query: str, link: str = "", pwd: str = "") -> str:
        """按自然语言描述挑选并下载分享中的文件或文件夹。

        用户说“下载所有 PDF”“把 2024 年的视频下下来”“只下文档”这类需要按条件挑选时调用；
        只下载一两项时用 pan_download_dir 更直接。

        Args:
            query(string): 用户想下载什么的描述，如“所有 PDF”“2024 年的视频”
            link(string): 百度网盘分享链接（可选；不传则用最近一次查看的目录）
            pwd(string): 提取码（可选）
        """
        if not query.strip():
            return "缺少 query 参数（想下载什么，如「所有 PDF」）"
        if self._is_blacklisted(event):
            return _MSG_BLACKLISTED
        surl, pwd, uid, err, _cached = self._resolve_tool_link(event, link, pwd)
        if err:
            return err
        if surl:
            result = await asyncio.to_thread(self._transfer_and_list, surl, pwd, uid)
            if "error" in result:
                return result["error"]
        nums, pick_err = await self._pick_with_ai(uid, query)
        if pick_err:
            return pick_err
        accepted, skipped = self._spawn_picked_downloads(event, uid, nums)
        if not accepted:
            return "这些项目已经在下载中，请用 pan_status 查看进度" if skipped else "没有找到可下载的项目"
        names = "、".join(accepted[:5]) + ("…" if len(accepted) > 5 else "")
        tail = f"；另有 {skipped} 项已在下载中" if skipped else ""
        return (f"已受理 {len(accepted)} 项下载：{names}{tail}。"
                "任务在后台排队执行，完成后把文件直接发给用户；请告知用户已开始，不要重复调用。")

    @filter.llm_tool(name="pan_status")
    async def pan_status(self, event: AstrMessageEvent, all_users: bool = False) -> str:
        """查询下载 / 转存任务进度。

        默认只查调用者自己的任务；all_users=true 时查全部用户（仅管理员可用）。
        单文件有百分比与已下载 / 总大小，文件夹与排队任务显示阶段和已用时。

        Args:
            all_users(boolean): 是否查看全部用户的任务（仅管理员可用），默认 false
        """
        if self._is_blacklisted(event):
            return _MSG_BLACKLISTED
        if all_users and not self._is_plugin_admin(event):
            return "⛔ 只有管理员可以查看全部任务"
        return self._render_download_status(event.get_sender_id(), all_users)

    @filter.llm_tool(name="pan_help")
    async def pan_help(self, event: AstrMessageEvent) -> str:
        """列出本插件能把百度网盘分享做什么，以及对应的说法。

        用户问“你能下载网盘吗”“怎么用”“支持哪些操作”时调用。返回能力清单与示例说法。
        """
        return (
            "本插件可以把百度网盘分享里的文件下载到本地并发送，或转存到你自己的网盘。\n"
            "可用说法：\n"
            "- 查看目录：发分享链接，或说「看看这个分享里有什么」（pan_list）\n"
            "- 下载：说「下载第 3 个」「下载 xxx 文件夹」（pan_download_dir）、「全部下载」（pan_download_all）\n"
            "- 转存：说「转存一下」「存到我的网盘」（pan_transfer）\n"
            "- 按条件挑：说「下载所有 PDF」（pan_pick）\n"
            "- 进度：说「下到哪了」（pan_status）\n"
            "对应命令：/pan <链接>、/pan down <序号或路径>、/pan pick <描述>、/pan status、/pan send [序号]"
        )

    @filter.llm_tool(name="pan_login_status")
    async def pan_login_status(self, event: AstrMessageEvent) -> str:
        """查询百度网盘账号当前是否已登录。

        用户问“登录了吗”“现在用的是哪个网盘账号”时调用。管理员会看到账号名，普通用户只看到已/未登录。
        """
        if self._is_blacklisted(event):
            return _MSG_BLACKLISTED
        return self._login_state_text(self._is_plugin_admin(event))

    @filter.llm_tool(name="pan_login")
    async def pan_login(self, event: AstrMessageEvent, action: str) -> str:
        """登录或退出百度网盘账号（仅管理员；账号为全群共用）。

        action 只支持 qr（扫码登录）与 logout（退出登录）。账密 / BDUSS / Cookie
        登录请让用户用 /pan login 命令，避免凭证经过模型与聊天记录。

        Args:
            action(string): qr（扫码登录）或 logout（退出登录）
        """
        if self._is_blacklisted(event):
            return _MSG_BLACKLISTED
        if not self._is_plugin_admin(event):
            return "⛔ 登录/退出仅管理员可用（该操作会影响全群共用的百度账号）"
        act = action.strip().lower()
        if act in ("qr", "qrcode", "扫码"):
            if not _ensure_bpcs_exe():
                install_err = await self._ensure_bpcs_ready()
                if install_err:
                    return install_err
            self._spawn_background_job(self._job_login_flow(event, ["login", "1"]))
            return "已发起扫码登录：二维码和后续提示会直接发到当前会话，请扫码确认。"
        if act in ("logout", "out", "退出"):
            async for result in self._login_dispatch(event, ["login", "0"]):
                await event.send(result)
            return "已执行退出登录，结果见上方消息。"
        return ("action 只支持 qr（扫码登录）或 logout（退出登录）；"
                "账密 / BDUSS / Cookie 登录请用 /pan login 命令")

    @filter.llm_tool(name="pan_pcs")
    async def pan_pcs(self, event: AstrMessageEvent, action: str = "update", mirror: str = "") -> str:
        """安装 / 更新百度网盘下载工具 BaiduPCS-Go（仅管理员）。

        action=update 下载或更新工具；action=off 清除已保存的加速代理；
        action=mirror 指定加速镜像后再下载/更新（镜像地址填在 mirror）。

        Args:
            action(string): update（安装/更新）、off（清除加速代理）或 mirror（指定镜像并更新）
            mirror(string): action=mirror 时的加速镜像地址，如 https://gh-proxy.org/
        """
        if self._is_blacklisted(event):
            return _MSG_BLACKLISTED
        if not self._is_plugin_admin(event):
            return "⛔ 工具安装/更新仅管理员可用（会下载并替换机器人本地程序）"
        act = action.strip().lower()
        if act in ("update", "install", "更新", "安装"):
            self._spawn_background_job(self._job_bpcs_update(event))
            return "已开始下载/更新 BaiduPCS-Go，完成后会通知。"
        if act in ("off", "clear", "清除"):
            state.github_proxy = ""
            try:
                os.remove(_GITHUB_PROXY_FILE)
            except OSError:
                pass
            return "已清除已保存的加速代理，回到自动挑选加速镜像的下载方式。"
        if act in ("mirror", "镜像"):
            target = mirror.strip()
            if not target:
                return "action=mirror 时需要同时提供 mirror 参数（如 https://gh-proxy.org/）"
            set_err = _set_github_proxy(target)
            if set_err:
                return f"❌ {set_err}"
            self._spawn_background_job(self._job_bpcs_update(event))
            return f"已保存加速镜像 {target}，并开始下载/更新 BaiduPCS-Go，完成后会通知。"
        return "action 只支持 update（安装/更新）、off（清除加速代理）或 mirror（指定镜像并更新）"

    async def _resolve_job_link(self, event: AstrMessageEvent, uid: str, link: str, pwd: str,
                                cached_surl: str, switch_checked: bool) -> str | None:
        """后台任务的链接解析序幕，返回可用的 surl；返回 None 表示已通知用户并应当终止。

        两个后台任务（下载 / 转存）共用同一段序幕，错误一律走 _notify_user 直发用户
        （后台任务不在命令生成器里，没有 yield 可用）。

        switch_checked：工具已同步检查过并占住了切链窗口（_switch_claims），
        这里再查一次只会看到自己的占位，把正常请求误判成「别人在下载」。"""
        surl = link
        if surl:
            if not switch_checked:
                blocked = self._check_switch_allowed(surl, uid)
                if blocked:
                    await self._notify_user(event, f"❌ {blocked}")
                    return None
            result = await asyncio.to_thread(self._transfer_and_list, surl, pwd, uid)
            if "error" in result:
                await self._notify_user(event, f"❌ {result['error']}")
                return None
        else:
            surl = cached_surl
        if not surl:
            await self._notify_user(event, f"❌ {_MSG_NEED_LIST}")
            return None
        return surl

    async def _job_download_and_send(self, event: AstrMessageEvent, uid: str, dl_key: str,
                                     folder_path: str, link: str, pwd: str,
                                     cached_surl: str = "", switch_checked: bool = False) -> None:
        """AI 工具的实际工作：查看链接（可选）→ 按需转存 → 下载 → 自动发送。

        在独立任务里执行（而不是留在工具调用栈上）：LLM 工具受框架 tool_call_timeout
        （默认 120 秒）约束，一次转存加下载动辄几分钟以上。folder_path 为空表示
        下载该分享的全部内容。link 为空时改用 cached_surl（工具受理那一刻的缓存快照），
        本任务不重读缓存——受理与执行之间用户可能已查看别的链接，重读会按那份分享里的
        同名文件转存下载。完成/失败的消息由本任务直接发给用户。"""
        try:
            surl = await self._resolve_job_link(event, uid, link, pwd, cached_surl, switch_checked)
            if not surl:
                return
            # 序号只在「本任务自己刚列出的目录树」里解析：link 非空时上一步已刷新缓存，
            # 此时读缓存才拿得到这棵树里的序号（受理时的缓存可能属于别的分享）。
            # link 为空说明工具受理时已用同一份缓存解析过，不能再解一次——路径恰好是
            # 纯数字文件名（如 "3"）时会被误当成序号（工具也是同样的条件，见 pan_download_dir）
            if folder_path and link:
                folder_path, sel_err = self._resolve_tree_selection(self._cache_get(uid), folder_path)
                if sel_err:
                    await self._notify_user(event, f"❌ {sel_err}")
                    return
            whole_share = not folder_path
            label = folder_path or "全部文件"
            try:
                guard, queued = await self._begin_download(uid, dl_key, label)
            except _DuplicateDownloadError:
                logger.warning(f"[baidu_netdisk] ⚠️ 重复下载请求已忽略: {dl_key}")
                await self._notify_user(event, _MSG_BUSY)
                return
            except _QuotaExceededError as e:
                logger.warning(f"[baidu_netdisk] ⚠️ 用户超出配额: {e}")
                await self._notify_user(event, f"⛔ {e}")
                return
            dl_future: asyncio.Future | None = None
            try:
                # 转存放在持锁期间：同一用户的两次下载不会同时往同一个 bucket 写文件
                if whole_share:
                    tr = await asyncio.to_thread(_transfer_via_api, surl, pwd, self._cloud_dir_for(uid))
                else:
                    # 传入已校验的链接：缓存若被并发的「查看其他链接」覆盖，宁可报错也不串台
                    tr = await asyncio.to_thread(self._ensure_transferred_sync, folder_path, uid, surl)
                if "error" in tr:
                    await self._notify_user(event, f"❌ {tr['error']}")
                    return
                _cloud_dirs_record(self._cloud_dir_for(uid))
                if queued:
                    await self._notify_user(
                        event,
                        f"⏳ 当前下载任务已满（上限 {_MAX_CONCURRENT_DOWNLOADS} 个），"
                        "本次已排队，前面的任务结束后自动开始...")
                # 整包下载时 tr 不带 name；取转存出来的根目录项作为下载目标，
                # 这样 BPCS 与本地核对的路径都限定在本次分享内容上，不会把转存目录里的旧文件一起下
                cloud_target = tr.get("name", "")
                if whole_share:
                    root_names = [str(n) for n in (tr.get("filenames") or []) if n]
                    logger.info(f"[baidu_netdisk] 整包转存完成，根目录项: {root_names}")
                    if len(root_names) == 1:
                        cloud_target = root_names[0]
                        label = root_names[0]
                        entry = self._download_status.get(dl_key)
                        if entry is not None:
                            entry["label"] = label
                self._set_download_phase(dl_key, "下载中")
                prog_q = queue.Queue()
                dl_future = guard.start(
                    download_from_cloud, cloud_target, self._get_max_mb(), prog_q,
                    self._cloud_dir_for(uid), _user_bucket(uid), False, True,
                    {"kind": "chat", "surl": surl, "pwd": pwd, "path": folder_path, "uid": uid},
                    self._download_controls.get(dl_key), uid)
                await self._watch_download_progress(event, dl_future, prog_q, dl_key)
                dl = await dl_future
                if "error" in dl:
                    await self._notify_user(event, f"❌ {dl['error']}")
                    return
                share_url = f"https://pan.baidu.com/s/{surl}"
                await self._deliver_download_result(event, dl, share_url, label)
            finally:
                if dl_future is None:
                    guard.abandon()  # worker 还没启动，立即归还锁与下载通道
                elif not dl_future.done():
                    # 任务被取消（插件重载/卸载）时下载线程仍在跑，结果不会有人发送
                    logger.warning(f"[baidu_netdisk] ⚠️ 后台任务被取消，下载仍在继续但结果不会发送: "
                                   f"{folder_path or '全部文件'}")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"[baidu_netdisk] ❌ 后台下载任务异常: {e}")
            await self._notify_user(event, f"❌ 下载任务异常: {e}")

    async def _job_transfer(self, event: AstrMessageEvent, uid: str, path: str,
                            link: str, pwd: str, cached_surl: str = "",
                            switch_checked: bool = False) -> None:
        """AI 工具「转存」的实际工作，在独立任务里执行（理由同 _job_download_and_send）。

        link 为空时改用 cached_surl（工具受理那一刻的缓存快照），本任务不重读缓存，
        避免按用户并发查看的新分享里的同名文件转存。"""
        try:
            surl = await self._resolve_job_link(event, uid, link, pwd, cached_surl, switch_checked)
            if not surl:
                return
            cloud_dir = self._cloud_dir_for(uid)
            if path:
                # 序号在列完目录后再解析；link 为空时工具已解析过（理由同 _job_download_and_send）
                if link:
                    path, sel_err = self._resolve_tree_selection(self._cache_get(uid), path)
                    if sel_err:
                        await self._notify_user(event, f"❌ {sel_err}")
                        return
                tr = await asyncio.to_thread(self._ensure_transferred_sync, path, uid, surl)
                if "error" in tr:
                    await self._notify_user(event, f"❌ {tr['error']}")
                    return
                _cloud_dirs_record(cloud_dir)
                await self._notify_user(event, f"✅ 已转存「{path}」到网盘 {cloud_dir}/{tr['name']}")
                return
            # 未指定 path：转存分享根目录全部内容
            tr = await asyncio.to_thread(_transfer_via_api, surl, pwd, cloud_dir)
            if "error" in tr:
                await self._notify_user(event, f"❌ {tr['error']}")
                return
            _cloud_dirs_record(cloud_dir)
            names = "、".join(tr.get("filenames", [])[:10]) or "全部内容"
            await self._notify_user(event, f"✅ 已转存（{names}）到网盘 {cloud_dir}")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"[baidu_netdisk] ❌ 后台转存任务异常: {e}")
            await self._notify_user(event, f"❌ 转存任务异常: {e}")

    async def _run_login_action(self, event: AstrMessageEvent, task: Callable[[], dict],
                                ok_text: Callable[[dict], str], *, warn: str = "", pending: str = "",
                                tail: str | None = None) -> AsyncGenerator[MessageEventResult, None]:
        """登录/退出各分支的公共骨架：私聊告警 → 进度提示 → 执行 → 报错或报成功（可选补一句）。

        写成生成器而不是用 event.send 直发：登录命令原本就是靠 yield 交由框架结果管线
        投递的，改成直发会绕过框架的结果处理，多段消息的时序也随之变化。

        warn 仅对凭据类登录（账号密码 / BDUSS / Cookie）给出，扫码与退出不需要；
        ok_text 接收结果字典，因为各方式的成功文案不同（是否含 STOKEN、是否带 output）。"""
        if warn and not event.is_private_chat():
            yield event.plain_result(warn)
        if pending:
            yield event.plain_result(pending)
        result = await asyncio.to_thread(task)
        if "error" in result:
            yield event.plain_result(f"❌ {result['error']}")
            return
        yield event.plain_result(ok_text(result))
        if tail:
            yield event.plain_result(tail)

    def _login_menu(self) -> str:
        """/pan login 登录菜单：数字简写或完整指令两种输入都可用（仅管理员可用）"""
        return (
            "百度网盘登录/退出方式（仅管理员可用；数字简写与完整指令任选其一）:\n"
            "1  扫码登录    /pan login 1  或  /pan login qr\n"
            "2  账密登录    /pan login 2 <账号> <密码>  或  /pan login pwd <账号> <密码>\n"
            "3  BDUSS       /pan login 3 <BDUSS> [STOKEN]  或  /pan login bduss <BDUSS> [STOKEN]\n"
            "4  Cookie      /pan login 4 <完整Cookies>  或  /pan login cookies <完整Cookies>\n"
            "0  退出登录    /pan login 0  或  /pan login out\n"
            "⚠️ 密码、BDUSS、Cookie 都等同于账号密码：请私聊执行，用完后撤回消息"
        )

    async def _login_dispatch(self, event: AstrMessageEvent, parts: list) -> AsyncGenerator[MessageEventResult, None]:
        """/pan login <方式> [参数]：统一登录入口，负责分发到具体登录/退出流程。

        全部文案都靠 yield 交给框架结果管线投递（与重构前一致）；各登录分支的
        「告警 → 进度 → 结果」骨架由 _run_login_action 统一，这里只负责转发。"""
        if len(parts) < 2 or parts[1].lower() in ("help", "-h"):
            yield event.plain_result(self._login_menu())
            return
        method = parts[1].lower()

        if method in ("1", "qr", "qrcode"):
            async for r in self._qrlogin_flow(event):
                yield r
            return

        if method in ("2", "pwd", "password"):
            if len(parts) < 4:
                yield event.plain_result("用法: /pan login 2 <百度账号> <密码>（或 /pan login pwd <账号> <密码>）")
                return
            async for r in self._run_login_action(
                event,
                lambda: login_bpcs(parts[2], parts[3], self._allow_insecure_tls()),
                lambda _r: "✅ 登录成功！BaiduPCS-Go 已保存登录凭证，全局生效。",
                warn="⚠️ 密码会出现在聊天记录中，建议私聊执行以防泄露",
                pending="⏳ 正在登录百度网盘...",
                tail="🔐 密码已出现在聊天记录中，建议撤回/删除该消息，防止泄露",
            ):
                yield r
            return

        if method in ("3", "bduss"):
            if len(parts) < 3 or len(parts[2]) < 10:
                yield event.plain_result(
                    "用法: /pan login 3 <BDUSS值> [STOKEN值]（或 /pan login bduss <BDUSS> [STOKEN]）\n"
                    "获取: 浏览器登录 pan.baidu.com → F12 → Application → Cookies → 复制 BDUSS 和 STOKEN 的值"
                )
                return
            bduss = parts[2]
            stoken = parts[3] if len(parts) >= 4 else ""
            extra = "（含STOKEN，转存可用）" if stoken else "（无STOKEN，转存可能不可用，仅下载）"
            async for r in self._run_login_action(
                event,
                lambda: login_bduss_bpcs(bduss, stoken, self._allow_insecure_tls()),
                lambda _r: f"✅ 登录成功！{extra}",
                warn="⚠️ BDUSS 等同于账号密码，会留在聊天记录中，建议私聊执行并撤回消息",
                pending="⏳ 正在登录...",
            ):
                yield r
            return

        if method in ("4", "cookies"):
            if len(parts) < 3 or len(parts[2]) < 50:
                yield event.plain_result(
                    "用法: /pan login 4 <完整Cookies字符串>（或 /pan login cookies <完整Cookies>）\n"
                    "获取: 浏览器登录 pan.baidu.com 后 F12 → Network → 任意请求 → 复制 Cookie 请求头"
                )
                return
            # Cookie 字符串本身不含空格分隔的多段，用剩余参数拼接，避免被空格截断
            cookie_str = " ".join(parts[2:])
            async for r in self._run_login_action(
                event,
                lambda: login_cookies_bpcs(cookie_str, self._allow_insecure_tls()),
                lambda r: f"✅ 登录成功！{r.get('output', '')}",
                warn="⚠️ Cookie 等同于账号密码，会留在聊天记录中，建议私聊执行并撤回消息",
                pending="⏳ 正在注入 Cookies...",
            ):
                yield r
            return

        if method in ("0", "out", "logout", "off"):
            async for r in self._run_login_action(
                event,
                lambda: logout_bpcs(self._allow_insecure_tls()),
                lambda _r: "✅ 已退出百度网盘登录，本地凭证已清除。如需重新登录请发送 /pan login 1 扫码登录",
                pending="⏳ 正在退出登录...",
            ):
                yield r
            return

        # 未知方式：提示并展示菜单
        yield event.plain_result(f"未知的登录方式: {parts[1]}")
        yield event.plain_result(self._login_menu())

    async def _qrlogin_flow(self, event: AstrMessageEvent) -> AsyncGenerator[MessageEventResult, None]:
        """/pan login 1/qr 子命令：扫码登录全流程（生成二维码 → 展示 → 轮询确认 → 注入凭证），全局生效"""
        sess = _req.Session()
        sess.headers.update({"User-Agent": _BROWSER_UA, "Accept-Language": "zh-CN,zh;q=0.9"})
        # Step 1: 获取二维码（session 会自动保存 BAIDUID 等初始 cookie）
        try:
            r = await asyncio.to_thread(
                lambda: sess.get(
                    "https://passport.baidu.com/v2/api/getqrcode?lp=pc&qrloginfrom=pc",
                    timeout=10,
                )
            )
            qdata = r.json()
        except Exception as e:
            yield event.plain_result(f"❌ 获取二维码失败: {e}")
            return
        if qdata.get("errno") != 0:
            yield event.plain_result("❌ 获取二维码失败")
            return
        qsign = qdata["sign"]
        qimgurl = "https://" + qdata["imgurl"]
        # 下载二维码图片
        try:
            img_r = await asyncio.to_thread(lambda: sess.get(qimgurl, timeout=10))
        except Exception as e:
            yield event.plain_result(f"❌ 下载二维码失败: {e}")
            return
        qr_path = os.path.join(PLUGIN_DATA_DIR, "qr_login.png")
        os.makedirs(os.path.dirname(qr_path), exist_ok=True)
        with open(qr_path, "wb") as f:
            f.write(img_r.content)
        # 发二维码图片
        yield event.chain_result([
            Image.fromFileSystem(qr_path),
            Plain("请用百度网盘 APP 扫码登录（3分钟内有效）")
        ])
        # Step 2: 轮询扫码状态
        gid = str(uuid.uuid4()).upper()
        confirmed = False
        for _ in range(60):
            await asyncio.sleep(3)
            tt = str(int(time.time() * 1000))
            poll_url = (
                f"https://passport.baidu.com/channel/unicast"
                f"?channel_id={qsign}&gid={gid}&tpl=mm"
                f"&_sdkFrom=1&apiver=v3&tt={tt}&_={tt}&callback="
            )
            try:
                pr = await asyncio.to_thread(lambda: sess.get(poll_url, timeout=35))
                ptext = (pr.text or "").strip()
            except Exception:
                continue
            if not ptext:
                continue
            # 去除可能的 JSONP 包裹
            if ptext.startswith("(") and ptext.endswith(")"):
                ptext = ptext[1:-1]
            if ptext.startswith("tangram") or ptext.startswith("callback"):
                ptext = ptext[ptext.index("(")+1:ptext.rindex(")")]
            # 解析 JSON
            try:
                pdata = _json.loads(ptext)
            except Exception:
                continue
            if pdata.get("errno") != 0:
                continue  # 未扫码
            cv_str = pdata.get("channel_v", "")
            if not cv_str:
                continue
            try:
                cv = _json.loads(cv_str) if isinstance(cv_str, str) else cv_str
            except Exception:
                continue
            if cv.get("status") == 1 and not confirmed:
                confirmed = True
                yield event.plain_result("✅ 已扫码，请在手机上确认登录")
                continue
            v = cv.get("v", "")
            if v:
                # Step 3: 用 v 换取登录凭证（session 自动带上之前累积的 cookie）
                login_url = (
                    f"https://passport.baidu.com/v3/login/main/qrbdusslogin"
                    f"?bduss={v}&u=&loginVersion=v4&qrcode=1&tpl=mm&apiver=v3"
                )
                try:
                    lr = await asyncio.to_thread(
                        lambda: sess.get(login_url, timeout=10, allow_redirects=False)
                    )
                except Exception as e:
                    yield event.plain_result(f"❌ 获取凭证失败: {e}")
                    return
                # 访问 pan.baidu.com 获取 pan 专用 cookie（csrfToken / PANPSC）
                try:
                    await asyncio.to_thread(
                        lambda: sess.get("https://pan.baidu.com/disk/main", timeout=10)
                    )
                except Exception as e:
                    # 预热只为补 pan 专用 cookie，失败时仍用已拿到的 cookie 继续登录
                    logger.warning(f"[baidu_netdisk] ⚠️ 登录后预热 pan cookie 失败: {e}")
                # 从 session 的 cookie jar 提取全部 cookie（已含 pan 专用 cookie）
                full_cookie = "; ".join(f"{k}={cv2}" for k, cv2 in sess.cookies.items())
                logger.info(f"[baidu_netdisk] qrlogin cookie keys: {list(sess.cookies.keys())}")
                logger.info(f"[baidu_netdisk] qrlogin full_cookie len: {len(full_cookie)}")
                bduss_m = re.search(r'BDUSS=([^\s;]+)', full_cookie)
                if not bduss_m:
                    yield event.plain_result("❌ 未能提取 BDUSS，登录失败")
                    return
                # Step 4: 用完整 cookie 登录 BaiduPCS-Go
                result = await asyncio.to_thread(login_cookies_bpcs, full_cookie,
                                                 self._allow_insecure_tls())
                if "error" in result:
                    # 回退到仅 BDUSS+STOKEN 方式
                    stoken_m = re.search(r'STOKEN=([^\s;]+)', full_cookie)
                    bduss_val = bduss_m.group(1)
                    stoken_val = stoken_m.group(1) if stoken_m else ""
                    result2 = await asyncio.to_thread(login_bduss_bpcs, bduss_val, stoken_val,
                                                      self._allow_insecure_tls())
                    if "error" in result2:
                        yield event.plain_result(f"❌ {result2['error']}")
                    else:
                        extra = "（含STOKEN，转存可能受限）" if stoken_val else "（无STOKEN）"
                        yield event.plain_result(f"✅ 扫码登录成功！{extra}")
                else:
                    yield event.plain_result("✅ 扫码登录成功！（完整cookie，转存可用）")
                return
        yield event.plain_result("❌ 二维码已超时，请重新发送 /pan login 1")

    @filter.command("pan", "下载百度网盘分享文件")
    async def on_pan(self, event: AstrMessageEvent, args: GreedyStr) -> AsyncGenerator[MessageEventResult, None]:
        """用法: /pan <链接或surl> [提取码]  |  /pan login 查看登录/退出菜单"""

        if self._is_blacklisted(event):
            return
        uid = event.get_sender_id()
        # 之前发送失败的结果在这里补发：机器人掉线时用户收不到任何提示，只能等他下次说话
        for notice in _notice_take(uid):
            yield event.plain_result(f"📬 之前有一条结果没能送达，补发如下：\n{notice}")
        parts = [p for p in str(args).split() if p]
        if not parts or parts[0] == "help":
            help_lines = [
                "用法:",
                "/pan <链接> [密码]  查看目录树（每项带序号）",
                "💡 可直接粘贴整段分享文案（含“链接:”与“提取码:”），自动识别链接与提取码",
                "/pan look  重新查看目录树（序号不变）",
                "/pan status  查看自己进行中的下载进度（百分比按本地文件大小估算）",
                "/pan status all  管理员查看所有用户的下载 / 转存任务",
                "/pan send [序号]  重新发送本地最近下载的文件（不带序号查看列表）",
                "/pan clean local|cloud|temp|all  清理本地 / 网盘临时文件（仅管理员）",
                "/pan resume [序号]  继续未完成的下载（不带序号查看列表）",
                "/pan quota [用户ID]  查看今日下载次数与流量（管理员可查他人；reset 重置）",
                "/pan pick <描述>  让模型从目录里按描述挑选并下载，如 /pan pick 下载所有 PDF",
                "/pan down <序号或路径>  下载文件夹或文件（自动识别类型；也支持直接传链接一键下载）",
                "💡 目录树每项前面的数字就是序号，可直接 /pan down 3 下载第 3 项",
                "/pan download <链接> [密码]  解析后自动下载整个分享",
                "💡 首次登录或下载时会自动安装 BaiduPCS-Go，无需手动执行 /pan pcs",
                "（以下命令仅管理员可用，可在插件配置「插件管理员」中授权他人；它们会改变全群共用的账号与工具）",
                "/pan login  登录/退出统一入口（发送 /pan login 查看登录菜单）",
                "/pan pcs  修复/更新 BaiduPCS-Go（首次登录或下载会自动安装，通常无需手动执行）",
                "/pan pcs git  强制直连 GitHub 官方原始链接（不用代理、不用镜像）",
                "/pan pcs <代理URL>  通过加速代理下载并保存（如 https://gh-proxy.org/）",
                "/pan pcs off  清除已保存的加速代理",
            ]
            yield event.plain_result("\n".join(help_lines))
            return

        if parts[0].lower() == "login" and not self._is_plugin_admin(event):
            # 登录/退出改的是全群共用的那一个百度账号：任何人 /pan login 0 就能把账号注销，
            # 或用 /pan login 3/4 把账号换成自己的（之后所有人的下载都转存进攻击者网盘）。
            # 因此与 /pan pcs 一样按管理类命令处理；这里放在 exe 自动下载之前，避免普通用户
            # 仅靠发一条 login 就触发二进制下载。
            yield event.plain_result(
                "⛔ 登录/退出仅管理员可用：该操作会影响全群共用的百度账号。\n"
                "💡 若插件尚未登录或提示工具缺失，请联系管理员执行 /pan login"
                "（管理员可在插件配置「插件管理员」中授权你操作）。")
            return

        if parts[0].lower() == "pcs":
            # 该命令会主动下载并替换机器人本地运行的可执行文件，也能改写下载来源
            # （加速镜像/代理），属管理类操作：普通用户只使用登录时自动触发、
            # 来源不可更改的下载，因此这里要求管理员身份
            if not self._is_plugin_admin(event):
                yield event.plain_result(
                    "⛔ /pan pcs 仅管理员可用。\n"
                    f"💡 普通用户无需手动操作：首次登录或下载时插件会自动安装所需的 {_BPCS_EXE_NAME}，仅在安装失败或需要换源时才用 /pan pcs。"
                )
                return
            state.auto_dl_failed = False  # 手动下载即重试自动下载标记
            if len(parts) > 1:
                arg2 = parts[1]
                if arg2 == "git":
                    # 强制只走 GitHub 官方原始链接直连：不用代理、也不用加速镜像
                    yield event.plain_result("⏳ 正在从 GitHub 官方 release 直连下载最新版 BaiduPCS-Go...")
                    result = await asyncio.to_thread(_download_github_exe, "", 3, False,
                                                     self._allow_insecure_tls())
                    if "ok" in result:
                        yield event.plain_result(
                            f"✅ {_BPCS_EXE_NAME} 下载成功！现在可以使用 /pan login 等命令了。"
                            + _digest_note(result)
                        )
                    else:
                        yield event.plain_result(
                            f"❌ 下载失败: {result.get('error', '未知错误')}\n"
                            "💡 网络不通时可改用 /pan pcs <加速镜像地址> 通过镜像下载，例如 /pan pcs https://gh-proxy.org/"
                        )
                    return
                if arg2.lower() == "off":
                    # 清除已保存的加速代理，回到「自动挑选可用镜像」的默认下载方式
                    state.github_proxy = ""
                    try:
                        os.remove(_GITHUB_PROXY_FILE)
                    except OSError:
                        pass  # 本来就没保存过代理
                    yield event.plain_result("🗑️ 已清除已保存的加速代理，回到自动挑选可用加速镜像的下载方式。")
                elif arg2.lower().startswith(("http://", "https://")):
                    # 保存并走指定加速代理下载
                    set_err = _set_github_proxy(arg2)
                    if set_err:
                        yield event.plain_result(f"❌ {set_err}")
                        return
                else:
                    yield event.plain_result("用法: /pan pcs [git|off|<加速镜像地址>]")
                    yield event.plain_result("  /pan pcs              修复/更新工具（通常无需手动执行：首次登录或下载会自动安装）")
                    yield event.plain_result("  /pan pcs git          强制直连 GitHub 官方原始链接（不用代理、不用镜像）")
                    yield event.plain_result("  /pan pcs <镜像地址>   指定加速镜像下载并保存（如 https://gh-proxy.org/，之后的自动安装也生效）")
                    yield event.plain_result("  /pan pcs off          清除已保存的加速代理，回到自动挑选镜像")
                    return
            # 默认流程：GitHub 官方 latest release；已保存代理则只走它，否则直连失败后自动挑选可用镜像
            via = f"加速代理 {state.github_proxy} " if state.github_proxy else ""
            yield event.plain_result(f"⏳ 正在{via}从 GitHub 官方 release 下载最新版 BaiduPCS-Go...（网络不通时会自动挑选可用加速镜像，可能稍慢）")
            result = await asyncio.to_thread(_download_github_exe, None, 3, True,
                                             self._allow_insecure_tls())
            if "ok" in result:
                used = f"（via 加速镜像 {result['via']}）" if result.get("via") else ""
                saved = " 加速代理已保存，登录时自动下载也会使用。" if state.github_proxy else ""
                yield event.plain_result(
                    f"✅ {_BPCS_EXE_NAME} 下载成功{used}！现在可以使用 /pan login 等命令了。{saved}"
                    + _digest_note(result)
                )
            else:
                yield event.plain_result(f"❌ 下载失败: {result.get('error', '未知错误')}")
            return

        # 登录菜单是纯文本，不需要 BaiduPCS-Go，先于 exe 校验直接展示
        if parts[0].lower() == "login" and (len(parts) < 2 or parts[1].lower() in ("help", "-h")):
            yield event.plain_result(self._login_menu())
            return

        if parts[0] == "look":
            cached_tree = self._cache_get(uid)["tree"]
            if cached_tree:
                yield event.plain_result(cached_tree)
            else:
                yield event.plain_result("请先使用 /pan <链接> [密码] 查看目录")
            return

        if parts[0].lower() == "status":
            show_all = len(parts) > 1 and parts[1].lower() in ("all", "全部")
            if show_all and not self._is_plugin_admin(event):
                yield event.plain_result("⛔ 只有管理员可以查看全部任务；普通用户只能看自己的进度（/pan status）")
                return
            yield event.plain_result(self._render_download_status(uid, show_all))
            return

        if parts[0].lower() == "send":
            async for result in self._send_local_dispatch(event, parts, uid):
                yield result
            return

        if parts[0].lower() == "quota":
            admin = self._is_plugin_admin(event)
            if len(parts) > 1 and parts[1].lower() == "reset":
                if not admin:
                    yield event.plain_result("⛔ 重置用量仅管理员可用")
                    return
                target = parts[2] if len(parts) > 2 else uid
                _usage_reset(target)
                yield event.plain_result(f"✅ 已重置用户 {target} 的今日用量")
                return
            target = parts[1] if len(parts) > 1 else uid
            if target != uid and not admin:
                yield event.plain_result("⛔ 只能查看自己的用量；管理员可查看他人")
                return
            usage = _usage_get(target)
            lines = [f"📊 用户 {target} 今日下载：{usage['count']} 次 / "
                     f"{_format_size(str(usage['bytes']))}"]
            if self._user_daily_limit > 0:
                lines.append(f"次数上限：{self._user_daily_limit} 次")
            if self._user_daily_mb > 0:
                lines.append(f"流量上限：{self._user_daily_mb} MB")
            if self._user_daily_limit <= 0 and self._user_daily_mb <= 0:
                lines.append("当前未设置每用户配额")
            yield event.plain_result("\n".join(lines))
            return

        if parts[0].lower() == "resume":
            admin = self._is_plugin_admin(event)
            candidates = self._resume_candidates(uid, admin)
            if len(parts) < 2:
                yield event.plain_result(self._render_resume_list(candidates, admin))
                return
            raw = parts[1].strip()
            if not raw.isdigit():
                yield event.plain_result("用法: /pan resume [序号]；不带序号先查看未完成列表")
                return
            index = int(raw)
            if index < 1 or index > len(candidates):
                yield event.plain_result(f"❌ 序号超出范围（当前列表 {len(candidates)} 项）")
                return
            meta = candidates[index - 1].get("meta") or {}
            resume = meta.get("resume") or {}
            kind = str(resume.get("kind") or "")
            if kind not in ("chat", "share"):
                yield event.plain_result("这个文件没有可用的分享来源，无法在聊天里续下；可在视图里点「继续下载」")
                return
            surl = str(resume.get("surl") or "")
            pwd = str(resume.get("pwd") or "")
            path = str(resume.get("path") or "")
            if not surl:
                yield event.plain_result("续下信息不完整，请重新发起下载")
                return
            dl_key = f"resume:{uid}:{path or surl}"
            if dl_key in self._active_downloads or dl_key in self._pending_jobs:
                yield event.plain_result(_MSG_BUSY)
                return
            self._spawn_background_job(
                self._job_download_and_send(event, uid, dl_key, path, surl, pwd),
                dl_key, uid, path or "全部文件")
            yield event.plain_result("✅ 已开始续下，完成后会把文件发到这里")
            return

        if parts[0].lower() == "clean":
            if not self._is_plugin_admin(event):
                yield event.plain_result("⛔ /pan clean 仅管理员可用（会删除本地或全群共用网盘里的临时文件）")
                return
            target = parts[1].lower() if len(parts) > 1 else ""
            if target in ("local", "本地"):
                count = await asyncio.to_thread(_cleanup_local_dir)
                yield event.plain_result(f"✅ 本地清理完成：删除 {count} 个文件/临时文件")
                return
            if target in ("cloud", "网盘"):
                count = await asyncio.to_thread(self._cleanup_cloud, 0)
                views = await asyncio.to_thread(self._cleanup_view_temp_dirs)
                yield event.plain_result(
                    f"✅ 网盘清理完成：删除 {count} 个插件临时目录、{views} 个 view-* 临时目录")
                return
            if target in ("temp", "临时"):
                views = await asyncio.to_thread(self._cleanup_view_temp_dirs)
                yield event.plain_result(f"✅ 已清理 {views} 个 view-* 临时目录")
                return
            if target in ("all", "全部"):
                local_count = await asyncio.to_thread(_cleanup_local_dir)
                cloud_count = await asyncio.to_thread(self._cleanup_cloud, 0)
                views = await asyncio.to_thread(self._cleanup_view_temp_dirs)
                yield event.plain_result(
                    f"✅ 清理完成：本地 {local_count} 个文件/临时文件，网盘 {cloud_count} 个临时目录、{views} 个 view-* 目录")
                return
            yield event.plain_result(
                "用法: /pan clean local|cloud|all\n"
                "  local  清理插件下载到本地的文件与过期临时文件\n"
                "  cloud  清理插件在网盘里创建的转存/临时目录\n"
                "  temp   只清理残留的 view-* 临时目录\n"
                "  all    两者都清理（仅管理员可用）")
            return

        # 与上面的权限门保持同样的大小写处理，否则 /pan LOGIN 会绕过分发被当成分享链接解析
        if parts[0].lower() == "login":
            if not _ensure_bpcs_exe():
                yield event.plain_result("⏳ 首次使用，正在自动下载 BaiduPCS-Go（仅需一次，之后直接可用）...")
                install_err = await self._ensure_bpcs_ready()
                if install_err:
                    yield event.plain_result(install_err)
                    return
            async for r in self._login_dispatch(event, parts):
                yield r
            return

        # down 与 download 等价：参数是分享链接时，先解析目录再自动下载整个分享
        if parts[0].lower() in ("down", "download"):
            rest = " ".join(parts[1:])
            # 只有明确的分享链接/分享文案才按「一键下载整个分享」处理：
            # 单纯几个字母的文件名（如 test）不能被当成裸 surl，否则会误转存别的内容
            one_shot_surl, _ = parse_share_link(rest)
            if one_shot_surl:
                one_shot_surl, one_shot_pwd = self._normalize_link(rest, "")
                if not _ensure_bpcs_exe():
                    yield event.plain_result("⏳ 首次使用下载功能，正在自动下载 BaiduPCS-Go（仅需一次，之后直接可用）...")
                    install_err = await self._ensure_bpcs_ready()
                    if install_err:
                        yield event.plain_result(install_err)
                        return
                dl_key = f"{uid}:down:all:{one_shot_surl}"
                if dl_key in self._active_downloads or dl_key in self._pending_jobs:
                    yield event.plain_result(_MSG_BUSY)
                    return
                # 先解析：链接失效、提取码错误在这里直接报错，不会先回「已受理」再失败；
                # 与查看链接同样先确认没有别的下载在跑，避免把缓存换成另一个分享
                blocked = self._check_switch_allowed(one_shot_surl, uid)
                if blocked:
                    yield event.plain_result(f"❌ {blocked}")
                    return
                yield event.plain_result("⏳ 正在解析分享目录...")
                result = await asyncio.to_thread(self._transfer_and_list, one_shot_surl, one_shot_pwd, uid)
                if "error" in result:
                    yield event.plain_result(f"❌ {result['error']}")
                    return
                # 解析完交给后台任务下载（与 AI 工具 pan_download_all 同一条链路）：
                # 命令本身不阻塞到下载结束，任务完成/失败会把结果直接发到当前会话
                self._spawn_background_job(self._job_download_and_send(
                    event, uid, dl_key, "", "", one_shot_pwd, one_shot_surl), dl_key, uid, "全部文件")
                yield event.plain_result(
                    "✅ 已解析分享并开始下载全部内容（目录树已缓存，可用 /pan look 查看）。"
                    "若前面已有下载任务，本次会先排队；完成后把文件直接发到这里")
                return

            # 下载文件夹或单个文件（自动识别类型）；使用本用户缓存的链接与目录树
            cached = self._cache_get(uid)
            if not cached["surl"]:
                yield event.plain_result("请先使用 /pan <链接> [密码] 查看目录")
                return
            if len(parts) < 2:
                yield event.plain_result(
                    "用法: /pan down <序号或路径>（先 /pan <链接> 查看目录），"
                    "或 /pan download <链接> [密码] 直接下载整个分享")
                return
            # 路径可能含空格，拼回完整参数；纯数字（如 3）按目录树序号解析
            dl_path, sel_err = self._resolve_tree_selection(cached, " ".join(parts[1:]))
            if sel_err:
                yield event.plain_result(f"❌ {sel_err}")
                return
            if not _ensure_bpcs_exe():
                yield event.plain_result("⏳ 首次使用下载功能，正在自动下载 BaiduPCS-Go（仅需一次，之后直接可用）...")
                install_err = await self._ensure_bpcs_ready()
                if install_err:
                    yield event.plain_result(install_err)
                    return
            # 用解析后的路径做去重键：同一项无论是用序号还是完整路径发起的，都视作同一个下载
            dl_key = f"{uid}:down:{dl_path}"
            logger.info(f"[baidu_netdisk] on_pan down: dl_path={dl_path}, progress_enabled={self._progress_enabled}")
            # 同一用户的下载串行执行 + 全局并发上限：锁、通道、去重键都由 worker 结束时释放，
            # 本协程被取消（插件重载、框架关闭命令生成器）也不会提前放锁（见 _DownloadGuard）
            try:
                guard, queued = await self._begin_download(uid, dl_key, dl_path)
            except _DuplicateDownloadError:
                logger.warning(f"[baidu_netdisk] ⚠️ on_pan: duplicate download blocked: {dl_key}")
                yield event.plain_result(_MSG_BUSY)
                return
            except _QuotaExceededError as e:
                logger.warning(f"[baidu_netdisk] ⚠️ on_pan: 用户超出配额: {e}")
                yield event.plain_result(f"⛔ {e}")
                return
            dl_future = None
            try:
                # 传入已校验的链接：缓存若在转存前被并发的「查看其他链接」覆盖，
                # 宁可报错让用户重来，也不能把另一个分享的同名文件下发（见 expected_surl）
                tr = await asyncio.to_thread(self._ensure_transferred_sync, dl_path, uid, cached["surl"])
                if "error" in tr:
                    yield event.plain_result(f"❌ {tr['error']}")
                    return
                # 自动识别类型（目录树已给出 is_dir）：下载前先告知用户是文件夹还是文件
                kind = "文件夹" if tr.get("is_dir") else "文件"
                yield event.plain_result(f"⏳ 正在下载{kind}: {dl_path} ...")
                self._set_download_phase(dl_key, "下载中")
                prog_q = queue.Queue()
                if queued:
                    yield event.plain_result(
                        f"⏳ 当前下载任务已满（上限 {_MAX_CONCURRENT_DOWNLOADS} 个），"
                        "本次已排队，前面的任务结束后自动开始...")
                dl_future = guard.start(
                    download_from_cloud, tr["name"], self._get_max_mb(), prog_q,
                    self._cloud_dir_for(uid), _user_bucket(uid), False, True,
                    {"kind": "chat", "surl": cached["surl"], "pwd": cached["pwd"],
                     "path": dl_path, "uid": uid},
                    self._download_controls.get(dl_key), uid)
                share_url = f"https://pan.baidu.com/s/{cached['surl']}"
                consumed: dict = {"by_command": False}

                def _fallback_delivery(fut: asyncio.Future) -> None:
                    # 命令被框架中断（生成器关闭、插件重载）时 await 会被取消，下载结果就再没人发送。
                    # 这里只约一个「稍后确认」的定时器（不立刻建任务）：命令正常接手时它什么都不做，
                    # 被中断时才建补发任务，避免与正常路径重复发送
                    asyncio.get_running_loop().call_later(
                        1.0, self._schedule_interrupt_delivery,
                        event, guard, consumed, share_url, dl_path)

                dl_future.add_done_callback(_fallback_delivery)
                # 先给下载线程 1 秒把 _info 放进队列（理由同 _watch_download_progress）
                await self._interruptible_sleep(dl_future, 1)
                file_info = None
                _last_prog_size = None
                _last_prog_time = None
                while not dl_future.done():
                    file_info, text = _next_progress(prog_q, file_info)
                    if file_info:
                        self._note_download_progress(dl_key, file_info)
                    if text is not None and self._progress_enabled:
                        yield event.plain_result(text)
                    # 监控本地文件大小：进度消息只在开启时发送，状态查询始终更新
                    if file_info and not dl_future.done():
                        fname, total = file_info[0], file_info[1]
                        current = _get_local_file_size(fname)
                        # 如果 total==0 但本地文件有大小，用本地文件大小作为 total
                        if total <= 0 and current > 0:
                            total = current
                            file_info = (fname, total) + tuple(file_info[2:])
                            self._note_download_progress(dl_key, file_info)
                        if current > 0 and total > 0:
                            now = time.time()
                            if _last_prog_time is None or now - _last_prog_time >= 1.0:
                                if _last_prog_size is not None and _last_prog_time is not None:
                                    dt = now - _last_prog_time
                                    if dt > 0:
                                        speed_bps = (current - _last_prog_size) / dt
                                        speed_str = f"{speed_bps/1024/1024:.2f} MB/s" if speed_bps >= 1024*1024 else f"{speed_bps/1024:.1f} KB/s"
                                        remain = (total - current) / speed_bps if speed_bps > 0 else 0
                                        if remain >= 3600:
                                            eta = f"{remain/3600:.1f}h"
                                        elif remain >= 60:
                                            eta = f"{remain/60:.1f}m"
                                        else:
                                            eta = f"{remain:.0f}s"
                                        _last_prog_size = current
                                        _last_prog_time = now
                                        pct = min(current / total * 100, 100.0)
                                        if self._progress_enabled:
                                            yield event.plain_result(f"⏬ {pct:.1f}%  {speed_str}  ETA {eta}")
                                        if current >= total:
                                            if self._progress_enabled:
                                                yield event.plain_result("✅ 下载完成，正在发送...")
                                            break
                                else:
                                    _last_prog_size = current
                                    _last_prog_time = now
                    await self._interruptible_sleep(dl_future, self._progress_interval)
                dl = await dl_future
                consumed["by_command"] = True  # 命令自己会发送，兜底补发到此为止
                logger.info(f"[baidu_netdisk] on_pan down: download complete, dl={dl}")
                if "error" in dl:
                    logger.error(f"[baidu_netdisk] ❌ on_pan down: download error: {dl['error']}")
                    yield event.plain_result(f"❌ {dl['error']}")
                else:
                    if dl.get("is_dir"):
                        # 文件夹不能直接发送：≤阈值逐个发，否则打包 zip，超限则降级为路径+清单。
                        # notify=False：这里会把返回文本 yield 给用户，内部再发一次就是重复发送
                        yield event.plain_result(
                            await self._send_folder(event, dl, share_url, notify=False))
                    else:
                        # 走统一发送策略：平台适配（onebot/official/other）、大小限制、
                        # 发送失败回退分享链接、上传超时只说「稍后送达」都由 _send_file 处理
                        result = await self._send_file(event, dl, share_url)
                        if result == _SEND_OK:
                            self._remove_local_after_send(dl)
                        elif result == _SEND_FAILED:
                            yield event.plain_result(
                                f"📁 发送未成功，文件已保存到本地：{dl['name']}（可用 /pan send 重新发送）")
            finally:
                if dl_future is None:
                    guard.abandon()  # worker 还没启动，立即归还锁与下载通道
                elif not dl_future.done():
                    # 命令被中断（插件重载/框架关闭生成器）时 worker 仍会把文件下完，
                    # 结果由 _fallback_delivery 挂的补发任务送出；这里只留一条日志便于排查
                    logger.warning("[baidu_netdisk] ⚠️ 命令被中断，下载仍在后台继续，完成后会自动补发结果; "
                                   f"文件在下载目录 {state.download_dir} 下按网盘路径查找")
            return

        if parts[0].lower() == "pick":
            query = " ".join(parts[1:]).strip()
            if not query:
                yield event.plain_result("用法: /pan pick <描述>（先 /pan <链接> 查看目录）\n"
                                         "例如: /pan pick 下载所有 PDF 和文档")
                return
            if not self._cache_get(uid)["items"]:
                yield event.plain_result("请先使用 /pan <链接> [密码] 查看目录，再用 /pan pick 挑选")
                return
            if not _ensure_bpcs_exe():
                yield event.plain_result("⏳ 首次使用下载功能，正在自动下载 BaiduPCS-Go（仅需一次，之后直接可用）...")
                install_err = await self._ensure_bpcs_ready()
                if install_err:
                    yield event.plain_result(install_err)
                    return
            yield event.plain_result("⏳ 正在让模型从目录中挑选...")
            picked_nums, pick_err = await self._pick_with_ai(uid, query)
            if pick_err:
                yield event.plain_result(pick_err)
                return
            accepted, skipped = self._spawn_picked_downloads(event, uid, picked_nums)
            if not accepted:
                yield event.plain_result(
                    "这些项目已经在下载中，可用 /pan status 查看进度" if skipped else "❌ 没有可下载的项目")
                return
            names = "、".join(accepted[:5]) + ("…" if len(accepted) > 5 else "")
            tail = f"；另有 {skipped} 项已在下载中" if skipped else ""
            yield event.plain_result(
                f"✅ 已受理 {len(accepted)} 项下载：{names}{tail}\n"
                "任务在后台排队执行，完成后把文件发到这里；可用 /pan status 查看进度")
            return

        # 默认: /pan <链接> [密码] → 查看目录树（整串交给 _normalize_link 统一解析）
        surl, pwd = self._normalize_link(" ".join(parts), "")

        if not surl:
            yield event.plain_result(f"❌ {_MSG_BAD_LINK}")
            return

        blocked = self._check_switch_allowed(surl, uid)
        if blocked:
            yield event.plain_result(f"❌ {blocked}")
            return

        yield event.plain_result("⏳ 正在获取目录结构...")
        result = await asyncio.to_thread(self._transfer_and_list, surl, pwd, uid)
        if "error" in result:
            yield event.plain_result(f"❌ {result['error']}")
        else:
            yield event.plain_result(result["text"])

    async def terminate(self) -> None:
        """插件被禁用/重载时调用（框架约定，见 core/star/base.py）。

        下载线程与 BPCS 子进程无法被安全中断，所以这里不强行取消，只把在途任务数写进日志：
        否则重载后用户看到的是「命令没反应」，管理员在日志里也找不到线索。"""
        await super().terminate()
        for task in list(self._send_list_timers.values()):
            task.cancel()
        self._send_list_timers.clear()
        self._send_list_msgs.clear()
        if self._background_tasks:
            logger.warning(f"[baidu_netdisk] ⚠️ 插件卸载时仍有 {len(self._background_tasks)} 个"
                           "后台下载/转存任务在跑，它们会继续执行但结果不会发送")
