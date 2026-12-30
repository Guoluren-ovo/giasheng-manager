# -*- coding: utf-8 -*-
"""system_api 自测脚本（音频输出控制 + 耳机按键监听映射）。

运行：
    .venv\Scripts\python.exe tests\test_system_api.py

说明：
- 使用 Flask test_client 走真实路由逻辑；
- 会短暂修改系统状态的地方（默认输出、耳机音量/静音、按键映射）都在
  try/finally 里恢复为测试前的值；
- 不会修改 F: 盘上的任何文件。
"""
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from flask import Flask  # noqa: E402

from backend import system_api  # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[PASS] {name}")
    else:
        FAIL += 1
        print(f"[FAIL] {name}  {detail}")


def make_client():
    app = Flask(__name__)
    app.register_blueprint(system_api.bp)
    app.config["TESTING"] = True
    return app.test_client()


def main():
    c = make_client()

    # ---------- 1. 音频设备枚举 ----------
    r = c.get("/api/audio/devices").get_json()
    check("GET /api/audio/devices ok", r and r.get("ok"), r)
    data = r["data"]
    devs = data["devices"]
    check("音频设备列表非空", len(devs) >= 1, devs)
    keys_ok = all({"id", "name", "is_default", "state", "volume", "muted", "is_headphone"} <= set(d) for d in devs)
    check("设备字段符合契约", keys_ok, devs[:1])
    check("default_id 属于设备列表", any(d["id"] == data["default_id"] for d in devs), data["default_id"])
    check("恰好一个默认设备", sum(1 for d in devs if d["is_default"]) == 1, [d["name"] for d in devs if d["is_default"]])
    hs = next((d for d in devs if d["is_headphone"]), None)
    check("识别到耳机 USB 声卡(USBAudio1.0)", hs is not None, [d["name"] for d in devs])
    if hs:
        vol_ok = isinstance(hs["volume"], (int, float)) and 0 <= hs["volume"] <= 1
        check("耳机音量在 0..1 且类型正确", vol_ok, hs["volume"])
        check("耳机 muted 为 bool", isinstance(hs["muted"], bool), hs["muted"])

    # ---------- 2. 默认输出切换（切换后立即恢复） ----------
    default_id = data["default_id"]
    other = next((d for d in devs if not d["is_default"]), None)
    if default_id and other:
        switched_ok = False
        try:
            rr = c.post("/api/audio/default", json={"id": other["id"]}).get_json()
            switched_ok = bool(rr and rr.get("ok") and rr["data"]["default_id"] == other["id"])
            check("POST /api/audio/default 切到其它设备", switched_ok, rr)
        finally:
            rb = c.post("/api/audio/default", json={"id": default_id}).get_json()
            restored = bool(rb and rb.get("ok") and rb["data"]["default_id"] == default_id)
            check("默认输出已恢复原设备", restored, rb)
    r_bad = c.post("/api/audio/default", json={"id": ""})
    check("POST /api/audio/default 缺 id 报 400", r_bad.status_code == 400 and not r_bad.get_json().get("ok"))
    r_bad2 = c.post("/api/audio/default", json={"id": "{不存在}"}).get_json()
    check("POST /api/audio/default 无效 id 返回失败", not r_bad2.get("ok"), r_bad2)

    # ---------- 3. 音量 / 静音（改后恢复） ----------
    if hs:
        orig_level = hs["volume"]
        orig_muted = hs["muted"]
        try:
            # 设置成原值 + tiny delta 再恢复，验证真实生效且返回一致
            target = 0.5 if abs(orig_level - 0.5) > 0.05 else 0.4
            rv = c.post("/api/audio/volume", json={"id": hs["id"], "level": target}).get_json()
            got = next(d for d in rv["data"]["devices"] if d["id"] == hs["id"])["volume"]
            check("POST /api/audio/volume level 生效", rv.get("ok") and abs(got - target) < 0.02, (rv, got))
            rd = c.post("/api/audio/volume", json={"id": hs["id"], "delta": 0.05}).get_json()
            got2 = next(d for d in rd["data"]["devices"] if d["id"] == hs["id"])["volume"]
            check("POST /api/audio/volume delta 生效", rd.get("ok") and got2 > got, (rd, got2))
            # 静音设成原值
            rm = c.post("/api/audio/mute", json={"id": hs["id"], "muted": (not orig_muted)}).get_json()
            gotm = next(d for d in rm["data"]["devices"] if d["id"] == hs["id"])["muted"]
            check("POST /api/audio/mute 生效", rm.get("ok") and gotm == (not orig_muted), (rm, gotm))
            rm2 = c.post("/api/audio/mute", json={"id": hs["id"], "muted": orig_muted}).get_json()
            check("POST /api/audio/mute 可设回原值", rm2.get("ok"))
        finally:
            c.post("/api/audio/volume", json={"id": hs["id"], "level": orig_level})
            c.post("/api/audio/mute", json={"id": hs["id"], "muted": orig_muted})
        r_bad = c.post("/api/audio/volume", json={"id": hs["id"], "level": 2}).get_json()
        check("volume level 越界被拒绝", not r_bad.get("ok"), r_bad)
        r_bad = c.post("/api/audio/volume", json={"id": hs["id"]}).get_json()
        check("volume 缺 level/delta 被拒绝", not r_bad.get("ok"), r_bad)

    # ---------- 4. 按键状态 / 映射 / 模拟事件 ----------
    orig_map_resp = c.get("/api/keys/mapping").get_json()["data"]
    orig_mapping = dict(orig_map_resp["mapping"])
    orig_listening = c.get("/api/keys/status").get_json()["data"]["listening"]
    check("GET /api/keys/mapping 返回 7 个动作", len(orig_map_resp["actions"]) == 7, orig_map_resp["actions"])
    check("GET /api/keys/mapping 含 6 个按键", set(orig_mapping) == set(system_api.MAPPING_KEYS), orig_mapping)

    try:
        # 模拟按键 + 事件轮询
        seq0 = c.get("/api/keys/events?since=0").get_json()["data"]["seq"]
        r = c.post("/api/keys/mapping", json={"mapping": {"play_pause": "preview_toggle", "next": "preview_next"}}).get_json()
        check("POST /api/keys/mapping 保存成功", r.get("ok") and r["data"]["mapping"]["play_pause"] == "preview_toggle", r)
        r_bad = c.post("/api/keys/mapping", json={"mapping": {"play_pause": "boom"}}).get_json()
        check("POST /api/keys/mapping 非法动作被拒绝", not r_bad.get("ok"), r_bad)
        r_sim = c.post("/api/keys/simulate", json={"key": "play_pause"}).get_json()
        check("POST /api/keys/simulate play_pause", r_sim.get("ok") and r_sim["data"]["event"]["key"] == "play_pause"
              and r_sim["data"]["event"]["action"] == "preview_toggle", r_sim)
        ev = c.get(f"/api/keys/events?since={seq0}").get_json()["data"]
        check("GET /api/keys/events 返回新增事件", ev["seq"] > seq0 and len(ev["events"]) == 1
              and ev["events"][0]["action"] == "preview_toggle", ev)
        check("事件包含 seq/key/action/time", {"seq", "key", "action", "time"} <= set(ev["events"][0]), ev["events"][0])
        # since=当前 seq 应无旧事件
        ev2 = c.get(f"/api/keys/events?since={ev['seq']}").get_json()["data"]
        check("since=最新 seq 不再返回旧事件", ev2["events"] == [], ev2)
        # unknown 按键
        r_sim2 = c.post("/api/keys/simulate", json={"key": "unknown"}).get_json()
        check("simulate unknown 的 action 为 none", r_sim2.get("ok") and r_sim2["data"]["event"]["action"] == "none", r_sim2)
        r_bad = c.post("/api/keys/simulate", json={"key": "nope"})
        check("simulate 非法 key 报 400", r_bad.status_code == 400 and not r_bad.get_json().get("ok"))

        # 监听开关
        r_off = c.post("/api/keys/listening", json={"enabled": False}).get_json()
        check("POST /api/keys/listening false 关闭监听", r_off.get("ok") and r_off["data"]["listening"] is False, r_off)
        r_on = c.post("/api/keys/listening", json={"enabled": True}).get_json()
        check("POST /api/keys/listening true 开启监听", r_on.get("ok") and r_on["data"]["listening"] is True, r_on)
        # 给线程一点时间连接 HID 设备
        deadline = time.time() + 3.0
        st = None
        while time.time() < deadline:
            st = c.get("/api/keys/status").get_json()["data"]
            if st.get("device"):
                break
            time.sleep(0.2)
        check("GET /api/keys/status 有 device 信息", st and st.get("device") is not None, st)
        check("按键状态含 listening/device/error/last_event/mapping",
              st and {"listening", "device", "error", "last_event", "mapping"} <= set(st), st)
        check("状态中 device 可 JSON 序列化且含路径", st and isinstance(st["device"].get("path"), str), st["device"] if st else None)
        # 监听开关参数校验
        r_bad = c.post("/api/keys/listening", json={})
        check("listening 缺 enabled 报 400", r_bad.status_code == 400)
    finally:
        # 恢复映射与监听设置
        c.post("/api/keys/mapping", json={"mapping": orig_mapping})
        c.post("/api/keys/listening", json={"enabled": orig_listening})
        if orig_listening:
            c.post("/api/keys/listening", json={"enabled": True})
        else:
            c.post("/api/keys/listening", json={"enabled": False})

    # ---------- 5. 配置文件持久化（契约要求映射存 data/keymap.json） ----------
    import json

    p_map = os.path.join(ROOT, "data", "keymap.json")
    p_state = os.path.join(ROOT, "data", "keys_state.json")
    check("data/keymap.json 已持久化", os.path.exists(p_map), p_map)
    if os.path.exists(p_map):
        with open(p_map, "r", encoding="utf-8") as f:
            saved_map = json.load(f)
        check("keymap.json 内容为纯映射且已恢复原值", saved_map == orig_mapping, (saved_map, orig_mapping))
    check("data/keys_state.json 已持久化", os.path.exists(p_state), p_state)
    if os.path.exists(p_state):
        with open(p_state, "r", encoding="utf-8") as f:
            saved_state = json.load(f)
        check("keys_state.json 记录了 listening", saved_state.get("listening") == orig_listening, saved_state)

    system_api.shutdown_background()
    print(f"\n===== 测试完成：PASS={PASS}  FAIL={FAIL} =====")
    if FAIL:
        sys.exit(1)


if __name__ == "__main__":
    main()