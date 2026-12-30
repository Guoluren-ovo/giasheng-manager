# -*- coding: utf-8 -*-
"""系统接口 Blueprint：音频输出控制 + 耳机按键监听/映射。

遵循 docs/接口约定.md 的 C 节：
    GET  /api/audio/devices
    POST /api/audio/default
    POST /api/audio/volume
    POST /api/audio/mute
    GET  /api/keys/status
    POST /api/keys/listening
    GET  /api/keys/mapping
    POST /api/keys/mapping
    GET  /api/keys/events?since=<seq>
    POST /api/keys/simulate
"""
from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any, Dict, List, Optional

from flask import Blueprint, jsonify, request

try:
    from . import audio, hid, state
except ImportError:  # 兼容以顶层模块方式导入
    import audio  # type: ignore
    import hid  # type: ignore
    import state  # type: ignore

bp = Blueprint("system_api", __name__)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
VALID_KEYS: List[str] = ["play_pause", "next", "prev", "volume_up", "volume_down", "mute", "unknown"]
MAPPING_KEYS: List[str] = ["play_pause", "next", "prev", "volume_up", "volume_down", "mute"]

ACTIONS: List[Dict[str, str]] = [
    {"id": "preview_toggle", "label": "试听 播放/暂停"},
    {"id": "preview_next", "label": "试听 下一首"},
    {"id": "preview_prev", "label": "试听 上一首"},
    {"id": "volume_up", "label": "系统音量 +5%"},
    {"id": "volume_down", "label": "系统音量 -5%"},
    {"id": "mute", "label": "系统静音切换"},
    {"id": "none", "label": "不执行动作（仅记录）"},
]
ACTION_IDS = {a["id"] for a in ACTIONS}

DEFAULT_MAPPING: Dict[str, str] = {k: "none" for k in MAPPING_KEYS}
MAPPING_NAME = "keymap"          # data/keymap.json：纯映射字典
LISTENING_NAME = "keys_state"    # data/keys_state.json：{"listening": bool}

_VOLUME_STEP = 0.05
_EVENT_HISTORY_MAX = 300

# ---------------------------------------------------------------------------
# 按键事件与配置（内存缓存 + JSON 持久化）
# ---------------------------------------------------------------------------
_lock = threading.RLock()
_state_loaded = False
_mapping: Dict[str, str] = dict(DEFAULT_MAPPING)
_listening: bool = True
_events: deque = deque(maxlen=_EVENT_HISTORY_MAX)
_seq: int = 0
_last_event: Optional[Dict[str, Any]] = None

_monitor_lock = threading.Lock()


def _normalize_mapping(raw: Any) -> Dict[str, str]:
    out = dict(DEFAULT_MAPPING)
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k in out and isinstance(v, str) and v in ACTION_IDS:
                out[k] = v
    return out


def _load_state_locked() -> None:
    global _state_loaded, _mapping, _listening
    if _state_loaded:
        return
    raw_map = state.load_json(MAPPING_NAME, default=None)
    _mapping = _normalize_mapping(raw_map)
    raw_listen = state.load_json(LISTENING_NAME, default=None)
    if isinstance(raw_listen, dict) and "listening" in raw_listen:
        _listening = bool(raw_listen.get("listening"))
    elif isinstance(raw_listen, bool):
        _listening = raw_listen
    else:
        _listening = True
    _state_loaded = True


def _get_mapping() -> Dict[str, str]:
    with _lock:
        _load_state_locked()
        return dict(_mapping)


def _get_listening() -> bool:
    with _lock:
        _load_state_locked()
        return bool(_listening)


def _set_mapping(new_mapping: Dict[str, str]) -> Dict[str, str]:
    global _mapping
    with _lock:
        _load_state_locked()
        _mapping = _normalize_mapping(new_mapping)
        snapshot = dict(_mapping)
    try:
        state.save_json(MAPPING_NAME, snapshot)
    except Exception:
        pass
    return snapshot


def _set_listening(enabled: bool) -> None:
    global _listening
    with _lock:
        _load_state_locked()
        _listening = bool(enabled)
    try:
        state.save_json(LISTENING_NAME, {"listening": bool(enabled)})
    except Exception:
        pass


def _handle_key(key: str) -> Dict[str, Any]:
    """收到一次按键「按下」：生成事件、执行后端动作（音量类）并记录历史。"""
    global _seq, _last_event

    if key not in VALID_KEYS:
        key = "unknown"

    with _lock:
        _load_state_locked()
        if key == "unknown":
            action = "none"
        else:
            action = _mapping.get(key, "none")
        _seq += 1
        event = {
            "seq": _seq,
            "key": key,
            "action": action,
            "time": time.strftime("%H:%M:%S"),
        }
        _events.append(event)
        _last_event = event

    # 音量/静音类动作由后端直接执行；preview_* 类动作留给前端轮询事件后处理
    if action == "volume_up":
        audio.adjust_default_volume(_VOLUME_STEP)
    elif action == "volume_down":
        audio.adjust_default_volume(-_VOLUME_STEP)
    elif action == "mute":
        audio.toggle_default_mute()
    return dict(event)


_monitor = hid.HidMonitor(on_key=_handle_key)


def _start_monitor() -> None:
    with _monitor_lock:
        if not _monitor.running:
            _monitor.start()


def _stop_monitor() -> None:
    with _monitor_lock:
        if _monitor.running:
            _monitor.stop()


def _ensure_auto_started() -> None:
    """若配置为监听中且线程没跑，则自动启动（供页面加载/轮询时调用）。"""
    if _get_listening() and not _monitor.running:
        _start_monitor()


def _keys_status_payload() -> Dict[str, Any]:
    mst = _monitor.status()
    with _lock:
        last = dict(_last_event) if _last_event else None
    return {
        "listening": bool(_monitor.running),
        "connected": bool(mst.get("connected")),
        "device": mst.get("device"),
        "error": mst.get("error"),
        "last_event": last,
        "mapping": _get_mapping(),
    }


def reconnect_keys(wait_seconds: float = 2.0) -> Dict[str, Any]:
    """扫描/重连时重置 HID 监听线程：停止后重新启动，并在 wait_seconds 内等待设备打开。

    若用户已把监听关闭（listening=False），保持关闭，仅返回当前状态。
    """
    try:
        wait_seconds = float(wait_seconds)
    except (TypeError, ValueError):
        wait_seconds = 2.0
    wait_seconds = max(0.0, min(wait_seconds, 6.0))
    if _get_listening():
        with _monitor_lock:
            try:
                _monitor.stop()
            except Exception:
                pass
            try:
                _monitor.start()
            except Exception:
                pass
    deadline = time.time() + wait_seconds
    st = _monitor.status()
    while not st.get("connected") and time.time() < deadline and _monitor.running:
        time.sleep(0.1)
        st = _monitor.status()
    return _keys_status_payload()


@bp.get("/api/keys/status")
def api_keys_status():
    _ensure_auto_started()
    try:
        return _ok(_keys_status_payload())
    except Exception as e:
        return _err(f"读取按键监听状态失败：{e}")


@bp.post("/api/keys/listening")
def api_keys_listening():
    body = _json_body()
    if "enabled" not in body:
        return _err("缺少 enabled 参数", 400)
    enabled = bool(body.get("enabled"))
    _set_listening(enabled)
    if enabled:
        _start_monitor()
    else:
        _stop_monitor()
    return _ok(_keys_status_payload())


def _mapping_payload() -> Dict[str, Any]:
    return {"mapping": _get_mapping(), "actions": list(ACTIONS)}


@bp.get("/api/keys/mapping")
def api_keys_mapping_get():
    return _ok(_mapping_payload())


@bp.post("/api/keys/mapping")
def api_keys_mapping_set():
    body = _json_body()
    mapping = body.get("mapping")
    if not isinstance(mapping, dict):
        return _err("mapping 需为对象", 400)
    for k, v in mapping.items():
        if k not in MAPPING_KEYS:
            return _err(f"未知按键：{k}", 400)
        if not isinstance(v, str) or v not in ACTION_IDS:
            return _err(f"未知动作：{v}", 400)
    merged = _get_mapping()
    merged.update(mapping)
    _set_mapping(merged)
    return _ok(_mapping_payload())


def start_background() -> None:
    """供 app.py 启动时调用；不抛异常。"""
    try:
        _ensure_auto_started()
    except Exception:
        pass


def shutdown_background() -> None:
    """供 app.py 退出时调用。"""
    try:
        _stop_monitor()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 响应工具
# ---------------------------------------------------------------------------
def _ok(data: Any, msg: Optional[str] = None):
    body: Dict[str, Any] = {"ok": True, "data": data}
    if msg:
        body["msg"] = msg
    return jsonify(body), 200


def _err(message: str, code: int = 200):
    return jsonify({"ok": False, "error": message}), code


def _json_body() -> Dict[str, Any]:
    body = request.get_json(silent=True)
    return body if isinstance(body, dict) else {}


# ---------------------------------------------------------------------------
# 音频设备
# ---------------------------------------------------------------------------
def _audio_payload() -> Dict[str, Any]:
    st = audio.get_audio_state()
    devices = [
        {
            "id": d["id"],
            "name": d["name"],
            "is_default": bool(d["is_default"]),
            "state": d.get("state", "active"),
            "volume": d.get("volume"),
            "muted": d.get("muted"),
            "is_headphone": bool(d.get("is_headphone")),
        }
        for d in st.get("devices", [])
    ]
    default_id = next((d["id"] for d in devices if d["is_default"]), st.get("default_id"))
    return {"devices": devices, "default_id": default_id}


@bp.get("/api/audio/devices")
def api_audio_devices():
    try:
        return _ok(_audio_payload())
    except Exception as e:
        return _err(f"枚举音频设备失败：{e}")


@bp.post("/api/audio/default")
def api_audio_default():
    body = _json_body()
    dev_id = str(body.get("id") or "").strip()
    if not dev_id:
        return _err("缺少设备 id", 400)
    try:
        audio.set_default_device(dev_id)
        return _ok(_audio_payload())
    except Exception as e:
        return _err(f"切换默认输出设备失败：{e}")


@bp.post("/api/audio/volume")
def api_audio_volume():
    body = _json_body()
    dev_id = str(body.get("id") or "").strip()
    if not dev_id:
        return _err("缺少设备 id", 400)
    try:
        if "level" in body and body.get("level") is not None:
            try:
                level = float(body["level"])
            except (TypeError, ValueError):
                return _err("level 需为 0..1 的数字", 400)
            if level < 0 or level > 1:
                return _err("level 需在 0..1 之间", 400)
            audio.set_device_volume(dev_id, level)
        elif "delta" in body and body.get("delta") is not None:
            try:
                delta = float(body["delta"])
            except (TypeError, ValueError):
                return _err("delta 需为数字", 400)
            audio.adjust_device_volume(dev_id, delta)
        else:
            return _err("需要提供 level（0..1）或 delta", 400)
        return _ok(_audio_payload())
    except KeyError as e:
        return _err(str(e))
    except Exception as e:
        return _err(f"调节音量失败：{e}")


@bp.post("/api/audio/mute")
def api_audio_mute():
    body = _json_body()
    dev_id = str(body.get("id") or "").strip()
    if not dev_id:
        return _err("缺少设备 id", 400)
    if "muted" not in body:
        return _err("缺少 muted 参数", 400)
    raw = body.get("muted")
    muted = bool(raw) if isinstance(raw, (bool, int)) else str(raw).lower() in ("1", "true", "yes", "on")
    try:
        audio.set_device_mute(dev_id, muted)
        return _ok(_audio_payload())
    except KeyError as e:
        return _err(str(e))
    except Exception as e:
        return _err(f"设置静音失败：{e}")


# ---------------------------------------------------------------------------
# 按键监听 / 映射 / 事件
# ---------------------------------------------------------------------------
@bp.get("/api/keys/events")
def api_keys_events():
    _ensure_auto_started()
    try:
        since = int(request.args.get("since", "0"))
    except (TypeError, ValueError):
        since = 0
    with _lock:
        seq = _seq
        events = [dict(e) for e in _events if e["seq"] > since]
    return _ok({"seq": seq, "events": events})


@bp.post("/api/keys/simulate")
def api_keys_simulate():
    body = _json_body()
    key = str(body.get("key") or "").strip()
    if key not in VALID_KEYS:
        return _err(f"不支持的按键：{key}（合法值：{', '.join(VALID_KEYS)}）", 400)
    event = _handle_key(key)
    return _ok({"event": event, "seq": event["seq"]})