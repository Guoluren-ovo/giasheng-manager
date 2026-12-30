# -*- coding: utf-8 -*-
"""music_transfer_api 自测：Flask test_client 覆盖 `/api/music/earphone/*`。

`backend.music_transfer` 由并行子 agent 实现，本脚本用 sys.modules 注入
fake 模块（返回契约 §6.9–6.10 形状的数据），不依赖真实队列/转码/F: 盘。

直接运行：python tests/test_music_transfer_api.py
退出码：0 = 全部通过，1 = 存在失败。
"""
import json
import os
import sys
import tempfile
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import flask  # noqa: E402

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
# 构造 fake backend.music_transfer（契约形状数据）
# ---------------------------------------------------------------------------

FAKE_JOB = {
    "id": "t_1a2b3c4d",
    "track_key": "MiguMusicClient:12345",
    "token": "tok_abc",
    "song_name": "晴天",
    "singers": "周杰伦",
    "ext": "mp3",
    "src_kind": "search",
    "status": "done",
    "stage": "完成",
    "progress": 100.0,
    "message": "已存入耳机",
    "error": None,
    "target_name": "晴天 - 周杰伦.mp3",
    "target_size": 123456,
    "duration_sec": 269.0,
    "action": "copied",
    "quality": {"bits_per_sample": 16, "sample_rate": 44100,
                "level": "ok", "note": ""},
    "overwrite": False,
    "created_at": 1700000000.0,
    "started_at": 1700000001.0,
    "finished_at": 1700000010.0,
    "updated_at": 1700000010.0,
}

FAKE_STATUS = {
    "busy": False,
    "current": None,
    "queue": [],
    "records": [FAKE_JOB],
    "counts": {"queued": 0, "running": 0, "done": 1, "error": 0, "skipped": 0},
    "total_count": 1,
    "done_count": 1,
    "failed_count": 0,
    "skipped_count": 0,
    "overall_progress": 100.0,
    "earphone": {"connected": True, "drive": "F:", "free_bytes": 123456789,
                 "total_bytes": 456789012, "count": 48},
}

FAKE_OPTIONS = {
    "modes": [
        {"id": "auto", "label": "智能（MP3/FLAC 原样，其余转 MP3 320k）"},
        {"id": "flac16", "label": "FLAC 16bit"},
        {"id": "mp3_320", "label": "MP3 320k"},
    ],
    "connected": True,
    "drive": "F:",
    "free_bytes": 123456789,
    "total_bytes": 456789012,
}

FAKE_CHECK = {
    "existing": {"MiguMusicClient:12345": "晴天 - 周杰伦.mp3"},
    "names": ["晴天 - 周杰伦.mp3"],
}

calls = {"enqueue": [], "cancel": 0, "clear": 0, "check": [], "options": 0}
options_raise = False


def fake_enqueue(tracks, options):
    calls["enqueue"].append({"tracks": tracks, "options": options})
    return {
        "jobs": [FAKE_JOB],
        "rejected": [],
        "total": len(tracks),
        "queued": 1,
        "error": None,
    }


def fake_get_status():
    return FAKE_STATUS


def fake_cancel_pending():
    calls["cancel"] += 1
    return 1


def fake_clear_records():
    calls["clear"] += 1
    return True


def fake_check_existing(tracks):
    calls["check"].append(tracks)
    return FAKE_CHECK


def fake_get_options():
    calls["options"] += 1
    if options_raise:
        raise RuntimeError("模拟传输选项读取失败")
    return FAKE_OPTIONS


def install_fake_module():
    fake = types.ModuleType("backend.music_transfer")
    fake.enqueue = fake_enqueue
    fake.get_status = fake_get_status
    fake.cancel_pending = fake_cancel_pending
    fake.clear_records = fake_clear_records
    fake.check_existing = fake_check_existing
    fake.get_options = fake_get_options
    sys.modules["backend.music_transfer"] = fake
    return fake


def main():
    tmp = tempfile.TemporaryDirectory(prefix="music_transfer_api_test_")
    try:
        install_fake_module()

        # 延迟导入：确保 fake 已注入 sys.modules
        from backend import music_transfer_api as api  # noqa: E402

        app = flask.Flask(__name__)
        app.register_blueprint(api.bp)
        client = app.test_client()

        # 1. enqueue 正常
        track = {"track_key": "MiguMusicClient:12345", "token": "tok_abc",
                 "song_name": "晴天", "singers": "周杰伦", "ext": "mp3"}
        resp = client.post("/api/music/earphone/enqueue",
                          json={"tracks": [track],
                                "options": {"force": "mp3_320",
                                             "overwrite": False}})
        body = resp.get_json()
        check(resp.status_code == 200, "enqueue 正常返回 200", str(resp.status_code))
        check(body.get("ok") is True, "enqueue 成功信封 ok=true")
        data = body.get("data") or {}
        check(isinstance(data.get("jobs"), list) and len(data["jobs"]) == 1,
              "enqueue data.jobs 含 1 条 job 快照")
        check(data.get("total") == 1 and data.get("queued") == 1,
              "enqueue data.total/queued 正确", str(data))
        check(data.get("error") is None, "enqueue data.error 为 null")
        check(calls["enqueue"][0]["options"].get("force") == "mp3_320",
              "enqueue 透传 options 给 transfer")

        # 2. enqueue 参数错误 → 400
        for label, payload in [
            ("body 缺 tracks", {}),
            ("tracks 不是列表", {"tracks": "晴天"}),
            ("tracks 空列表", {"tracks": []}),
        ]:
            resp = client.post("/api/music/earphone/enqueue", json=payload)
            body = resp.get_json()
            check(resp.status_code == 400, f"enqueue {label} → 400",
                  str(resp.status_code))
            check(body.get("ok") is False and body.get("error"),
                  f"enqueue {label} 失败信封 ok=false + 中文 error", str(body))

        # 3. status 字段（§6.10）
        resp = client.get("/api/music/earphone/status")
        body = resp.get_json()
        check(resp.status_code == 200 and body.get("ok") is True,
              "status 返回 200 且 ok=true")
        st = body.get("data") or {}
        for key in ("busy", "current", "queue", "records", "counts",
                    "total_count", "done_count", "failed_count",
                    "skipped_count", "overall_progress", "earphone"):
            check(key in st, f"status 含字段 {key}")
        check(st["busy"] is False, "status.busy=false")
        ep = st["earphone"]
        for key in ("connected", "drive", "free_bytes", "total_bytes", "count"):
            check(key in ep, f"status.earphone 含字段 {key}")

        # 4. progress SSE：至少 1 条 progress 帧，busy=false 后结束
        resp = client.get("/api/music/earphone/progress")
        check(resp.status_code == 200, "progress SSE 200", str(resp.status_code))
        check(resp.mimetype == "text/event-stream",
              "progress Content-Type = text/event-stream", resp.mimetype)
        check(resp.headers.get("Cache-Control") == "no-cache",
              "progress Cache-Control: no-cache")
        raw = resp.data.decode("utf-8")
        frames = [f for f in raw.split("\n\n") if f.strip()]
        check(len(frames) >= 1, f"progress 至少推送 1 帧（实际 {len(frames)}）", raw)
        progress_frames = [f for f in frames if f.startswith("event: progress")]
        check(len(progress_frames) >= 1, "progress 帧事件名为 progress")
        first_data = progress_frames[0].split("data: ", 1)[1]
        parsed = json.loads(first_data)
        check(parsed.get("busy") is False, "首帧 data 为 status 对象且 busy=false")
        check(parsed.get("earphone", {}).get("drive") == "F:",
              "首帧 data 含 earphone 快照")

        # 5. cancel
        resp = client.post("/api/music/earphone/cancel")
        body = resp.get_json()
        check(resp.status_code == 200 and body.get("ok") is True,
              "cancel 返回 200 且 ok=true")
        check(body["data"].get("cancelled") == 1, "cancel data.cancelled=1")
        check(calls["cancel"] == 1, "cancel 调用了 transfer.cancel_pending")

        # 6. records/clear
        resp = client.post("/api/music/earphone/records/clear")
        body = resp.get_json()
        check(resp.status_code == 200 and body.get("ok") is True,
              "records/clear 返回 200 且 ok=true")
        check(body["data"].get("cleared") is True,
              "records/clear data.cleared=true")
        check(calls["clear"] == 1, "records/clear 调用了 transfer.clear_records")

        # 7. check
        resp = client.post("/api/music/earphone/check",
                           json={"tracks": [{"track_key": "MiguMusicClient:12345",
                                             "song_name": "晴天",
                                             "singers": "周杰伦",
                                             "ext": "mp3"}]})
        body = resp.get_json()
        check(resp.status_code == 200 and body.get("ok") is True,
              "check 返回 200 且 ok=true")
        ck = body["data"]
        check("existing" in ck and "names" in ck, "check data 含 existing/names")
        check(ck["existing"].get("MiguMusicClient:12345") == "晴天 - 周杰伦.mp3",
              "check existing 映射正确")
        check(calls["check"][0][0]["song_name"] == "晴天",
              "check 透传 tracks 给 transfer.check_existing")

        # 8. options
        resp = client.get("/api/music/earphone/options")
        body = resp.get_json()
        check(resp.status_code == 200 and body.get("ok") is True,
              "options 返回 200 且 ok=true")
        op = body["data"]
        check(isinstance(op.get("modes"), list) and len(op["modes"]) == 3,
              "options data.modes 3 种格式")
        for key in ("connected", "drive", "free_bytes", "total_bytes"):
            check(key in op, f"options data 含字段 {key}")

        # 9. 失败信封：transfer 抛异常 → 200 + ok=false
        global options_raise
        options_raise = True
        resp = client.get("/api/music/earphone/options")
        body = resp.get_json()
        check(resp.status_code == 200, "失败场景 HTTP 200", str(resp.status_code))
        check(body.get("ok") is False and body.get("error"),
              "失败信封 ok=false + 中文 error", str(body))
        options_raise = False

        # 10. 路由边界：本模块未 import music_api，且未注册非 earphone 路由
        src = open(os.path.join(ROOT, "backend", "music_transfer_api.py"),
                   encoding="utf-8").read()
        check("backend.music_api" not in src, "未 import backend.music_api")
        rules = [r.rule for r in app.url_map.iter_rules()
                 if r.endpoint != "static"]
        check(all(rule.startswith("/api/music/earphone/") for rule in rules),
              "仅注册 /api/music/earphone/* 路由", str(rules))
    finally:
        tmp.cleanup()
        sys.modules.pop("backend.music_transfer", None)

    print(f"\nPASS={passed} FAIL={failed}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
