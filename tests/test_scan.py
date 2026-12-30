# -*- coding: utf-8 -*-
"""扫描 / 重新连接设备 单元测试（不依赖真实设备，全部 monkeypatch）。

运行：
  C:\\Users\\...\\Python310\\python.exe -m pytest tests/test_scan.py -v
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from backend import device, system_api, device_api


def _st(connected=True, raw=True, supported=True, entries=49):
    return {
        "connected": connected,
        "vid": "4C4A",
        "pid": "4155",
        "device_name": "BR36 UDISK USB Device" if connected else "",
        "drive": "F:" if connected else "",
        "drive_path": "F:\\" if connected else "",
        "filesystem": "FAT32" if connected else "",
        "total_bytes": 8_000_000_000 if connected else 0,
        "free_bytes": 6_900_000_000 if connected else 0,
        "used_bytes": 1_100_000_000 if connected else 0,
        "fat32": {"supported": supported and connected, "entry_count": entries if connected else 0,
                  "cluster_size": 32768, "bytes_per_sector": 512},
        "usb_audio": {"speaker": "USB Audio Device" if connected else None,
                      "mic": "USB Audio Device" if connected else None},
        "elevated": False,
        "raw_access": bool(raw and connected),
        "message": "" if connected else "未检测到 USB\\VID_4C4A&PID_4155 设备",
    }


def test_find_powershell_prefers_absolute(monkeypatch):
    p = device._find_powershell()
    assert p, "应能定位到 PowerShell 可执行文件"
    assert p.lower().endswith("powershell.exe")
    # 标准 Windows 环境下应优先返回绝对路径（不依赖 PATH）
    if os.path.exists(r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"):
        assert os.path.isabs(p)


def test_run_ps_uses_absolute_and_returns_output(monkeypatch):
    monkeypatch.setattr(device, "_PS_CACHE", {"exe": None})
    out = device._run_ps("Write-Output 'hello-ps'")
    assert "hello-ps" in out


def test_scan_online_fast(monkeypatch):
    calls = {"n": 0}

    def fake_probe():
        calls["n"] += 1
        return _st()

    monkeypatch.setattr(device, "_probe", fake_probe)
    monkeypatch.setattr(device, "hid_interface_status",
                        lambda: {"present": True, "device": {"name": "USB Composite Device"}, "error": None})
    t0 = time.time()
    res = device.scan_device(wait_seconds=3.0, interval=0.5)
    dt = time.time() - t0
    sc = res["scan"]
    assert res["connected"] is True and res["drive"] == "F:"
    assert res["entry_count"] == 49
    assert sc["found"] is True and sc["complete"] is True
    assert sc["attempts"] == 1
    assert dt < 1.0, f"设备在线应立即返回，实际 {dt:.2f}s"
    assert sc["steps"] == []
    assert sc["title"] == "已连接伽声耳机"
    assert "49" in sc["message"] and "F:" in sc["message"] and "正常" in sc["message"]
    assert sc["hid"]["present"] is True


def test_scan_retry_until_plugged_in(monkeypatch):
    seq = [_st(connected=False), _st(connected=False), _st()]
    it = iter(seq)
    calls = {"n": 0}

    def fake_probe():
        calls["n"] += 1
        try:
            return next(it)
        except StopIteration:
            return _st()

    monkeypatch.setattr(device, "_probe", fake_probe)
    monkeypatch.setattr(device, "hid_interface_status", lambda: {"present": False, "device": None, "error": None})
    t0 = time.time()
    res = device.scan_device(wait_seconds=3.0, interval=0.2)
    dt = time.time() - t0
    sc = res["scan"]
    assert calls["n"] == 3 and sc["attempts"] == 3
    assert sc["found"] is True and sc["complete"] is True
    # 两次失败各睡 0.2s，第三次成功立即返回
    assert 0.3 <= dt < 1.5


def test_scan_not_found_returns_steps(monkeypatch):
    calls = {"n": 0}

    def fake_probe():
        calls["n"] += 1
        return _st(connected=False)

    monkeypatch.setattr(device, "_probe", fake_probe)
    monkeypatch.setattr(device, "hid_interface_status", lambda: {"present": False, "device": None, "error": None})
    t0 = time.time()
    res = device.scan_device(wait_seconds=1.0, interval=0.5)
    dt = time.time() - t0
    sc = res["scan"]
    assert res["connected"] is False and res["entry_count"] == 0
    assert sc["found"] is False and sc["complete"] is False
    assert 2 <= sc["attempts"] <= 4, f"1 秒内应探测 2~4 次，实际 {sc['attempts']}"
    assert calls["n"] == sc["attempts"]
    assert 0.9 <= dt < 1.6, f"耗时 {dt:.2f}s"
    assert sc["title"] == "未找到伽声耳机"
    assert len(sc["steps"]) == 5
    assert any("数据线" in s for s in sc["steps"])
    assert any("USB" in s for s in sc["steps"])
    assert any("无需安装驱动" in s for s in sc["steps"])
    assert "未检测到" in sc["message"]
    assert sc["checked_at"]


def test_scan_partial_when_raw_unavailable(monkeypatch):
    monkeypatch.setattr(device, "_probe", lambda: _st(raw=False))
    monkeypatch.setattr(device, "hid_interface_status", lambda: {"present": False, "device": None, "error": None})
    res = device.scan_device(wait_seconds=0.3, interval=0.2)
    sc = res["scan"]
    assert sc["found"] is True and sc["complete"] is False
    assert "受限" in sc["title"] or "受限" in sc["message"]
    assert sc["steps"], "部分能力受限时应给出排查步骤"
    assert "受限访问" not in sc["message"] or "占用" in sc["message"]


def test_scan_respects_wait_bounds(monkeypatch):
    monkeypatch.setattr(device, "_probe", lambda: _st(connected=False))
    monkeypatch.setattr(device, "hid_interface_status", lambda: {"present": False, "device": None, "error": None})
    t0 = time.time()
    res = device.scan_device(wait_seconds=0, interval=0.5)
    assert time.time() - t0 < 0.5
    assert res["scan"]["attempts"] == 1
    assert res["scan"]["waited_sec"] == 0


def test_invalidate_cache(monkeypatch):
    device._CACHE["at"] = time.time()
    device._CACHE["data"] = {"connected": True}
    device.invalidate_cache()
    assert device._CACHE["data"] is None and device._CACHE["at"] == 0.0


def test_hid_interface_status(monkeypatch):
    from backend import hid as hid_mod
    monkeypatch.setattr(hid_mod, "enumerate_headset", lambda: {"name": "USB Composite Device", "interface": 4})
    assert device.hid_interface_status()["present"] is True
    monkeypatch.setattr(hid_mod, "enumerate_headset", lambda: None)
    h = device.hid_interface_status()
    assert h == {"present": False, "device": None, "error": None}


# --------------------------------------------------------------------------- #
# reconnect_keys（用假 monitor，不碰真实 HID）
# --------------------------------------------------------------------------- #
class _FakeMonitor:
    def __init__(self, connect_after=0, never=False):
        self.running = False
        self.calls = []
        self.connect_after = connect_after
        self.never = never
        self._connected = False

    def start(self):
        self.running = True
        self.calls.append("start")

    def stop(self):
        self.running = False
        self.calls.append("stop")

    def status(self):
        if self.never:
            return {"connected": False, "device": None, "error": None}
        if self.running and not self._connected:
            self.connect_after -= 1
            if self.connect_after <= 0:
                self._connected = True
        return {"connected": bool(self.running and self._connected),
                "device": {"name": "USB Composite Device"} if (self.running and self._connected) else None,
                "error": None}


def test_reconnect_keys_restarts_listener(monkeypatch):
    fake = _FakeMonitor(connect_after=1)
    monkeypatch.setattr(system_api, "_monitor", fake)
    monkeypatch.setattr(system_api, "_get_listening", lambda: True)
    monkeypatch.setattr(system_api, "_get_mapping", lambda: {"play_pause": "none"})
    res = system_api.reconnect_keys(wait_seconds=1.0)
    assert fake.calls == ["stop", "start"]
    assert res["listening"] is True and res["connected"] is True
    assert res["device"]["name"] == "USB Composite Device"


def test_reconnect_keys_keeps_closed_when_listening_off(monkeypatch):
    fake = _FakeMonitor(connect_after=0)
    monkeypatch.setattr(system_api, "_monitor", fake)
    monkeypatch.setattr(system_api, "_get_listening", lambda: False)
    monkeypatch.setattr(system_api, "_get_mapping", lambda: {})
    res = system_api.reconnect_keys(wait_seconds=0.2)
    assert fake.calls == []
    assert res["listening"] is False and res["connected"] is False
    assert "connected" in res


def test_scan_endpoint_partial_and_not_found(monkeypatch):
    app = device_api.bp
    from flask import Flask
    a = Flask(__name__)
    a.register_blueprint(app)
    c = a.test_client()

    monkeypatch.setattr(device, "_probe", lambda: _st(connected=False))
    monkeypatch.setattr(device, "hid_interface_status", lambda: {"present": False, "device": None, "error": None})
    fake = _FakeMonitor(never=True)
    monkeypatch.setattr(system_api, "_monitor", fake)
    monkeypatch.setattr(system_api, "_get_listening", lambda: True)
    monkeypatch.setattr(system_api, "_get_mapping", lambda: {})
    r = c.post("/api/device/scan", json={"wait": 0.2})
    j = r.get_json()
    assert r.status_code == 200 and j["ok"] is True
    d = j["data"]
    assert d["connected"] is False
    assert d["scan"]["found"] is False and len(d["scan"]["steps"]) == 5
    assert d["keys"]["connected"] is False and d["keys"]["listening"] is True
    assert fake.calls == ["stop", "start"]

    monkeypatch.setattr(device, "_probe", lambda: _st())
    monkeypatch.setattr(device, "hid_interface_status",
                        lambda: {"present": True, "device": {"name": "USB Composite Device"}, "error": None})
    fake2 = _FakeMonitor(connect_after=0)
    monkeypatch.setattr(system_api, "_monitor", fake2)
    r = c.post("/api/device/scan", json={"wait": 3})
    j = r.get_json()
    d = j["data"]
    assert d["connected"] is True and d["drive"] == "F:" and d["entry_count"] == 49 and d["raw_access"] is True
    assert d["scan"]["found"] is True and d["scan"]["complete"] is True
    assert "按键监听：已连接" in d["scan"]["message"]
    assert d["keys"]["connected"] is True
    assert d["scan"]["hid"]["present"] is True