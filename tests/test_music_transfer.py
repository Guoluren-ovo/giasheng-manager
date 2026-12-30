# -*- coding: utf-8 -*-
"""music_transfer 自测：临时目录 + 注入设备目标，绝不碰真实 F:。

覆盖：
- 设备未连接 → 全部 rejected；
- 成功复制流程、进度单调递增、产物落盘、时长回读；
- 重名同大小 skipped；重名不同大小改名 (2)；overwrite 覆盖 replaced；
- 容量不足报错；校验失败清理残留；
- 记录持久化与启动恢复；check_existing 标记；cancel_pending；
- MP3 320k 转码流程。

运行：python tests/test_music_transfer.py  （退出码 0=全通过，1=有失败）
"""
import importlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import config  # noqa: E402
from backend import music_transfer as mt  # noqa: E402
from backend import device, library, order, music_store  # noqa: E402

passed = 0
failed = 0


def check(cond, label, extra=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"[PASS] {label}")
    else:
        failed += 1
        print(f"[FAIL] {label} {extra}")


# ---------------------------------------------------------------------------
# 临时目录与配置重定向（不写真实 data / downloads / F:）
# ---------------------------------------------------------------------------

TMP = tempfile.mkdtemp(prefix="music_transfer_test_")
TMP_ROOT = os.path.join(TMP, "earphone")     # 模拟耳机根目录
TMP_STATE = os.path.join(TMP, "state")       # 模拟 data/
TMP_TMP = os.path.join(TMP, "tmp")           # 模拟 music_tmp/
for d in (TMP_ROOT, TMP_STATE, TMP_TMP):
    os.makedirs(d, exist_ok=True)

config.DATA_DIR = TMP_STATE
config.MUSIC_TMP_DIR = TMP_TMP

DEV_STATUS = {
    "connected": True,
    "drive": "TEST",
    "drive_path": TMP_ROOT,
    "free_bytes": 10 ** 9,
    "total_bytes": 10 ** 9,
}

APPLIED_ORDER = []


def restore_patches():
    # 设备 / 曲库 / 顺序：测试环境不探测真实 USB，不写真实 FAT 顺序
    device.invalidate_cache = lambda: None
    device.get_device_status = lambda refresh=False: dict(DEV_STATUS)
    library.scan = lambda force=False: {"ok": True}
    order.apply_order = lambda names, note="": APPLIED_ORDER.append(
        {"names": list(names), "note": note})


restore_patches()
_orig_get_order = order.get_order
_orig_apply_order = order.apply_order
mt.set_device_override(DEV_STATUS)

# ---------------------------------------------------------------------------
# fake backend.music（music.py 尚未落盘；这里注入测试曲目解析能力）
# ---------------------------------------------------------------------------

SRC_BY_IDENT = {}  # identifier -> 本地音频文件路径

fake_music = types.SimpleNamespace(
    REGISTRY={},
    local_download_path=lambda payload, source_id: SRC_BY_IDENT.get(
        str(payload.get("identifier", ""))),
    search_source_once=lambda source_id, keyword, timeout=None: [],
    pick_match=lambda cands, name, singers, identifier="": None,
    MANAGER=types.SimpleNamespace(
        client=lambda sid: types.SimpleNamespace(
            default_download_headers={}, default_download_cookies={})),
)
sys.modules["backend.music"] = fake_music

# fake music_store.get_track（临时内存库）
STORE = {}
music_store.get_track = lambda key, db_path=None: STORE.get(key)


# ---------------------------------------------------------------------------
# 生成 1s 正弦测试音频（mp3 / flac）+ 坏文件
# ---------------------------------------------------------------------------

import imageio_ffmpeg  # noqa: E402

FF = imageio_ffmpeg.get_ffmpeg_exe()


def gen_sine(path, freq=440, duration=1):
    subprocess.run(
        [FF, "-y", "-hide_banner", "-loglevel", "error",
         "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={duration}",
         "-ar", "44100", "-ac", "2", path],
        check=True, capture_output=True)


MP3_A = os.path.join(TMP, "a.mp3")
MP3_B = os.path.join(TMP, "b.mp3")
FLAC_A = os.path.join(TMP, "a.flac")
BAD_FILE = os.path.join(TMP, "bad.mp3")
gen_sine(MP3_A, 440, 1)
gen_sine(MP3_B, 660, 2)   # 时长不同 → 字节大小不同，用于重名/覆盖用例
gen_sine(FLAC_A, 520, 1)
with open(BAD_FILE, "wb") as f:
    f.write(b"this is not an audio file")

SRC_BY_IDENT = {
    "100": MP3_A,   # 成功复制
    "200": MP3_B,   # 重名不同大小 / overwrite
    "300": FLAC_A,  # 转码 MP3 320k
    "400": BAD_FILE,  # 校验失败
    "500": MP3_A,   # 顺序追加去重
    "501": MP3_A,   # 顺序失败提示保留
}

STORE["MiguMusicClient:100"] = {
    "song_name": "测试歌", "singers": "测试歌手", "ext": "mp3",
    "source": "Migu", "identifier": "100",
}
STORE["MiguMusicClient:200"] = {
    "song_name": "测试歌", "singers": "测试歌手", "ext": "mp3",
    "source": "Migu", "identifier": "200",
}
STORE["MiguMusicClient:300"] = {
    "song_name": "Flac歌", "singers": "Flac歌手", "ext": "flac",
    "source": "Migu", "identifier": "300",
}
STORE["MiguMusicClient:400"] = {
    "song_name": "坏歌", "singers": "坏歌手", "ext": "mp3",
    "source": "Migu", "identifier": "400",
}
STORE["MiguMusicClient:500"] = {
    "song_name": "去重歌", "singers": "歌手", "ext": "mp3",
    "source": "Migu", "identifier": "500",
}
STORE["MiguMusicClient:501"] = {
    "song_name": "失败歌", "singers": "歌手", "ext": "mp3",
    "source": "Migu", "identifier": "501",
}


def wait_job(job_id, timeout=30):
    """轮询等待任务结束；返回 (record, 进度快照列表)。"""
    deadline = time.time() + timeout
    progresses = []
    while time.time() < deadline:
        st = mt.get_status()
        cur = st["current"]
        if cur and cur["id"] == job_id:
            progresses.append(cur["progress"])
        rec = next((r for r in st["records"] if r["id"] == job_id), None)
        if rec:
            return rec, progresses
        time.sleep(0.05)
    return None, progresses


def track(track_key, name, singers, ext, identifier=None):
    t = {"track_key": track_key, "song_name": name, "singers": singers, "ext": ext}
    if identifier:
        t["identifier"] = identifier
    return t


def main():
    global mt
    # ---- T1 设备未连接：全部 rejected ----
    mt.reset_state()
    mt.set_device_override({"connected": False, "drive": "", "drive_path": "",
                            "free_bytes": 0, "total_bytes": 0})
    res = mt.enqueue(
        [track("MiguMusicClient:100", "测试歌", "测试歌手", "mp3")],
        {"force": "auto"})
    check(res["error"] == "未检测到伽声耳机，请先到「设备连接」页扫描设备",
          "T1 未连接返回指定中文错误", res.get("error"))
    check(res["total"] == 0 and len(res["rejected"]) == 1,
          "T1 未连接任务全部进 rejected")
    mt.set_device_override(DEV_STATUS)

    # ---- T2 成功复制流程 + 进度单调递增 ----
    res = mt.enqueue(
        [track("MiguMusicClient:100", "测试歌", "测试歌手", "mp3", "100")],
        {"force": "auto"})
    check(len(res["jobs"]) == 1 and res["error"] is None, "T2 入队成功")
    job_id = res["jobs"][0]["id"]
    rec, progs = wait_job(job_id)
    check(rec is not None, "T2 任务完成")
    if rec:
        check(rec["status"] == "done", "T2 状态 done", rec.get("error"))
        check(rec["action"] == "copied", "T2 action=copied", rec.get("action"))
        check(rec["target_name"] == "测试歌 - 测试歌手.mp3",
              "T2 目标文件名正确", rec.get("target_name"))
        check(os.path.isfile(os.path.join(TMP_ROOT, rec["target_name"])),
              "T2 产物已写入模拟耳机根目录")
        check(rec["duration_sec"] and rec["duration_sec"] > 0,
              "T2 回读时长有效", rec.get("duration_sec"))
        mono = all(progs[i] <= progs[i + 1] for i in range(len(progs) - 1))
        check(mono, "T2 进度单调递增", str(progs))
        check(rec["progress"] == 100, "T2 进度到 100", rec.get("progress"))
        tgt = rec["target_name"]
        dup = any(a["names"].count(tgt) > 1 for a in APPLIED_ORDER)
        check(not dup, "T2 顺序名单无重复条目")

    # ---- T3 重名同大小 → skipped ----
    res = mt.enqueue(
        [track("MiguMusicClient:100", "测试歌", "测试歌手", "mp3", "100")],
        {"force": "auto"})
    rec, _ = wait_job(res["jobs"][0]["id"])
    check(rec and rec["status"] == "skipped", "T3 同名同大小 skipped",
          rec.get("error") if rec else "")
    check(rec and rec["action"] == "skipped_exists", "T3 action=skipped_exists",
          rec.get("action") if rec else "")
    check(len([n for n in os.listdir(TMP_ROOT) if n.endswith(".mp3")]) == 1,
          "T3 未重复写盘")

    # ---- T4 重名不同大小 → 改名 (2) ----
    res = mt.enqueue(
        [track("MiguMusicClient:200", "测试歌", "测试歌手", "mp3", "200")],
        {"force": "auto"})
    rec, _ = wait_job(res["jobs"][0]["id"])
    check(rec and rec["status"] == "done", "T4 任务完成",
          rec.get("error") if rec else "")
    check(rec and rec["target_name"] == "测试歌 - 测试歌手 (2).mp3",
          "T4 改名 (2)", rec.get("target_name"))
    check(os.path.isfile(os.path.join(TMP_ROOT, rec["target_name"])),
          "T4 (2) 文件落盘")

    # ---- T5 overwrite=true → replaced 覆盖原文件 ----
    orig = os.path.join(TMP_ROOT, "测试歌 - 测试歌手.mp3")
    res = mt.enqueue(
        [track("MiguMusicClient:200", "测试歌", "测试歌手", "mp3", "200")],
        {"force": "auto", "overwrite": True})
    rec, _ = wait_job(res["jobs"][0]["id"])
    check(rec and rec["status"] == "done" and rec["action"] == "replaced",
          "T5 overwrite replaced", rec and rec.get("action"))
    check(os.path.getsize(orig) == os.path.getsize(MP3_B),
          "T5 原文件已被覆盖为第二首内容")

    # ---- T6 容量不足 → 报错 ----
    mt.set_device_override({"connected": True, "drive": "TEST",
                            "drive_path": TMP_ROOT, "free_bytes": 1024,
                            "total_bytes": 10 ** 9})
    res = mt.enqueue(
        [track("MiguMusicClient:100", "测试歌", "测试歌手", "mp3", "100")],
        {"force": "auto"})
    rec, _ = wait_job(res["jobs"][0]["id"])
    check(rec and rec["status"] == "error", "T6 容量不足任务失败",
          rec.get("status") if rec else "")
    check(rec and "剩余空间不足" in (rec.get("error") or ""),
          "T6 错误文案为空间不足", rec.get("error") if rec else "")
    mt.set_device_override(DEV_STATUS)

    # ---- T7 校验失败 → 残留清理 ----
    res = mt.enqueue(
        [track("MiguMusicClient:400", "坏歌", "坏歌手", "mp3", "400")],
        {"force": "auto"})
    rec, _ = wait_job(res["jobs"][0]["id"])
    check(rec and rec["status"] == "error", "T7 校验失败任务失败",
          rec.get("status") if rec else "")
    check(rec and "校验" in (rec.get("error") or ""),
          "T7 错误文案指向校验", rec.get("error") if rec else "")
    check(not os.path.exists(os.path.join(TMP_ROOT, "坏歌 - 坏歌手.mp3")),
          "T7 失败产物已清理")

    # ---- T8 记录持久化 + 启动恢复 ----
    state_file = os.path.join(TMP_STATE, "music_transfer_records.json")
    check(os.path.isfile(state_file), "T8 记录已持久化到状态文件")
    with open(state_file, "r", encoding="utf-8") as f:
        persisted = json.load(f)
    check(isinstance(persisted.get("items"), list) and len(persisted["items"]) >= 5,
          "T8 持久化记录条数 ≥5", str(len(persisted.get("items") or [])))

    # 模拟重启：重新导入模块，应从状态文件恢复记录
    sys.modules.pop("backend.music_transfer", None)
    importlib.import_module("backend.music_transfer")
    mt = sys.modules["backend.music_transfer"]
    mt.set_device_override(DEV_STATUS)
    restore_patches()
    restored = mt.get_records()["items"]
    check(len(restored) == len(persisted["items"]),
          "T8 重启后记录恢复条数一致",
          f"{len(restored)} vs {len(persisted['items'])}")

    # ---- T9 check_existing 标记 ----
    res = mt.check_existing([
        track("MiguMusicClient:100", "测试歌", "测试歌手", "mp3"),
        track("MiguMusicClient:999", "不存在的歌", "谁", "mp3"),
    ])
    check(res["existing"].get("MiguMusicClient:100") == "测试歌 - 测试歌手.mp3",
          "T9 已在耳机曲目被标记", res["existing"])
    check("MiguMusicClient:999" not in res["existing"], "T9 未收录曲目不标记")
    check(any(n.endswith(".mp3") for n in res["names"]),
          "T9 names 列表含根目录音频文件")

    # ---- T10 cancel_pending 取消排队 ----
    mt.reset_state()
    APPLIED_ORDER.clear()
    mt._ensure_worker = lambda: None  # 暂停消费，保留排队任务
    try:
        for i in (100, 200, 300):
            STORE[f"MiguMusicClient:{i}"]["identifier"] = str(i)
        res = mt.enqueue([
            track("MiguMusicClient:100", "测试歌", "测试歌手", "mp3", "100"),
            track("MiguMusicClient:200", "测试歌", "测试歌手", "mp3", "200"),
            track("MiguMusicClient:300", "Flac歌", "Flac歌手", "flac", "300"),
        ], {"force": "auto"})
        check(len(res["jobs"]) == 3, "T10 三任务排队")
        cancelled = mt.cancel_pending()
        check(cancelled["cancelled"] == 3, "T10 取消 3 个排队任务",
              str(cancelled))
        st = mt.get_status()
        check(all(r["error"] == "已取消" for r in st["records"]),
              "T10 记录标记为已取消")
    finally:
        # 恢复真实 worker 启动逻辑
        sys.modules.pop("backend.music_transfer", None)
        importlib.import_module("backend.music_transfer")
        mt = sys.modules["backend.music_transfer"]
        mt.set_device_override(DEV_STATUS)
        restore_patches()

    # ---- T11 MP3 320k 转码流程 ----
    res = mt.enqueue(
        [track("MiguMusicClient:300", "Flac歌", "Flac歌手", "flac", "300")],
        {"force": "mp3_320"})
    rec, _ = wait_job(res["jobs"][0]["id"])
    check(rec and rec["status"] == "done", "T11 转码任务完成",
          rec.get("error") if rec else "")
    check(rec and rec["action"] == "transcoded_mp3_320",
          "T11 action=transcoded_mp3_320", rec and rec.get("action"))
    check(rec and rec["target_name"] == "Flac歌 - Flac歌手.mp3",
          "T11 转码产物扩展名 mp3", rec and rec.get("target_name"))
    check(rec and rec["duration_sec"] and rec["duration_sec"] > 0,
          "T11 转码产物时长有效", rec and rec.get("duration_sec"))

    # ---- T13 顺序已含目标名（自然在末尾）：不重复、apply_order 不传重复名单 ----
    mt.reset_state()
    APPLIED_ORDER.clear()
    for f in os.listdir(TMP_ROOT):
        os.remove(os.path.join(TMP_ROOT, f))
    target_500 = "去重歌 - 歌手.mp3"
    order.get_order = lambda: {"entries": [
        {"name": "旧歌.mp3", "is_dir": False, "is_volume": False},
        {"name": target_500, "is_dir": False, "is_volume": False},
    ]}
    try:
        res = mt.enqueue(
            [track("MiguMusicClient:500", "去重歌", "歌手", "mp3", "500")],
            {"force": "auto"})
        rec, _ = wait_job(res["jobs"][0]["id"])
        check(rec and rec["status"] == "done", "T13 任务完成",
              rec.get("error") if rec else "")
        check(os.path.isfile(os.path.join(TMP_ROOT, target_500)),
              "T13 产物落盘")
        dup = any(a["names"].count(target_500) > 1 for a in APPLIED_ORDER)
        check(not dup, "T13 apply_order 名单无重复条目")
        # 目标已在末尾时无需重排：apply_order 可不被调用
        check(all(target_500 not in a["names"] for a in APPLIED_ORDER) or
              all(a["names"].count(target_500) == 1 for a in APPLIED_ORDER),
              "T13 已在末尾不产生重复调用")
    finally:
        order.get_order = _orig_get_order
        order.apply_order = _orig_apply_order

    # ---- T14 apply_order 抛错：任务仍 done，message 同时保留完成文案与失败提示 ----
    order.get_order = lambda: {"entries": [
        {"name": "旧歌.mp3", "is_dir": False, "is_volume": False}]}
    order.apply_order = lambda names, note="": (_ for _ in ()).throw(
        RuntimeError("模拟顺序写盘失败"))
    try:
        res = mt.enqueue(
            [track("MiguMusicClient:501", "失败歌", "歌手", "mp3", "501")],
            {"force": "auto"})
        rec, _ = wait_job(res["jobs"][0]["id"])
        check(rec and rec["status"] == "done", "T14 顺序失败不判任务失败",
              rec.get("error") if rec else "")
        check(rec and "已传到耳机" in rec["message"],
              "T14 message 保留完成文案", rec and rec["message"])
        check(rec and "未能调整顺序" in rec["message"],
              "T14 message 保留顺序失败提示", rec and rec["message"])
    finally:
        order.get_order = _orig_get_order
        order.apply_order = _orig_apply_order

    # ---- T12 get_options ----
    opts = mt.get_options()
    check(opts["connected"] is True and opts["drive"] == "TEST",
          "T12 options 设备状态正确")
    check(len(opts["modes"]) == 3, "T12 三种传输模式", str(opts["modes"]))

    # 清理临时目录（不影响真实项目）
    shutil.rmtree(TMP, ignore_errors=True)

    print(f"\nPASS={passed} FAIL={failed}")
    sys.exit(0 if failed == 0 else 1)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:
        import traceback
        traceback.print_exc()
        shutil.rmtree(TMP, ignore_errors=True)
        print(f"\nPASS={passed} FAIL={failed + 1}")
        sys.exit(1)
