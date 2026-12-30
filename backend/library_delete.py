# -*- coding: utf-8 -*-
"""伽声管家 · 删除耳机歌曲（仅耳机 U 盘根目录音频文件）

安全规则：
- 只允许删除耳机 U 盘根目录（library.ROOT_PATH）下的音频文件（library.AUDIO_EXTS）；
- 拒绝路径分隔符 / 绝对路径 / 目录穿越 / 目录 / 非音频；
- 名称匹配忽略大小写，兼容 FAT32 8.3 短名（结果返回实际文件名）；
- 耳机传输队列 busy 时拒绝删除（DeleteError code=409）；
- 逐首删除，单首失败不影响其他；成功后同步移除 library_cache 对应项，
  避免慢 U 盘全量重扫，并写入 data/library_delete_log.json（最新在前，保留 200 条）。
"""
import os
import re
import threading
from datetime import datetime

from backend import library, state

MAX_BATCH = 100
LOG_KEY = "library_delete_log"
LOG_LIMIT = 200
AUDIO_HINT = "mp3/flac/aac/wav/m4a/ogg/wma"

_LOCK = threading.RLock()


class DeleteError(Exception):
    """请求级错误（带建议 HTTP 状态码，消息为中文）。"""

    def __init__(self, message, code=400):
        super().__init__(message)
        self.message = message
        self.code = code


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _safe_name(name):
    """是否只是单纯文件名（不含路径、盘符、穿越）。"""
    if not isinstance(name, str):
        return False
    name = name.strip()
    if not name or name in (".", ".."):
        return False
    if name != os.path.basename(name):
        return False
    if "/" in name or "\\" in name or ":" in name:
        return False
    if re.match(r"^[A-Za-z]:", name):
        return False
    return True


def _list_root_audio(root):
    """扫描根目录音频文件，返回 (casefold 表, 错误消息或 None)。"""
    table = {}
    try:
        with os.scandir(root) as it:
            for entry in it:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        continue
                    ext = os.path.splitext(entry.name)[1].lower()
                    if ext not in library.AUDIO_EXTS:
                        continue
                    st = entry.stat()
                    table[entry.name.casefold()] = {
                        "name": entry.name,
                        "path": entry.path,
                        "size": int(st.st_size),
                    }
                except OSError:
                    continue
    except FileNotFoundError:
        return None, "未检测到耳机 U 盘（F:），请连接耳机后重试"
    except OSError as exc:
        return None, f"读取耳机 U 盘失败，请检查连接后重试（{exc.strerror or exc}）"
    return table, None


def _friendly_error(exc):
    if isinstance(exc, PermissionError):
        return "文件正在使用中（可能正在播放），请先停止播放后重试"
    if isinstance(exc, FileNotFoundError):
        return "文件不存在（可能已被删除）"
    if isinstance(exc, OSError):
        if getattr(exc, "winerror", None) in (32, 33):
            return "文件正在使用中（可能正在播放），请先停止播放后重试"
        return f"删除失败：{exc.strerror or exc}"
    return f"删除失败：{exc}"


def _refresh_cache_after_delete(actual_names):
    """从 library_cache 移除已删除项（其余缓存保持可命中，避免慢盘重扫）。"""
    try:
        cache = state.load_json("library_cache", None)
        if not isinstance(cache, dict) or not isinstance(cache.get("items"), list):
            return
        gone = {n.casefold() for n in actual_names}
        old_items = cache["items"]
        new_items = [it for it in old_items
                     if str(it.get("name", "")).casefold() not in gone]
        if len(new_items) != len(old_items):
            cache["items"] = new_items
            cache["scanned_at"] = _now()
            state.save_json("library_cache", cache)
    except Exception:
        pass


def _append_log(deleted):
    if not deleted:
        return
    try:
        logs = state.load_json(LOG_KEY, [])
        if not isinstance(logs, list):
            logs = []
        now = _now()
        fresh = [{"time": now, "name": d["name"], "size": d["size"]}
                 for d in deleted]
        state.save_json(LOG_KEY, (fresh + logs)[:LOG_LIMIT])
    except Exception:
        pass


def delete_tracks(names):
    """删除耳机 U 盘根目录下的指定音频文件。

    参数 names: list[str]（单首或批量，去重且最多 MAX_BATCH 首）。
    返回 {"deleted":[{"name","size"}], "failed":[{"name","error"}],
          "deleted_count", "failed_count", "remaining"}。
    请求级错误抛 DeleteError(message, code)。
    """
    if not isinstance(names, (list, tuple)):
        raise DeleteError("参数 names 必须是文件名数组", 400)

    cleaned = []
    seen = set()
    for raw in names:
        if not isinstance(raw, str):
            raise DeleteError("文件名必须是字符串", 400)
        name = raw.strip()
        if not _safe_name(name):
            raise DeleteError(f"文件名不合法：{raw}", 400)
        key = name.casefold()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(name)

    if not cleaned:
        raise DeleteError("请选择要删除的歌曲", 400)
    if len(cleaned) > MAX_BATCH:
        raise DeleteError(f"一次最多删除 {MAX_BATCH} 首歌曲", 400)

    # 传输中禁止删除（与传输队列互斥，避免写盘/删除冲突）
    try:
        from backend import music_transfer
        if music_transfer.is_busy():
            raise DeleteError("正在传输歌曲，请等待传输完成后再删除", 409)
    except DeleteError:
        raise
    except Exception:
        pass

    root = os.path.abspath(library.ROOT_PATH)
    if not os.path.isdir(root):
        raise DeleteError("未检测到耳机 U 盘（F:），请连接耳机后重试", 503)

    table, listing_err = _list_root_audio(root)
    if listing_err:
        raise DeleteError(listing_err, 503)

    deleted, failed, actual_deleted = [], [], []
    for req_name in cleaned:
        ext = os.path.splitext(req_name)[1].lower()
        if ext not in library.AUDIO_EXTS:
            failed.append({"name": req_name,
                           "error": f"仅支持删除音频文件（{AUDIO_HINT}）"})
            continue
        ent = table.get(req_name.casefold())
        if not ent:
            failed.append({"name": req_name, "error": "文件不存在于耳机 U 盘根目录"})
            continue
        try:
            path = os.path.abspath(ent["path"])
            if os.path.dirname(path).casefold() != root.casefold():
                failed.append({"name": ent["name"], "error": "文件不在耳机 U 盘根目录，已拒绝删除"})
                continue
            os.remove(path)
        except Exception as exc:
            failed.append({"name": ent["name"], "error": _friendly_error(exc)})
            continue
        deleted.append({"name": ent["name"], "size": ent["size"]})
        actual_deleted.append(ent["name"])

    if actual_deleted:
        with _LOCK:
            _refresh_cache_after_delete(actual_deleted)
            _append_log(deleted)
        try:
            from backend import device
            device.invalidate_cache()
        except Exception:
            pass

    remaining = None
    try:
        remaining = 0
        with os.scandir(root) as it:
            for entry in it:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        continue
                    if os.path.splitext(entry.name)[1].lower() in library.AUDIO_EXTS:
                        remaining += 1
                except OSError:
                    continue
    except OSError:
        remaining = None

    return {
        "deleted": deleted,
        "failed": failed,
        "deleted_count": len(deleted),
        "failed_count": len(failed),
        "remaining": remaining,
    }
