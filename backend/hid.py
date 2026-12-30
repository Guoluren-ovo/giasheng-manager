# -*- coding: utf-8 -*-
"""监听伽声骨传导耳机（VID_4C4A / PID_4155，HID MI_04）的媒体按键。

已实测该接口的 HID Report Descriptor（51 字节）：
    Usage Page 0x0C (Consumer), Usage 0x01, Collection Application,
    共 16 个 1-bit 输入字段（2 字节输入报告）：
      bit0  Volume Increment (0xE9)    音量+
      bit1  Volume Decrement (0xEA)    音量-
      bit2  Mute (0xE2)                静音
      bit3  Play/Pause (0xCD)          播放/暂停
      bit4  Scan Next Track (0xB5)     下一曲
      bit5  Scan Previous Track (0xB6) 上一曲
      bit6  Fast Forward (0xB3)        快进
      bit7  Stop (0xB7)                停止
      bit8  AC Home (0xCA)             主页
      bit9  AC Back (0xCB)             返回
      bit10 AC Forward (0xCC)          前进
      bit11 0xE0                       保留
      bit12 0x150                      保留
      bit13 0x151                      保留
      bit14 Play (0xB0)                播放
      bit15 Pause (0xB1)               暂停

本模块只负责「读 HID 报告 + 识别按下边沿并回调按键名」；按键映射、事件日志、
音量动作在 system_api.py 中实现。
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable, Dict, Optional

VENDOR_ID = 0x4C4A
PRODUCT_ID = 0x4155

# bit 序号 -> 逻辑按键名（与 docs/接口约定.md 的合法 key 对齐）
KEY_BY_BIT: Dict[int, str] = {
    0: "volume_up",
    1: "volume_down",
    2: "mute",
    3: "play_pause",
    4: "next",
    5: "prev",
    6: "unknown",
    7: "unknown",
    8: "unknown",
    9: "unknown",
    10: "unknown",
    11: "unknown",
    12: "unknown",
    13: "unknown",
    14: "play_pause",  # Play
    15: "play_pause",  # Pause
}

# 每个 bit 的 HID Usage 与中文名（调试/状态展示用）
BIT_USAGE: Dict[int, tuple] = {
    0: ("0xE9", "音量+"),
    1: ("0xEA", "音量-"),
    2: ("0xE2", "静音"),
    3: ("0xCD", "播放/暂停"),
    4: ("0xB5", "下一曲"),
    5: ("0xB6", "上一曲"),
    6: ("0xB3", "快进"),
    7: ("0xB7", "停止"),
    8: ("0xCA", "主页"),
    9: ("0xCB", "返回"),
    10: ("0xCC", "前进"),
    11: ("0xE0", "保留键"),
    12: ("0x150", "保留键"),
    13: ("0x151", "保留键"),
    14: ("0xB0", "播放"),
    15: ("0xB1", "暂停"),
}


def _json_safe_device(d: Dict[str, Any]) -> Dict[str, Any]:
    path = d.get("path")
    if isinstance(path, (bytes, bytearray)):
        path = bytes(path).decode("utf-8", "ignore")
    return {
        "vid": f"{VENDOR_ID:04X}",
        "pid": f"{PRODUCT_ID:04X}",
        "name": d.get("product") or "USB Composite Device",
        "product": d.get("product") or "",
        "manufacturer": d.get("manufacturer") or "",
        "serial": d.get("serial") or "",
        "usage_page": d.get("usage_page"),
        "usage": d.get("usage"),
        "interface": d.get("interface_number"),
        "path": path or "",
    }


def enumerate_headset() -> Optional[Dict[str, Any]]:
    """查找在线的耳机 HID 消费者控制接口；不存在返回 None。"""
    try:
        import hid
    except Exception:
        return None
    try:
        for d in hid.enumerate(VENDOR_ID, PRODUCT_ID):
            if d.get("interface_number") == 4 or d.get("usage_page") == 0x0C:
                return _json_safe_device(d)
    except Exception:
        return None
    return None


def _parse_bits(raw: Any) -> int:
    bits = 0
    for i, b in enumerate(list(raw)[:2]):
        bits |= (int(b) & 0xFF) << (8 * i)
    return bits


class HidMonitor:
    """后台线程轮询耳机 HID 输入报告；线程安全地保存连接状态。"""

    def __init__(self, on_key: Optional[Callable[[str], None]] = None,
                 poll_interval: float = 0.012):
        self.on_key = on_key
        self.poll_interval = poll_interval
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._stop_evt = threading.Event()
        self._connected = False
        self._device_info: Optional[Dict[str, Any]] = None
        self._last_error: Optional[str] = None
        self._pressed_bits = 0
        self._last_report: Optional[list] = None

    # ---------------- 公共接口 ----------------
    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def start(self) -> None:
        if self.running:
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._run, name="hid-monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        t = self._thread
        if t and t.is_alive():
            t.join(timeout=1.5)

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "connected": self._connected,
                "device": self._device_info if self._connected else None,
                "error": self._last_error,
                "last_report": self._last_report,
            }

    # ---------------- 内部实现 ----------------
    def _notify(self, key: str) -> None:
        cb = self.on_key
        if cb is None:
            return
        try:
            cb(key)
        except Exception:
            pass

    def _handle_report(self, raw: Any) -> None:
        raw_list = [int(x) for x in raw]
        bits = _parse_bits(raw_list)
        with self._lock:
            prev = self._pressed_bits
            changed = prev ^ bits
            self._pressed_bits = bits
            self._last_report = raw_list
        # 只为「新按下」的 bit 上报事件（抬起/释放不产生按键事件）
        pressed_now = changed & bits
        if not pressed_now:
            return
        for bit in range(16):
            if pressed_now & (1 << bit):
                self._notify(KEY_BY_BIT.get(bit, "unknown"))

    def _run(self) -> None:
        try:
            import hid
        except Exception as e:
            with self._lock:
                self._last_error = f"未安装 hidapi：{e}"
                self._connected = False
            return

        dev = None
        while not self._stop_evt.is_set():
            if dev is None:
                info = enumerate_headset()
                if info is None:
                    with self._lock:
                        self._connected = False
                        self._device_info = None
                        self._last_error = None
                        self._pressed_bits = 0
                    time.sleep(0.5)
                    continue
                try:
                    dev = hid.device()
                    dev.open_path(info["path"].encode("utf-8"))
                    dev.set_nonblocking(1)
                    with self._lock:
                        self._connected = True
                        self._device_info = info
                        self._last_error = None
                        self._pressed_bits = 0
                        self._last_report = None
                except Exception as e:
                    with self._lock:
                        self._connected = False
                        self._device_info = None
                        self._last_error = f"打开 HID 设备失败：{e}"
                    try:
                        dev.close()
                    except Exception:
                        pass
                    dev = None
                    time.sleep(0.5)
                    continue

            try:
                # 一次把缓冲里的报告读完，避免积压导致状态滞后
                got_any = False
                while not self._stop_evt.is_set():
                    raw = dev.read(64)
                    if not raw:
                        break
                    got_any = True
                    self._handle_report(raw)
                if not got_any:
                    time.sleep(self.poll_interval)
            except Exception as e:
                # 设备被拔掉/重置：关闭后回到重连循环
                with self._lock:
                    self._connected = False
                    self._device_info = None
                    self._last_error = f"读取 HID 设备失败：{e}"
                    self._pressed_bits = 0
                try:
                    dev.close()
                except Exception:
                    pass
                dev = None
                time.sleep(0.5)

        try:
            if dev is not None:
                dev.close()
        except Exception:
            pass
        with self._lock:
            self._connected = False
            self._device_info = None


if __name__ == "__main__":
    print("device:", enumerate_headset())
    m = HidMonitor(on_key=lambda k: print(f"按键按下: {k}"))
    m.start()
    print("监听中，请按耳机按键（Ctrl+C 退出）...")
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        m.stop()