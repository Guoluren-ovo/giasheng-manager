# -*- coding: utf-8 -*-
"""伽声管家 · 在线音乐「存到耳机」路由（Blueprint）。

仅负责 §6.9 的 `/api/music/earphone/*` 薄路由层 + SSE 进度订阅；
实际队列 / 转码 / 校验逻辑在 `backend.music_transfer`（由另一模块实现）。

信封：成功 `{"ok": true, "data": ...}`；失败 `{"ok": false, "error": "中文"}`，
HTTP 200（参数错误 400）。SSE 路由除外（`text/event-stream`）。
"""
import json
import time

from flask import Blueprint, Response, jsonify, request, stream_with_context

from backend import music_transfer as transfer

bp = Blueprint("music_transfer", __name__)

_PROGRESS_INTERVAL = 0.4  # SSE 轮询间隔（秒）


def _ok(data, msg=None):
    body = {"ok": True, "data": data}
    if msg:
        body["msg"] = msg
    return jsonify(body), 200


def _fail(error, code=200):
    return jsonify({"ok": False, "error": error}), code


def _json_body():
    return request.get_json(force=True, silent=True) or {}


# ---------------------------------------------------------------------------
# 存到耳机（§6.9）
# ---------------------------------------------------------------------------


@bp.route("/api/music/earphone/enqueue", methods=["POST"])
def api_earphone_enqueue():
    body = _json_body()
    tracks = body.get("tracks")
    options = body.get("options") or {}
    if not isinstance(tracks, list) or len(tracks) == 0:
        return _fail("tracks 必须是非空列表", 400)
    try:
        data = transfer.enqueue(tracks, options)
        return _ok(data)
    except Exception as e:
        return _fail(f"加入传输队列失败: {repr(e)}")


@bp.route("/api/music/earphone/status", methods=["GET"])
def api_earphone_status():
    try:
        return _ok(transfer.get_status())
    except Exception as e:
        return _fail(f"读取传输状态失败: {repr(e)}")


def _progress_stream():
    """SSE：连接即推一条 progress；之后约每 0.4s 推一条；
    busy=false 且至少推过一条后关闭。"""
    pushed = 0
    while True:
        status = transfer.get_status()
        payload = json.dumps(status, ensure_ascii=False)
        yield f"event: progress\ndata: {payload}\n\n"
        pushed += 1
        if status.get("busy") is False and pushed >= 1:
            return
        time.sleep(_PROGRESS_INTERVAL)


@bp.route("/api/music/earphone/progress", methods=["GET"])
def api_earphone_progress():
    resp = Response(
        stream_with_context(_progress_stream()),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )
    return resp


@bp.route("/api/music/earphone/cancel", methods=["POST"])
def api_earphone_cancel():
    try:
        cancelled = transfer.cancel_pending()
        return _ok({"cancelled": cancelled})
    except Exception as e:
        return _fail(f"取消排队失败: {repr(e)}")


@bp.route("/api/music/earphone/records/clear", methods=["POST"])
def api_earphone_records_clear():
    try:
        transfer.clear_records()
        return _ok({"cleared": True})
    except Exception as e:
        return _fail(f"清空传输记录失败: {repr(e)}")


@bp.route("/api/music/earphone/check", methods=["POST"])
def api_earphone_check():
    body = _json_body()
    tracks = body.get("tracks") or []
    if not isinstance(tracks, list):
        return _fail("tracks 必须是列表", 400)
    try:
        return _ok(transfer.check_existing(tracks))
    except Exception as e:
        return _fail(f"检查耳机已有曲目失败: {repr(e)}")


@bp.route("/api/music/earphone/options", methods=["GET"])
def api_earphone_options():
    try:
        return _ok(transfer.get_options())
    except Exception as e:
        return _fail(f"读取传输选项失败: {repr(e)}")
