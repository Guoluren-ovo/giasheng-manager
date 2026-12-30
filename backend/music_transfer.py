# -*- coding: utf-8 -*-
"""伽声管家 · 在线音乐「存到耳机」传输队列。

职责：入队校验 → 后台单线程串行消费（准备音源 → 下载 → 识别格式 → 转码/复制
→ 容量/重名 → .part 写入耳机根目录 → 回读校验 → 追加顺序末尾 → 刷新曲库）。
已结束任务记录持久化到 state("music_transfer_records")，最多 50 条，启动时恢复。

红线：
- 本模块不写任何 HTTP 路由；路由层在 backend/music_transfer_api.py。
- 不直接操作 F: 盘；真机写盘路径一律取设备状态返回的 drive_path。
- 单测通过 set_device_override() 注入临时目录，绝不触碰真实 F:。
"""
import os
import subprocess
import threading
import time
import uuid

import requests

import config
from backend import device, order, library, transcode, state, music_store

try:  # 关闭 urllib3 不安全请求警告（verify=False）
    requests.packages.urllib3.disable_warnings()
except Exception:
    pass

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

_RECORD_LIMIT = 50
_CHUNK = 256 * 1024
_FREE_MARGIN = 16 * 1024 * 1024          # 写盘前预留 16MB 余量
_VALID_FORCE = {"auto", "flac16", "mp3_320"}
_COPY_EXTS = {"mp3", "flac"}
_AUDIO_EXTS = {"mp3", "flac", "m4a", "aac", "wav", "ogg", "ape", "wma", "opus"}

# ---------------------------------------------------------------------------
# 模块级状态（线程安全）
# ---------------------------------------------------------------------------

_LOCK = threading.RLock()
_queue: list[dict] = []          # 待跑 / 运行中的任务（按入队顺序）
_records: list[dict] = []        # 已结束任务（done / error / skipped）
_running: dict | None = None
_worker: threading.Thread | None = None
_specs: dict[str, dict] = {}     # job id -> 内部解析规格（不入快照、不持久化）
_batch_ids: set[str] = set()      # 当前批次 job id 集合
_batch_total = 0                  # 当前批次任务数

# 测试用设备目标注入：非 None 时替代 device.get_device_status()
DRIVE_OVERRIDE: dict | None = None


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _now() -> float:
    return time.time()


def _safe_remove(path: str) -> None:
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def _snapshot(job: dict) -> dict:
    """导出任务快照（剔除内部规格字段；quality 深拷贝）。"""
    snap = dict(job)
    snap["quality"] = dict(job.get("quality") or {})
    return snap


def _set_stage(job: dict, stage: str, progress: float, message: str,
               error: str | None = None) -> None:
    job["stage"] = stage
    job["progress"] = round(min(100.0, max(0.0, float(progress))), 2)
    job["message"] = message
    job["updated_at"] = _now()
    if error is not None:
        job["error"] = error


def _sz(n: int) -> str:
    n = int(n or 0)
    return f"{n / 1048576:.1f}MB" if n >= 1048576 else f"{max(1, n // 1024)}KB"


def _music():
    """懒加载 backend.music（避免循环导入；music.py 未就绪时抛异常由上层捕获）。"""
    from backend import music  # noqa: PLC0415
    return music


def _item_label(item) -> str:
    if not isinstance(item, dict):
        return "未命名"
    for key in ("token", "track_key"):
        if item.get(key):
            return str(item[key])[:24]
    return str(item.get("song_name") or "未命名")


def _probe(path: str) -> dict | None:
    """用 mutagen 读取音频元数据；解析失败返回 None。"""
    try:
        from mutagen import File as MFile  # noqa: PLC0415
        audio = MFile(path)
        if audio is None or audio.info is None:
            return None
        info = audio.info
        return {
            "bits_per_sample": getattr(info, "bits_per_sample", None),
            "sample_rate": getattr(info, "sample_rate", None),
            "channels": getattr(info, "channels", None),
            "duration": getattr(info, "length", None),
        }
    except Exception:
        return None


def _quality_meta(meta: dict | None, ext: str) -> dict:
    bits = (meta or {}).get("bits_per_sample")
    sr = (meta or {}).get("sample_rate")
    level = "ok"
    note = ""
    if ext == "flac" and ((bits and bits > 16) or (sr and sr > 48000)):
        level = "warn"
        parts = []
        if bits and bits > 16:
            parts.append(f"{bits}bit")
        if sr and sr > 48000:
            parts.append(f"{int(round(sr / 1000))}kHz")
        note = "".join(parts) + "，建议转 FLAC 16bit(可转16bit)"
    return {"bits_per_sample": bits, "sample_rate": sr,
            "level": level, "note": note}


# ---------------------------------------------------------------------------
# 设备目标（支持测试注入）
# ---------------------------------------------------------------------------

def set_device_override(status: dict | None) -> None:
    """测试用：注入设备目标状态（dict，含 connected/drive/drive_path/free_bytes/total_bytes）。

    传 None 恢复真实设备探测。仅测试使用，禁止业务代码调用。
    """
    global DRIVE_OVERRIDE
    DRIVE_OVERRIDE = dict(status) if status else None


def _device_target(refresh: bool = True) -> dict:
    if DRIVE_OVERRIDE is not None:
        return dict(DRIVE_OVERRIDE)
    return device.get_device_status(refresh=refresh) or {}


# ---------------------------------------------------------------------------
# 异常类型
# ---------------------------------------------------------------------------

class TransferError(Exception):
    """传输队列业务异常（中文原因）。"""


# ---------------------------------------------------------------------------
# 记录持久化
# ---------------------------------------------------------------------------

def _persist_records() -> None:
    items = sorted(
        (_snapshot(j) for j in _records),
        key=lambda j: j.get("finished_at") or 0,
        reverse=True,
    )[:_RECORD_LIMIT]
    state.save_json("music_transfer_records", {"items": items})


# ---------------------------------------------------------------------------
# 入队：音源解析与校验
# ---------------------------------------------------------------------------

def _norm_options(options: dict | None) -> dict:
    options = options or {}
    force = options.get("force", "auto")
    if force not in _VALID_FORCE:
        force = "auto"
    return {"force": force, "overwrite": bool(options.get("overwrite", False))}


def _resolve_spec(item: dict) -> tuple[dict | None, dict | None]:
    """校验单个 item，返回 (spec, rejected)；二者其一为 None。"""
    if not isinstance(item, dict):
        return None, {"name": "未命名", "reason": "条目格式不正确"}

    token = item.get("token")
    track_key = item.get("track_key")
    name = str(item.get("song_name") or "未知曲目")
    singers = str(item.get("singers") or "")
    ext = str(item.get("ext") or "mp3").lower().lstrip(".")

    # ---- token：搜索结果 / 注册表中已解析曲目 ----
    if token:
        try:
            music = _music()
        except Exception as err:
            return None, {"name": _item_label(item), "reason": f"音乐模块未就绪：{err}"}
        entry = music.REGISTRY.get(token)
        if not entry:
            return None, {"name": _item_label(item), "reason": "曲目已过期，请重新搜索"}
        song = entry.get("song_info")
        ext = str(getattr(song, "ext", ext) or ext).lower().lstrip(".")
        spec = {
            "kind": "token", "entry": entry, "song": song,
            "name": str(getattr(song, "song_name", "") or name),
            "singers": str(getattr(song, "singers", "") or singers),
            "ext": ext, "src_kind": "search", "track_key": None,
            "token": token, "identifier": getattr(song, "identifier", "") or "",
        }
        return spec, None

    # ---- track_key：收藏 / 最近播放 ----
    if track_key:
        key = str(track_key)
        rec = music_store.get_track(key)
        if not rec:
            return None, {"name": _item_label(item),
                          "reason": "找不到这首歌的收藏或播放记录"}
        payload = rec if isinstance(rec, dict) else {}
        p_name = str(payload.get("song_name") or name)
        p_singers = str(payload.get("singers") or singers)
        p_ext = str(payload.get("ext") or ext or "mp3").lower().lstrip(".")
        source_id = key.split(":", 1)[0] if ":" in key else str(payload.get("source") or "")
        src_kind = "recent" if ("played_at" in rec or "play_count" in rec) else "favorite"
        spec = {
            "kind": "track", "payload": payload, "source_id": source_id,
            "name": p_name, "singers": p_singers, "ext": p_ext,
            "src_kind": src_kind, "track_key": key, "token": None,
            "identifier": payload.get("identifier", "") or "",
        }
        # 优先本机已有下载副本
        local = None
        try:
            music = _music()
            local = music.local_download_path(payload, source_id)
        except Exception:
            local = None
        if local:
            spec["kind"] = "track_local"
            spec["src"] = local
        return spec, None

    return None, {"name": _item_label(item), "reason": "无法识别的音源类型"}


def enqueue(items, options=None) -> dict:
    """把在线曲目加入传输队列。

    items: 扁平 payload 列表（含 token 或 track_key）；
    options: {"force": "auto|flac16|mp3_320", "overwrite": bool}。
    返回 §6.9 契约结构：jobs / rejected / total / queued / error。
    """
    opts = _norm_options(options)
    items = items or []

    status = _device_target()
    connected = bool(status.get("connected")) and bool(status.get("drive"))
    if not connected:
        msg = "未检测到伽声耳机，请先到「设备连接」页扫描设备"
        return {
            "jobs": [],
            "rejected": [{"name": _item_label(it), "reason": msg} for it in items],
            "total": 0, "queued": 0, "error": msg,
        }

    jobs: list[dict] = []
    rejected: list[dict] = []
    for item in items:
        try:
            spec, rej = _resolve_spec(item)
        except Exception as err:
            rejected.append({"name": _item_label(item),
                             "reason": f"音源解析失败：{err}"})
            continue
        if rej:
            rejected.append(rej)
            continue

        job = {
            "id": "t_" + uuid.uuid4().hex[:8],
            "track_key": spec.get("track_key"),
            "token": spec.get("token"),
            "song_name": spec["name"], "singers": spec["singers"],
            "ext": spec["ext"], "src_kind": spec["src_kind"],
            "status": "queued", "stage": "等待中", "progress": 0,
            "message": "已加入传输队列", "error": None,
            "target_name": None, "target_size": None, "duration_sec": None,
            "action": None,
            "quality": {"bits_per_sample": None, "sample_rate": None,
                        "level": "ok", "note": ""},
            "overwrite": opts["overwrite"],
            "created_at": _now(), "started_at": None,
            "finished_at": None, "updated_at": _now(),
        }
        _specs[job["id"]] = {"spec": spec, "options": opts}
        with _LOCK:
            if not _queue and _running is None:
                _batch_ids.clear()
                globals()["_batch_total"] = 0
            _queue.append(job)
            _batch_ids.add(job["id"])
            globals()["_batch_total"] += 1
        jobs.append(_snapshot(job))

    _ensure_worker()
    return {"jobs": jobs, "rejected": rejected,
            "total": len(jobs), "queued": len(jobs), "error": None}


# ---------------------------------------------------------------------------
# 队列消费线程
# ---------------------------------------------------------------------------

def _ensure_worker() -> None:
    global _worker
    with _LOCK:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_worker_loop, daemon=True)
            _worker.start()


def _worker_loop() -> None:
    global _running
    while True:
        with _LOCK:
            if not _queue:
                return
            job = _queue.pop(0)
            _running = job
        try:
            _run_job(job)
        except Exception as err:  # 兜底：单任务异常不拖垮线程
            _finish_error(job, f"传输异常：{err}")
        finally:
            with _LOCK:
                _running = None
                _records.append(job)
                _specs.pop(job["id"], None)
            try:
                _persist_records()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# 音源准备
# ---------------------------------------------------------------------------

def _download_remote(job: dict, url: str, headers, cookies, ext: str,
                     tmp_files: list[str]) -> str:
    os.makedirs(config.MUSIC_TMP_DIR, exist_ok=True)
    dst = os.path.join(config.MUSIC_TMP_DIR, f"dl_{job['id']}.{ext or 'mp3'}")
    tmp_files.append(dst)
    _set_stage(job, "下载中", 5, "正在连接音源…")
    one_mb = 1024 * 1024
    try:
        with requests.get(url, headers=headers, cookies=cookies, stream=True,
                          timeout=(10, 30), verify=False) as resp:
            resp.raise_for_status()
            total = int(resp.headers.get("Content-Length", 0) or 0)
            done = 0
            with open(dst, "wb") as fp:
                for chunk in resp.iter_content(chunk_size=_CHUNK):
                    if not chunk:
                        continue
                    fp.write(chunk)
                    done += len(chunk)
                    if total > 0:
                        job["progress"] = round(min(30.0, 5 + 25 * done / total), 2)
                        job["message"] = f"正在下载 {done / one_mb:.1f}MB / {total / one_mb:.1f}MB"
                    else:
                        import math  # noqa: PLC0415
                        p = 5 + 24 * (1 - math.exp(-done / (8 * one_mb)))
                        job["progress"] = round(min(29.0, p), 2)
                        job["message"] = f"正在下载 {done / one_mb:.1f}MB"
                    job["updated_at"] = _now()
    except Exception as err:
        _safe_remove(dst)
        raise TransferError(f"网络下载失败：{err}")
    if not os.path.isfile(dst) or os.path.getsize(dst) <= 0:
        _safe_remove(dst)
        raise TransferError("网络下载失败：产物为空")
    job["progress"] = 30
    job["message"] = "音源下载完成"
    job["updated_at"] = _now()
    return dst


def _resolve_source(job: dict, spec: dict, tmp_files: list[str]) -> str:
    """准备音源；返回本地可读取的源文件路径。"""
    _set_stage(job, "准备音源", 5, "正在准备音源")

    if spec["kind"] == "token":
        song = spec["song"]
        url = getattr(song, "download_url", None)
        if not isinstance(url, str) or not url.startswith("http"):
            raise TransferError("该曲目没有可用的下载地址")
        return _download_remote(job, url, spec["entry"].get("headers"),
                                spec["entry"].get("cookies"),
                                spec["ext"], tmp_files)

    if spec["kind"] == "track_local":
        if not os.path.isfile(spec["src"]):
            raise TransferError("本地音源文件不存在")
        return spec["src"]

    if spec["kind"] == "track":
        payload, source_id = spec["payload"], spec["source_id"]
        keyword = f"{spec['name']} {spec['singers']}".strip()
        try:
            music = _music()
            cands = music.search_source_once(source_id, keyword, timeout=None)
            match = music.pick_match(cands, spec["name"], spec["singers"],
                                     identifier=spec["identifier"])
        except Exception as err:
            raise TransferError(f"重新解析音源失败：{err}")
        if not match:
            raise TransferError("原音乐源暂时搜不到了，可手动搜索试试")
        headers, cookies = {}, {}
        try:
            client = music.MANAGER.client(source_id)
            headers = dict(getattr(client, "default_download_headers", {}) or {})
            cookies = dict(getattr(client, "default_download_cookies", {}) or {})
        except Exception:
            pass
        url = getattr(match, "download_url", None)
        if not isinstance(url, str) or not url.startswith("http"):
            raise TransferError("该曲目没有可用的下载地址")
        spec["name"] = str(getattr(match, "song_name", "") or spec["name"])
        spec["singers"] = str(getattr(match, "singers", "") or spec["singers"])
        spec["ext"] = str(getattr(match, "ext", spec["ext"]) or spec["ext"]).lower().lstrip(".")
        job["song_name"], job["singers"], job["ext"] = (
            spec["name"], spec["singers"], spec["ext"])
        return _download_remote(job, url, headers, cookies,
                                 spec["ext"], tmp_files)

    raise TransferError("音源类型无法识别")


# ---------------------------------------------------------------------------
# 格式决策 / 转码
# ---------------------------------------------------------------------------

def _decide_mode(force: str, ext: str) -> tuple[str, str, str]:
    """返回 (mode, out_ext, action)。"""
    if force == "flac16":
        return "flac16", "flac", "transcoded_flac16"
    if force == "mp3_320":
        return "mp3", "mp3", "transcoded_mp3_320"
    if ext in _COPY_EXTS:
        return "copy", ext, "copied"
    return "mp3", "mp3", "transcoded_mp3_320"


def _transcode(job: dict, src: str, mode: str, src_duration: float | None,
               tmp_files: list[str]) -> str:
    ff = transcode.get_ffmpeg_path()
    if not ff:
        raise TransferError("未找到 ffmpeg，无法转码")
    os.makedirs(config.MUSIC_TMP_DIR, exist_ok=True)
    out_ext = "mp3" if mode == "mp3" else "flac"
    out = os.path.join(config.MUSIC_TMP_DIR, f"out_{job['id']}.{out_ext}")
    tmp_files.append(out)
    label = "MP3 320k" if mode == "mp3" else "FLAC 16bit"
    _set_stage(job, "转码中", 31, f"转码中 0%（{label}）")

    cmd = [ff, "-y", "-hide_banner", "-nostats", "-loglevel", "error",
           "-progress", "pipe:1", "-i", src]
    if mode == "mp3":
        cmd += ["-vn", "-map_metadata", "0", "-id3v2_version", "3",
                "-c:a", "libmp3lame", "-b:a", "320k", "-ar", "44100", "-ac", "2"]
    else:
        meta = _probe(src) or {}
        sr = int(meta.get("sample_rate") or 44100)
        ch = int(meta.get("channels") or 2)
        cmd += ["-vn", "-c:a", "flac", "-sample_fmt", "s16",
                "-ar", str(min(sr, 44100)), "-ac", str(min(ch, 2))]
    cmd.append(out)

    trans_start = _now()
    out_time = 0.0
    parsed = False
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1, encoding="utf-8", errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception as err:
        _safe_remove(out)
        raise TransferError(f"ffmpeg 调用失败：{err}")

    try:
        for line in proc.stdout:
            line = line.strip()
            if line.startswith("out_time_us="):
                try:
                    out_time = int(line.split("=")[1]) / 1_000_000
                    parsed = True
                except ValueError:
                    pass
            elif line.startswith("out_time_ms="):
                try:
                    out_time = int(line.split("=")[1]) / 1000
                    parsed = True
                except ValueError:
                    pass
            elif line == "progress=continue":
                if parsed and src_duration:
                    r = min(1.0, out_time / src_duration)
                    p = 31 + 39 * r
                else:
                    elapsed = _now() - trans_start
                    p = min(66.0, 31 + 35 * elapsed / 60)
                job["progress"] = round(p, 2)
                job["message"] = f"转码中 {p:.0f}%（{label}）"
                job["updated_at"] = _now()
        proc.wait(timeout=600)
    except subprocess.TimeoutExpired:
        proc.kill()
        _safe_remove(out)
        raise TransferError("ffmpeg 转码超时（600s）")
    except Exception as err:
        _safe_remove(out)
        raise TransferError(f"ffmpeg 调用失败：{err}")

    if proc.returncode != 0:
        err_lines = (proc.stderr.read() or "").strip().splitlines()
        _safe_remove(out)
        raise TransferError("ffmpeg 转码失败：" + (err_lines[-1] if err_lines else "未知错误"))
    if not os.path.isfile(out) or os.path.getsize(out) <= 0:
        _safe_remove(out)
        raise TransferError("转码产物为空")
    job["progress"] = 70
    job["message"] = f"转码完成（{label}）"
    job["updated_at"] = _now()
    return out


# ---------------------------------------------------------------------------
# 单任务执行
# ---------------------------------------------------------------------------

def _finish_error(job: dict, msg: str) -> None:
    job["status"] = "error"
    job["stage"] = "失败"
    job["error"] = msg
    job["finished_at"] = _now()
    job["updated_at"] = _now()


def _action_text(action: str | None) -> str:
    return {
        "copied": "原样拷贝",
        "replaced": "已替换同名文件",
        "transcoded_mp3_320": "已转 MP3 320k",
        "transcoded_flac16": "已转 FLAC 16bit",
        "skipped_exists": "已在耳机（跳过）",
    }.get(action or "", action or "")


def _refresh_after_job() -> None:
    """每完成一首后刷新设备缓存 / 设备状态 / 曲库；刷新失败不判任务失败。"""
    try:
        device.invalidate_cache()
        device.get_device_status(refresh=True)
        library.scan(force=True)
    except Exception:
        pass


def _run_job(job: dict) -> None:
    spec = _specs[job["id"]]["spec"]
    opts = _specs[job["id"]]["options"]
    tmp_files: list[str] = []
    dest: str | None = None
    part: str | None = None

    try:
        job["started_at"] = _now()
        src = _resolve_source(job, spec, tmp_files)

        # 识别格式
        _set_stage(job, "识别格式", 31, "正在识别音频格式")
        meta = _probe(src)
        job["quality"] = _quality_meta(meta, spec["ext"])
        src_duration = (meta or {}).get("duration")

        mode, out_ext, action = _decide_mode(opts["force"], spec["ext"])

        # 目标文件名
        if spec["src_kind"] in ("search", "favorite", "recent"):
            base = (f"{transcode.sanitize_filename(spec['name'])} - "
                    f"{transcode.sanitize_filename(spec['singers'])}")
        else:
            base = os.path.splitext(
                transcode.sanitize_filename(os.path.basename(spec["name"])))[0]
        base = base[:120]

        # 转码先落 tmp，便于取实际产物大小
        product_path = src
        if mode != "copy":
            product_path = _transcode(job, src, mode, src_duration, tmp_files)

        # 容量检查（刷新设备状态）
        _set_stage(job, "检查容量", 33, "正在检查耳机剩余空间")
        status = _device_target()
        drive_path = status.get("drive_path") or ""
        free_bytes = int(status.get("free_bytes") or 0)
        product_size = os.path.getsize(product_path)
        if free_bytes <= product_size + _FREE_MARGIN:
            raise TransferError(
                f"耳机剩余空间不足（可用 {_sz(free_bytes)}，需要 {_sz(product_size)}）")

        # 重名处理
        target_name = f"{base}.{out_ext}"
        dest = os.path.join(drive_path, target_name)
        if os.path.exists(dest):
            exist_size = os.path.getsize(dest)
            if exist_size == product_size:
                job["status"] = "skipped"
                job["stage"] = "跳过"
                job["action"] = "skipped_exists"
                job["target_name"] = target_name
                job["target_size"] = exist_size
                job["message"] = "已在耳机（同名同大小，跳过）"
                job["finished_at"] = _now()
                job["updated_at"] = _now()
                return
            if opts["overwrite"]:
                action = "replaced"
            else:
                n = 2
                while True:
                    cand = os.path.join(drive_path, f"{base} ({n}).{out_ext}")
                    if not os.path.exists(cand):
                        dest, target_name = cand, os.path.basename(cand)
                        break
                    n += 1

        # 写入耳机根：先 .part 再原子替换
        part = dest + ".part"
        _set_stage(job, "复制中", 70, "正在复制到耳机")
        one_mb = 1024 * 1024
        copied = 0
        with open(part, "wb") as fp:
            with open(product_path, "rb") as sf:
                while True:
                    chunk = sf.read(_CHUNK)
                    if not chunk:
                        break
                    fp.write(chunk)
                    copied += len(chunk)
                    if product_size > 0:
                        job["progress"] = round(min(90.0, 70 + 20 * copied / product_size), 2)
                        job["message"] = (f"正在复制 {copied / one_mb:.1f}MB / "
                                          f"{product_size / one_mb:.1f}MB")
                        job["updated_at"] = _now()
        os.replace(part, dest)
        part = None

        # 回读校验：大小 + mutagen 可解析时长
        _set_stage(job, "校验中", 90, "正在回读校验产物")
        if not os.path.isfile(dest) or os.path.getsize(dest) != product_size:
            _safe_remove(dest)
            raise TransferError("回读校验失败：产物大小不一致")
        job["progress"] = 93
        job["updated_at"] = _now()
        out_meta = _probe(dest)
        if not out_meta or not out_meta.get("duration") or out_meta["duration"] <= 0:
            _safe_remove(dest)
            raise TransferError("回读校验失败：产物无法被音频解析器识别")
        job["duration_sec"] = round(out_meta["duration"], 2)
        job["progress"] = 96
        job["updated_at"] = _now()

        # 追加顺序末尾（失败不判任务失败）
        _set_stage(job, "调整顺序", 96, "正在调整播放顺序")
        order_hint = None
        try:
            order_res = order.get_order()
            cur = [e["name"] for e in order_res["entries"]
                   if not e["is_dir"] and not e.get("is_volume")]
            # 新文件落盘后目录项可能已自然在末尾；先剔除已存在的目标名，避免重复条目
            cur2 = [n for n in cur if n != target_name]
            new_names = cur2 + [target_name]
            if new_names != cur:
                order.apply_order(new_names, note="在线音乐存入: " + target_name)
        except Exception as err:
            order_hint = f"未能调整顺序：{err}"

        job["status"] = "done"
        job["stage"] = "完成"
        job["progress"] = 100
        job["target_name"] = target_name
        job["target_size"] = product_size
        job["action"] = action
        base_msg = f"已传到耳机：{target_name}（{_action_text(action)}）"
        if order_hint:
            base_msg += f"；（提示：{order_hint}）"
        job["message"] = base_msg
        job["finished_at"] = _now()
        job["updated_at"] = _now()

    except TransferError as err:
        for leftover in (dest, part):
            if leftover:
                _safe_remove(leftover)
        _finish_error(job, str(err))
    except Exception as err:
        for leftover in (dest, part):
            if leftover:
                _safe_remove(leftover)
        _finish_error(job, f"传输异常：{err}")
    finally:
        for f in tmp_files:
            _safe_remove(f)
        _refresh_after_job()


# ---------------------------------------------------------------------------
# 状态 / 记录查询
# ---------------------------------------------------------------------------

def is_busy() -> bool:
    with _LOCK:
        return _running is not None or any(j["status"] == "queued" for j in _queue)


def _earphone_snapshot(status: dict) -> dict:
    drive_path = status.get("drive_path") or ""
    count = 0
    if status.get("connected") and drive_path and os.path.isdir(drive_path):
        try:
            for name in os.listdir(drive_path):
                ext = os.path.splitext(name)[1].lower().lstrip(".")
                if ext in _AUDIO_EXTS:
                    count += 1
        except OSError:
            pass
    return {
        "connected": bool(status.get("connected")),
        "drive": status.get("drive") or "",
        "free_bytes": int(status.get("free_bytes") or 0),
        "total_bytes": int(status.get("total_bytes") or 0),
        "count": count,
    }


def get_status() -> dict:
    with _LOCK:
        queue = [_snapshot(j) for j in _queue if j["status"] in ("queued", "running")]
        current = _snapshot(_running) if _running is not None else None
        counts = {"queued": 0, "running": 0, "done": 0, "error": 0, "skipped": 0}
        for j in _queue:
            if j["status"] == "queued":
                counts["queued"] += 1
        if _running is not None:
            counts["running"] += 1

        done_count = failed_count = skipped_count = 0
        for j in _records:
            if j["id"] not in _batch_ids:
                continue
            if j["status"] == "done":
                done_count += 1
            elif j["status"] == "error":
                failed_count += 1
            elif j["status"] == "skipped":
                skipped_count += 1
            counts[j["status"]] = counts.get(j["status"], 0) + 1

        total_count = _batch_total
        ended = done_count + failed_count + skipped_count
        if total_count == 0:
            overall_progress = 0.0
        else:
            running_frac = (_running["progress"] / 100.0) if _running is not None else 0.0
            overall_progress = round(100 * (ended + running_frac) / total_count, 1)
            if ended >= total_count and _running is None:
                overall_progress = 100.0

        records = sorted(
            (_snapshot(j) for j in _records),
            key=lambda j: j.get("finished_at") or 0,
            reverse=True,
        )[:_RECORD_LIMIT]

    status = _device_target()
    return {
        "busy": is_busy(),
        "current": current,
        "queue": queue,
        "records": records,
        "counts": counts,
        "total_count": total_count,
        "done_count": done_count,
        "failed_count": failed_count,
        "skipped_count": skipped_count,
        "overall_progress": overall_progress,
        "earphone": _earphone_snapshot(status),
    }


def snapshot_status_for_sse() -> dict:
    """SSE 推送用状态快照（与 get_status 同构）。"""
    return get_status()


def get_records(limit: int = 50) -> dict:
    with _LOCK:
        items = sorted(
            (_snapshot(j) for j in _records),
            key=lambda j: j.get("finished_at") or 0,
            reverse=True,
        )
    return {"items": items[:limit]}


def clear_records() -> dict:
    with _LOCK:
        _records.clear()
    state.save_json("music_transfer_records", {"items": []})
    return {"cleared": True}


def cancel_pending() -> dict:
    """取消所有排队中（queued）任务；运行中的任务不受影响。"""
    cancelled = 0
    with _LOCK:
        for j in _queue:
            if j["status"] == "queued":
                j["status"] = "error"
                j["stage"] = "失败"
                j["error"] = "已取消"
                j["message"] = "已取消（排队中取消）"
                j["finished_at"] = _now()
                _records.append(j)
                cancelled += 1
    try:
        _persist_records()
    except Exception:
        pass
    return {"cancelled": cancelled}


def check_existing(tracks) -> dict:
    """标记哪些曲目已在耳机根目录。

    返回 {"existing": {track_key: 目标文件名}, "names": [根目录全部音频文件名]}。
    """
    status = _device_target()
    drive_path = status.get("drive_path") or ""
    names: list[str] = []
    if status.get("connected") and drive_path and os.path.isdir(drive_path):
        try:
            names = [n for n in os.listdir(drive_path)
                     if os.path.splitext(n)[1].lower().lstrip(".") in _AUDIO_EXTS]
        except OSError:
            names = []
    name_set = set(names)
    existing: dict[str, str] = {}
    for t in tracks or []:
        if not isinstance(t, dict):
            continue
        key = t.get("track_key")
        if not key:
            continue
        base = (f"{transcode.sanitize_filename(t.get('song_name') or '')} - "
                f"{transcode.sanitize_filename(t.get('singers') or '')}")
        ext = str(t.get("ext") or "mp3").lower().lstrip(".")
        target = f"{base}.{ext}"
        if target in name_set:
            existing[str(key)] = target
    return {"existing": existing, "names": names}


def get_options() -> dict:
    status = _device_target()
    return {
        "modes": [
            {"id": "auto", "label": "智能（MP3/FLAC 原样，其余转 MP3 320k）"},
            {"id": "flac16", "label": "FLAC 16bit"},
            {"id": "mp3_320", "label": "MP3 320k"},
        ],
        "connected": bool(status.get("connected")),
        "drive": status.get("drive") or "",
        "free_bytes": int(status.get("free_bytes") or 0),
        "total_bytes": int(status.get("total_bytes") or 0),
    }


# ---------------------------------------------------------------------------
# 测试用重置
# ---------------------------------------------------------------------------

def reset_state() -> None:
    """测试用：清空内存队列 / 记录 / 规格，并清持久化记录。"""
    global _worker
    with _LOCK:
        _queue.clear()
        _records.clear()
        _specs.clear()
        _running = None
        _batch_ids.clear()
        globals()["_batch_total"] = 0
        _worker = None
    state.save_json("music_transfer_records", {"items": []})


# ---------------------------------------------------------------------------
# 启动时恢复历史记录
# ---------------------------------------------------------------------------

try:
    _stored = state.load_json("music_transfer_records", default={"items": []}) or {}
    _records = list(_stored.get("items") or [])
except Exception:
    _records = []
