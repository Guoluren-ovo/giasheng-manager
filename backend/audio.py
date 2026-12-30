# -*- coding: utf-8 -*-
"""电脑端音频控制模块（伽声管家）。

能力：
- 枚举 Windows 处于活动状态的输出（渲染）设备
- 读取/切换系统默认输出设备（Console / Multimedia / Communications 三个角色）
- 读取/设置指定输出端点的音量（0..1）与静音
- 调节默认输出设备音量、切换静音（供 HID 按键映射使用）
- 发送媒体键（控制电脑当前播放器）

依赖：comtypes、pycaw。所有 COM 对象都在调用线程内重新创建，
因此 Flask 多线程请求与 HID 监听线程都能安全使用。
"""
from __future__ import annotations

import ctypes
import threading
import time
from typing import Any, Dict, List, Optional

# 伽声耳机 USB 声卡在 Windows 中的端点名带此后缀：扬声器 (USBAudio1.0)
HEADSET_AUDIO_KEYWORD = "USBAudio1.0"

_tls = threading.local()


def _com_init() -> None:
    """当前线程首次访问 Core Audio 前初始化 COM（与 comtypes 的 STA 模式一致）。"""
    if getattr(_tls, "com_ready", False):
        return
    try:
        import comtypes

        try:
            comtypes.CoInitialize()
        except OSError:
            # 该线程已以其他模式初始化过 COM，无需重复初始化
            pass
    except Exception:
        pass
    _tls.com_ready = True


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------
def _is_render(dev_id: str) -> bool:
    # 渲染端点 id 形如 {0.0.0.00000000}.{guid}；采集端点为 {0.0.1....}
    return str(dev_id).startswith("{0.0.0.")


def _is_active(state: Any) -> bool:
    return "active" in str(state).lower() and "inactive" not in str(state).lower()


def _friendly_name(dev: Any) -> str:
    try:
        name = dev.FriendlyName
        if callable(name):
            name = name()
        return str(name or "")
    except Exception:
        return ""


def _is_headphone(name: str) -> bool:
    return HEADSET_AUDIO_KEYWORD.lower() in (name or "").lower()


def _read_scalar(dev: Any) -> Optional[float]:
    try:
        value = float(dev.EndpointVolume.GetMasterVolumeLevelScalar())
        return max(0.0, min(1.0, value))
    except Exception:
        return None


def _read_mute(dev: Any) -> Optional[bool]:
    try:
        return bool(dev.EndpointVolume.GetMute())
    except Exception:
        return None


def _get_default_id() -> Optional[str]:
    """当前系统默认输出设备 id（以 Multimedia 角色为准，逐级回退）。"""
    _com_init()
    try:
        from pycaw.utils import AudioUtilities

        spk = AudioUtilities.GetSpeakers()
        if spk is not None and getattr(spk, "id", None):
            return spk.id
    except Exception:
        pass
    try:
        from comtypes import CoCreateInstance, CLSCTX_INPROC_SERVER
        from pycaw.api.mmdeviceapi import IMMDeviceEnumerator
        from pycaw.constants import CLSID_MMDeviceEnumerator, EDataFlow, ERole

        enum = CoCreateInstance(CLSID_MMDeviceEnumerator, IMMDeviceEnumerator, CLSCTX_INPROC_SERVER)
        for role in (ERole.eMultimedia, ERole.eConsole, ERole.eCommunications):
            try:
                d = enum.GetDefaultAudioEndpoint(EDataFlow.eRender.value, role.value)
                did = d.GetId()
                if did:
                    return did
            except Exception:
                continue
    except Exception:
        pass
    return None


def _find_active_render(device_id: str) -> Any:
    """在当前线程重新枚举并返回指定 id 的活动渲染端点对象；找不到抛 KeyError。"""
    from pycaw.utils import AudioUtilities

    target = (device_id or "").lower()
    if not target:
        raise KeyError("缺少设备 id")
    for d in AudioUtilities.GetAllDevices():
        try:
            if d.id.lower() == target and _is_render(d.id) and _is_active(d.state):
                return d
        except Exception:
            continue
    raise KeyError(f"未找到可用的输出设备：{device_id}")


def _find_default_render() -> Any:
    did = _get_default_id()
    if did:
        try:
            return _find_active_render(did)
        except KeyError:
            pass
    from pycaw.utils import AudioUtilities

    for d in AudioUtilities.GetAllDevices():
        try:
            if _is_render(d.id) and _is_active(d.state):
                return d
        except Exception:
            continue
    raise RuntimeError("没有可用的输出设备")


# ---------------------------------------------------------------------------
# 对外接口：设备枚举与状态
# ---------------------------------------------------------------------------
def list_render_devices() -> List[Dict[str, Any]]:
    """列出当前处于活动状态的所有电脑输出设备。"""
    _com_init()
    from pycaw.utils import AudioUtilities

    default_id = _get_default_id()
    default_l = (default_id or "").lower()
    out: List[Dict[str, Any]] = []
    for d in AudioUtilities.GetAllDevices():
        try:
            if not _is_render(d.id) or not _is_active(d.state):
                continue
            name = _friendly_name(d)
            scalar = _read_scalar(d)
            headphone = _is_headphone(name)
            out.append({
                "id": d.id,
                "name": name,
                "is_default": d.id.lower() == default_l,
                "is_headphone": headphone,
                "is_headset": headphone,  # 兼容旧内部字段
                "state": "active",
                "volume": round(scalar, 3) if scalar is not None else None,
                "muted": _read_mute(d),
            })
        except Exception:
            continue
    out.sort(key=lambda x: (not x["is_default"], not x["is_headphone"], x["name"]))
    return out


def get_audio_state() -> Dict[str, Any]:
    devices = list_render_devices()
    default_id = _get_default_id()
    current = next((d for d in devices if d["is_default"]), None)
    headset = next((d for d in devices if d["is_headphone"]), None)
    return {
        "devices": devices,
        "default_id": default_id,
        "current": current,
        "headset": headset,
        "headset_connected": headset is not None,
    }


def set_default_device(device_id: str) -> Dict[str, Any]:
    """把系统默认输出（Console / Multimedia / Communications）切到指定设备。"""
    _com_init()
    _find_active_render(device_id)  # 校验设备存在且可用
    from pycaw.utils import AudioUtilities
    from pycaw.constants import ERole

    try:
        roles = [ERole.eConsole, ERole.eMultimedia, ERole.eCommunications]
    except Exception:
        roles = None
    AudioUtilities.SetDefaultDevice(device_id, roles)
    time.sleep(0.2)
    return get_audio_state()


def set_device_volume(device_id: str, level: float) -> Dict[str, Any]:
    """设置指定输出端点音量，level 取值 0..1。"""
    _com_init()
    value = max(0.0, min(1.0, float(level)))
    dev = _find_active_render(device_id)
    dev.EndpointVolume.SetMasterVolumeLevelScalar(value, None)
    return get_audio_state()


def adjust_device_volume(device_id: str, delta: float) -> Dict[str, Any]:
    """在当前音量基础上增减（delta 为 -1..1 的小数，如 0.05 表示 +5%）。"""
    _com_init()
    dev = _find_active_render(device_id)
    cur = _read_scalar(dev)
    if cur is None:
        cur = 0.0
    value = max(0.0, min(1.0, cur + float(delta)))
    dev.EndpointVolume.SetMasterVolumeLevelScalar(value, None)
    return get_audio_state()


def set_device_mute(device_id: str, muted: bool) -> Dict[str, Any]:
    _com_init()
    dev = _find_active_render(device_id)
    dev.EndpointVolume.SetMute(1 if muted else 0, None)
    return get_audio_state()


def adjust_default_volume(delta: float) -> bool:
    """调节系统默认输出设备的音量（供按键映射 action=volume_up/volume_down 使用）。"""
    _com_init()
    try:
        dev = _find_default_render()
        cur = _read_scalar(dev)
        value = max(0.0, min(1.0, (cur if cur is not None else 0.0) + float(delta)))
        dev.EndpointVolume.SetMasterVolumeLevelScalar(value, None)
        if value > 0:
            try:
                dev.EndpointVolume.SetMute(0, None)
            except Exception:
                pass
        return True
    except Exception:
        return False


def toggle_default_mute() -> bool:
    """切换系统默认输出设备的静音状态（供按键映射 action=mute 使用）。"""
    _com_init()
    try:
        dev = _find_default_render()
        cur = _read_mute(dev)
        dev.EndpointVolume.SetMute(0 if cur else 1, None)
        return True
    except Exception:
        return False


# 耳机 USB 声卡专用便捷接口（按名称 "USBAudio1.0" 匹配）
def get_headset_volume() -> Dict[str, Any]:
    _com_init()
    for d in list_render_devices():
        if d["is_headphone"]:
            return {"connected": True, "volume": d["volume"], "muted": d["muted"], "id": d["id"], "name": d["name"]}
    return {"connected": False, "volume": None, "muted": None}


def set_headset_volume(level: float) -> Dict[str, Any]:
    hs = get_headset_volume()
    if not hs["connected"]:
        raise RuntimeError("未检测到伽声耳机的 USB 声卡（USBAudio1.0）")
    set_device_volume(hs["id"], level)
    return get_headset_volume()


def set_headset_mute(muted: bool) -> Dict[str, Any]:
    hs = get_headset_volume()
    if not hs["connected"]:
        raise RuntimeError("未检测到伽声耳机的 USB 声卡（USBAudio1.0）")
    set_device_mute(hs["id"], muted)
    return get_headset_volume()


# ---------------------------------------------------------------------------
# 发送媒体键（控制电脑当前正在播放的媒体，如声轨播放器 / 浏览器等）
# ---------------------------------------------------------------------------
_VK = {
    "play_pause": 0xB3,
    "next": 0xB0,
    "prev": 0xB1,
    "stop": 0xB2,
    "mute": 0xAD,
    "volume_up": 0xAF,
    "volume_down": 0xAE,
}


def send_media_key(action: str) -> bool:
    """向系统发送一个媒体键（按下 + 抬起）。返回是否识别该动作。"""
    vk = _VK.get(action)
    if vk is None:
        return False
    user32 = ctypes.windll.user32
    KEYEVENTF_KEYUP = 0x0002
    KEYEVENTF_EXTENDEDKEY = 0x0001
    user32.keybd_event(vk, 0, KEYEVENTF_EXTENDEDKEY, 0)
    time.sleep(0.03)
    user32.keybd_event(vk, 0, KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP, 0)
    return True


if __name__ == "__main__":
    import json

    print(json.dumps(get_audio_state(), ensure_ascii=False, indent=2))
    print("headset volume:", get_headset_volume())