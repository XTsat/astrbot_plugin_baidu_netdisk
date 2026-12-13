"""核心层：QQ 闪传上传。

闪传是 NapCat / SnowLuma 等 OneBot 协议端的扩展动作（`create_flash_task` /
`get_share_link`）。插件只要有一个已登录 QQ 的 OneBot 机器人实例，就能把本地文件
上传成闪传文件集，拿到 `qfile.qq.com` 分享链接后发到任意聊天平台——因此闪传不再受
「当前会话是哪个平台」限制，只受「有没有配置 QQ 机器人」限制。
"""

import asyncio
import os
from collections.abc import Awaitable, Callable
from typing import cast

from astrbot.api import logger
from astrbot.api.star import Context

from ..domain.constants import _FLASH_ACTION_TIMEOUT, _FLASH_VALIDITY_SECONDS_DEFAULT


def _as_dict(value: object) -> dict[str, object]:
    """把接口返回收敛成 dict（非 dict 一律视为空，避免各处重复 isinstance）。"""
    return cast("dict[str, object]", value) if isinstance(value, dict) else {}


def _first_str(*values: object) -> str:
    """按顺序取第一个非空字符串。"""
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _platform_name(inst: object) -> str:
    meta = getattr(inst, "meta", None)
    if not callable(meta):
        return ""
    try:
        return str(meta().name or "")
    except Exception:
        return ""


def _platform_id(inst: object) -> str:
    meta = getattr(inst, "meta", None)
    if not callable(meta):
        return ""
    try:
        return str(meta().id or "")
    except Exception:
        return ""


def _resolve_client(context: Context, platform_id: str) -> tuple[object | None, str]:
    """按配置的 ID 找到 QQ(OneBot) 平台实例并取出 call_action 客户端。

    返回 `(client, 错误文案)`；`platform_id` 留空时自动用第一个已连接的 aiocqhttp 实例。
    """
    manager = getattr(context, "platform_manager", None)
    insts = getattr(manager, "platform_insts", None)
    candidates = [inst for inst in (insts or []) if _platform_name(inst) == "aiocqhttp"]
    if not candidates:
        return None, "没有已连接的 QQ(OneBot) 机器人"

    chosen: object | None = None
    if platform_id:
        for inst in candidates:
            if _platform_id(inst) == platform_id:
                chosen = inst
                break
        if chosen is None:
            logger.warning(
                f"[baidu_netdisk] ⚠️ 闪传指定的 QQ 平台 {platform_id} 未连接，改用第一个可用的 QQ 机器人")
    if chosen is None:
        chosen = candidates[0]

    client: object | None = None
    get_client = getattr(chosen, "get_client", None)
    if callable(get_client):
        try:
            client = get_client()
        except Exception as e:
            logger.warning(f"[baidu_netdisk] ⚠️ 取 QQ 机器人客户端失败: {e}")
    if client is None:
        client = getattr(chosen, "bot", None)
    if client is None or not callable(getattr(client, "call_action", None)):
        return None, "QQ 机器人没有可用的 call_action 接口"
    return client, ""


def _result_error(resp: object) -> str:
    """从 OneBot 返回里取出错误（`result`/`retcode` 非 0 才算失败）。"""
    data = _as_dict(resp)
    code = data.get("result")
    if code is None:
        code = data.get("retcode")
        if code is None:
            code = data.get("code")
    if isinstance(code, int) and code != 0:
        return _first_str(data.get("errMsg"), data.get("message"), f"闪传接口返回错误码 {code}")
    return ""


def _extract_share(resp: object) -> tuple[str, str]:
    """从 create_flash_task / get_share_link 的返回里取 `(分享链接, fileSetId)`。

    不同协议端/版本把结果放在 `createFlashTransferResult` 里、直接铺平、或再包一层
    `data`，这里三种都兼容，取不到就返回空串由调用方决定是否再查一次。
    """
    data = _as_dict(resp)
    inner = _as_dict(data.get("createFlashTransferResult"))
    url = _first_str(data.get("shareLink"), inner.get("shareLink"))
    fileset = _first_str(
        data.get("fileSetId"), data.get("fileset_id"), inner.get("fileSetId"), inner.get("fileset_id"))
    if not url and not fileset:
        wrapped = _as_dict(data.get("data"))
        inner2 = _as_dict(wrapped.get("createFlashTransferResult"))
        url = _first_str(wrapped.get("shareLink"), inner2.get("shareLink"))
        fileset = _first_str(wrapped.get("fileSetId"), inner2.get("fileSetId"))
    return url, fileset


async def upload_via_flash(context: Context, platform_id: str, file_paths: list[str],
                           name: str = "",
                           validity_seconds: int = _FLASH_VALIDITY_SECONDS_DEFAULT) -> dict[str, object]:
    """用配置的 QQ 机器人把本地文件上传为闪传文件集。

    返回 `{"url": 分享链接, "fileset_id": 文件集 ID}`，失败返回 `{"error": 文案}`。
    文件路径必须是本地绝对路径（闪传由协议端读取本机文件，不能传下载链接）。
    """
    paths = [p for p in file_paths if isinstance(p, str) and p]
    if not paths:
        return {"error": "没有可上传的文件"}
    missing = [p for p in paths if not os.path.isfile(p)]
    if missing:
        return {"error": f"文件不存在: {missing[0]}"}

    client, err = _resolve_client(context, platform_id)
    if client is None:
        return {"error": err or "没有可用的 QQ(OneBot) 机器人"}
    call_action = cast("Callable[..., Awaitable[object]]",
                       getattr(client, "call_action"))

    try:
        resp = await asyncio.wait_for(
            call_action(
                "create_flash_task",
                files=paths if len(paths) > 1 else paths[0],
                name=name or "",
                validitySeconds=int(validity_seconds),
            ),
            timeout=_FLASH_ACTION_TIMEOUT,
        )
    except asyncio.TimeoutError:
        logger.warning("[baidu_netdisk] ⚠️ 闪传上传超时")
        return {"error": "闪传上传超时"}
    except Exception as e:
        logger.warning(f"[baidu_netdisk] ⚠️ 闪传上传失败: {e}")
        return {"error": f"闪传上传失败: {e}"}

    err_text = _result_error(resp)
    if err_text:
        logger.warning(f"[baidu_netdisk] ⚠️ 闪传上传失败: {err_text}")
        return {"error": err_text}

    url, fileset = _extract_share(resp)
    if not url and fileset:
        try:
            link_resp = await asyncio.wait_for(
                call_action("get_share_link", fileset_id=fileset),
                timeout=_FLASH_ACTION_TIMEOUT,
            )
        except Exception as e:
            logger.warning(f"[baidu_netdisk] ⚠️ 获取闪传分享链接失败: {e}")
            link_resp = None
        if link_resp is not None:
            link_err = _result_error(link_resp)
            if link_err:
                logger.warning(f"[baidu_netdisk] ⚠️ 获取闪传分享链接失败: {link_err}")
            url = _first_str(url, _as_dict(link_resp).get("shareLink"))

    if not url:
        return {"error": "闪传已上传但没拿到分享链接（协议端可能不支持闪传）"}
    logger.info(f"[baidu_netdisk] 闪传成功: fileset={fileset or '未知'} url={url[:60]}")
    return {"url": url, "fileset_id": fileset}
