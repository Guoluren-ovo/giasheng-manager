# -*- coding: utf-8 -*-
"""设备 / 顺序相关 HTTP 接口（Blueprint ``bp``）。

路由全路径见 docs/接口约定.md A 节；统一信封：
成功 ``{"ok": true, "data": ..., "msg": "可选"}``；
失败 ``{"ok": false, "error": "中文错误信息"}``，HTTP 200。
"""
from flask import Blueprint, jsonify, request

from backend import device, order

bp = Blueprint("device", __name__)


def _ok(data, msg=None):
    body = {"ok": True, "data": data}
    if msg:
        body["msg"] = msg
    return jsonify(body)


def _err(message, code=200):
    return jsonify({"ok": False, "error": message}), code


def _body():
    return request.get_json(silent=True) or {}


@bp.route("/api/device/status")
def device_status():
    try:
        return _ok(device.get_device_status())
    except Exception as e:
        return _err(f"设备状态获取失败：{e}")


@bp.route("/api/device/refresh", methods=["POST"])
def device_refresh():
    try:
        device.invalidate_cache()
        return _ok(device.get_device_status(refresh=True))
    except Exception as e:
        return _err(f"设备状态刷新失败：{e}")


@bp.route("/api/device/scan", methods=["POST"])
def device_scan():
    """扫描/重新连接设备：清缓存 → 强制重新探测（USB 设备/磁盘→盘符/FAT32/卷信息/USB 声卡/HID）
    → 重置并重启 HID 按键监听线程 → 返回完整设备状态 + scan 中文结果说明与排查步骤。"""
    body = _body()
    wait = body.get("wait", 3.0) if isinstance(body, dict) else 3.0
    try:
        result = device.scan_device(wait_seconds=wait)
    except Exception as e:
        return _err(f"扫描设备失败：{e}")

    # 重置并重启 HID 按键监听线程，等待其重新连接（监听关闭时保持关闭）
    keys = None
    try:
        from backend import system_api
        keys = system_api.reconnect_keys(wait_seconds=2.0)
    except Exception as e:
        keys = {"listening": False, "connected": False, "device": None,
                "error": f"按键监听重连失败：{e}", "last_event": None, "mapping": {}}

    scan = result.get("scan") or {}
    hid = scan.get("hid") or {}
    keys_online = bool(keys.get("connected"))
    if keys_online:
        keys_sentence = "按键监听：已连接（" + ((keys.get("device") or {}).get("name") or "HID 设备") + "）。"
    elif keys.get("listening"):
        keys_sentence = "按键监听：监听已开启，但暂未连上 HID 按键接口" + (f"（{keys.get('error')}）" if keys.get("error") else "") + "。"
    else:
        keys_sentence = "按键监听：已关闭（可在「按键映射」页开启）。"
    # 设备在线且核心能力正常时，把按键状态补进结果文案
    if scan.get("found") and scan.get("complete"):
        scan["message"] = (scan.get("message") or "") + keys_sentence
    scan["keys_connected"] = keys_online
    scan["hid"] = {"present": bool(hid.get("present") or keys_online),
                   "device": hid.get("device") or (keys.get("device") if keys_online else None),
                   "error": hid.get("error"), "monitor_connected": keys_online}
    result["scan"] = scan
    result["keys"] = {
        "listening": bool(keys.get("listening")),
        "connected": keys_online,
        "device": keys.get("device"),
        "error": keys.get("error"),
        "last_event": keys.get("last_event"),
    }
    return _ok(result)


@bp.route("/api/device/eject", methods=["POST"])
def device_eject():
    try:
        dev = device.get_device_status()
        if not dev["connected"]:
            return _err("设备未连接，无法弹出")
        result = device.safe_eject(dev["drive"])
        return _ok(result)
    except Exception as e:
        return _err(f"弹出失败：{e}")


@bp.route("/api/order")
def order_get():
    try:
        return _ok(order.get_order())
    except Exception as e:
        return _err(f"顺序读取失败：{e}")


@bp.route("/api/order/preview", methods=["POST"])
def order_preview():
    try:
        names = _body().get("names")
        return _ok(order.preview_order(names))
    except Exception as e:
        return _err(f"顺序预览失败：{e}")


@bp.route("/api/order/plan", methods=["POST"])
def order_plan():
    try:
        names = _body().get("names")
        return _ok(order.save_plan(names))
    except order.OrderError as e:
        return _err(str(e))
    except Exception as e:
        return _err(f"草稿保存失败：{e}")


@bp.route("/api/order/apply", methods=["POST"])
def order_apply():
    try:
        body = _body()
        names = body.get("names")
        note = body.get("note", "")
        return _ok(order.apply_order(names, note))
    except order.OrderError as e:
        return _err(str(e))
    except Exception as e:
        return _err(f"写盘重排失败：{e}")


@bp.route("/api/order/rollback", methods=["POST"])
def order_rollback():
    try:
        backup_id = _body().get("backup_id")
        return _ok(order.rollback(backup_id))
    except order.OrderError as e:
        return _err(str(e))
    except Exception as e:
        return _err(f"回滚失败：{e}")


@bp.route("/api/order/history")
def order_history():
    try:
        return _ok({"items": order.get_history()})
    except Exception as e:
        return _err(f"历史读取失败：{e}")
