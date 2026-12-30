# -*- coding: utf-8 -*-
"""子agent A 自测：设备识别 / FAT32 解析重排 / 顺序接口 / 写盘回滚（mock）。

运行：
  C:\\Users\\...\\Python310\\python.exe -m pytest tests/test_device.py -v

自测阶段不对真实 F: 执行 raw 写 / 回滚 / 弹出；真实写盘由整合阶段执行。
"""
import os
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

import config
from backend import device, fat32, order, device_api


# --------------------------------------------------------------------------- #
# 合成 FAT32 镜像构造
# --------------------------------------------------------------------------- #
FILE_NAMES = [
    "晴天.mp3",
    "海浪.flac",
    "English Song.mp3",
    "测试中文长文件名超过十三字元的歌曲.flac",
    "simple.wav",
    "另一首歌.flac",
    "最后一首.mp3",
    "第八首歌曲.mp3",
    "Ninth Track.flac",
]

SHORT_11 = [
    "QINGTIANMP3",
    "HAILANG1FLA",
    "ENGLISH1MP3",
    "CESHIZH1FLA",
    "SIMPLE  WAV",
    "LINGYIS1FLA",
    "ZUIHOU1MP3",
    "DIBAIS1MP3",
    "NINTH1FLA",
]


def _lfn_slot(ordinal, text, checksum, last):
    raw = bytearray(32)
    raw[0] = ordinal | (0x40 if last else 0)
    b = text.encode("utf-16le")
    raw[1:11] = b[0:10].ljust(10, b"\x00")
    raw[14:26] = b[10:22].ljust(12, b"\x00")
    raw[28:32] = b[22:26].ljust(4, b"\x00")
    raw[11] = 0x0F
    raw[13] = checksum
    return bytes(raw)


def _short_slot(n8, e3, attr, cluster, size):
    raw = bytearray(32)
    raw[0:8] = n8.ljust(8, " ").encode("ascii")
    raw[8:11] = e3.ljust(3, " ").encode("ascii")
    raw[11] = attr
    struct.pack_into("<H", raw, 20, cluster >> 16)
    struct.pack_into("<H", raw, 26, cluster & 0xFFFF)
    struct.pack_into("<I", raw, 28, size)
    return bytes(raw)


def _lfn_group(name, short11, cluster, size, attr=0x20):
    chunks = [name[i:i + 13] for i in range(0, len(name), 13)]
    short_bytes = short11[0:8].ljust(8, " ").encode("ascii") + \
        short11[8:11].ljust(3, " ").encode("ascii")
    ck = fat32.lfn_checksum(short_bytes)
    slots = []
    for k, part in enumerate(reversed(chunks), start=1):
        slots.append(_lfn_slot(len(chunks) - k + 1, part, ck, last=(k == 1)))
    slots.append(_short_slot(short11[0:8], short11[8:11], attr, cluster, size))
    return slots


def build_image():
    """构造合成 FAT32 镜像：bps=512, spc=1, 2 份 FAT, 根目录 2 簇。"""
    img = bytearray(20 * 512)
    boot = bytearray(512)
    boot[0:3] = b"\xeb\x00\x90"
    struct.pack_into("<H", boot, 11, 512)   # bytes_per_sector
    boot[13] = 1                            # sectors_per_cluster
    struct.pack_into("<H", boot, 14, 1)     # reserved
    boot[16] = 2                            # num_fats
    struct.pack_into("<I", boot, 36, 2)     # fat_size_32
    struct.pack_into("<I", boot, 44, 2)     # root_cluster
    img[0:512] = boot

    # FAT1 扇区 1-2，FAT2 扇区 3-4；根目录簇链 2 -> 3 -> EOC
    for fat_sec in (1, 3):
        struct.pack_into("<I", img, fat_sec * 512 + 2 * 4, 3)
        struct.pack_into("<I", img, fat_sec * 512 + 3 * 4, 0x0FFFFFFF)

    slots = []
    # 卷标
    slots.append(_short_slot("BACKUP_V", "OL", 0x08, 0, 0))
    # 目录
    slots.append(_short_slot("DOCS", "    ", 0x10, 4, 0))
    # 文件
    for i, (name, short) in enumerate(zip(FILE_NAMES, SHORT_11), start=200):
        slots += _lfn_group(name, short, i, 1000 + i)
    # 已删项 + 终止项
    deleted = bytearray(32)
    deleted[0] = 0xE5
    slots.append(bytes(deleted))
    slots.append(bytes(32))

    root = bytearray(32 * 32)
    for i, s in enumerate(slots):
        root[i * 32:(i + 1) * 32] = s
    img[5 * 512:6 * 512] = root[0:512]
    img[6 * 512:7 * 512] = root[512:1024]
    return img


class MemVolume:
    """内存卷句柄，替代真实 raw 句柄供 apply/rollback 走通代码路径。"""

    def __init__(self, data):
        self.data = bytearray(data)

    def read(self, offset, length):
        return bytes(self.data[offset:offset + length])

    def write(self, offset, data):
        self.data[offset:offset + len(data)] = data

    def flush(self):
        pass

    def ioctl(self, code, inbuf=None):
        return True

    def close(self):
        pass


def _parse_root(img):
    reader = fat32.MemoryReader(img)
    bpb = fat32.parse_bpb(reader.read(0, 512))
    lay = fat32.layout(bpb)
    root, chain = fat32.read_chain(reader, lay, bpb["root_cluster"])
    return fat32.parse_directory(root), root, lay, chain


# --------------------------------------------------------------------------- #
# 1. 合成镜像解析 / 重排
# --------------------------------------------------------------------------- #
def test_parse_order_and_fields():
    img = build_image()
    entries, _root, _lay, _chain = _parse_root(img)
    names = [e["name"] for e in entries]
    assert names[0] == "BACKUP_V.OL"          # 卷标
    assert names[1] == "DOCS"                 # 目录
    files = [e["name"] for e in entries if not e["is_dir"] and not e["is_volume"]]
    assert files == FILE_NAMES
    for e in entries:
        if e["has_lfn"]:
            assert e["checksum_ok"], f"LFN 校验和失效：{e['name']}"
    dir_entry = entries[1]
    assert dir_entry["is_dir"] is True
    file0 = entries[2]
    assert file0["size"] == 1200
    assert file0["start_cluster"] == 200


def test_reorder_preserves_groups():
    img = build_image()
    entries, root, _lay, _chain = _parse_root(img)
    target = list(reversed(FILE_NAMES))
    new_bytes = fat32.build_reordered(root, entries, target)

    v = fat32.verify_reordered(new_bytes, target, entries)
    assert v["ok"], v["errors"]

    new_entries = fat32.parse_directory(new_bytes)
    new_files = [e["name"] for e in new_entries
                 if not e["is_dir"] and not e["is_volume"]]
    assert new_files == target
    # 原文件集合不变
    assert set(new_files) == set(FILE_NAMES)
    # 每个文件的槽位整组保留（LFN 数量一致）
    orig_groups = {e["name"]: len(e["slots"]) for e in entries}
    new_groups = {e["name"]: len(e["slots"]) for e in new_entries}
    assert new_groups == orig_groups


def test_reorder_validation_errors():
    img = build_image()
    entries, root, _lay, _chain = _parse_root(img)
    with pytest.raises(ValueError, match="缺少文件"):
        fat32.build_reordered(root, entries, FILE_NAMES[:-1])
    with pytest.raises(ValueError, match="多出文件"):
        fat32.build_reordered(root, entries, FILE_NAMES + ["ghost.mp3"])
    with pytest.raises(ValueError, match="重复"):
        fat32.build_reordered(root, entries, [FILE_NAMES[0]] + FILE_NAMES)


# --------------------------------------------------------------------------- #
# 2. apply / rollback（mock 内存镜像）
# --------------------------------------------------------------------------- #
def _patch_runtime(monkeypatch, tmp_path, vol):
    monkeypatch.setattr(config, "BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(order.device, "open_volume",
                        lambda drive, rw=False: vol)
    monkeypatch.setattr(order.device, "get_device_status",
                        lambda refresh=False: {"connected": True,
                                               "drive": "F:",
                                               "drive_path": "F:\\",
                                               "raw_access": True})


def test_apply_then_rollback(monkeypatch, tmp_path):
    img = build_image()
    vol = MemVolume(img)
    _patch_runtime(monkeypatch, tmp_path, vol)

    target = list(reversed(FILE_NAMES))
    res = order.apply_order(target, note="自测重排")
    assert res["verified"] is True
    assert res["order_after"] == target
    assert res["changed"] is True

    entries, root, _lay, _chain = _parse_root(vol.data)
    v = fat32.verify_reordered(root, target, entries)
    assert v["ok"], v["errors"]

    rb = order.rollback(res["backup_id"])
    assert rb["verified"] is True
    entries2, root2, _lay2, _chain2 = _parse_root(vol.data)
    files2 = [e["name"] for e in entries2
              if not e["is_dir"] and not e["is_volume"]]
    assert files2 == FILE_NAMES

    history = order.get_history()
    kinds = [h["kind"] for h in history]
    assert "apply" in kinds and "rollback" in kinds


def test_apply_failure_auto_rollback(monkeypatch, tmp_path):
    img = build_image()
    vol = MemVolume(img)
    original = bytes(img)
    _patch_runtime(monkeypatch, tmp_path, vol)

    def fake_verify(root, target, original_entries=None):
        return {"ok": False, "errors": ["注入的校验失败"],
                "entries": [], "names": []}

    monkeypatch.setattr(order.fat32, "verify_reordered", fake_verify)
    with pytest.raises(order.OrderError, match="自动回滚"):
        order.apply_order(list(reversed(FILE_NAMES)), note="失败注入")

    # 镜像字节必须与原始一致
    assert bytes(vol.data) == original


# --------------------------------------------------------------------------- #
# 3. Flask 接口
# --------------------------------------------------------------------------- #
def test_api_routes(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.setattr(config, "DATA_DIR", str(tmp_path / "data"))

    from flask import Flask
    app = Flask(__name__)
    app.register_blueprint(device_api.bp)
    client = app.test_client()

    r = client.get("/api/device/status")
    assert r.get_json()["ok"] is True

    r = client.get("/api/order")
    body = r.get_json()
    assert body["ok"] is True
    assert "entries" in body["data"]

    current = [e["name"] for e in body["data"]["entries"] if not e["is_dir"]]

    r = client.post("/api/order/preview", json={"names": ["不存在.mp3"]})
    body = r.get_json()
    assert body["ok"] is True
    assert body["data"]["valid"] is False
    assert body["data"]["errors"]

    r = client.post("/api/order/preview", json={"names": current})
    assert r.get_json()["data"]["valid"] is True

    r = client.post("/api/order/plan", json={"names": current})
    body = r.get_json()
    assert body["ok"] is True
    assert body["data"]["saved"] is True

    r = client.get("/api/order/history")
    assert r.get_json()["data"]["items"] == []


# --------------------------------------------------------------------------- #
# 4. 真实 F: 只读验证（未连接则跳过；不做任何写操作）
# --------------------------------------------------------------------------- #
def test_real_f_readonly():
    dev = device.get_device_status(refresh=True)
    if not dev["connected"]:
        pytest.skip("真实设备未连接")

    res = order.get_order()
    assert res["mode"] == "fat32_raw", f"raw 不可用：{res.get('message')}"

    h = device.open_volume(dev["drive"])
    try:
        boot = h.read(0, 512)
        bpb = fat32.parse_bpb(boot)
        lay = fat32.layout(bpb)
        root, _chain = fat32.read_chain(h, lay, bpb["root_cluster"])
    finally:
        h.close()
    indep = [e["name"] for e in fat32.parse_directory(root)]

    live = [e["name"] for e in res["entries"]]
    assert live == indep, "GET /api/order 顺序与 FAT 原始条目顺序不一致"
    assert len(live) == len(indep)
    print("\n真实 F: 条目数：", len(live))
    print("前 5 个顺序：", live[:5])
