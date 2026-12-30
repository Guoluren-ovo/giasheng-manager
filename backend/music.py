# -*- coding: utf-8 -*-
"""伽声管家 · 在线音乐核心模块

职责：musicdl 客户端管理、曲目注册表、SSE 流式搜索、试听/下载/重放解析。
约束：
- 本模块不写任何路由（路由由 backend/music_api.py 提供）；
- 顶层不 import backend.music_api / music_transfer / music_store，
  重放时如需要持久化记录，在函数内 lazy import music_store；
- 下载落 config.MUSIC_DOWNLOAD_DIR/<short>/<歌名 - 歌手>.<ext>（.part 临时文件再替换）。
"""
import json
import os
import queue
import re
import threading
import time
import uuid

import requests

import config
from musicdl import musicdl

requests.packages.urllib3.disable_warnings()

# ---------------------------------------------------------------------------
# 音源配置（与 docs/音乐功能约定.md §4 一致；默认仅咪咕）
# ---------------------------------------------------------------------------
SEARCH_SIZE_PER_SOURCE = 8
PER_SOURCE_TIMEOUT = 35

SUPPORTED_SOURCES = {
    "MiguMusicClient":        {"label": "咪咕音乐", "short": "Migu",         "default": True},
    "NeteaseMusicClient":     {"label": "网易云音乐", "short": "Netease",     "default": False},
    "KuwoMusicClient":        {"label": "酷我音乐", "short": "Kuwo",         "default": False},
    "QQMusicClient":          {"label": "QQ音乐",   "short": "QQ",           "default": False},
    "KugouMusicClient":       {"label": "酷狗音乐", "short": "Kugou",        "default": False},
    "SodaMusicClient":        {"label": "汽水音乐", "short": "Soda",         "default": False},
    "QianqianMusicClient":    {"label": "千千音乐", "short": "Qianqian",     "default": False},
    "BilibiliMusicClient":    {"label": "B站",     "short": "Bilibili",     "default": False},
    "FiveSingMusicClient":    {"label": "5sing",   "short": "FiveSing",     "default": False},
    "StreetVoiceMusicClient": {"label": "街声",     "short": "StreetVoice", "default": False},
    "XimalayaMusicClient":    {"label": "喜马拉雅", "short": "Ximalaya",     "default": False},
    "LizhiMusicClient":       {"label": "荔枝",     "short": "Lizhi",        "default": False},
    "QingtingMusicClient":    {"label": "蜻蜓FM",   "short": "Qingting",     "default": False},
}

SOURCE_ORDER = [
    "MiguMusicClient", "NeteaseMusicClient", "KuwoMusicClient", "QQMusicClient",
    "KugouMusicClient", "SodaMusicClient", "QianqianMusicClient", "BilibiliMusicClient",
    "FiveSingMusicClient", "StreetVoiceMusicClient",
    "XimalayaMusicClient", "LizhiMusicClient", "QingtingMusicClient",
]

DEFAULT_SOURCES = ["MiguMusicClient"]


# ---------------------------------------------------------------------------
# musicdl 客户端管理：懒构建单例，内部锁
# ---------------------------------------------------------------------------
class SourceManager:
    def __init__(self):
        self._lock = threading.Lock()
        self._mc = None

    def _build(self):
        cfg = {s: {"search_size_per_source": SEARCH_SIZE_PER_SOURCE, "disable_print": True,
                   "work_dir": config.MUSIC_TMP_DIR}
               for s in SUPPORTED_SOURCES}
        return musicdl.MusicClient(music_sources=list(SUPPORTED_SOURCES.keys()),
                                   init_music_clients_cfg=cfg)

    def client(self, source_id):
        if source_id not in SUPPORTED_SOURCES:
            raise ValueError(f"不支持的音乐源：{source_id}")
        with self._lock:
            if self._mc is None:
                self._mc = self._build()
        return self._mc.music_clients[source_id]


MANAGER = SourceManager()


# ---------------------------------------------------------------------------
# 内存注册表：token -> {song_info, source, headers, cookies}
# ---------------------------------------------------------------------------
class TrackRegistry:
    def __init__(self):
        self._lock = threading.Lock()
        self._tracks = {}

    def add(self, song_info, source_id):
        token = uuid.uuid4().hex[:16]
        client = MANAGER.client(source_id)
        headers = dict(getattr(client, "default_download_headers", {}) or {})
        headers.update(dict(getattr(song_info, "default_download_headers", {}) or {}))
        cookies = dict(getattr(client, "default_download_cookies", {}) or {})
        cookies.update(dict(getattr(song_info, "default_download_cookies", {}) or {}))
        with self._lock:
            self._tracks[token] = {
                "song_info": song_info,
                "source": source_id,
                "headers": headers,
                "cookies": cookies,
            }
        return token

    def get(self, token):
        with self._lock:
            return self._tracks.get(token)


REGISTRY = TrackRegistry()


# ---------------------------------------------------------------------------
# 曲目标识 / 扁平 payload
# ---------------------------------------------------------------------------
def _s(v):
    return "" if v is None else str(v)


def track_key(song_info, source_id) -> str:
    """稳定标识：{source_id}:{identifier}；无 identifier 时 {source_id}:{song_name}|{singers}。"""
    ident = str(getattr(song_info, "identifier", "") or "").strip()
    if ident:
        return f"{source_id}:{ident}"
    name = str(getattr(song_info, "song_name", "") or "").strip()
    singers = str(getattr(song_info, "singers", "") or "").strip()
    return f"{source_id}:{name}|{singers}"


def track_payload(song_info, token) -> dict:
    """序列化为前后端/store 共用的扁平 payload（§3）。"""
    source_id = _s(getattr(song_info, "source", ""))
    meta = SUPPORTED_SOURCES.get(source_id, {})
    ext = _s(getattr(song_info, "ext", "")).lower().lstrip(".")
    return {
        "token": token,
        "track_key": track_key(song_info, source_id),
        "identifier": _s(getattr(song_info, "identifier", "")),
        "source": meta.get("short", source_id),
        "source_id": source_id,
        "source_label": meta.get("label", source_id),
        "song_name": _s(getattr(song_info, "song_name", "")) or "未知曲目",
        "singers": _s(getattr(song_info, "singers", "")) or "未知艺人",
        "album": _s(getattr(song_info, "album", "")),
        "ext": ext,
        "file_size": _s(getattr(song_info, "file_size", "")),
        "duration": _s(getattr(song_info, "duration", "")),
        "cover_url": _s(getattr(song_info, "cover_url", "")),
        "has_lyric": bool(getattr(song_info, "lyric", None)),
        "lossless": ext in {"flac", "wav", "ape", "alac"},
    }


# ---------------------------------------------------------------------------
# 搜索内部工具
# ---------------------------------------------------------------------------
class _NullProgress:
    """替代 rich.Progress，调用 musicdl 内部 _search 时不渲染终端。"""
    def add_task(self, *a, **k):
        return 0

    def update(self, *a, **k):
        pass

    def advance(self, *a, **k):
        pass

    def __getattr__(self, _):
        return lambda *a, **k: None


def _safe_search(client, keyword, url, bucket, progress):
    # musicdl 各源 _search 签名在不同版本间有差异（有的接受 progress_id，有的不接受），
    # 按兼容顺序尝试，避免多传/少传参数把异常静默吞掉。
    attempts = (
        dict(keyword=keyword, search_url=url, request_overrides={},
             song_infos=bucket, progress=progress, progress_id=0),
        dict(keyword=keyword, search_url=url, request_overrides={},
             song_infos=bucket, progress=progress),
    )
    for kwargs in attempts:
        try:
            client._search(**kwargs)
            return
        except TypeError:
            continue
        except Exception:
            return


def search_source_once(source_id, keyword, timeout=None) -> list:
    """阻塞取单源候选 SongInfo 列表（超时或异常时返回空列表）。"""
    if source_id not in SUPPORTED_SOURCES:
        return []
    try:
        client = MANAGER.client(source_id)
    except Exception:
        return []
    progress = _NullProgress()
    try:
        search_urls = client._constructsearchurls(keyword=keyword, rule={}, request_overrides={})
    except Exception:
        return []
    if not search_urls:
        return []
    buckets = [[] for _ in search_urls]
    threads = []
    for i, url in enumerate(search_urls):
        t = threading.Thread(target=_safe_search,
                             args=(client, keyword, url, buckets[i], progress), daemon=True)
        t.start()
        threads.append(t)
    deadline = time.time() + (timeout or min(PER_SOURCE_TIMEOUT, 20))
    for t in threads:
        left = deadline - time.time()
        if left > 0:
            t.join(timeout=left)
    out = []
    for b in buckets:
        out.extend(b)
    return out


def _norm_text(s):
    return re.sub(r"[\W_]+", "", (s or "").lower())


def pick_match(candidates, song_name, singers, identifier=""):
    """从候选中选出与已存曲目最匹配的一首；不确定时返回 None。纯逻辑，不触网。"""
    n_name, n_singers = _norm_text(song_name), _norm_text(singers)
    singer_tokens = [t for t in re.split(r"[/&,、;]+", singers or "") if _norm_text(t)]
    best, best_score = None, 0
    for c in candidates or []:
        cid = str(getattr(c, "identifier", "") or "")
        cn = _norm_text(getattr(c, "song_name", ""))
        cs = _norm_text(getattr(c, "singers", ""))
        score = 0
        if identifier and cid and cid == identifier:
            score += 25
        if n_name and cn:
            if cn == n_name:
                score += 10
            elif n_name in cn or cn in n_name:
                score += 5
        if n_singers and cs:
            if cs == n_singers:
                score += 6
            elif n_singers in cs or cs in n_singers:
                score += 3
            elif any(_norm_text(tok) and _norm_text(tok) in cs for tok in singer_tokens):
                score += 3
        if score > best_score:
            best, best_score = c, score
    if best is None or best_score < 5:
        return None
    return best


# ---------------------------------------------------------------------------
# 流式搜索：多源并发，结果一解析出来就推 SSE 文本块
# ---------------------------------------------------------------------------
def _drain(buckets, cursors, source, seen, lock, emit):
    """把各分页桶中新出现的曲目逐条发出；按 identifier 去重。"""
    emitted = 0
    for i, bucket in enumerate(buckets):
        while cursors[i] < len(bucket):
            song_info = bucket[cursors[i]]
            cursors[i] += 1
            try:
                ident = str(getattr(song_info, "identifier", None) or "")
                with lock:
                    if ident in seen:
                        continue
                    seen.add(ident)
                token = REGISTRY.add(song_info, source)
                emit("result", track_payload(song_info, token))
                emitted += 1
            except Exception:
                continue
    return emitted


def search_stream(keyword, sources):
    """生成 SSE 文本块（`event: <name>\\ndata: <json>\\n\\n`），多源并发推送。"""
    out = queue.Queue()
    seen = set()
    seen_lock = threading.Lock()
    active = {"n": 0}

    def emit(event, data):
        out.put(f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n")

    def run_source(source):
        try:
            client = MANAGER.client(source)
            progress = _NullProgress()
            try:
                search_urls = client._constructsearchurls(keyword=keyword, rule={}, request_overrides={})
            except Exception as err:
                emit("source_error", {"source": source, "message": f"搜索失败：{err}"})
                return
            buckets = [[] for _ in search_urls]
            threads = []
            for i, url in enumerate(search_urls):
                t = threading.Thread(target=_safe_search,
                                     args=(client, keyword, url, buckets[i], progress), daemon=True)
                t.start()
                threads.append(t)
            deadline = time.time() + PER_SOURCE_TIMEOUT
            cursors = [0] * len(buckets)
            count = 0
            while True:
                count += _drain(buckets, cursors, source, seen, seen_lock, emit)
                alive = any(t.is_alive() for t in threads)
                if not alive or time.time() > deadline:
                    break
                time.sleep(0.12)
            count += _drain(buckets, cursors, source, seen, seen_lock, emit)
            timed_out = any(t.is_alive() for t in threads)
            emit("source_done", {"source": source, "count": count, "timed_out": timed_out})
        except Exception as err:
            emit("source_error", {"source": source, "message": f"搜索失败：{err}"})
        finally:
            with seen_lock:
                active["n"] -= 1
                if active["n"] == 0:
                    out.put(None)  # 哨兵：全部源完成

    valid = [s for s in SOURCE_ORDER if s in (sources or [])]
    if not valid:
        yield 'event: done\ndata: {"count": 0}\n\n'
        return

    active["n"] = len(valid)
    for source in valid:
        emit("source_start", {"source": source, "label": SUPPORTED_SOURCES[source]["label"]})
        threading.Thread(target=run_source, args=(source,), daemon=True).start()

    total = 0
    while True:
        msg = out.get()
        if msg is None:
            break
        if msg.startswith("event: result"):
            total += 1
        yield msg
    yield f"event: done\ndata: {json.dumps({'count': total}, ensure_ascii=False)}\n\n"


# ---------------------------------------------------------------------------
# 下载到本机
# ---------------------------------------------------------------------------
def safe_filename(name) -> str:
    """清洗 Windows 非法字符，截 120 字。"""
    name = re.sub(r'[\\/:*?"<>|]', "_", str(name or "track")).strip()
    return name[:120] or "track"


def _short_of(source_id):
    return SUPPORTED_SOURCES.get(source_id, {}).get("short", source_id)


def _compose_name(name, singers, ext):
    name_part = safe_filename(name or "track")
    singer_part = safe_filename(singers or "")
    base = f"{name_part} - {singer_part}" if singer_part else name_part
    return f"{base}.{ext}"


def local_download_path(payload, source_id) -> str:
    """downloads/<short>/<歌名 - 歌手>.<ext>；文件存在返回绝对路径，否则 None。"""
    payload = payload or {}
    ext = str(payload.get("ext") or "mp3").lstrip(".").lower()
    short = _short_of(source_id)
    fname = _compose_name(payload.get("song_name"), payload.get("singers"), ext)
    path = os.path.join(config.MUSIC_DOWNLOAD_DIR, short, fname)
    return path if os.path.isfile(path) else None


DOWNLOADS = {}
DL_LOCK = threading.Lock()


def _set_dl(download_id, **fields):
    with DL_LOCK:
        rec = DOWNLOADS.setdefault(download_id, {"download_id": download_id})
        rec.update(fields)
        rec["updated"] = time.time()


def get_download(download_id) -> dict:
    with DL_LOCK:
        rec = DOWNLOADS.get(download_id)
        return dict(rec) if rec else None


def start_download(token) -> dict:
    """后台线程下载；token 不存在抛 ValueError(中文)。"""
    entry = REGISTRY.get(token)
    if not entry:
        raise ValueError("曲目已过期，请重新搜索")
    download_id = uuid.uuid4().hex[:16]
    song = entry["song_info"]
    ext0 = (str(getattr(song, "ext", "") or "mp3")).lstrip(".").lower()
    name0 = _compose_name(getattr(song, "song_name", ""), getattr(song, "singers", ""), ext0)
    _set_dl(download_id, status="starting", downloaded=0, total=0, speed=0.0,
            name=name0, path="", rel_path="", rel_url="", message="")
    threading.Thread(target=_run_download, args=(download_id, token), daemon=True).start()
    return {"download_id": download_id}


def _run_download(download_id, token):
    entry = REGISTRY.get(token)
    if not entry:
        _set_dl(download_id, status="error", message="曲目已过期，请重新搜索")
        return
    song = entry["song_info"]
    source_id = entry["source"]
    url = getattr(song, "download_url", None)
    if not isinstance(url, str) or not url.startswith("http"):
        _set_dl(download_id, status="error", message="该曲目没有可用的下载地址")
        return

    short = _short_of(source_id)
    ext = (str(getattr(song, "ext", "") or "mp3")).lstrip(".").lower()
    fname = _compose_name(getattr(song, "song_name", ""), getattr(song, "singers", ""), ext)
    sub = os.path.join(config.MUSIC_DOWNLOAD_DIR, short)
    os.makedirs(sub, exist_ok=True)
    path = os.path.join(sub, fname)
    rel_path = os.path.join("downloads", short, fname)
    rel_url = f"/api/music/local/{short}/{fname}"
    tmp = path + ".part"

    try:
        with requests.get(url, headers=entry["headers"], cookies=entry["cookies"],
                          stream=True, timeout=(10, 30), verify=False) as resp:
            resp.raise_for_status()
            total = int(float(resp.headers.get("Content-Length", 0) or 0))
            if total <= 0:
                total = int(getattr(song, "file_size_bytes", 0) or 0)
            _set_dl(download_id, status="downloading", total=total, downloaded=0,
                    speed=0.0, name=fname, path=path, rel_path=rel_path, rel_url=rel_url)
            done = 0
            last = time.time()
            last_bytes = 0
            with open(tmp, "wb") as fp:
                for chunk in resp.iter_content(chunk_size=256 * 1024):
                    if not chunk:
                        continue
                    fp.write(chunk)
                    done += len(chunk)
                    now = time.time()
                    if now - last >= 0.25:
                        speed = (done - last_bytes) / (now - last)
                        _set_dl(download_id, downloaded=done, total=total, speed=speed)
                        last, last_bytes = now, done
        os.replace(tmp, path)
        _set_dl(download_id, status="done", downloaded=done, total=total or done,
                speed=0.0, name=fname, path=path, rel_path=rel_path, rel_url=rel_url)
    except Exception as err:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        _set_dl(download_id, status="error", message=f"下载失败：{err}")


def list_downloads() -> list:
    """扫描 downloads/ 全部本地副本。"""
    root = config.MUSIC_DOWNLOAD_DIR
    out = []
    if not os.path.isdir(root):
        return out
    for short in sorted(os.listdir(root)):
        sub = os.path.join(root, short)
        if not os.path.isdir(sub):
            continue
        for fname in sorted(os.listdir(sub)):
            if fname.endswith(".part"):
                continue
            fpath = os.path.join(sub, fname)
            if not os.path.isfile(fpath):
                continue
            try:
                st = os.stat(fpath)
            except OSError:
                continue
            out.append({
                "name": fname,
                "rel_path": os.path.join("downloads", short, fname),
                "rel_url": f"/api/music/local/{short}/{fname}",
                "size": st.st_size,
                "mtime": st.st_mtime,
                "source": short,
            })
    return out


# ---------------------------------------------------------------------------
# 重放解析：本地副本优先，否则重搜原源并注册新 token
# ---------------------------------------------------------------------------
def start_replay(track_key_value) -> dict:
    key = str(track_key_value or "").strip()
    if not key:
        raise ValueError("缺少曲目信息")
    source_id, _, tail = key.partition(":")
    if not source_id:
        raise ValueError("曲目标识不完整")

    # 优先从持久化库（收藏/历史）取回快照；失败再查内存注册表；都没有时从 key 还原
    payload = None
    try:
        from backend import music_store
        payload = music_store.get_track(key)
    except Exception:
        payload = None

    if not isinstance(payload, dict):
        for entry in REGISTRY._tracks.values():
            if track_key(entry["song_info"], entry["source"]) == key:
                payload = track_payload(entry["song_info"], None)
                break

    if not isinstance(payload, dict):
        name, _, singers = tail.partition("|")
        payload = {"track_key": key, "source_id": source_id,
                   "song_name": name, "singers": singers, "ext": "mp3"}

    payload.setdefault("track_key", key)
    payload["source_id"] = source_id

    # 1) 本地副本优先
    local = local_download_path(payload, source_id)
    if local:
        short = _short_of(source_id)
        fname = os.path.basename(local)
        return {"mode": "local", "url": f"/api/music/local/{short}/{fname}", "track": payload}

    # 2) 重新搜索原音乐源
    if source_id not in SUPPORTED_SOURCES:
        raise ValueError("原音乐源已不可用，可手动搜索试试")
    name = str(payload.get("song_name") or "").strip()
    singers = str(payload.get("singers") or "").strip()
    keyword = f"{name} {singers}".strip()
    if not keyword:
        raise ValueError("原音乐源暂时搜不到了，可手动搜索试试")
    try:
        cands = search_source_once(source_id, keyword)
        best = pick_match(cands, name, singers, str(payload.get("identifier") or ""))
    except Exception:
        best = None
    if best is None:
        raise ValueError("原音乐源暂时搜不到了，可手动搜索试试")
    token = REGISTRY.add(best, source_id)
    return {"mode": "stream", "token": token, "track": track_payload(best, token)}


# ---------------------------------------------------------------------------
# 测试用：清空内存状态（不动磁盘文件）
# ---------------------------------------------------------------------------
def reset_state():
    with REGISTRY._lock:
        REGISTRY._tracks.clear()
    with DL_LOCK:
        DOWNLOADS.clear()
