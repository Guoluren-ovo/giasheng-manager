# -*- coding: utf-8 -*-
"""整合联调：对已启动的 127.0.0.1:5002 服务逐接口做真实 HTTP 检查。

只做只读检查与可恢复的写操作（草稿/标注/映射），不执行真实重排与弹出。
运行：python tests/e2e_api.py
"""
import json
import sys
import urllib.parse

import requests

BASE = "http://127.0.0.1:5002"
s = requests.Session()
passed = 0
failed = []


def check(cond, label, extra=""):
    global passed
    if cond:
        passed += 1
        print(f"[PASS] {label}" + (f" | {extra}" if extra else ""))
    else:
        failed.append(label)
        print(f"[FAIL] {label}" + (f" | {extra}" if extra else ""))


def get(path, **kw):
    r = s.get(BASE + path, timeout=60, **kw)
    return r, r.json()


def post(path, body=None):
    r = s.post(BASE + path, json=body or {}, timeout=120)
    return r, r.json()


def patch(path, body):
    r = s.patch(BASE + path, json=body, timeout=30)
    return r, r.json()


# ---------- 首页与静态资源 ----------
r = s.get(BASE + "/", timeout=10)
check(r.status_code == 200 and "<html" in r.text.lower(), "GET / 返回 HTML", f"len={len(r.text)}")
for asset in ["/static/app.css", "/static/app.js"]:
    r = s.get(BASE + asset, timeout=10)
    check(r.status_code == 200 and len(r.content) > 1000, f"静态资源 {asset}", f"{len(r.content)}B")

# ---------- ping ----------
r, j = get("/api/ping")
check(j.get("ok") and not j["data"]["failed"], "GET /api/ping 三模块均已加载",
      str([m["module"] for m in j["data"]["modules"]]))

# ---------- 设备 ----------
r, j = get("/api/device/status")
d = j["data"]
check(j["ok"] and d["connected"] and d["drive"] == "F:", "GET /api/device/status 已连接 F:",
      f"{d['device_name']} {d['filesystem']} {round(d['total_bytes']/1e9,2)}GB")
check(d["fat32"]["supported"] and d["fat32"]["entry_count"] >= 48, "FAT32 摘要可用",
      f"cluster={d['fat32']['cluster_size']} entries={d['fat32']['entry_count']}")
r, j = post("/api/device/refresh")
check(j["ok"] and j["data"]["connected"], "POST /api/device/refresh")

# ---------- 扫描 / 重新连接设备 ----------
import time as _time
_t0 = _time.time()
r, j = post("/api/device/scan", {"wait": 3})
_took = _time.time() - _t0
sd = j.get("data") or {}
ss = sd.get("scan") or {}
check(r.status_code == 200 and j.get("ok"), "POST /api/device/scan 返回 ok", f"HTTP {r.status_code} 用时 {_took:.2f}s")
check(sd.get("connected") is True and sd.get("drive") == "F:", "扫描结果：connected=true drive=F:")
check(sd.get("entry_count") == 49 and (sd.get("fat32") or {}).get("entry_count") == 49, "扫描结果：根目录 49 个条目",
      f"entry_count={sd.get('entry_count')}")
check(sd.get("raw_access") is True and (sd.get("fat32") or {}).get("supported") is True, "扫描结果：raw_access=true / FAT32 已识别")
check(bool((sd.get("usb_audio") or {}).get("speaker")), "扫描结果：USB 声卡正常", str(sd.get("usb_audio")))
check(ss.get("found") is True and ss.get("complete") is True and ss.get("attempts", 0) >= 1, "scan.found/complete/attempts",
      f"attempts={ss.get('attempts')} elapsed={ss.get('elapsed_sec')}s")
check(isinstance(ss.get("message"), str) and "已找到伽声耳机" in ss.get("message", "") and ss.get("title"), "scan 中文结果说明",
      (ss.get("title") or "") + " | " + (ss.get("message") or "")[:46])
check(_took < 6.0, "设备在线时扫描快速返回（< 6s）", f"{_took:.2f}s")
k_scan = sd.get("keys") or {}
check(k_scan.get("connected") is True and bool(k_scan.get("device")), "扫描结果：keys device 在线（HID 监听已重置并重连）",
      str((k_scan.get("device") or {}).get("name")))
check(bool((ss.get("hid") or {}).get("present")), "scan.hid.present=True（MI_04 HID 接口存在）")
r, j = get("/api/keys/status")
check(j["ok"] and j["data"].get("connected") is True and j["data"].get("listening") is True,
      "GET /api/keys/status 含 connected=true 且 listening=true",
      f"connected={j['data'].get('connected')} listening={j['data'].get('listening')} device={(j['data'].get('device') or {}).get('name')}")

# ---------- 顺序 ----------
r, j = get("/api/order")
o = j["data"]
audio_entries = [e for e in o["entries"] if not e["is_dir"] and not e.get("is_volume")]
check(j["ok"] and o["mode"] == "fat32_raw", "GET /api/order 为 fat32_raw 模式", f"entries={len(o['entries'])}")
check(len(audio_entries) == 48, "真实顺序含 48 个音频条目", f"前3={[e['name'] for e in audio_entries[:3]]}")
names = [e["name"] for e in audio_entries]

r, j = post("/api/order/preview", {"names": names})
check(j["ok"] and j["data"]["valid"] and j["data"]["changed_count"] == 0, "preview 原顺序 changed_count=0")
swapped = names[:]
swapped[0], swapped[1] = swapped[1], swapped[0]
r, j = post("/api/order/preview", {"names": swapped})
check(j["ok"] and j["data"]["valid"] and j["data"]["changed_count"] in (1, 2), "preview 交换前两首 changed_count>0（LCS 最小移动数）",
      str(j["data"]["changed_count"]))
r, j = post("/api/order/preview", {"names": names[:-1]})
check(j["ok"] and j["data"]["valid"] is False and j["data"]["errors"], "preview 缺文件被拒",
      (j["data"]["errors"] or [""])[0][:40])
r, j = post("/api/order/preview", {"names": names + ["不存在.mp3"]})
check(j["ok"] and j["data"]["valid"] is False, "preview 多出文件被拒")

r, j = post("/api/order/plan", {"names": swapped})
check(j["ok"] and j["data"]["saved"] and j["data"]["count"] == 48, "POST /api/order/plan 保存草稿")
r, j = get("/api/order")
check(j["data"]["pending_plan"] == swapped and j["data"]["up_to_date"] is False, "GET /api/order 返回待应用草稿")
r, j = post("/api/order/plan", {"names": names})
r, j = get("/api/order")
check(j["data"]["up_to_date"] is True, "草稿恢复为当前顺序后 up_to_date=True")

r, j = get("/api/order/history")
check(j["ok"] and isinstance(j["data"]["items"], list), "GET /api/order/history", f"条数={len(j['data']['items'])}")

# ---------- 曲库 ----------
r, j = get("/api/library")
lib = j["data"]
items = lib["items"]
check(j["ok"] and lib["count"] == 48 and len(items) == 48, "GET /api/library 返回 48 首", f"total={lib['total_bytes']}")
sample = items[0]
required = ["name", "path", "size", "ext", "format", "codec", "bitrate_kbps", "sample_rate", "channels",
            "bits_per_sample", "duration_sec", "title", "artist", "album", "has_cover", "compat",
            "tags", "rating", "favorite", "note", "order_index", "stream_url"]
missing_fields = [k for k in required if k not in sample]
check(not missing_fields, "曲库条目字段齐全", str(missing_fields) if missing_fields else sample["name"])
check(all(it["compat"]["level"] in ("ok", "warn", "bad") for it in items), "每首都带合法 compat.level",
      str(lib.get("summary")))
check(all(it["duration_sec"] and it["sample_rate"] for it in items), "每首都有时长与采样率")
aac = [it for it in items if it["ext"] == "aac"]
check(len(aac) == 1 and aac[0]["compat"]["level"] == "warn", "AAC 条目被标记 warn", aac[0]["compat"]["issues"][0][:30] if aac else "")

r, j = get("/api/library/detail", params={"name": sample["name"]})
check(j["ok"] and j["data"].get("name") == sample["name"], "GET /api/library/detail")

stream_url = sample["stream_url"]
r = s.get(BASE + stream_url, headers={"Range": "bytes=0-499"}, timeout=30)
check(r.status_code == 206 and len(r.content) == 500, "GET /api/library/stream 支持 Range（206）",
      f"{r.status_code} {len(r.content)}B")

# 标注 PATCH + 还原
orig_meta = {"tags": sample["tags"], "rating": sample["rating"], "favorite": sample["favorite"], "note": sample["note"]}
r, j = patch("/api/library/item", {"name": sample["name"], "favorite": True, "rating": 5, "tags": ["测试标签"], "note": "联调备注"})
check(j["ok"] and j["data"]["favorite"] is True and j["data"]["rating"] == 5 and "测试标签" in j["data"]["tags"],
      "PATCH /api/library/item 更新收藏/评分/标签/备注")
r, j = patch("/api/library/item", orig_meta | {"name": sample["name"]})
check(j["ok"] and j["data"]["favorite"] == orig_meta["favorite"] and j["data"]["rating"] == orig_meta["rating"],
      "PATCH 标注已还原")
r, j = patch("/api/library/item", {"name": "../evil.mp3", "rating": 1})
check(j.get("ok") is False, "PATCH 非法文件名被拒", str(j.get("error"))[:40])

r, j = get("/api/import/formats")
check(j["ok"] and len(j["data"]["targets"]) == 3 and j["data"]["ffmpeg"].lower().endswith(".exe"),
      "GET /api/import/formats", str([t["id"] for t in j["data"]["targets"]]))

# ---------- 音频输出 ----------
r, j = get("/api/audio/devices")
ad = j["data"]
check(j["ok"] and len(ad["devices"]) >= 2 and ad["default_id"], "GET /api/audio/devices")
hp = [x for x in ad["devices"] if x["is_headphone"]]
check(len(hp) == 1 and "USBAudio" in hp[0]["name"], "识别 USBAudio1.0 耳机端点 is_headphone=True",
      hp[0]["name"] if hp else "none")
keys_dev = {"id", "name", "is_default", "state", "volume", "muted", "is_headphone"}
check(all(keys_dev.issubset(set(x.keys())) for x in ad["devices"]), "音频设备字段齐全")

# ---------- 按键 ----------
r, j = get("/api/keys/status")
ks = j["data"]
check(j["ok"] and "listening" in ks and "device" in ks and "mapping" in ks, "GET /api/keys/status",
      f"listening={ks['listening']} error={ks['error']}")
r, j = get("/api/keys/mapping")
mp = j["data"]
check(j["ok"] and set(mp["mapping"].keys()) == {"play_pause", "next", "prev", "volume_up", "volume_down", "mute"},
      "GET /api/keys/mapping 六个键位")
check(len(mp["actions"]) >= 6, "GET /api/keys/mapping 动作列表", str([a["id"] for a in mp["actions"]]))

orig_map = dict(mp["mapping"])
new_map = dict(orig_map); new_map["play_pause"] = "preview_toggle"; new_map["next"] = "preview_next"
r, j = post("/api/keys/mapping", {"mapping": new_map})
check(j["ok"] and j["data"]["mapping"]["play_pause"] == "preview_toggle", "POST /api/keys/mapping 保存")
r, j = post("/api/keys/simulate", {"key": "play_pause"})
ev = j["data"]["event"]
check(j["ok"] and ev["key"] == "play_pause" and ev["action"] == "preview_toggle", "POST /api/keys/simulate 产生事件", str(ev))
seq0 = j["data"]["seq"]
r, j = get("/api/keys/events", params={"since": seq0})
check(j["ok"] and j["data"]["seq"] == seq0 and j["data"]["events"] == [], "GET /api/keys/events?since=最新 无旧事件")
r, j = post("/api/keys/simulate", {"key": "next"})
r, j = get("/api/keys/events", params={"since": seq0})
check(j["ok"] and len(j["data"]["events"]) == 1 and j["data"]["events"][0]["action"] == "preview_next",
      "GET /api/keys/events 拉取到新事件")
r, j = post("/api/keys/mapping", {"mapping": orig_map})
check(j["ok"] and j["data"]["mapping"] == orig_map, "keystroke 映射已还原")

# ---------- 备份 ----------
r, j = get("/api/backups")
check(j["ok"] and isinstance(j["data"]["backups"], list), "GET /api/backups", f"条数={len(j['data']['backups'])}")

print(f"\n===== API 联调完成：PASS={passed}  FAIL={len(failed)} =====")
if failed:
    print("FAILED:", failed)
sys.exit(1 if failed else 0)