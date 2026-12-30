# -*- coding: utf-8 -*-
"""伽声管家 · 在线音乐 路由 Blueprint（不含 /api/music/earphone/*，归传输模块）。

路由全路径 `/api/music/...`，信封：成功 {"ok": true, "data": ...}，
失败 {"ok": false, "error": "中文错误信息"}；参数错误 400，不存在 404，
SSE 路由（text/event-stream）除外。

路由层保持单薄：曲目注册表 / 搜索流 / 下载 / 重放等能力来自 `backend.music`
（按需 lazy import，模块未就绪不拖垮整个 app 注册）；本地数据（收藏 / 历史 /
统计）来自 `backend.music_store`。
"""
import hashlib
import os
from urllib.parse import quote

import requests
import urllib3
from flask import (Blueprint, Response, jsonify, request, send_file,
                   send_from_directory, stream_with_context)

import config
from backend import music_settings as settings_store
from backend import music_store as store

urllib3.disable_warnings()

bp = Blueprint("music", __name__)

_AUDIO_MIME = {
    "mp3": "audio/mpeg", "flac": "audio/flac", "wav": "audio/wav",
    "m4a": "audio/mp4", "aac": "audio/aac", "ape": "audio/x-ape",
    "ogg": "audio/ogg", "wma": "audio/x-ms-wma",
}


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------

def _load_music():
    """lazy import backend.music；模块缺失 / 未就绪时返回 None，不抛异常。"""
    try:
        from backend import music  # type: ignore
        return music
    except Exception:
        return None


def _ok(data, msg=None):
    body = {"ok": True, "data": data}
    if msg:
        body["msg"] = msg
    return jsonify(body), 200


def _fail(error, code=200):
    return jsonify({"ok": False, "error": error}), code


def _supported(music):
    return getattr(music, "SUPPORTED_SOURCES", None) or {}


def _source_order(music):
    order = getattr(music, "SOURCE_ORDER", None)
    if order:
        return order
    return list(_supported(music).keys())


def _default_sources(music):
    defaults = getattr(music, "DEFAULT_SOURCES", None)
    if defaults:
        return list(defaults)
    supported = _supported(music)
    return [sid for sid in _source_order(music) if supported.get(sid, {}).get("default")]


def _parse_sources(raw, music):
    """解析 sources 查询参数：过滤到合法音源；非法 / 空则回落默认音源。"""
    supported = _supported(music)
    picked = []
    for item in str(raw or "").split(","):
        sid = item.strip()
        if sid and sid in supported and sid not in picked:
            picked.append(sid)
    if not picked:
        picked = _default_sources(music)
    return picked


def _sniff_image_type(data):
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


# ---------------------------------------------------------------------------
# 6.1 音源列表
# ---------------------------------------------------------------------------

@bp.route("/api/music/sources", methods=["GET"])
def api_music_sources():
    music = _load_music()
    supported = _supported(music)
    sources = []
    for sid in _source_order(music):
        meta = supported.get(sid) or {}
        sources.append({
            "id": sid,
            "label": meta.get("label", sid),
            "short": meta.get("short", sid),
            "default": bool(meta.get("default", False)),
        })
    return _ok({"sources": sources, "defaults": _default_sources(music)})


# ---------------------------------------------------------------------------
# 6.2 搜索（SSE 流）
# ---------------------------------------------------------------------------

@bp.route("/api/music/search", methods=["GET"])
def api_music_search():
    keyword = (request.args.get("q") or "").strip()
    if not keyword:
        return _fail("请输入搜索关键词", 400)

    music = _load_music()
    if music is None:
        return _fail("在线音乐模块未就绪，请稍后再试", 503)

    sources = _parse_sources(request.args.get("sources", ""), music)

    # 记录搜索历史：失败不阻断搜索流
    try:
        supported = _supported(music)
        shorts = [supported[s]["short"] for s in sources if s in supported]
        store.record_search_history(keyword, shorts)
    except Exception:
        pass

    def generate():
        yield "retry: 10000\n\n"
        try:
            for block in music.search_stream(keyword, sources):
                if block:
                    yield block
        except Exception as exc:
            import json
            yield ("event: source_error\ndata: "
                   + json.dumps({"source": "*", "message": f"搜索失败: {exc}"},
                                 ensure_ascii=False) + "\n\n")

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------------------
# 6.3 在线音频流（代理上游，支持 Range）
# ---------------------------------------------------------------------------

@bp.route("/api/music/stream/<token>", methods=["GET"])
def api_music_stream(token):
    music = _load_music()
    entry = None if music is None else music.REGISTRY.get(token)
    if not entry:
        return "expired", 404

    song = entry.get("song_info") if isinstance(entry, dict) else None
    url = getattr(song, "download_url", None) if song is not None else None
    if not isinstance(url, str) or not url.startswith("http"):
        return "no audio url", 404

    upstream_headers = dict(entry.get("headers") or {})
    range_header = request.headers.get("Range")
    if range_header:
        upstream_headers["Range"] = range_header

    try:
        up = requests.get(url, headers=upstream_headers,
                          cookies=entry.get("cookies"), stream=True,
                          timeout=(10, 30), verify=False)
    except Exception as exc:
        return f"upstream error: {exc}", 502

    ext = (str(getattr(song, "ext", "mp3") or "mp3")).lstrip(".").lower()
    resp_headers = {
        "Content-Type": _AUDIO_MIME.get(ext, "application/octet-stream"),
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-cache",
    }
    for h in ("Content-Length", "Content-Range"):
        if h in up.headers:
            resp_headers[h] = up.headers[h]

    def generate():
        try:
            for chunk in up.iter_content(chunk_size=64 * 1024):
                if chunk:
                    yield chunk
        finally:
            up.close()

    return Response(stream_with_context(generate()), status=up.status_code,
                    headers=resp_headers)


# ---------------------------------------------------------------------------
# 6.4 封面：实时结果（token）/ 已保存曲目（key，磁盘缓存）
# ---------------------------------------------------------------------------

@bp.route("/api/music/cover/<token>", methods=["GET"])
def api_music_cover_token(token):
    music = _load_music()
    entry = None if music is None else music.REGISTRY.get(token)
    if not entry:
        return "", 404
    song = entry.get("song_info") if isinstance(entry, dict) else None
    url = getattr(song, "cover_url", None) if song is not None else None
    if not isinstance(url, str) or not url.startswith("http"):
        return "", 404
    try:
        ua = (entry.get("headers") or {}).get("User-Agent", "Mozilla/5.0")
        up = requests.get(url, headers={"User-Agent": ua},
                          timeout=(10, 20), verify=False)
        ctype = up.headers.get("Content-Type", "image/jpeg")
        return Response(up.content, status=up.status_code, headers={
            "Content-Type": ctype,
            "Cache-Control": "public, max-age=86400",
        })
    except Exception:
        return "", 502


@bp.route("/api/music/cover", methods=["GET"])
def api_music_cover_key():
    key = (request.args.get("key") or "").strip()
    if not key:
        return "", 404

    rec = store.get_track(key)
    if not rec:
        return "", 404
    url = rec.get("cover_url") or ""
    if not isinstance(url, str) or not url.startswith("http"):
        return "", 404

    os.makedirs(config.MUSIC_COVER_DIR, exist_ok=True)
    base = os.path.join(config.MUSIC_COVER_DIR,
                        hashlib.sha1(key.encode("utf-8")).hexdigest())
    type_file = base + ".type"

    if os.path.isfile(base):
        ctype = "image/jpeg"
        if os.path.isfile(type_file):
            try:
                with open(type_file, "r", encoding="utf-8") as fp:
                    ctype = fp.read().strip() or ctype
            except Exception:
                pass
        return send_file(base, mimetype=ctype, max_age=86400)

    try:
        up = requests.get(url, headers={"User-Agent": "Mozilla/5.0"},
                          timeout=(10, 20), verify=False)
        if up.status_code != 200 or not up.content:
            return "", 502
        data = up.content
        ctype = (up.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if not ctype.startswith("image/"):
            ctype = _sniff_image_type(data)
        with open(base, "wb") as fp:
            fp.write(data)
        try:
            with open(type_file, "w", encoding="utf-8") as fp:
                fp.write(ctype)
        except Exception:
            pass
        return Response(data, mimetype=ctype,
                        headers={"Cache-Control": "public, max-age=86400"})
    except Exception:
        return "", 502


# ---------------------------------------------------------------------------
# 6.5 歌词
# ---------------------------------------------------------------------------

@bp.route("/api/music/lyric/<token>", methods=["GET"])
def api_music_lyric(token):
    music = _load_music()
    entry = None if music is None else music.REGISTRY.get(token)
    if not entry:
        return _ok({"lyric": ""})
    song = entry.get("song_info") if isinstance(entry, dict) else None
    lyric = getattr(song, "lyric", "") if song is not None else ""
    return _ok({"lyric": lyric or ""})


# ---------------------------------------------------------------------------
# v2 下载设置（§11.1 / §11.2）
# ---------------------------------------------------------------------------

@bp.route("/api/music/settings", methods=["GET"])
def api_music_settings_get():
    return _ok(settings_store.get_settings())


@bp.route("/api/music/settings", methods=["POST"])
def api_music_settings_post():
    raw = request.get_json(force=True, silent=True)
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        return _fail("设置参数格式错误，应为 JSON 对象", 400)
    try:
        result = settings_store.save_settings(raw)
    except ValueError as exc:
        return _fail(str(exc), 400)
    return _ok(result)


# ---------------------------------------------------------------------------
# 6.6 下载到本机（v2：target=local|earphone）
# ---------------------------------------------------------------------------

@bp.route("/api/music/download", methods=["POST"])
def api_music_download():
    body = request.get_json(force=True, silent=True) or {}
    target = str(body.get("target") or "local").strip().lower()
    if target not in ("local", "earphone"):
        return _fail("下载位置参数不正确（仅支持 local 或 earphone）", 400)

    if target == "earphone":
        return _download_to_earphone(body)

    # ---- local：完全保持原逻辑，仅在返回上新增 mode=local ----
    token = (body.get("token") or "").strip()
    if not token:
        return _fail("缺少曲目 token", 400)

    music = _load_music()
    entry = None if music is None else music.REGISTRY.get(token)
    if not entry:
        return _fail("曲目已过期，请重新搜索", 404)

    try:
        result = music.start_download(token)
    except ValueError as exc:
        return _fail(str(exc), 404)
    except Exception as exc:
        return _fail(f"下载启动失败: {exc}", 502)
    result = dict(result or {})
    result.setdefault("mode", "local")
    return _ok(result)


def _download_to_earphone(body):
    """target=earphone：解析曲目后加入耳机传输队列（§11.3）。

    不调用 start_download、不写 downloads/；设备未连接时 enqueue 返回
    jobs=[]/queued=0/rejected/error，仍以 200 ok:true 原样透传。
    """
    token = (body.get("token") or "").strip()
    track_key = (body.get("track_key") or "").strip()
    if not token and not track_key:
        return _fail("缺少曲目 token", 400)

    music = _load_music()
    if music is None:
        return _fail("在线音乐模块未就绪，请稍后再试", 503)

    payload = None
    entry = music.REGISTRY.get(token) if token else None
    if entry:
        payload = music.track_payload(entry["song_info"], token)
    elif track_key:
        record = store.get_track(track_key)
        if record:
            payload = dict(record)
    if payload is None:
        return _fail("曲目已过期，请重新搜索", 404)

    current = settings_store.get_settings()
    opts = body.get("options")
    opts = opts if isinstance(opts, dict) else {}
    force = opts.get("force") or current.get("force") or "auto"
    overwrite_raw = opts.get("overwrite")
    overwrite = overwrite_raw if isinstance(overwrite_raw, bool) \
        else current.get("overwrite", False)

    try:
        from backend import music_transfer as transfer  # lazy import
        enqueued = transfer.enqueue([payload],
                                    {"force": force, "overwrite": overwrite})
    except Exception as exc:
        return _fail(f"加入耳机传输队列失败：{exc}", 502)

    result = dict(enqueued or {})
    result["mode"] = "earphone"
    return _ok(result)


@bp.route("/api/music/download/<download_id>", methods=["GET"])
def api_music_download_status(download_id):
    music = _load_music()
    if music is None:
        return _fail("在线音乐模块未就绪，请稍后再试", 503)
    rec = music.get_download(download_id)
    if not rec:
        return _fail("下载任务不存在", 404)
    return _ok(rec)


def _normalize_local_item(rec):
    """把 music.list_downloads() 的本地副本记录归一化到前端清单结构。

    music.list_downloads() 已返回 name/rel_path/rel_url/size/mtime/source，
    这里原样保留，缺失字段再兜底推导。
    """
    rel_path = rec.get("rel_path") or rec.get("path") or ""
    name = rec.get("name") or os.path.basename(rel_path.replace("\\", "/"))
    short = rec.get("source") or rec.get("short") or ""
    if not short and rel_path:
        parts = rel_path.replace("\\", "/").split("/")
        if len(parts) >= 2:
            short = parts[-2]
    rel_url = rec.get("rel_url") or ""
    if not rel_url and short and name:
        rel_url = f"/api/music/local/{quote(short)}/{quote(name)}"
    return {
        "name": name,
        "rel_path": rel_path,
        "rel_url": rel_url,
        "size": rec.get("size", rec.get("file_size", 0)),
        "mtime": rec.get("mtime", 0),
        "source": short,
    }


@bp.route("/api/music/downloads", methods=["GET"])
def api_music_downloads():
    music = _load_music()
    if music is None:
        return _ok({"items": []})
    try:
        items = [_normalize_local_item(rec) for rec in music.list_downloads()]
    except Exception as exc:
        return _fail(f"读取本机下载列表失败: {exc}")
    return _ok({"items": items})


@bp.route("/api/music/local/<short>/<path:fname>", methods=["GET"])
def api_music_local(short, fname):
    music = _load_music()
    valid = {meta.get("short") for meta in _supported(music).values()}
    if short not in valid:
        return "not found", 404
    directory = os.path.join(config.MUSIC_DOWNLOAD_DIR, short)
    return send_from_directory(directory, fname, conditional=True)


# ---------------------------------------------------------------------------
# 6.7 收藏 / 播放历史 / 搜索历史 / 统计
# ---------------------------------------------------------------------------

@bp.route("/api/music/favorites", methods=["GET"])
def api_music_favorites():
    return _ok({"items": store.get_favorites()})


@bp.route("/api/music/favorites/toggle", methods=["POST"])
def api_music_favorites_toggle():
    body = request.get_json(force=True, silent=True) or {}
    track = body.get("track")
    if not isinstance(track, dict) or not track:
        return _fail("缺少曲目信息 track", 400)
    try:
        result = store.toggle_favorite(track)
    except ValueError as exc:
        return _fail(str(exc), 400)
    except Exception as exc:
        return _fail(f"收藏操作失败: {exc}")
    return _ok(result)


@bp.route("/api/music/play", methods=["POST"])
def api_music_play():
    body = request.get_json(force=True, silent=True) or {}
    track = body.get("track")
    if not isinstance(track, dict) or not track:
        return _fail("缺少曲目信息 track", 400)
    try:
        result = store.record_play(track)
    except ValueError as exc:
        return _fail(str(exc), 400)
    except Exception as exc:
        return _fail(f"记录播放失败: {exc}")
    return _ok(result)


@bp.route("/api/music/history/search", methods=["GET"])
def api_music_history_search():
    try:
        limit = max(1, min(100, int(request.args.get("limit", 20))))
    except (TypeError, ValueError):
        limit = 20
    return _ok({"items": store.get_search_history(limit=limit)})


@bp.route("/api/music/history/search", methods=["DELETE"])
def api_music_history_search_delete():
    q = (request.args.get("q") or "").strip()
    deleted = store.delete_search_history(q or None)
    return _ok({"deleted": int(deleted or 0)})


@bp.route("/api/music/history/plays", methods=["GET"])
def api_music_history_plays():
    try:
        limit = max(1, min(500, int(request.args.get("limit", 200))))
    except (TypeError, ValueError):
        limit = 200
    return _ok({"items": store.get_play_history(limit=limit)})


@bp.route("/api/music/history/plays", methods=["DELETE"])
def api_music_history_plays_delete():
    deleted = store.clear_play_history()
    return _ok({"deleted": int(deleted or 0)})


@bp.route("/api/music/stats", methods=["GET"])
def api_music_stats():
    return _ok(store.get_stats())


# ---------------------------------------------------------------------------
# 6.8 重放：优先本地副本，其次重搜原源并注册新 token
# ---------------------------------------------------------------------------

@bp.route("/api/music/replay", methods=["POST"])
def api_music_replay():
    body = request.get_json(force=True, silent=True) or {}
    track_key = (body.get("track_key") or "").strip()
    if not track_key:
        return _fail("缺少曲目 track_key", 400)

    music = _load_music()
    if music is None:
        return _fail("在线音乐模块未就绪，请稍后再试", 503)

    try:
        result = music.start_replay(track_key)
    except ValueError as exc:
        return _fail(str(exc), 404)
    except Exception as exc:
        return _fail(f"重放解析失败: {exc}", 502)
    return _ok(result)
