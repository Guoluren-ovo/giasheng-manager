# -*- coding: utf-8 -*-
"""伽声管家 · 在线音乐下载设置（下载位置等）

持久化到 data/music_settings.json（通过 backend.state 原子读写）：
- download_mode: "local"（下载到本机，默认）| "earphone"（直接下载到耳机 U 盘）
- force: "auto" | "flac16" | "mp3_320"
- overwrite: bool
"""
import copy
import threading

from backend import state

SETTINGS_KEY = "music_settings"
DEFAULT_DOWNLOAD_MODE = "local"
ALLOWED_DOWNLOAD_MODES = ("local", "earphone")
ALLOWED_FORCE_MODES = ("auto", "flac16", "mp3_320")
DEFAULT_SETTINGS = {
    "download_mode": DEFAULT_DOWNLOAD_MODE,
    "force": "auto",
    "overwrite": False,
}

_LOCK = threading.RLock()


def _normalize(raw):
    """把磁盘内容校验/补齐成合法设置；非法字段回落默认值。"""
    data = copy.deepcopy(DEFAULT_SETTINGS)
    if not isinstance(raw, dict):
        return data
    mode = raw.get("download_mode")
    if mode in ALLOWED_DOWNLOAD_MODES:
        data["download_mode"] = mode
    force = raw.get("force")
    if force in ALLOWED_FORCE_MODES:
        data["force"] = force
    overwrite = raw.get("overwrite")
    if isinstance(overwrite, bool):
        data["overwrite"] = overwrite
    return data


def get_settings():
    """读取当前设置（总是返回完整 dict，缺失/损坏回落默认值）。"""
    with _LOCK:
        raw = state.load_json(SETTINGS_KEY, None)
        return _normalize(raw)


def save_settings(patch):
    """部分更新设置并持久化。

    patch 为 None 时仅返回当前设置；未知键忽略；非法值抛 ValueError(中文) 且不写盘。
    """
    if patch is None:
        return get_settings()
    if not isinstance(patch, dict):
        raise ValueError("设置参数格式错误，应为 JSON 对象")
    with _LOCK:
        cur = _normalize(state.load_json(SETTINGS_KEY, None))
        if "download_mode" in patch:
            value = patch.get("download_mode")
            if value not in ALLOWED_DOWNLOAD_MODES:
                raise ValueError("download_mode 只能是 local（下载到本机）或 earphone（直接下载到耳机 U 盘）")
            cur["download_mode"] = value
        if "force" in patch:
            value = patch.get("force")
            if value not in ALLOWED_FORCE_MODES:
                raise ValueError("force 只能是 auto、flac16 或 mp3_320")
            cur["force"] = value
        if "overwrite" in patch:
            value = patch.get("overwrite")
            if not isinstance(value, bool):
                raise ValueError("overwrite 必须是布尔值 true/false")
            cur["overwrite"] = value
        state.save_json(SETTINGS_KEY, cur)
        return copy.deepcopy(cur)


def set_download_mode(mode):
    """快捷设置下载位置，返回完整设置。"""
    return save_settings({"download_mode": mode})