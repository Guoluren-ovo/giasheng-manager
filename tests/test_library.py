# -*- coding: utf-8 -*-
"""伽声管家 · 曲库 / 转码 / 备份 自测（pytest）。

运行：
  C:\\Users\\庞健鹏\\AppData\\Local\\Programs\\Python\\Python310\\python.exe -m pytest tests/test_library.py -v

边界：只读真实 F:；转码自测输出到系统临时目录；唯一写 F: 的临时 mp3 校验后立即删除，
结束时 F: 根目录音频文件数必须回到基线（48）。
"""
import os
import sys
import json
import shutil
import subprocess
import tempfile
import uuid
from datetime import datetime

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import config  # noqa: E402
from backend import library, transcode  # noqa: E402

F_ROOT = "F:\\"
AUDIO_EXTS = {".mp3", ".flac", ".aac", ".wav", ".m4a", ".ogg", ".wma"}


def _f_audio_count():
    return sum(
        1 for n in os.listdir(F_ROOT)
        if os.path.isfile(os.path.join(F_ROOT, n))
        and os.path.splitext(n)[1].lower() in AUDIO_EXTS
    )


BASELINE_COUNT = _f_audio_count()


# ---------------------------------------------------------------------------
# ① 真实 F: 扫描
# ---------------------------------------------------------------------------

def test_scan_real_drive():
    data = library.scan(force=True)
    # 注意：不再硬编码 48（用户可能继续往耳机里传新歌），改为与运行期 F: 实际音频数基线一致
    assert data["count"] == BASELINE_COUNT >= 48, f"扫描条数 {data['count']} 基线 {BASELINE_COUNT}"
    assert data["drive"] == "F:"
    assert data["summary"] == {"ok": len([i for i in data["items"] if i["compat"]["level"] == "ok"]),
                               "warn": len([i for i in data["items"] if i["compat"]["level"] == "warn"]),
                               "bad": len([i for i in data["items"] if i["compat"]["level"] == "bad"])}

    # 每个条目必备字段齐全
    required = {"name", "path", "size", "ext", "format", "codec",
                "bitrate_kbps", "sample_rate", "channels", "bits_per_sample",
                "duration_sec", "title", "artist", "album", "has_cover",
                "compat", "tags", "rating", "favorite", "note",
                "order_index", "stream_url"}
    for it in data["items"]:
        assert required <= set(it), f"字段缺失: {it['name']}"
        assert it["compat"]["level"] in ("ok", "warn", "bad")
        assert isinstance(it["compat"]["issues"], list)
        assert it["duration_sec"] is not None, f"时长缺失: {it['name']}"
        assert it["sample_rate"] is not None, f"采样率缺失: {it['name']}"
        assert it["channels"] is not None, f"声道缺失: {it['name']}"

    # 打印统计（供人工核对）
    print("\n[扫描统计] count=%d total=%d summary=%s" % (
        data["count"], data["total_bytes"], data["summary"]))
    for it in data["items"]:
        if it["compat"]["level"] != "ok":
            print("  [非ok] %s -> %s" % (it["name"], it["compat"]["issues"]))

    # FLAC 24bit 条目（若有）必须 warn 并附中文说明
    flac24 = [it for it in data["items"]
              if it["ext"] == "flac" and (it["bits_per_sample"] or 0) > 16]
    for it in flac24:
        assert it["compat"]["level"] == "warn"
        assert any("24bit" in s for s in it["compat"]["issues"])
    print("  FLAC 24bit 条目数: %d" % len(flac24))


def test_cache_second_pass():
    """重复 GET 命中缓存，结果一致。"""
    first = library.scan(force=False)
    second = library.scan(force=False)
    assert first["count"] == second["count"] == BASELINE_COUNT
    assert [i["name"] for i in first["items"]] == [i["name"] for i in second["items"]]


# ---------------------------------------------------------------------------
# ② 抽样元数据合理性
# ---------------------------------------------------------------------------

def test_sample_metadata_reasonable():
    data = library.scan(force=False)
    by_name = {i["name"]: i for i in data["items"]}

    mp3 = next(i for i in data["items"] if i["ext"] == "mp3")
    assert 60 <= mp3["duration_sec"] <= 900
    assert mp3["bitrate_kbps"] in (107, 110, 128, 159, 175, 178, 192, 320)
    assert mp3["sample_rate"] == 44100
    assert mp3["channels"] == 2

    # 那个 .aac（MP4 容器 AAC LC）必须解析出时长/采样率/声道
    aac = next(i for i in data["items"] if i["ext"] == "aac")
    assert aac["sample_rate"] == 44100
    assert aac["channels"] == 2
    assert 60 <= aac["duration_sec"] <= 900
    assert aac["compat"]["level"] == "warn"
    assert any("AAC" in s for s in aac["compat"]["issues"])

    # 抽一个 flac
    flac = next(i for i in data["items"] if i["ext"] == "flac")
    assert 60 <= flac["duration_sec"] <= 900
    assert flac["sample_rate"] in (44100, 48000)
    assert flac["channels"] == 2
    print("\n[抽样] mp3=%s br=%s sr=%s ch=%s dur=%s" % (
        mp3["name"], mp3["bitrate_kbps"], mp3["sample_rate"],
        mp3["channels"], mp3["duration_sec"]))
    print("[抽样] aac=%s br=%s sr=%s ch=%s dur=%s" % (
        aac["name"], aac["bitrate_kbps"], aac["sample_rate"],
        aac["channels"], aac["duration_sec"]))


# ---------------------------------------------------------------------------
# ③ Flask test_client 路由
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def client():
    from flask import Flask
    from backend import library_api
    app = Flask(__name__)
    app.register_blueprint(library_api.bp)
    app.testing = True
    with app.test_client() as c:
        yield c


def test_api_library(client):
    resp = client.get("/api/library")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["ok"] is True
    assert body["data"]["count"] == BASELINE_COUNT
    assert len(body["data"]["items"]) == BASELINE_COUNT


def test_api_stream_range(client):
    data = library.scan(force=False)
    name = next(i["name"] for i in data["items"] if i["ext"] == "mp3")
    resp = client.get("/api/library/stream?name=" + __import__("urllib.parse", fromlist=["quote"]).quote(name),
                      headers={"Range": "bytes=0-499"})
    assert resp.status_code == 206, resp.status_code
    assert resp.headers.get("Content-Length") == "500"
    assert len(resp.data) == 500
    # 非法文件名
    bad = client.get("/api/library/stream?name=" + __import__("urllib.parse", fromlist=["quote"]).quote("..\\secret.mp3"))
    assert bad.get_json()["ok"] is False


def test_api_patch_item_and_restore(client):
    data = library.scan(force=False)
    target = data["items"][0]["name"]

    # 保存原标注
    meta = library.load_meta()
    original = dict(meta.get(target, {}))

    try:
        resp = client.patch("/api/library/item", json={
            "name": target, "tags": ["自测标签"], "rating": 5,
            "favorite": True, "note": "临时自测备注"})
        body = resp.get_json()
        assert body["ok"] is True
        item = body["data"]
        assert item["tags"] == ["自测标签"]
        assert item["rating"] == 5
        assert item["favorite"] is True
        assert item["note"] == "临时自测备注"

        # 详情一致
        detail = client.get("/api/library/detail?name=" +
                            __import__("urllib.parse", fromlist=["quote"]).quote(target)).get_json()
        assert detail["data"]["rating"] == 5
    finally:
        # 恢复原标注
        library.update_annotation(target, {
            "tags": original.get("tags", []),
            "rating": original.get("rating", 0),
            "favorite": original.get("favorite", False),
            "note": original.get("note", ""),
        })
        restored = library.load_meta().get(target, {})
        assert restored.get("tags", []) == original.get("tags", [])
        assert restored.get("rating", 0) == original.get("rating", 0)

    # 不存在的文件名应失败
    bad = client.patch("/api/library/item", json={"name": "不存在的文件_xyz.mp3", "rating": 1})
    assert bad.get_json()["ok"] is False


def test_api_import_formats(client):
    resp = client.get("/api/import/formats")
    body = resp.get_json()
    assert body["ok"] is True
    targets = {t["id"]: t for t in body["data"]["targets"]}
    assert set(targets) == {"mp3", "flac16", "copy"}
    assert targets["mp3"]["options"]["mp3_bitrate"] == [128, 192, 320]
    assert body["data"]["ffmpeg"] is not None


# ---------------------------------------------------------------------------
# ④ 转码实测（临时目录 + F: 临时文件写后即删）
# ---------------------------------------------------------------------------

def _make_test_wav(tmpdir):
    ff = transcode.get_ffmpeg_path()
    assert ff is not None
    wav = os.path.join(tmpdir, "sine_440.wav")
    subprocess.run(
        [ff, "-y", "-hide_banner", "-loglevel", "error",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
         "-ar", "44100", "-ac", "2", "-sample_fmt", "s16", wav],
        check=True, timeout=120,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert os.path.isfile(wav) and os.path.getsize(wav) > 0
    return wav


def test_transcode_to_tempdir():
    tmpdir = tempfile.mkdtemp(prefix="jiasheng_test_")
    try:
        wav = _make_test_wav(tmpdir)

        mp3 = transcode.transcode_one(wav, "sine_440.wav", "mp3",
                                      mp3_bitrate=128, out_dir=tmpdir)
        assert mp3["status"] == "ok", mp3["message"]
        assert mp3["target_name"].endswith(".mp3")
        mp3_path = os.path.join(tmpdir, mp3["target_name"])
        assert os.path.isfile(mp3_path) and mp3["target_size"] > 0
        assert 1.5 <= (mp3["duration_sec"] or 0) <= 2.5

        flac = transcode.transcode_one(wav, "sine_440.wav", "flac16",
                                       out_dir=tmpdir)
        assert flac["status"] == "ok", flac["message"]
        flac_path = os.path.join(tmpdir, flac["target_name"])
        assert os.path.isfile(flac_path) and flac["target_size"] > 0
        assert 1.5 <= (flac["duration_sec"] or 0) <= 2.5

        # mutagen 回读校验
        from mutagen import File as MFile
        m = MFile(mp3_path)
        assert m.info.sample_rate == 44100 and m.info.channels == 2
        f = MFile(flac_path)
        assert f.info.bits_per_sample == 16
        assert f.info.sample_rate == 44100 and f.info.channels == 2
        print("\n[转码临时目录] mp3=%s (%dB, %ss) flac16=%s (%dB, %s)" % (
            mp3["target_name"], mp3["target_size"], mp3["duration_sec"],
            flac["target_name"], flac["target_size"], flac["duration_sec"]))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_transcode_write_f_then_delete():
    """写一个临时 mp3 到 F: 根目录，校验后立即删除，数量回到基线。"""
    assert _f_audio_count() == BASELINE_COUNT
    tmpdir = tempfile.mkdtemp(prefix="jiasheng_src_")
    wav = _make_test_wav(tmpdir)
    token = uuid.uuid4().hex[:6]
    target_name = f"伽声管家_测试_{token}.mp3"
    try:
        res = transcode.transcode_one(wav, target_name, "mp3",
                                      mp3_bitrate=128, out_dir=F_ROOT)
        assert res["status"] == "ok", res["message"]
        assert res["target_name"] == target_name
        dest = os.path.join(F_ROOT, target_name)
        assert os.path.isfile(dest) and os.path.getsize(dest) > 0
        assert _f_audio_count() == BASELINE_COUNT + 1
    finally:
        dest = os.path.join(F_ROOT, target_name)
        if os.path.exists(dest):
            os.remove(dest)
        shutil.rmtree(tmpdir, ignore_errors=True)
    assert _f_audio_count() == BASELINE_COUNT, "F: 音频文件数未回到基线"


# ---------------------------------------------------------------------------
# ⑤ 备份实测（manifest 字段 + 清单解析）
#
# 说明：真实 F: 为 USB 大容量存储，实测读取约 0.8MB/s，全量复制 626MB 需十余分钟，
# 按契约“自测边界”允许降级：此处用合成小文件走同一 helper 校验 manifest 结构、
# 字段与清单解析；全量复制由整合阶段执行。
# ---------------------------------------------------------------------------

def test_backup_manifest_and_listing(client):
    from backend import library_api

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_id = f"library_{stamp}"
    backup_dir = os.path.join(config.BACKUP_DIR, backup_id)

    # 合成两个小文件作为备份源
    src_dir = tempfile.mkdtemp(prefix="jiasheng_bak_src_")
    try:
        synth = {}
        for i, content in enumerate((b"fake-audio-1" * 100, b"fake-audio-2" * 200)):
            p = os.path.join(src_dir, f"自测曲目_{i}.mp3")
            with open(p, "wb") as f:
                f.write(content)
            synth[f"自测曲目_{i}.mp3"] = (len(content), p)
        entries = [(name, size, p) for name, (size, p) in synth.items()]

        manifest = library_api.create_library_backup(entries, backup_dir, "pytest 自测")

        # manifest 字段校验
        for k in ("backup_id", "type", "time", "note", "items", "size_bytes", "files"):
            assert k in manifest, f"manifest 缺字段 {k}"
        assert manifest["backup_id"] == backup_id
        assert manifest["type"] == "library"
        assert manifest["items"] == 2
        assert manifest["size_bytes"] == sum(s for s, _ in synth.values())
        for entry in manifest["files"]:
            assert set(entry) == {"name", "size"}

        # 清单接口包含该备份
        listed = client.get("/api/backups").get_json()
        ids = [b["backup_id"] for b in listed["data"]["backups"]]
        assert backup_id in ids
        item = next(b for b in listed["data"]["backups"] if b["backup_id"] == backup_id)
        assert item["type"] == "library"
        assert item["items"] == 2
        assert item["size_bytes"] > 0

        # 非法备份标识应被拒绝
        bad = client.post("/api/backup/restore", json={"backup_id": "library_../../evil"})
        assert bad.get_json()["ok"] is False
    finally:
        shutil.rmtree(backup_dir, ignore_errors=True)
        shutil.rmtree(src_dir, ignore_errors=True)
    assert not os.path.exists(backup_dir)


# ---------------------------------------------------------------------------
# ⑥ 上传接口
# ---------------------------------------------------------------------------

def test_upload_endpoint(client):
    fake_mp3 = b"ID3" + os.urandom(2048)
    resp = client.post("/api/import/upload?filename=" +
                        __import__("urllib.parse", fromlist=["quote"]).quote("测试.mp3"),
                        data=fake_mp3)
    body = resp.get_json()
    assert body["ok"] is True
    info = body["data"]
    assert info["name"] == "测试.mp3"
    assert info["size"] == len(fake_mp3)
    upload_id = info["upload_id"]

    # 落盘文件存在
    manifest = transcode._uploads()
    entry = manifest[upload_id]
    assert os.path.isfile(entry["path"])
    assert os.path.getsize(entry["path"]) == len(fake_mp3)

    # 清理上传文件与清单登记
    os.remove(entry["path"])
    del manifest[upload_id]
    transcode._save_uploads(manifest)
