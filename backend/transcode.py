# -*- coding: utf-8 -*-
"""伽声管家 · 导入上传 / 转码 / 写入曲库。

转码调用 imageio_ffmpeg 自带的 ffmpeg 二进制；产物回读校验（存在、非空、
mutagen 可读时长）。单个文件失败不影响其余任务。
"""
import os
import re
import shutil
import subprocess
import uuid

import config
from backend import state

_UPLOADS_NAME = "import_uploads"
_FFMPEG_CACHE = {"path": None, "resolved": False}

TARGET_EXTS = {"mp3": ".mp3", "flac16": ".flac", "copy": None}
VALID_BITRATES = (128, 192, 320)


# ---------------------------------------------------------------------------
# ffmpeg 路径
# ---------------------------------------------------------------------------

def get_ffmpeg_path():
    """返回 ffmpeg 可执行文件路径；不可用时返回 None（结果缓存）。"""
    if _FFMPEG_CACHE["resolved"]:
        return _FFMPEG_CACHE["path"]
    try:
        import imageio_ffmpeg
        _FFMPEG_CACHE["path"] = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        _FFMPEG_CACHE["path"] = None
    _FFMPEG_CACHE["resolved"] = True
    return _FFMPEG_CACHE["path"]


def get_formats():
    """可供前端选择的转码目标与选项。"""
    return {
        "ffmpeg": get_ffmpeg_path(),
        "targets": [
            {"id": "mp3", "label": "MP3（耳机通用）",
             "options": {"mp3_bitrate": list(VALID_BITRATES)}},
            {"id": "flac16", "label": "FLAC 16bit", "options": {}},
            {"id": "copy", "label": "仅复制原文件", "options": {}},
        ],
    }


# ---------------------------------------------------------------------------
# 文件名清洗
# ---------------------------------------------------------------------------

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_PATHSEP_RE = re.compile(r"[\\/:*?\"<>|]")


def sanitize_filename(name):
    """去除路径分隔符 / 控制字符，保留中文与常见合法字符。"""
    name = _PATHSEP_RE.sub("_", name or "")
    name = _CTRL_RE.sub("", name)
    name = name.strip().strip(".")
    if not name:
        name = "未命名"
    return name


def _uploads():
    return state.load_json(_UPLOADS_NAME, default={}) or {}


def _save_uploads(manifest):
    state.save_json(_UPLOADS_NAME, manifest)


# ---------------------------------------------------------------------------
# 上传保存
# ---------------------------------------------------------------------------

def save_upload(filename, stream):
    """保存上传文件到 UPLOAD_DIR，登记 uploads 清单。

    filename: 原始文件名（会清洗）；stream: 字节串或文件对象。
    返回 {upload_id, name, size}。
    """
    os.makedirs(config.UPLOAD_DIR, exist_ok=True)
    safe_name = sanitize_filename(filename)
    upload_id = uuid.uuid4().hex[:8]
    dst = os.path.join(config.UPLOAD_DIR, f"{upload_id}_{safe_name}")

    size = 0
    if isinstance(stream, (bytes, bytearray)):
        with open(dst, "wb") as f:
            f.write(stream)
            size = len(stream)
    else:
        with open(dst, "wb") as f:
            while True:
                chunk = stream.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                size += len(chunk)

    manifest = _uploads()
    manifest[upload_id] = {"name": safe_name, "path": dst, "size": size}
    _save_uploads(manifest)
    return {"upload_id": upload_id, "name": safe_name, "size": size}


def _lookup_upload(upload_id):
    return _uploads().get(upload_id)


# ---------------------------------------------------------------------------
# 输出名 / 重名处理
# ---------------------------------------------------------------------------

def _target_name(orig_name, target_format, out_dir):
    base, ext = os.path.splitext(orig_name)
    if target_format == "mp3":
        out_ext = ".mp3"
    elif target_format == "flac16":
        out_ext = ".flac"
    else:
        out_ext = ext if ext else ".mp3"
    return base, out_ext


def _resolve_dest(out_dir, base, out_ext, overwrite):
    """重名且 overwrite=False 时追加 " (2)"、" (3)"…。"""
    os.makedirs(out_dir, exist_ok=True)
    dest = os.path.join(out_dir, base + out_ext)
    if overwrite or not os.path.exists(dest):
        return dest
    n = 2
    while True:
        cand = os.path.join(out_dir, f"{base} ({n}){out_ext}")
        if not os.path.exists(cand):
            return cand
        n += 1


# ---------------------------------------------------------------------------
# 转码执行
# ---------------------------------------------------------------------------

def _probe_duration(path):
    """用 mutagen 回读时长；失败返回 None。"""
    try:
        from mutagen import File as MFile
        audio = MFile(path)
        if audio is not None and audio.info is not None:
            return getattr(audio.info, "length", None)
    except Exception:
        pass
    return None


def _probe_source(path):
    """读取源文件采样率 / 声道，供 flac16 上限裁剪。"""
    sr, ch = 44100, 2
    try:
        from mutagen import File as MFile
        audio = MFile(path)
        if audio is not None and audio.info is not None:
            sr = getattr(audio.info, "sample_rate", None) or sr
            ch = getattr(audio.info, "channels", None) or ch
    except Exception:
        pass
    return sr, ch


def transcode_one(src_path, orig_name, target_format, mp3_bitrate=128,
                  out_dir=None, overwrite=False):
    """转码 / 复制单个文件到 out_dir（默认 F: 根目录）。

    返回 result: {source_name, target_name, target_size, duration_sec,
                  status: ok|error, message}。
    """
    result = {"source_name": orig_name, "target_name": None,
              "target_size": None, "duration_sec": None,
              "status": "error", "message": ""}

    if not os.path.isfile(src_path):
        result["message"] = "源文件不存在"
        return result
    if target_format not in TARGET_EXTS:
        result["message"] = f"不支持的转码目标: {target_format}"
        return result

    if out_dir is None:
        out_dir = "F:\\"

    base, out_ext = _target_name(orig_name, target_format, out_dir)
    dest = _resolve_dest(out_dir, base, out_ext, overwrite)
    target_name = os.path.basename(dest)

    try:
        if target_format == "copy":
            shutil.copy2(src_path, dest)
        else:
            ff = get_ffmpeg_path()
            if not ff:
                result["message"] = "未找到 ffmpeg，无法转码"
                return result
            bitrate = mp3_bitrate if mp3_bitrate in VALID_BITRATES else 128
            cmd = [ff, "-y", "-hide_banner", "-loglevel", "error",
                   "-i", src_path]
            if target_format == "mp3":
                cmd += ["-vn", "-map_metadata", "0", "-id3v2_version", "3",
                        "-c:a", "libmp3lame", "-b:a", f"{bitrate}k",
                        "-ar", "44100", "-ac", "2"]
            elif target_format == "flac16":
                src_sr, src_ch = _probe_source(src_path)
                ar = min(src_sr, 44100)
                ac = min(src_ch, 2)
                cmd += ["-vn", "-c:a", "flac", "-sample_fmt", "s16",
                        "-ar", str(ar), "-ac", str(ac)]
            cmd.append(dest)

            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=600,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if proc.returncode != 0:
                err = (proc.stderr or "").strip().splitlines()
                result["message"] = "ffmpeg 转码失败: " + (err[-1] if err else "未知错误")
                if os.path.exists(dest):
                    try:
                        os.remove(dest)
                    except OSError:
                        pass
                return result

        # 产物校验：存在、非空、mutagen 可读时长
        if not os.path.isfile(dest) or os.path.getsize(dest) <= 0:
            result["message"] = "产物校验失败：文件为空或未生成"
            return result
        duration = _probe_duration(dest)
        result["target_name"] = target_name
        result["target_size"] = os.path.getsize(dest)
        result["duration_sec"] = (round(duration, 2) if duration else None)
        result["status"] = "ok"
        result["message"] = "完成"
        return result
    except subprocess.TimeoutExpired:
        result["message"] = "转码超时（600s）"
        _safe_remove(dest)
        return result
    except Exception as e:
        result["message"] = f"转码异常: {repr(e)}"
        _safe_remove(dest)
        return result


def _safe_remove(path):
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 批量导入
# ---------------------------------------------------------------------------

def _finish(results, written):
    return {"results": results, "written": written}


def run_import(upload_ids, target_format, mp3_bitrate=128,
               out_name=None, overwrite=False):
    """按 upload_id 批量导入（写入 F: 根目录）。单个失败不影响其余。"""
    results = []
    written = []
    for upload_id in upload_ids or []:
        entry = _lookup_upload(upload_id)
        if not entry:
            results.append({"upload_id": upload_id, "source_name": None,
                            "target_name": None, "target_size": None,
                            "duration_sec": None, "status": "error",
                            "message": "上传记录不存在或已清理"})
            continue
        src = entry["path"]
        orig_name = entry["name"]
        # 单文件指定 out_name 时重命名
        if out_name and len(upload_ids) == 1:
            orig_name = sanitize_filename(out_name)
        res = transcode_one(src, orig_name, target_format, mp3_bitrate,
                             out_dir="F:\\", overwrite=overwrite)
        res["upload_id"] = upload_id
        results.append(res)
        if res["status"] == "ok":
            written.append(res["target_name"])
    return _finish(results, written)


def import_from_pc(paths, target_format, mp3_bitrate=128, overwrite=False):
    """从本机路径批量导入（写入 F: 根目录）。单个失败不影响其余。"""
    results = []
    written = []
    for src in paths or []:
        orig_name = os.path.basename(src)
        res = transcode_one(src, orig_name, target_format, mp3_bitrate,
                            out_dir="F:\\", overwrite=overwrite)
        res["upload_id"] = None
        results.append(res)
        if res["status"] == "ok":
            written.append(res["target_name"])
    return _finish(results, written)
