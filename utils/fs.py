"""工具层：原子写、JSON 读改写事务、通知/清单、目录遍历与本地文件判定。"""

import contextlib
import hashlib
import json as _json
import os
import threading
import time
from collections.abc import Callable, Iterator

from astrbot.api import logger

from ..domain.constants import _DAILY_TICK_SECONDS, _IS_WINDOWS, USER_DIR_MODE_RAW
from ..domain.paths import _FILE_WRITE_LOCK, _MANIFEST_LOCK, _MANIFEST_PATH, _NOTICE_LOCK, _NOTICE_MAX_CHARS, _NOTICE_MAX_PER_USER, _NOTICE_PATH
from ..domain.state import state


def _atomic_write(path: str, text: str, mode: int | None = None) -> None:
    """原子写入文本：先写同目录的 .tmp，再 os.replace 覆盖目标文件。

    直接 open(..., "w") 会先把原文件截断再逐块写：进程在写入途中被中断（重启、OOM）
    就会留下半个文件，下次读取直接解析失败。

    mode 非空时给临时文件设权限再 replace：os.replace 会把临时文件的权限带到目标文件上，
    而 open() 新建临时文件走的是 umask（通常 0644），用它覆盖 0600 的凭证文件等于降权。"""
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    tmp = f"{path}.tmp"
    with _FILE_WRITE_LOCK:
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            if mode is not None:
                os.chmod(tmp, mode)
            os.replace(tmp, path)
        except OSError:
            # 写失败时清掉半截临时文件；原文件因尚未 replace 而保持完整
            with contextlib.suppress(OSError):
                os.remove(tmp)
            raise

def _atomic_write_json(path: str, data: object, indent: int = 2,
                       mode: int | None = None) -> None:
    """原子写入 JSON（UTF-8、保留中文可读）。"""
    _atomic_write(path, _json.dumps(data, ensure_ascii=False, indent=indent), mode)

_SKIP_WRITE: object = object()  # transform 返回它表示「本次无需落盘」（见 _write_json_locked）

def _read_json(path: str, default: object) -> object:
    """读 JSON 文件，缺失/损坏/格式不符时返回 default。

    各存储的字段清洗（历史格式兼容、类型归一）留在各自调用方，这里只管读与兜底。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return _json.load(f)
    except Exception:
        return default

def _write_json_locked(path: str, lock: threading.Lock, transform: Callable, log_tag: str) -> None:
    """在锁内完成「读 → 改 → 原子写」的事务。

    读-改-写必须整体串行：两个并发下载各自「读到旧数据再写回」会丢掉对方刚写入的内容。
    transform 接收当前数据、返回要写回的新数据；返回 _SKIP_WRITE 表示本次无需落盘
    （例如没有待补发项时不该凭空创建文件）。

    除 OSError 外还吞掉序列化错误（TypeError/ValueError）：调用方都在下载完成这类
    不允许失败的主流程里，落盘失败只该记一条警告，不该把整条下载链路带崩。"""
    with lock:
        data = transform(_read_json(path, {}))
        if data is _SKIP_WRITE:
            return
        try:
            _atomic_write_json(path, data)
        except (OSError, TypeError, ValueError) as e:
            logger.warning(f"[baidu_netdisk] ⚠️ {log_tag}: {e}")

def _notice_queue(uid: str, text: str) -> None:
    """记录一条发送失败的最终结果，等该用户下次交互时补发。

    机器人掉线 / 会话过期时，一次发送失败就意味着用户既拿不到文件也拿不到原因；
    重试之外再落盘一份，用户下次说话时还能看到。"""
    if not uid or not text:
        return

    def _add(notices: object) -> dict:
        data = _clean_notices(notices)
        items = data.setdefault(uid, [])
        items.append(text[:_NOTICE_MAX_CHARS])
        del items[:-_NOTICE_MAX_PER_USER]
        return data

    _write_json_locked(_NOTICE_PATH, _NOTICE_LOCK, _add, "保存待补发结果失败")

def _notice_take(uid: str) -> list[str]:
    """取出并清除该用户的待补发结果；没有待补发项时不落盘。"""
    taken: list[str] = []

    def _pop(notices: object) -> object:
        data = _clean_notices(notices)
        items = data.pop(uid, [])
        if not items:
            # 没有东西可取就不写：这个函数每次 /pan 都会被调用，无条件写会让每条
            # 命令都多一次写盘，还会把不存在的文件凭空创建成 {}、把损坏文件覆盖成 {}
            return _SKIP_WRITE
        taken.extend(items)
        return data

    _write_json_locked(_NOTICE_PATH, _NOTICE_LOCK, _pop, "保存待补发结果失败")
    return taken

def _clean_notices(data: object) -> dict:
    """把落盘的待补发数据归一成 `{uid: [文本]}`，丢弃历史格式里非法/空的条目。"""
    if not isinstance(data, dict):
        return {}
    return {str(k): [str(t) for t in v] for k, v in data.items()
            if isinstance(v, list) and v}

_USAGE_PATH = os.path.join(os.path.dirname(_MANIFEST_PATH), "user_usage.json")
_USAGE_LOCK = threading.Lock()

def _usage_day() -> str:
    return time.strftime("%Y-%m-%d")

def _usage_load() -> dict:
    data = _read_json(_USAGE_PATH, {})
    days = data.get("days") if isinstance(data, dict) else {}
    return days if isinstance(days, dict) else {}

def _usage_today() -> dict[str, dict]:
    """今天每个用户的下载次数与字节数（视图「今日用量」用）。"""
    day = _usage_load().get(_usage_day()) or {}
    if not isinstance(day, dict):
        return {}
    rows: dict[str, dict] = {}
    for uid, item in day.items():
        if not isinstance(item, dict):
            continue
        rows[str(uid)] = {"count": int(item.get("count") or 0),
                          "bytes": int(item.get("bytes") or 0)}
    return rows

def _usage_get(uid: str) -> dict:
    """当天该用户的下载次数与字节数。"""
    day = _usage_load().get(_usage_day()) or {}
    item = day.get(str(uid)) if isinstance(day, dict) else None
    if not isinstance(item, dict):
        return {"count": 0, "bytes": 0}
    return {"count": int(item.get("count") or 0), "bytes": int(item.get("bytes") or 0)}

def _usage_add(uid: str, count: int = 0, bytes: int = 0) -> dict:
    """累加当天用量；只保留最近 31 天，避免统计文件无限增长。"""
    uid = str(uid or "")
    if not uid or (count <= 0 and bytes <= 0):
        return _usage_get(uid)
    today = _usage_day()

    def _update(current: object) -> dict:
        days = current.get("days") if isinstance(current, dict) else {}
        days = dict(days) if isinstance(days, dict) else {}
        day = days.get(today) if isinstance(days.get(today), dict) else {}
        entry = day.get(uid) if isinstance(day.get(uid), dict) else {}
        entry["count"] = int(entry.get("count") or 0) + max(0, int(count))
        entry["bytes"] = int(entry.get("bytes") or 0) + max(0, int(bytes))
        day[uid] = entry
        days[today] = day
        keep = sorted(days)[-31:]
        return {"days": {k: days[k] for k in keep}}

    _write_json_locked(_USAGE_PATH, _USAGE_LOCK, _update, "save user usage")
    return _usage_get(uid)

def _usage_reset(uid: str) -> None:
    """清空该用户当天的统计（管理员排查/临时放行用）。"""
    uid = str(uid or "")
    if not uid:
        return
    today = _usage_day()

    def _update(current: object) -> dict:
        days = current.get("days") if isinstance(current, dict) else {}
        days = dict(days) if isinstance(days, dict) else {}
        day = days.get(today) if isinstance(days.get(today), dict) else {}
        day.pop(uid, None)
        days[today] = day
        return {"days": days}

    _write_json_locked(_USAGE_PATH, _USAGE_LOCK, _update, "reset user usage")

_CLOUD_DIRS_PATH = os.path.join(os.path.dirname(_MANIFEST_PATH), "cloud_dirs.json")
_CLOUD_DIRS_LOCK = threading.Lock()

def _cloud_dirs_load() -> dict:
    data = _read_json(_CLOUD_DIRS_PATH, {})
    dirs = data.get("dirs") if isinstance(data, dict) else {}
    return dirs if isinstance(dirs, dict) else {}

def _cloud_dirs_record(path: str) -> None:
    """登记插件在网盘里用过的转存/临时目录，供「清理网盘」按记录删除（不盲扫用户网盘）。"""
    path = str(path or "").rstrip("/")
    base = str(state.cloud_save_dir or "").rstrip("/")
    if not path or not base or not path.startswith(base + "/"):
        return
    def _update(current: object) -> dict:
        dirs = current.get("dirs") if isinstance(current, dict) else {}
        dirs = dict(dirs) if isinstance(dirs, dict) else {}
        dirs[path] = time.time()
        now = time.time()
        dirs = {p: t for p, t in dirs.items() if now - float(t or 0) < 90 * 86400}
        return {"dirs": dirs}
    _write_json_locked(_CLOUD_DIRS_PATH, _CLOUD_DIRS_LOCK, _update, "save cloud dirs")

def _cloud_dirs_drop(paths: list) -> None:
    if not paths:
        return
    drop = set(paths)
    def _update(current: object) -> dict:
        dirs = current.get("dirs") if isinstance(current, dict) else {}
        dirs = dict(dirs) if isinstance(dirs, dict) else {}
        for p in drop:
            dirs.pop(p, None)
        return {"dirs": dirs}
    _write_json_locked(_CLOUD_DIRS_PATH, _CLOUD_DIRS_LOCK, _update, "drop cloud dirs")

_EXPECTED_PATH = os.path.join(os.path.dirname(_MANIFEST_PATH), "download_expected.json")
_EXPECTED_LOCK = threading.Lock()

def _expected_load() -> dict:
    data = _read_json(_EXPECTED_PATH, {})
    files = data.get("files") if isinstance(data, dict) else {}
    return files if isinstance(files, dict) else {}

def _expected_lookup(path: str) -> dict:
    meta = _expected_load().get(path)
    return dict(meta) if isinstance(meta, dict) else {}

def _expected_record(paths: list, expected: int, resume: dict | None = None) -> None:
    """下载开始前登记「本地路径 → 预期大小 + 续下信息」，供识别未完成文件与重新下载。"""
    expected = int(expected or 0)
    clean = [p for p in paths if p and _is_inside_download_dir(p)]
    if expected <= 0 or not clean:
        return

    def _update(current: object) -> dict:
        files = current.get("files") if isinstance(current, dict) else {}
        files = dict(files) if isinstance(files, dict) else {}
        now = time.time()
        for path in clean:
            files[path] = {"expected": expected, "resume": resume or {}, "updated": now}
        # 只保留 30 天内登记过的条目，避免清单无限增长
        files = {p: v for p, v in files.items()
                 if isinstance(v, dict) and now - float(v.get("updated") or 0) < 30 * 86400}
        return {"files": files}

    _write_json_locked(_EXPECTED_PATH, _EXPECTED_LOCK, _update, "save expected sizes")

def _manifest_load() -> set:
    """读取本插件下载过的文件清单。"""
    data = _read_json(_MANIFEST_PATH, set())
    # 兼容两种历史格式：{"files": [...]} 与裸 list
    return set(data.get("files", [])) if isinstance(data, dict) else set(data)

def _manifest_save(paths: set) -> None:
    try:
        _atomic_write_json(_MANIFEST_PATH, {"files": sorted(paths)})
    except OSError as e:
        logger.warning(f"[baidu_netdisk] ⚠️ save cleanup manifest failed: {e}")

def _manifest_add(paths: list) -> None:
    """登记插件下载到本地的文件，供定时清理使用。

    只登记下载目录内的路径：清理会真删文件，越界路径（`..` 拼接、他人目录）一律拒绝。"""
    new = {p for p in paths if p}
    refused = {p for p in new if not _is_inside_download_dir(p)}
    if refused:
        logger.warning(f"[baidu_netdisk] ⚠️ 拒绝登记下载目录之外的路径: {sorted(refused)}")
        new -= refused
    if not new:
        return
    # 读-改-写整体串行（见 _write_json_locked）：否则并发下载会互相覆盖刚登记的清单
    # 落盘格式必须与 _manifest_save 一致（{"files": [...]}），否则 _manifest_load 读不回
    _write_json_locked(_MANIFEST_PATH, _MANIFEST_LOCK,
                       lambda _cur: {"files": sorted(_manifest_load() | new)}, "save cleanup manifest failed")

def _cleanup_local_dir() -> int:
    """清理本插件下载并登记过的本地文件（不会动下载目录里的其他文件）。

    同时删除超过 1 天的百度网盘临时文件（`.BaiduPCS-Go-downloading`），避免中断残留永久占盘。"""
    # 全程持锁：删除过程中若有下载完成并登记新文件，会被这里的旧快照覆盖而丢失
    with _MANIFEST_LOCK:
        paths = _manifest_load()
        if not paths:
            return
        removed = 0
        remain = set()
        for p in paths:
            if not _is_inside_download_dir(p):
                # 早期版本或异常拼接可能留下越界条目：绝不删除，并从清单里剔除
                logger.warning(f"[baidu_netdisk] ⚠️ 清理清单含下载目录之外的路径，已忽略: {p}")
                continue
            try:
                if os.path.isfile(p):
                    os.remove(p)
                    removed += 1
                elif os.path.exists(p):
                    remain.add(p)  # 目录等非普通文件，保留不动
            except OSError as e:
                logger.warning(f"[baidu_netdisk] ⚠️ cleanup skip {p}: {e}")
                remain.add(p)
        _manifest_save(remain)
    # 清理超过一天的下载临时文件（BPCS 中断残留）；不碰其他文件
    temp_removed = 0
    root = state.download_dir
    if root and os.path.isdir(root):
        cutoff = time.time() - 86400
        for cur, _dirs, names in os.walk(root):
            for name in names:
                if not name.endswith(".BaiduPCS-Go-downloading"):
                    continue
                path = os.path.join(cur, name)
                try:
                    if os.path.getmtime(path) >= cutoff:
                        continue
                    os.remove(path)
                    temp_removed += 1
                except OSError as e:
                    logger.warning(f"[baidu_netdisk] ⚠️ 清理临时文件失败 {path}: {e}")
    total = removed + temp_removed
    if total:
        logger.info(f"[baidu_netdisk] local cleanup: removed {removed} 个下载文件、{temp_removed} 个临时文件")
    return total

def _schedule_local_cleanup(hour: int) -> None:
    """安排每天定时清理本地下载文件（仅清理插件自己下载的文件）。"""
    state.local_cleanup_hour = hour
    if hour < 0 or hour > 23:
        logger.info("[baidu_netdisk] local auto-cleanup disabled")
    if state.cleanup_thread_started:
        # 线程只起一次：小时数每次循环重新读 state.local_cleanup_hour，
        # 所以设置页改完时间不用重载插件
        return
    state.cleanup_thread_started = True
    _start_daily_worker("baidupan-cleanup",
                        lambda: state.local_cleanup_hour,
                        _cleanup_local_dir)

def _start_daily_worker(name: str, hour_getter: Callable[[], int],
                        action: Callable[[], None]) -> None:
    """起一个每天定点执行 action 的守护线程。

    hour_getter 每轮重新取值（-1/非法值 = 关闭，继续空转等待），每次只睡
    最多 `_DAILY_TICK_SECONDS` 秒，所以改小时或在关闭/开启之间切换最迟一个
    tick 生效，不用重载插件；执行失败只记日志，不让线程退出。"""
    def _sleep_until(target: float, hour: int) -> bool:
        """睡到 target；期间小时数被改过就返回 True（让调用方重新算目标）。"""
        while True:
            remaining = target - time.time()
            if remaining <= 0:
                return False
            time.sleep(min(remaining, _DAILY_TICK_SECONDS))
            if hour_getter() != hour:
                return True

    def _worker() -> None:
        while True:
            hour = hour_getter()
            if hour < 0 or hour > 23:
                time.sleep(_DAILY_TICK_SECONDS)
                continue
            now = time.localtime()
            target = time.mktime((now.tm_year, now.tm_mon, now.tm_mday,
                                  hour, 0, 0, 0, 0, -1))
            if target <= time.time():
                target += 86400  # 今天已过点，排到明天
            if _sleep_until(target, hour):
                continue  # 等待期间改了时间：重新算，别按旧时刻执行
            try:
                action()
            except Exception as e:
                logger.warning(f"[baidu_netdisk] ⚠️ 定时任务 {name} 执行失败: {e}")
            time.sleep(_DAILY_TICK_SECONDS)

    threading.Thread(target=_worker, daemon=True, name=name).start()

def _user_bucket(user_id: str) -> str:
    """用户标识 → 转存子目录名（网盘转存目录与本地镜像路径共用）。

    默认 hash：稳定短哈希，不把 QQ 号等原始标识写进网盘目录名；
    配置 user_dir_mode=raw 时直接用原始标识（如 QQ 号），便于在网盘里按用户核查。"""
    raw = str(user_id or "").strip()
    if not raw:
        return "ushared"
    if state.user_dir_mode == USER_DIR_MODE_RAW:
        # 这个值会拼进网盘路径与本地目录名：原样带入 `/`、`\` 会把用户写到别的层级，
        # 所以非 [字母/数字/_/-] 一律换成 `_`；截断避免超长 ID 撑爆路径长度限制
        return "".join(c if (c.isalnum() or c in "_-") else "_" for c in raw)[:64]
    return "u" + hashlib.blake2b(raw.encode("utf-8"), digest_size=6).hexdigest()

def _iter_file_stats(root: str) -> Iterator[tuple[str, os.stat_result]]:
    """遍历目录下所有文件，产出 (绝对路径, stat)，跳过遍历中消失/无权限的文件。

    三处「快照 / 收集 / 比对新增」重复了同一段 os.walk + OSError 容错，
    统一走这里；容错语义（单个文件 stat 失败不影响整次遍历）必须保持一致。"""
    for cur, _, names in os.walk(root):
        for n in names:
            p = os.path.join(cur, n)
            try:
                yield p, os.stat(p)
            except OSError:
                continue  # 遍历途中被删除或不可读，跳过该文件而非中断整次收集

def _path_in_bucket(dirpath: str, bucket: str) -> bool:
    """判断某个**目录**是否落在本次下载的隔离子目录（bucket）内；bucket 为空视为全部命中。

    统一反斜杠后按路径分量比较，因此 bucket 名恰好出现在文件名里不会造成误命中——
    所以调用方传目录，不要传文件路径。"""
    return not bucket or bucket in dirpath.replace("\\", "/").split("/")

def _snapshot_local_files(root: str) -> dict:
    """记录目录下每个文件的 (大小, mtime)，用于判断哪些文件是本次下载产生的。"""
    snap = {}
    if not root or not os.path.isdir(root):
        return snap
    for p, st in _iter_file_stats(root):
        snap[p] = (st.st_size, st.st_mtime_ns)
    return snap

def _recent_files(root: str, limit: int = 50, max_scan: int = 3000, bucket: str = "") -> list:
    """按修改时间倒序收集目录下最近的若干文件（供 WebUI 视图与 /pan send 使用）。

    bucket 非空时只收该隔离子目录下的文件（普通用户只能看到/重发自己的文件）。
    `.BaiduPCS-Go-downloading` 是 BPCS 的下载临时文件：同一路径已有正式文件时并入正式
    文件并标记 partial，不单独占一条记录；只有正式文件不存在时才单独展示。"""
    if not root or not os.path.isdir(root):
        return []
    suffix = ".BaiduPCS-Go-downloading"
    found: dict[str, dict] = {}
    temps: dict[str, dict] = {}
    scanned = 0
    for cur, _dirs, names in os.walk(root):
        if bucket and not _path_in_bucket(cur, bucket):
            continue  # 继续向下遍历，只是这一层不算
        for name in names:
            scanned += 1
            if scanned > max_scan:
                break
            path = os.path.join(cur, name)
            try:
                st = os.stat(path)
            except OSError:
                continue
            if name.endswith(suffix):
                final_path = path[:-len(suffix)]
                temps[final_path] = {
                    "name": os.path.basename(final_path), "path": path,
                    "size": st.st_size, "mtime": st.st_mtime, "partial": True,
                }
            else:
                found[path] = {
                    "name": name, "path": path, "size": st.st_size,
                    "mtime": st.st_mtime, "partial": False,
                }
        if scanned > max_scan:
            break
    for final_path, temp_entry in temps.items():
        if final_path in found:
            found[final_path]["partial"] = True
        else:
            found[final_path] = temp_entry
    ordered = sorted(found.values(), key=lambda item: item["mtime"], reverse=True)
    return ordered[:max(0, int(limit))]

def _collect_files_under(root: str) -> list:
    """收集目录下所有文件为 {path, name, size}。"""
    return [{"path": p, "name": os.path.basename(p), "size": st.st_size}
            for p, st in _iter_file_stats(root)]

def _collect_files_in_named_dirs(root: str, dir_name: str, since: float) -> list:
    """收集 root 下名为 dir_name 的目录里、本次下载开始后写过的文件。

    BPCS 在不同版本/平台上不保证保留完整远端路径：按远端路径镜像定位不到时，用
    「同名目录 + 文件修改时间晚于下载开始」兜底，避免文件夹下载明明成功却报
    「未找到本次下载的文件」。只认 since 之后写过的文件，早先的同名目录不算。"""
    if not root or not dir_name or not os.path.isdir(root):
        return []
    found: dict[str, dict] = {}
    for cur, dirs, _files in os.walk(root):
        if dir_name not in dirs:
            continue
        target = os.path.join(cur, dir_name)
        for item in _collect_files_under(target):
            path = item["path"]
            if path in found:
                continue
            try:
                if os.path.getmtime(path) < since:
                    continue
            except OSError:
                continue
            found[path] = item
    return list(found.values())

def _collect_new_files(root: str, before: dict, bucket: str = "") -> list:
    """收集 root 下相对 before 快照「新增或内容有变化」的文件，即本次下载产生的文件。

    bucket 非空时只认该子目录下的文件：转存目录按用户隔离，bucket 未命中说明本地目录
    结构与预期不符，此时宁可返回空（上层报「未找到本次下载的文件」）也不能回退成
    「下载期间所有变化过的文件」——那正是并发下载时把他人文件当成自己的发出去的路径。"""
    matched, others = [], []
    for p, st in _iter_file_stats(root):
        if before.get(p) == (st.st_size, st.st_mtime_ns):
            continue  # 下载前已存在且大小/时间未变，不是本次产生的
        # 按「所在目录」分类而非文件路径：bucket 是目录名，用文件路径判断会让
        # 名字恰好等于 bucket 的文件被误算进本次结果
        target = matched if _path_in_bucket(os.path.dirname(p), bucket) else others
        target.append({"path": p, "name": os.path.basename(p), "size": st.st_size})
    if bucket:
        return matched
    return matched or others

def _validate_remote_path(path: str) -> str:
    """用户/远程给出的网盘路径能否安全用于本地路径拼接；返回错误描述，合法返回空串。

    网盘路径本身是规范化的，正常不会出现上一级引用（`..`）；而 Windows 上 `\\` 是路径
    分隔符，远程文件名里的 `\\` 会让本地镜像路径跑到下载目录之外——登记进清理清单就等于
    让定时任务真去删那个路径。"""
    if not path:
        return ""
    parts = [p for p in path.replace("\\", "/").split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        return "路径包含上一级目录引用（..），已拒绝"
    if _IS_WINDOWS and "\\" in path:
        return "路径包含反斜杠，Windows 上无法安全下载该文件"
    return ""

def _is_inside_download_dir(path: str) -> bool:
    """路径是否落在下载目录内（`..` 与符号链接都先 realpath 归一化再比较）。"""
    if not state.download_dir or not path:
        return False
    try:
        root = os.path.realpath(state.download_dir)
        return os.path.commonpath([root, os.path.realpath(path)]) == root
    except (OSError, ValueError):
        return False  # 不同盘符（Windows）等无法比较的情况一律视为越界
