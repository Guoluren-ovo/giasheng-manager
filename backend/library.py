# -*- coding: utf-8 -*-
"""伽声管家 · 曲库扫描 / 元数据解析 / 兼容性标记 / 标注合并。

只负责 F: 根目录音频文件的读取与内存/缓存数据，不写 U 盘任何内容；
标注持久化到 data/library_meta.json，扫描缓存到 data/library_cache.json。
"""
import os
import re
import urllib.parse
from datetime import datetime

import config
from backend import state

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

AUDIO_EXTS = {".mp3", ".flac", ".aac", ".wav", ".m4a", ".ogg", ".wma"}
IGNORE_DIRS = {"System Volume Information", "$RECYCLE.BIN", "RECYCLER",
                "Config.Msi", "found.000", "FOUND.000"}

DRIVE = "F:"
ROOT_PATH = "F:\\"

# 文件名中视为“特殊符号”的字符（保守估计，出现即 warn）
_SPECIAL_RE = re.compile(r"[#@%!=+[\]{};~`\\/|<>?*]")

_CACHE_NAME = "library_cache"
_META_NAME = "library_meta"


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# 路径安全
# ---------------------------------------------------------------------------

def find_audio(name):
    """按文件名在 F: 根目录定位真实音频文件。

    做路径安全校验：拒绝目录穿越、绝对路径、非白名单扩展名；
    返回规范化的绝对路径，不合法或不存在时返回 None。
    """
    if not name or not isinstance(name, str):
        return None
    # 拒绝路径分隔符 / 穿越 / 绝对路径
    if name != os.path.basename(name):
        return None
    if name in (".", ".."):
        return None
    if re.match(r"^[A-Za-z]:", name):
        return None
    ext = os.path.splitext(name)[1].lower()
    if ext not in AUDIO_EXTS:
        return None
    path = os.path.join(ROOT_PATH, name)
    try:
        if os.path.isfile(path):
            return os.path.normcase(os.path.abspath(path))
    except OSError:
        return None
    return None


# ---------------------------------------------------------------------------
# 元数据解析
# ---------------------------------------------------------------------------

def _tag_text(value):
    if value is None:
        return ""
    try:
        if isinstance(value, list):
            return " ".join(str(v) for v in value if v is not None)
        text = getattr(value, "text", None)
        if text is not None:
            return " ".join(str(v) for v in text)
        return str(value)
    except Exception:
        return str(value)


def _read_common(tags, key_aliases):
    for alias in key_aliases:
        if tags and alias in tags:
            return _tag_text(tags[alias])
    return ""


def _parse_adts(path, size):
    """自写 ADTS 帧头解析（mutagen 不可用时兜底）。返回 info 字典。"""
    info = {"bitrate": None, "sample_rate": None, "channels": None,
            "length": None, "bits_per_sample": None, "codec": "aac"}
    try:
        with open(path, "rb") as f:
            header = f.read(10)
        if len(header) < 7 or header[0] != 0xFF or (header[1] & 0xF0) != 0xF0:
            return info
        sr_idx = (header[2] >> 2) & 0x0F
        ch_cfg = ((header[2] & 0x01) << 2) | ((header[3] >> 6) & 0x03)
        sr_table = [96000, 88200, 64000, 48000, 44100, 32000, 24000,
                    22050, 16000, 12000, 11025, 8000]
        sample_rate = sr_table[sr_idx] if 0 <= sr_idx < len(sr_table) else None
        info["sample_rate"] = sample_rate
        info["channels"] = ch_cfg if ch_cfg > 0 else None

        # 逐帧遍历估算时长（大文件按步长抽样控制耗时）
        frame_length = ((header[3] & 0x03) << 11) | (header[4] << 3) | (header[5] >> 5)
        if frame_length <= 0:
            return info
        frames = 0
        offset = 0
        step = 1
        with open(path, "rb") as f:
            while offset < size:
                f.seek(offset)
                b = f.read(2)
                if len(b) < 2 or b[0] != 0xFF or (b[1] & 0xF0) != 0xF0:
                    break
                frames += 1
                if frame_length > 0:
                    offset += frame_length
                if frames >= 20000:  # 抽样上限
                    break
        if sample_rate and frames > 0:
            info["length"] = frames * 1024.0 / sample_rate
            if info["length"] > 0:
                info["bitrate"] = int(size * 8.0 / info["length"])
    except Exception:
        pass
    return info


def _ffmpeg_probe(path):
    """用 ffmpeg stderr 兜底解析（无 ffprobe）。返回 info 字典。"""
    info = {"bitrate": None, "sample_rate": None, "channels": None,
            "length": None, "bits_per_sample": None, "codec": None}
    try:
        from backend import transcode
        ff = transcode.get_ffmpeg_path()
        if not ff:
            return info
        import subprocess
        proc = subprocess.run(
            [ff, "-hide_banner", "-i", path],
            capture_output=True, text=True, timeout=60,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        stderr = proc.stderr or ""
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", stderr)
        if m:
            h, mn, s = int(m.group(1)), int(m.group(2)), float(m.group(3))
            info["length"] = h * 3600 + mn * 60 + s
        m = re.search(r"bitrate:\s*(\d+)\s*kb/s", stderr)
        if m:
            info["bitrate"] = int(m.group(1)) * 1000
        m = re.search(r"Audio:\s*([^,]+),\s*(\d+)\s*Hz,\s*(\S+)", stderr)
        if m:
            info["codec"] = m.group(1).strip()
            info["sample_rate"] = int(m.group(2))
            ch = m.group(3)
            info["channels"] = {"mono": 1, "stereo": 2}.get(ch, None)
    except Exception:
        pass
    return info


def parse_metadata(path, ext):
    """解析单个音频文件。任何异常都不抛出，失败字段置 None。

    返回 dict: {title, artist, album, has_cover, format, codec, bitrate,
                sample_rate, channels, bits_per_sample, duration_sec, raw_tags}
    """
    result = {
        "title": "", "artist": "", "album": "", "has_cover": False,
        "format": ext.upper().lstrip("."), "codec": None,
        "bitrate": None, "sample_rate": None, "channels": None,
        "bits_per_sample": None, "duration_sec": None, "raw_tags": {},
    }
    try:
        if ext == ".mp3":
            from mutagen.mp3 import MP3
            audio = MP3(path)
            info = audio.info
            tags = audio.tags
            result["title"] = _read_common(tags, ["TIT2", "TIT1"])
            result["artist"] = _read_common(tags, ["TPE1", "TPE2"])
            result["album"] = _read_common(tags, ["TALB"])
            if tags:
                result["has_cover"] = any(k.startswith("APIC") for k in tags)
                result["raw_tags"] = {k: _tag_text(v) for k, v in tags.items()}
            result["codec"] = "mp3"
            result["bitrate"] = int(getattr(info, "bitrate", 0) or 0)
            result["sample_rate"] = getattr(info, "sample_rate", None)
            result["channels"] = getattr(info, "channels", None)
            result["duration_sec"] = getattr(info, "length", None)

        elif ext == ".flac":
            from mutagen.flac import FLAC
            audio = FLAC(path)
            info = audio.info
            tags = audio.tags
            result["title"] = _read_common(tags, ["title"])
            result["artist"] = _read_common(tags, ["artist", "artists"])
            result["album"] = _read_common(tags, ["album"])
            result["has_cover"] = len(audio.pictures) > 0
            if tags:
                result["raw_tags"] = {k: _tag_text(v) for k, v in tags.items()}
            result["codec"] = "flac"
            result["bitrate"] = int(getattr(info, "bitrate", 0) or 0)
            result["sample_rate"] = getattr(info, "sample_rate", None)
            result["channels"] = getattr(info, "channels", None)
            result["bits_per_sample"] = getattr(info, "bits_per_sample", None)
            result["duration_sec"] = getattr(info, "length", None)

        elif ext in (".aac", ".m4a"):
            from mutagen import File as MFile
            audio = MFile(path)
            mp4 = audio is not None and audio.__class__.__name__ == "MP4"
            if mp4:
                info = audio.info
                tags = audio.tags
                result["title"] = _read_common(tags, ["©nam"])
                result["artist"] = _read_common(tags, ["©ART", "©ARTist"])
                result["album"] = _read_common(tags, ["©alb"])
                if tags:
                    result["has_cover"] = "covr" in tags
                    result["raw_tags"] = {k: _tag_text(v) for k, v in tags.items()}
                result["codec"] = getattr(info, "codec_description", "aac")
                result["bitrate"] = getattr(info, "bitrate", None)
                result["sample_rate"] = getattr(info, "sample_rate", None)
                result["channels"] = getattr(info, "channels", None)
                result["duration_sec"] = getattr(info, "length", None)
            else:
                # ADTS 裸流：自写帧头解析
                size = os.path.getsize(path)
                info = _parse_adts(path, size)
                result["codec"] = "aac"
                result["bitrate"] = info["bitrate"]
                result["sample_rate"] = info["sample_rate"]
                result["channels"] = info["channels"]
                result["duration_sec"] = info["length"]
                if result["duration_sec"] is None:
                    probe = _ffmpeg_probe(path)
                    result["codec"] = probe["codec"] or "aac"
                    result["bitrate"] = probe["bitrate"]
                    result["sample_rate"] = probe["sample_rate"]
                    result["channels"] = probe["channels"]
                    result["duration_sec"] = probe["length"]
        else:
            from mutagen import File as MFile
            audio = MFile(path)
            if audio is not None:
                info = audio.info
                tags = audio.tags
                if tags:
                    result["raw_tags"] = {k: _tag_text(v) for k, v in tags.items()}
                result["title"] = _read_common(tags, ["title", "TIT2", "©nam"])
                result["artist"] = _read_common(tags, ["artist", "author", "TPE1", "©ART"])
                result["album"] = _read_common(tags, ["album", "TALB", "©alb"])
                result["codec"] = getattr(info, "codec_description", None) or ext.lstrip(".")
                result["bitrate"] = getattr(info, "bitrate", None)
                result["sample_rate"] = getattr(info, "sample_rate", None)
                result["channels"] = getattr(info, "channels", None)
                result["bits_per_sample"] = getattr(info, "bits_per_sample", None)
                result["duration_sec"] = getattr(info, "length", None)
            else:
                probe = _ffmpeg_probe(path)
                result.update({
                    "codec": probe["codec"], "bitrate": probe["bitrate"],
                    "sample_rate": probe["sample_rate"],
                    "channels": probe["channels"],
                    "duration_sec": probe["length"],
                })
    except Exception as e:
        result["raw_tags"] = {"parse_error": repr(e)}
    return result


# ---------------------------------------------------------------------------
# 兼容性规则
# ---------------------------------------------------------------------------

def _compat_for(ext, meta, name):
    issues = []
    level = "ok"

    if ext == ".mp3":
        sr = meta["sample_rate"]
        br = meta["bitrate"]
        ch = meta["channels"]
        if sr not in (44100, 48000):
            issues.append(f"MP3 采样率 {sr} 非常规（44.1k/48k），部分机型可能无法解码")
        if br is not None and br > 320 * 1000:
            issues.append(f"MP3 码率 {br // 1000}k 极高，部分机型解码可能不稳")
        if ch is not None and ch > 2:
            issues.append(f"MP3 声道数 {ch} 超出立体声，部分机型可能不支持")

    elif ext == ".flac":
        bits = meta["bits_per_sample"]
        sr = meta["sample_rate"]
        ch = meta["channels"]
        if bits is not None and bits > 16:
            issues.append("24bit 高解析，机内解码可能不支持，建议转 16bit")
        if sr is not None and sr > 48000:
            issues.append(f"采样率 {sr}Hz 高于 48kHz，部分机型解码可能不支持")
        if ch is not None and ch > 2:
            issues.append(f"声道数 {ch} 超出立体声，部分机型可能不支持")

    elif ext in (".aac", ".m4a"):
        issues.append("AAC/ADTS 兼容性因固件而异，建议优先 MP3 或 FLAC 16bit")

    elif ext == ".wav":
        issues.append("WAV 体积较大且部分机型兼容性有限，建议转 MP3 或 FLAC")
    elif ext == ".ogg":
        issues.append("OGG 兼容性因固件而异，建议优先 MP3 或 FLAC 16bit")
    elif ext == ".wma":
        issues.append("WMA 兼容性因固件而异，建议优先 MP3 或 FLAC 16bit")
    else:
        issues.append("未知音频格式，兼容性不确定")
        level = "bad"

    # 文件名检查
    base = os.path.basename(name)
    if len(base) > 80:
        issues.append("文件名较长/含特殊字符，部分机型显示不全")
    elif _SPECIAL_RE.search(base):
        issues.append("文件名较长/含特殊字符，部分机型显示不全")

    # 解析失败兜底
    if meta["duration_sec"] is None and meta["bitrate"] is None and meta["sample_rate"] is None:
        issues.append("元数据解析失败")
        level = "bad"

    if issues and level != "bad":
        level = "warn"
    return {"level": level, "issues": issues}


# ---------------------------------------------------------------------------
# 标注合并
# ---------------------------------------------------------------------------

def load_meta():
    """读取标注表 {name: {tags, rating, favorite, note}}。"""
    return state.load_json(_META_NAME, default={}) or {}


def save_meta(meta):
    state.save_json(_META_NAME, meta)


def _merge_meta(item, meta):
    ann = meta.get(item["name"], {}) or {}
    item["tags"] = list(ann.get("tags", []) or [])
    item["rating"] = int(ann.get("rating", 0) or 0)
    item["favorite"] = bool(ann.get("favorite", False))
    item["note"] = ann.get("note", "") or ""
    return item


# ---------------------------------------------------------------------------
# 扫描主流程
# ---------------------------------------------------------------------------

def _list_root_entries():
    """扫描 F: 根目录音频文件，返回 [(entry_path, name, size, mtime, ext)]。"""
    entries = []
    try:
        with os.scandir(ROOT_PATH) as it:
            for entry in it:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        continue
                    if entry.name in IGNORE_DIRS:
                        continue
                    ext = os.path.splitext(entry.name)[1].lower()
                    if ext not in AUDIO_EXTS:
                        continue
                    stat = entry.stat()
                    entries.append((entry.path, entry.name, stat.st_size,
                                    int(stat.st_mtime), ext))
                except OSError:
                    continue
    except OSError:
        pass
    return entries


def _build_item(path, name, size, mtime, ext, order_index):
    meta = parse_metadata(path, ext)
    item = {
        "name": name,
        "path": path,
        "size": size,
        "ext": ext.lstrip("."),
        "format": meta["format"],
        "codec": meta["codec"],
        "bitrate_kbps": (meta["bitrate"] // 1000) if meta["bitrate"] else None,
        "sample_rate": meta["sample_rate"],
        "channels": meta["channels"],
        "bits_per_sample": meta["bits_per_sample"],
        "duration_sec": (round(meta["duration_sec"], 2)
                         if meta["duration_sec"] is not None else None),
        "title": meta["title"],
        "artist": meta["artist"],
        "album": meta["album"],
        "has_cover": meta["has_cover"],
        "compat": _compat_for(ext, meta, name),
        "tags": [], "rating": 0, "favorite": False, "note": "",
        "order_index": order_index,
        "stream_url": "/api/library/stream?name=" + urllib.parse.quote(name),
        "_raw_tags": meta["raw_tags"],
        "_mtime": mtime,
    }
    return item


def scan(force=False):
    """扫描曲库。force=True 强制重扫；否则命中缓存（name+size+mtime 一致）秒回。

    返回 data 字典（与 GET /api/library 契约一致）。
    """
    entries = _list_root_entries()
    cache = None if force else state.load_json(_CACHE_NAME, default=None)

    cached_items = {}
    if cache and isinstance(cache, dict) and isinstance(cache.get("items"), list):
        for it in cache["items"]:
            cached_items[it["name"]] = it

    # 缓存有效性：文件名集合 + size + mtime 一致
    fresh = True
    if cached_items:
        if set(cached_items.keys()) != {e[1] for e in entries}:
            fresh = False
        else:
            for _, name, size, mtime, _ in entries:
                old = cached_items.get(name)
                if not old or old.get("size") != size or old.get("_mtime") != mtime:
                    fresh = False
                    break
    else:
        fresh = False

    meta = load_meta()
    items = []

    if fresh:
        for idx, (_, name, size, mtime, ext) in enumerate(entries):
            old = dict(cached_items[name])
            old["size"] = size
            old["_mtime"] = mtime
            old["order_index"] = idx
            items.append(old)
    else:
        for idx, (path, name, size, mtime, ext) in enumerate(entries):
            item = _build_item(path, name, size, mtime, ext, idx)
            items.append(item)
        # 写缓存（去掉标注字段，标注每次合并）
        cache_payload = {
            "scanned_at": _now(),
            "items": [{k: v for k, v in it.items()} for it in items],
        }
        try:
            state.save_json(_CACHE_NAME, cache_payload)
        except Exception:
            pass

    for it in items:
        _merge_meta(it, meta)

    total_bytes = sum(it["size"] for it in items)
    summary = {"ok": 0, "warn": 0, "bad": 0}
    for it in items:
        summary[it["compat"]["level"]] += 1

    data = {
        "drive": DRIVE,
        "scanned_at": _now(),
        "count": len(items),
        "total_bytes": total_bytes,
        "summary": summary,
        "items": items,
    }
    return data


def get_item(name):
    """按文件名取单条 item（含扫描结果）；不存在返回 None。"""
    data = scan(force=False)
    for it in data["items"]:
        if it["name"] == name:
            return it
    return None


def detail(name):
    """单曲完整元数据（含原始 tags 摘要）。"""
    item = get_item(name)
    if item is None:
        return None
    out = {k: v for k, v in item.items() if not k.startswith("_")}
    # detail 保留原始 tags 摘要
    out["raw_tags"] = item.get("_raw_tags", {})
    return out


def update_annotation(name, patches):
    """更新标注。文件名不在 F: 根目录时返回 (None, 错误信息)。

    patches 可包含 tags/rating/favorite/note。
    """
    path = find_audio(name)
    if path is None:
        return None, "文件不存在于 F: 根目录，无法更新标注"

    meta = load_meta()
    ann = dict(meta.get(name, {}) or {})
    if "tags" in patches:
        tags = patches["tags"]
        if not isinstance(tags, list):
            return None, "tags 必须为字符串数组"
        ann["tags"] = [str(t) for t in tags]
    if "rating" in patches:
        try:
            rating = int(patches["rating"])
        except (TypeError, ValueError):
            return None, "rating 必须为 0-5 的整数"
        ann["rating"] = max(0, min(5, rating))
    if "favorite" in patches:
        ann["favorite"] = bool(patches["favorite"])
    if "note" in patches:
        ann["note"] = str(patches["note"])
    # 全部为默认值时不落标注，保持 meta 干净
    is_default = (not ann.get("tags") and ann.get("rating", 0) == 0
                  and not ann.get("favorite") and not ann.get("note"))
    if is_default:
        meta.pop(name, None)
    else:
        meta[name] = ann
    save_meta(meta)

    item = get_item(name)
    return item, None
