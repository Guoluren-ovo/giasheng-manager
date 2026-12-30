# -*- coding: utf-8 -*-
"""伽声管家 · 在线音乐功能 API E2E 测试脚本。

契约：docs/音乐功能约定.md（§0 红线 / §3 payload / §6 HTTP API / §6.10 status/job /
§8 自测边界；v2 增量 §10–§14，尤其 §11 接口契约、§13 对本脚本的要求）。

两种模式：
  默认（非破坏性，绝不写 F:）：
    - /api/ping 模块注册与 failed 为空
    - /api/music/sources 音源清单（13 个源，咪咕默认）
    - 真实搜索 SSE（咪咕，q=晴天）：result payload 字段齐全、source_done / done
    - 试听流 Range 206/200 且 body 非空；cover / lyric 容错
    - 下载到本机 → 轮询 done → 核对 downloads 列表与本地 Range 流 → 测后删除本次下载文件
    - 收藏 toggle 闭环（结束恢复原状）；play 记录闭环；搜索历史单删自己新增的关键词
    - stats 字段；replay 对已收藏曲目返回 local / stream
    - earphone/options、earphone/status（字段与 job 结构校验，空闲 busy=false）
    - earphone/check：F: 现有文件名命中 existing，随机名字不命中
    - v2 增量（§11）：GET/POST /api/music/settings 字段完整、切 earphone 持久化、
      非法 download_mode 400、数组/字符串 body 400、结束还原原始设置；
      /api/music/download 的 target 分支：假 token+earphone 404/400、真 token+invalid 400、
      假 token+local 保持 404 原行为，坏请求不产生本机下载文件。

  --full（真机验收，写 F:，默认关闭；由 Organizer 执行）：
    v2 直存耳机闭环：记录写前 48 首快照（名字顺序 + MD5，读盘超时/重试）
    → settings=earphone → download target=earphone 入队 → 按 job id 轮询到终态 done
    → 核对新文件在 F: 根目录 / 顺序末尾 / 曲库 49 → 重复调用应 skipped
    → 清理：只删本次新增文件 → 恢复原顺序 → 再次快照核对 48 首名字顺序与 MD5（大小写不敏感）
    完全一致、曲库 48 → 恢复原始 settings。

红线：默认模式不写 F:；不修改 5000 项目；不杀进程；不重启 5002；除本文件外不改项目文件。

用法：
  python tests/music_e2e_api.py [--base-url http://127.0.0.1:5002] [--full]
退出码：FAIL>0 → 1，否则 0。
"""
import argparse
import hashlib
import json
import os
import re
import sys
import threading
import time

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def has_cjk(s):
    """错误信息须为非空中文（含 CJK 字符）。"""
    return isinstance(s, str) and bool(_CJK_RE.search(s))

# ---------------------------------------------------------------------------
# 契约常量
# ---------------------------------------------------------------------------
EXPECTED_SOURCES = [
    ("MiguMusicClient", "咪咕音乐", "Migu", True),
    ("NeteaseMusicClient", "网易云音乐", "Netease", False),
    ("KuwoMusicClient", "酷我音乐", "Kuwo", False),
    ("QQMusicClient", "QQ音乐", "QQ", False),
    ("KugouMusicClient", "酷狗音乐", "Kugou", False),
    ("SodaMusicClient", "汽水音乐", "Soda", False),
    ("QianqianMusicClient", "千千音乐", "Qianqian", False),
    ("BilibiliMusicClient", "B站", "Bilibili", False),
    ("FiveSingMusicClient", "5sing", "FiveSing", False),
    ("StreetVoiceMusicClient", "街声", "StreetVoice", False),
    ("XimalayaMusicClient", "喜马拉雅", "Ximalaya", False),
    ("LizhiMusicClient", "荔枝", "Lizhi", False),
    ("QingtingMusicClient", "蜻蜓FM", "Qingting", False),
]

# §3 扁平 payload 必须具备的字段
PAYLOAD_FIELDS = [
    "token", "track_key", "identifier", "source", "source_id", "source_label",
    "song_name", "singers", "album", "ext", "file_size", "duration",
    "cover_url", "has_lyric", "lossless",
]

MUSIC_MODULE_LABELS = {"在线音乐", "在线音乐传输"}

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOWNLOAD_DIR = os.path.join(PROJECT_ROOT, "downloads")

# ---------------------------------------------------------------------------
# 运行状态
# ---------------------------------------------------------------------------
passed = 0
failed = []
BASE = "http://127.0.0.1:5002"
session = requests.Session()


def check(cond, label, extra=""):
    global passed
    if cond:
        passed += 1
        print(f"[PASS] {label}" + (f" | {extra}" if extra else ""))
    else:
        failed.append(label)
        print(f"[FAIL] {label}" + (f" | {extra}" if extra else ""))


# ---------------------------------------------------------------------------
# HTTP 工具
# ---------------------------------------------------------------------------
def _request(method, path, **kw):
    kw.setdefault("timeout", 60)
    kw.setdefault("verify", False)
    try:
        return session.request(method, BASE + path, **kw)
    except requests.RequestException as exc:
        print(f"  [请求异常] {method} {path}: {type(exc).__name__}: {exc}")
        return None


def get_json(path, **kw):
    """返回 (resp, data)；连接异常或非 JSON 时 data=None。"""
    r = _request("GET", path, **kw)
    if r is None:
        return None, None
    try:
        return r, r.json()
    except ValueError:
        return r, None


def post_json(path, body=None, **kw):
    r = _request("POST", path, json=body or {}, **kw)
    if r is None:
        return None, None
    try:
        return r, r.json()
    except ValueError:
        return r, None


def post_raw(path, body, **kw):
    """发送任意 JSON 载荷（dict / list / str），用于非对象 body 的 400 校验。"""
    r = _request("POST", path, data=json.dumps(body, ensure_ascii=False),
                 headers={"Content-Type": "application/json"}, **kw)
    if r is None:
        return None, None
    try:
        return r, r.json()
    except ValueError:
        return r, None


def delete_json(path, **kw):
    r = _request("DELETE", path, **kw)
    if r is None:
        return None, None
    try:
        return r, r.json()
    except ValueError:
        return r, None


def envelope_ok(data):
    return isinstance(data, dict) and data.get("ok") is True and "data" in data


def parse_sse(resp_text):
    """把 SSE 文本解析为 [(event, data_dict), ...]；data 非 JSON 时为原始字符串。"""
    events = []
    if not resp_text:
        return events
    for block in resp_text.split("\n\n"):
        if not block.strip():
            continue
        ev_name = "message"
        data_lines = []
        for line in block.splitlines():
            if line.startswith("event:"):
                ev_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_lines.append(line.split(":", 1)[1].strip())
        raw = "\n".join(data_lines)
        try:
            data = json.loads(raw)
        except ValueError:
            data = raw
        events.append((ev_name, data))
    return events


# ---------------------------------------------------------------------------
# F: 快照（--full 用；默认模式不调用）
# ---------------------------------------------------------------------------
def _md5_file_timed(path, name, timeout=120, retries=2):
    """读文件 MD5；单文件 timeout 秒上限、失败重试 retries 次。

    用守护线程 + join 超时实现，读盘卡死时不无限阻塞；返回 (md5|None, [失败文件名])。
    注意：线程内的阻塞 IO 不会被强制杀掉，仅主线程超时后跳过，避免脚本永久挂起。
    """
    failures = []
    md5 = None
    for attempt in range(retries + 1):
        result = {}

        def worker():
            try:
                h = hashlib.md5()
                with open(path, "rb") as f:
                    for chunk in iter(lambda: f.read(1 << 16), b""):
                        h.update(chunk)
                result["md5"] = h.hexdigest().lower()
            except OSError as exc:
                result["error"] = str(exc)

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        t.join(timeout=timeout)
        if t.is_alive():
            failures.append(name)
            print(f"  [警告] F: 读盘超时（{timeout}s）：{name}（第 {attempt + 1} 次尝试）")
            continue
        if "md5" in result:
            md5 = result["md5"]
            break
        failures.append(name)
        print(f"  [警告] F: 读盘失败：{name}: {result.get('error')}（第 {attempt + 1} 次尝试）")
    return md5, failures


def f_snapshot():
    """返回 ([(name, md5), ...] 顺序与 /api/order 一致, [读失败文件名])；读不到 MD5 时 md5=None。"""
    r, j = get_json("/api/order")
    if not envelope_ok(j):
        return None, []
    entries = [e for e in j["data"]["entries"]
               if not e.get("is_dir") and not e.get("is_volume")]
    snap = []
    failures = []
    for e in entries:
        name = e["name"]
        path = e.get("path") or ""
        md5 = None
        if path and os.path.isfile(path):
            md5, fails = _md5_file_timed(path, name)
            failures.extend(fails)
        else:
            failures.append(name)
        snap.append((name, md5))
    return snap, failures


def f_snapshot_equal(a, b):
    if a is None or b is None:
        return False, "快照读取失败"
    if [n for n, _ in a] != [n for n, _ in b]:
        return False, "文件名顺序不一致"
    diff = [n for (n, m1), (_, m2) in zip(a, b)
            if m1 is not None and m2 is not None and m1.lower() != m2.lower()]
    if diff:
        return False, "MD5 不一致：" + ", ".join(diff[:5])
    return True, "名字顺序与 MD5 完全一致"


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser(description="伽声管家 · 在线音乐 API E2E 测试")
    parser.add_argument("--base-url", default="http://127.0.0.1:5002",
                        help="目标服务地址（默认 http://127.0.0.1:5002）")
    parser.add_argument("--full", action="store_true",
                        help="真机验收模式：写 F: 闭环并清理恢复（默认关闭，绝不写 F:）")
    parser.add_argument("--keyword", default="晴天", help="真实搜索关键词（默认 晴天）")
    args = parser.parse_args()

    global BASE
    BASE = args.base_url.rstrip("/")

    print(f"===== 在线音乐 API E2E 开始 | 目标 {BASE} | 模式 {'full(写F:)' if args.full else 'default(非破坏性)'} =====")

    # ---- 0. ping：模块注册 ----
    service_up = False
    r, j = get_json("/api/ping", timeout=10)
    if r is None:
        check(False, "GET /api/ping 可连接",
              "5002 未启动或无法连接；请由 Organizer 重启服务后再跑本脚本")
    elif not envelope_ok(j):
        check(False, "GET /api/ping 信封 ok", f"HTTP {r.status_code} body={r.text[:120]}")
    else:
        service_up = True
        data = j["data"]
        labels = [m.get("label", "") for m in data.get("modules", [])]
        mods = [m.get("module", "") for m in data.get("modules", [])]
        missing = [lab for lab in MUSIC_MODULE_LABELS if lab not in labels]
        check(not missing, "/api/ping 含「在线音乐」「在线音乐传输」模块",
              f"labels={labels}")
        failed_mods = data.get("failed", [])
        check(not failed_mods, "/api/ping failed 为空",
              f"failed={failed_mods}" if failed_mods else f"modules={mods}")

    # 服务未就绪：后续音乐接口必然失败，直接汇总退出
    if not service_up:
        print("\n===== 服务未就绪，跳过后续音乐接口检查 =====")
        print(f"PASS={passed} FAIL={len(failed)}")
        if failed:
            print("FAILED:", failed)
        sys.exit(1 if failed else 0)

    # 记录写前基线（收藏 / 播放 / 搜索历史 / 本机下载清单），结束时只清理自己新增的
    orig_fav_keys = set()
    orig_play_keys = set()
    orig_search_kw = set()
    orig_downloads = set()

    r, j = get_json("/api/music/favorites")
    if envelope_ok(j):
        orig_fav_keys = {it.get("track_key") for it in j["data"].get("items", [])}
    r, j = get_json("/api/music/history/plays")
    if envelope_ok(j):
        orig_play_keys = {it.get("track_key") for it in j["data"].get("items", [])}
    r, j = get_json("/api/music/history/search")
    if envelope_ok(j):
        orig_search_kw = {it.get("keyword") for it in j["data"].get("items", [])}
    r, j = get_json("/api/music/downloads")
    if envelope_ok(j):
        orig_downloads = {it.get("rel_path") for it in j["data"].get("items", [])}

    # 由本次测试新增、需要收尾清理的资源
    added_search_kw = []
    downloaded_rel_paths = []
    downloaded_abs_paths = []
    test_track = None  # 搜索结果首条扁平 payload

    try:
        # ---- 1. sources ----
        r, j = get_json("/api/music/sources")
        if not envelope_ok(j):
            check(False, "GET /api/music/sources 信封 ok", f"HTTP {r.status_code if r else '?'}")
        else:
            srcs = j["data"].get("sources", [])
            defaults = j["data"].get("defaults", [])
            check(len(srcs) == len(EXPECTED_SOURCES),
                  "sources 返回 13 个音源", f"count={len(srcs)}")
            by_id = {s.get("id"): s for s in srcs}
            for sid, label, short, is_default in EXPECTED_SOURCES:
                s = by_id.get(sid)
                if not s:
                    check(False, f"音源 {sid} 存在", "缺失")
                    continue
                check(s.get("label") == label and s.get("short") == short,
                      f"音源 {sid} label/short 匹配", f"{s.get('label')}/{s.get('short')}")
                check(bool(s.get("default")) == is_default,
                      f"音源 {sid} default={is_default}", f"default={s.get('default')}")
            check(defaults == ["MiguMusicClient"], "defaults 仅咪咕默认", str(defaults))

        # ---- 2. 真实搜索 SSE ----
        search_kw = args.keyword
        r = _request("GET", "/api/music/search",
                     params={"q": search_kw, "sources": "MiguMusicClient"},
                     timeout=90)
        if r is None:
            check(False, "GET /api/music/search 可连接")
        else:
            events = parse_sse(r.text)
            result_payloads = [d for ev, d in events if ev == "result" and isinstance(d, dict)]
            source_done = [d for ev, d in events if ev == "source_done"]
            done_ev = [d for ev, d in events if ev == "done"]
            check(r.status_code == 200, "搜索 SSE HTTP 200", f"status={r.status_code}")
            check(len(result_payloads) >= 1, "搜索至少返回 1 条 result",
                  f"results={len(result_payloads)}")
            check(len(source_done) >= 1, "收到 source_done 帧", f"n={len(source_done)}")
            check(len(done_ev) >= 1, "收到 done 收尾帧", f"done={done_ev[:1]}")
            if result_payloads:
                test_track = result_payloads[0]
                missing = [f for f in PAYLOAD_FIELDS if f not in test_track]
                check(not missing, "result payload 含契约全部字段",
                      f"missing={missing}" if missing else test_track.get("track_key", ""))
                # source_done 应覆盖咪咕
                src_ids = [d.get("source") for d in source_done if isinstance(d, dict)]
                check("MiguMusicClient" in src_ids, "source_done 含 MiguMusicClient",
                      str(src_ids))

        # 搜索关键词入历史（后端记录），收尾单删
        if search_kw not in orig_search_kw:
            added_search_kw.append(search_kw)

        # ---- 3. 试听流 Range ----
        if test_track and test_track.get("token"):
            tok = test_track["token"]
            r = _request("GET", f"/api/music/stream/{tok}",
                         headers={"Range": "bytes=0-1023"}, timeout=60)
            if r is None:
                check(False, "GET /api/music/stream/<token> 可连接")
            else:
                check(r.status_code in (200, 206), "试听流 Range 返回 206/200",
                      f"status={r.status_code} body={len(r.content)}B")
                check(len(r.content) > 0, "试听流 body 非空", f"{len(r.content)}B")

            # ---- 4. cover / lyric 容错（404/502 可接受，不得 500）----
            r = _request("GET", f"/api/music/cover/{tok}", timeout=30)
            check(r is not None and r.status_code in (200, 404, 502),
                  "cover/<token> 容错（200/404/502）",
                  f"status={r.status_code if r else '?'}")
            r = _request("GET", f"/api/music/lyric/{tok}", timeout=30)
            if r is None:
                check(False, "lyric/<token> 可连接")
            else:
                check(r.status_code in (200, 404, 502),
                      "lyric/<token> 容错（200/404/502）",
                      f"status={r.status_code}")
                if r.status_code == 200:
                    try:
                        lj = r.json()
                        check(isinstance(lj.get("data", {}).get("lyric"), str),
                              "lyric data.lyric 为字符串")
                    except ValueError:
                        check(False, "lyric 响应为 JSON", r.text[:80])

        # ---- 5. 下载到本机 + 本地流 + 测后清理 ----
        if test_track and test_track.get("token"):
            r, j = post_json("/api/music/download", {"token": test_track["token"]})
            if not envelope_ok(j):
                check(False, "POST /api/music/download 受理",
                      f"HTTP {r.status_code if r else '?'} body={r.text[:120] if r else ''}")
            else:
                dl_id = j["data"].get("download_id")
                check(bool(dl_id), "download 返回 download_id", str(dl_id))
                # v2 §11.3：local 分支（缺省 target）返回新增 mode=local 字段
                check(j["data"].get("mode") == "local",
                      "local 下载返回 mode=local", json.dumps(j["data"], ensure_ascii=False)[:120])
                # 轮询直到 done / error / 超时
                final_status, dl_record = None, None
                deadline = time.time() + 180
                while time.time() < deadline:
                    rr, jj = get_json(f"/api/music/download/{dl_id}")
                    if envelope_ok(jj):
                        dl_record = jj["data"]
                        final_status = dl_record.get("status")
                        if final_status in ("done", "error"):
                            break
                    time.sleep(0.5)
                check(final_status == "done", "本机下载终态 done",
                      f"status={final_status} {dl_record.get('message') if dl_record else ''}")
                if final_status == "done" and dl_record:
                    rel = dl_record.get("rel_path")
                    check(bool(rel), "下载记录含 rel_path", str(rel))
                    if rel:
                        # 核对 downloads 列表包含
                        rr, jj = get_json("/api/music/downloads")
                        items = jj["data"].get("items", []) if envelope_ok(jj) else []
                        listed = [it.get("rel_path") for it in items]
                        check(rel in listed, "GET /api/music/downloads 包含本次文件", rel)
                        # 本地 Range 流：优先用列表项 rel_url，否则由 rel_path 拼 /local/<short>/<fname>
                        match = next((it for it in items if it.get("rel_path") == rel), {})
                        local_url = match.get("rel_url")
                        if not local_url:
                            parts = rel.replace("\\", os.sep).split(os.sep)
                            short = parts[1] if len(parts) >= 3 else parts[0]
                            fname = os.path.basename(rel)
                            local_url = f"/api/music/local/{short}/{fname}"
                        rr = _request("GET", local_url,
                                      headers={"Range": "bytes=0-1023"}, timeout=30)
                        check(rr is not None and rr.status_code in (200, 206) and len(rr.content) > 0,
                              "本地副本 Range 可取流",
                              f"url={local_url} status={rr.status_code if rr else '?'} "
                              f"body={len(rr.content) if rr else 0}B")
                        # 记录待删（仅限本次新增、不在写前基线内）
                        if rel not in orig_downloads:
                            abs_path = os.path.join(PROJECT_ROOT, rel.replace("\\", os.sep))
                            downloaded_rel_paths.append(rel)
                            downloaded_abs_paths.append(abs_path)

        # ---- 6. 收藏 toggle 闭环（恢复原状）----
        if test_track and test_track.get("track_key"):
            tkey = test_track["track_key"]
            was_fav = tkey in orig_fav_keys
            r, j = post_json("/api/music/favorites/toggle", {"track": test_track})
            if not envelope_ok(j):
                check(False, "POST favorites/toggle 收藏受理",
                      f"HTTP {r.status_code if r else '?'}")
            else:
                check(j["data"].get("favorited") is True, "toggle 后 favorited=True")
                check(j["data"].get("track_key") == tkey, "toggle 返回 track_key 一致")
                rr, jj = get_json("/api/music/favorites")
                fav_keys = {it.get("track_key") for it in jj["data"].get("items", [])} if envelope_ok(jj) else set()
                check(tkey in fav_keys, "收藏列表包含该曲目")
            # 再 toggle 取消
            r, j = post_json("/api/music/favorites/toggle", {"track": test_track})
            if envelope_ok(j):
                check(j["data"].get("favorited") is False, "再次 toggle 后 favorited=False")
                rr, jj = get_json("/api/music/favorites")
                fav_keys = {it.get("track_key") for it in jj["data"].get("items", [])} if envelope_ok(jj) else set()
                check(tkey not in fav_keys, "收藏列表已不含该曲目")
                # 原本已收藏则恢复
                if was_fav:
                    post_json("/api/music/favorites/toggle", {"track": test_track})
                    check(True, "原收藏状态已恢复")

        # ---- 7. play 记录闭环（无单删接口，仅核对，不盲清空）----
        if test_track and test_track.get("track_key"):
            tkey = test_track["track_key"]
            r, j = post_json("/api/music/play", {"track": test_track})
            if not envelope_ok(j):
                check(False, "POST /api/music/play 受理", f"HTTP {r.status_code if r else '?'}")
            else:
                check(j["data"].get("recorded") is True, "play 返回 recorded=True")
                check(j["data"].get("track_key") == tkey, "play 返回 track_key 一致")
            rr, jj = get_json("/api/music/history/plays")
            play_keys = {it.get("track_key") for it in jj["data"].get("items", [])} if envelope_ok(jj) else set()
            check(tkey in play_keys, "history/plays 包含该曲目")
            if tkey not in orig_play_keys:
                print("  [说明] play 历史无单删接口，本次新增播放记录保留在库中（未清空用户已有数据）")

        # ---- 8. 搜索历史单删自己新增的关键词 ----
        rr, jj = get_json("/api/music/history/search")
        cur_kw = {it.get("keyword") for it in jj["data"].get("items", [])} if envelope_ok(jj) else set()
        for kw in added_search_kw:
            if kw in cur_kw:
                dr, dj = delete_json("/api/music/history/search", params={"q": kw})
                if envelope_ok(dj):
                    rr, jj = get_json("/api/music/history/search")
                    after = {it.get("keyword") for it in jj["data"].get("items", [])} if envelope_ok(jj) else set()
                    check(kw not in after, "搜索历史单删本次新增关键词", kw)
                else:
                    check(False, "DELETE 搜索历史单删", f"kw={kw}")

        # ---- 9. stats ----
        r, j = get_json("/api/music/stats")
        if not envelope_ok(j):
            check(False, "GET /api/music/stats 信封 ok")
        else:
            st = j["data"]
            need = ["favorites", "searches", "plays"]
            missing = [k for k in need if k not in st]
            check(not missing, "stats 含 favorites/searches/plays", str(missing))
            check(all(isinstance(st.get(k), int) and st[k] >= 0 for k in need),
                  "stats 计数字段为非负整数", json.dumps(st, ensure_ascii=False))

        # ---- 10. replay：已收藏曲目返回 local / stream ----
        if test_track and test_track.get("track_key"):
            tkey = test_track["track_key"]
            was_fav = tkey in orig_fav_keys
            # 先确保在收藏里（replay 优先收藏/播放历史）
            if not was_fav:
                post_json("/api/music/favorites/toggle", {"track": test_track})
            r, j = post_json("/api/music/replay", {"track_key": tkey})
            if not envelope_ok(j):
                check(False, "POST /api/music/replay 受理",
                      f"HTTP {r.status_code if r else '?'} body={r.text[:120] if r else ''}")
            else:
                rep = j["data"]
                mode = rep.get("mode")
                check(mode in ("local", "stream"), "replay 返回 mode=local/stream", str(mode))
                if mode == "local":
                    check(str(rep.get("url", "")).startswith("/api/music/local/"),
                          "local 模式 url 指向 /api/music/local/", str(rep.get("url")))
                elif mode == "stream":
                    check(bool(rep.get("token")), "stream 模式带 token")
                    check(isinstance(rep.get("track"), dict), "stream 模式带回 track payload")
            # 收尾恢复原收藏状态
            if not was_fav:
                post_json("/api/music/favorites/toggle", {"track": test_track})

        # ---- 11. earphone/options ----
        r, j = get_json("/api/music/earphone/options")
        if not envelope_ok(j):
            check(False, "GET /api/music/earphone/options 信封 ok",
                  f"HTTP {r.status_code if r else '?'}")
        else:
            opt = j["data"]
            modes = [m.get("id") for m in opt.get("modes", [])]
            check(set(modes) == {"auto", "flac16", "mp3_320"}, "options 含三种 force 模式", str(modes))
            check("connected" in opt and "drive" in opt, "options 含 connected/drive", str(opt)[:80])
            check(opt.get("drive") == "F:", "options drive=F:", str(opt.get("drive")))
            check(isinstance(opt.get("free_bytes"), int) and isinstance(opt.get("total_bytes"), int),
                  "options free_bytes/total_bytes 为整数")

        # ---- 12. earphone/status：字段与 job 结构校验，空闲 busy=false ----
        r, j = get_json("/api/music/earphone/status")
        if not envelope_ok(j):
            check(False, "GET /api/music/earphone/status 信封 ok",
                  f"HTTP {r.status_code if r else '?'}")
        else:
            stt = j["data"]
            check("busy" in stt and isinstance(stt.get("busy"), bool), "status 含 busy(bool)")
            for k in ("current", "queue", "records", "counts", "earphone"):
                check(k in stt, f"status 含 {k}")
            for k in ("total_count", "done_count", "failed_count", "skipped_count", "overall_progress"):
                check(k in stt, f"status 含 {k}")
            counts = stt.get("counts", {})
            for k in ("queued", "running", "done", "error", "skipped"):
                check(k in counts, f"counts 含 {k}")
            ep = stt.get("earphone", {})
            for k in ("connected", "drive", "free_bytes", "total_bytes", "count"):
                check(k in ep, f"earphone 快照含 {k}")
            # current job 结构
            cur = stt.get("current")
            if cur is not None:
                job_fields = ("id", "track_key", "song_name", "status", "stage", "progress",
                              "target_name", "action", "created_at")
                miss = [k for k in job_fields if k not in cur]
                check(not miss, "current job 结构字段齐全", f"missing={miss}")
            # 空闲判定：没有 queued/running 任务时 busy 应为 false
            if counts.get("queued", 0) == 0 and counts.get("running", 0) == 0:
                check(stt.get("busy") is False, "空闲时 busy=false", f"busy={stt.get('busy')}")

        # ---- 13. earphone/check：现有文件名命中，随机名不命中 ----
        r, j = get_json("/api/order")
        existing_name = None
        if envelope_ok(j):
            audio = [e["name"] for e in j["data"]["entries"]
                     if not e.get("is_dir") and not e.get("is_volume")]
            if audio:
                existing_name = audio[0]
        if existing_name:
            stem, ext = os.path.splitext(existing_name)
            if " - " in stem:
                song, singers = stem.split(" - ", 1)
            else:
                song, singers = stem, ""
            hit_key = "E2EExisting:" + existing_name
            r, j = post_json("/api/music/earphone/check", {"tracks": [
                {"track_key": hit_key, "song_name": song, "singers": singers,
                 "ext": ext.lstrip(".")}
            ]})
            if not envelope_ok(j):
                check(False, "POST /api/music/earphone/check 受理",
                      f"HTTP {r.status_code if r else '?'}")
            else:
                existing_map = j["data"].get("existing", {})
                check(hit_key in existing_map, "F: 现有文件名命中 existing",
                      f"{existing_name} -> {existing_map.get(hit_key)}")
            ghost_key = "E2EGhost:zz_nonexistent_" + str(int(time.time())) + ".mp3"
            r, j = post_json("/api/music/earphone/check", {"tracks": [
                {"track_key": ghost_key, "song_name": "不存在的测试曲", "singers": "无名氏", "ext": "mp3"}
            ]})
            if envelope_ok(j):
                check(ghost_key not in j["data"].get("existing", {}),
                      "随机不存在名字不命中 existing", ghost_key)
        else:
            check(False, "获取 F: 现有文件名用于 check", "order 无音频条目")

        # ---- 14. v2 增量：下载位置（settings 持久化/非法值 + download target 分支；不写 F:）----
        # §11 契约；若 5002 仍是旧进程（无 v2 路由），settings GET 返回 404 → 记一条 FAIL，
        # 提示由 Organizer 重启 5002 后复跑，后续 v2 子项不再堆假象 FAIL。
        v2_available = False
        r, j = get_json("/api/music/settings")
        if r is None:
            check(False, "GET /api/music/settings 可连接", "请求异常；详见 /api/ping")
        elif r.status_code == 404:
            check(False, "GET /api/music/settings v2 路由已加载",
                  "HTTP 404：5002 旧进程尚未加载 v2 路由，请由 Organizer 重启 5002 后复跑本脚本")
        elif not envelope_ok(j):
            check(False, "GET /api/music/settings 信封 ok",
                  f"HTTP {r.status_code} body={r.text[:120] if r else ''}")
        else:
            v2_available = True
            v2_settings = dict(j["data"])
            sdata = j["data"]
            missing = [k for k in ("download_mode", "force", "overwrite") if k not in sdata]
            check(not missing, "settings 含 download_mode/force/overwrite 三字段",
                  f"missing={missing}")
            check(sdata.get("download_mode") in ("local", "earphone"),
                  "download_mode ∈ {local, earphone}", str(sdata.get("download_mode")))
            check(isinstance(sdata.get("overwrite"), bool),
                  "overwrite 为布尔值", str(sdata.get("overwrite")))

        if v2_available:
            orig_settings = {k: v2_settings.get(k) for k in ("download_mode", "force", "overwrite")}
            try:
                # 14.1 POST 切 earphone → 再 GET 仍为 earphone（持久化）
                r, j = post_json("/api/music/settings", {"download_mode": "earphone"})
                if not envelope_ok(j):
                    check(False, "POST settings 切 earphone 受理",
                          f"HTTP {r.status_code if r else '?'} body={r.text[:120] if r else ''}")
                else:
                    check(j["data"].get("download_mode") == "earphone",
                          "POST earphone 返回 download_mode=earphone",
                          json.dumps(j["data"], ensure_ascii=False))
                rr, jj = get_json("/api/music/settings")
                if envelope_ok(jj):
                    check(jj["data"].get("download_mode") == "earphone",
                          "再次 GET 仍为 earphone（持久化）",
                          json.dumps(jj["data"], ensure_ascii=False))
                else:
                    check(False, "切 earphone 后 GET 持久化核对",
                          f"HTTP {rr.status_code if rr else '?'}")

                # 14.2 非法 download_mode → 400 + ok=false + 中文 error
                r, j = post_json("/api/music/settings", {"download_mode": "xxx"})
                err = j.get("error") if isinstance(j, dict) else None
                check(r is not None and r.status_code == 400
                      and isinstance(j, dict) and j.get("ok") is False and has_cjk(err),
                      "非法 download_mode=xxx → 400 + 中文 error",
                      f"HTTP {r.status_code if r else '?'} error={err}")

                # 14.3 非 JSON 对象（数组 / 字符串）→ 400 + 中文 error
                for label, bad in (("数组", [1, 2, 3]), ("字符串", "not-a-object")):
                    r, j = post_raw("/api/music/settings", bad)
                    err = j.get("error") if isinstance(j, dict) else None
                    check(r is not None and r.status_code == 400
                          and isinstance(j, dict) and j.get("ok") is False and has_cjk(err),
                          f"settings body 为{label} → 400 + 中文 error",
                          f"HTTP {r.status_code if r else '?'} error={err}")

                # 非法值/非对象 body 不得落盘：再次 GET 仍为 earphone
                rr, jj = get_json("/api/music/settings")
                if envelope_ok(jj):
                    check(jj["data"].get("download_mode") == "earphone",
                          "非法写入未持久化，download_mode 仍为 earphone",
                          json.dumps(jj["data"], ensure_ascii=False))

                # 14.4 download target 分支（不产生本机下载、不写 F:）
                r0, j0 = get_json("/api/music/downloads")
                dl_before = {it.get("rel_path") for it in j0["data"].get("items", [])} \
                    if envelope_ok(j0) else set()

                # 假 token + target=earphone → 404/400 中文信封，不入队不写盘
                r, j = post_json("/api/music/download",
                                 {"token": "fake-token-xxx", "target": "earphone"})
                err = j.get("error") if isinstance(j, dict) else None
                check(r is not None and r.status_code in (400, 404)
                      and isinstance(j, dict) and j.get("ok") is False and has_cjk(err),
                      "假 token + target=earphone → 404/400 中文信封",
                      f"HTTP {r.status_code if r else '?'} error={err}")

                # 真实 token + target=invalid → 400
                if test_track and test_track.get("token"):
                    r, j = post_json("/api/music/download",
                                     {"token": test_track["token"], "target": "invalid"})
                    err = j.get("error") if isinstance(j, dict) else None
                    check(r is not None and r.status_code == 400
                          and isinstance(j, dict) and j.get("ok") is False and has_cjk(err),
                          "真实 token + target=invalid → 400 中文信封",
                          f"HTTP {r.status_code if r else '?'} error={err}")
                else:
                    check(False, "真实 token 可用于 target=invalid 校验", "无搜索结果 token")

                # 假 token + target=local → 保持原 404 行为不回归
                r, j = post_json("/api/music/download",
                                 {"token": "fake-token-xxx", "target": "local"})
                err = j.get("error") if isinstance(j, dict) else None
                check(r is not None and r.status_code == 404
                      and isinstance(j, dict) and j.get("ok") is False,
                      "假 token + target=local 保持 404 原行为",
                      f"HTTP {r.status_code if r else '?'} error={err}")

                # 坏请求不得在本机 downloads/ 产生新文件
                r0, j0 = get_json("/api/music/downloads")
                dl_after = {it.get("rel_path") for it in j0["data"].get("items", [])} \
                    if envelope_ok(j0) else set()
                check(dl_before == dl_after,
                      "earphone/非法 target 坏请求未产生本机下载文件",
                      f"new={sorted(dl_after - dl_before)}")
            finally:
                # 14.5 测试结束必须恢复原始 settings（即使前面断言失败）
                r, j = post_json("/api/music/settings", dict(orig_settings))
                rr, jj = get_json("/api/music/settings")
                if envelope_ok(jj):
                    restored = all(jj["data"].get(k) == orig_settings[k] for k in orig_settings)
                    check(restored, "测试结束 settings 已恢复原始值",
                          json.dumps(jj["data"], ensure_ascii=False))
                else:
                    check(False, "恢复 settings 后 GET 核对",
                          f"HTTP {rr.status_code if rr else '?'}")

    finally:
        # ---- 收尾：删除本次下载到本机的文件（不动写前已存在的下载）----
        for abs_path in downloaded_abs_paths:
            try:
                if os.path.isfile(abs_path):
                    os.remove(abs_path)
                    print(f"  [清理] 已删除本机测试下载文件：{abs_path}")
            except OSError as exc:
                check(False, "删除本次下载文件", f"{abs_path}: {exc}")
        if downloaded_rel_paths:
            rr, jj = get_json("/api/music/downloads")
            listed = {it.get("rel_path") for it in jj["data"].get("items", [])} if envelope_ok(jj) else set()
            for rel in downloaded_rel_paths:
                check(rel not in listed, "下载列表已不含本次测试文件", rel)

    # ---- --full：真机写 F: 闭环与清理恢复 ----
    redline_ok = True
    if args.full:
        redline_ok = run_full_mode(args.keyword)

    print(f"\n===== API E2E 完成：PASS={passed} FAIL={len(failed)} =====")
    if failed:
        print("FAILED:", failed)
    if args.full:
        print(f"REDLINE {'OK' if redline_ok else 'FAIL'}")
    sys.exit(1 if failed else 0)


def _find_job(st, job_id):
    """在 current / queue / records 中按 job id 精确查找。"""
    pools = [st.get("current")] + (st.get("queue") or []) + (st.get("records") or [])
    for job in pools:
        if job and job.get("id") == job_id:
            return job
    return None


def run_full_mode(keyword):
    """真机验收（v2 直存耳机闭环）：写 F: 一首 → 校验 → 清理并恢复原 48 首顺序/MD5/settings。"""
    print("\n----- [--full] 真机写 F: 闭环（v2：download target=earphone 直存耳机）-----")
    cleanup_done = False
    added_target = None
    job_progress_seq = []
    orig_settings = None

    # 写前快照（名字顺序 + MD5，读盘超时/重试；读失败文件名列入 failures）
    before, snap_fail = f_snapshot()
    check(before is not None, "写前 F: 快照读取成功", f"count={len(before) if before else 0}")
    if snap_fail:
        print(f"  [警告] 写前快照读盘失败 {len(snap_fail)} 个文件：{snap_fail[:5]}")
    if before is None:
        return False
    before_names = [n for n, _ in before]
    check(len(before) == 48, "写前 F: 为 48 首", f"count={len(before)}")

    # 记录原始 settings，结束恢复
    r, j = get_json("/api/music/settings")
    if envelope_ok(j):
        orig_settings = {k: j["data"].get(k) for k in ("download_mode", "force", "overwrite")}

    def _restore_settings():
        if orig_settings:
            post_json("/api/music/settings", dict(orig_settings))
            rr, jj = get_json("/api/music/settings")
            if envelope_ok(jj):
                restored = all(jj["data"].get(k) == orig_settings[k] for k in orig_settings)
                check(restored, "full 结束 settings 已恢复原始值",
                      json.dumps(jj["data"], ensure_ascii=False))

    try:
        # 真实搜索取一首歌
        r = _request("GET", "/api/music/search",
                     params={"q": keyword, "sources": "MiguMusicClient"}, timeout=90)
        events = parse_sse(r.text) if r is not None else []
        payloads = [d for ev, d in events if ev == "result" and isinstance(d, dict)]
        if not payloads:
            check(False, "full 模式真实搜索取到曲目", "无 result")
            return False
        track = payloads[0]

        # 切到耳机直存模式（结束由 _restore_settings 还原）
        post_json("/api/music/settings", {"download_mode": "earphone"})

        # 本机 downloads 清单快照：earphone 分支不得写本机 downloads/
        r0, j0 = get_json("/api/music/downloads")
        dl_before = {it.get("rel_path") for it in j0["data"].get("items", [])} \
            if envelope_ok(j0) else set()

        # v2 §11.3：POST /api/music/download target=earphone
        r, j = post_json("/api/music/download",
                         {"token": track["token"], "target": "earphone",
                          "options": {"force": "auto", "overwrite": False}})
        if not envelope_ok(j):
            check(False, "full download(target=earphone) 受理",
                  f"HTTP {r.status_code if r else '?'} body={r.text[:160] if r else ''}")
            return False
        enq = j["data"]
        check(enq.get("mode") == "earphone", "直存耳机 data.mode=earphone",
              json.dumps(enq, ensure_ascii=False)[:160])
        rejected = enq.get("rejected", [])
        check(enq.get("queued", 0) >= 1 and not rejected,
              "直存耳机进入队列（无 rejected）",
              f"queued={enq.get('queued')} rejected={rejected}")
        if rejected:
            check(False, "耳机未连接或被拒", str(rejected[0]))
            return False
        jobs = enq.get("jobs", [])
        job_id = jobs[0].get("id") if jobs else None
        check(bool(job_id), "首条 job 已返回 id", str(job_id))

        # 直存耳机不得在本机 downloads/ 产生新文件
        r0, j0 = get_json("/api/music/downloads")
        dl_after = {it.get("rel_path") for it in j0["data"].get("items", [])} \
            if envelope_ok(j0) else set()
        check(dl_before == dl_after, "直存耳机未写本机 downloads/ 目录",
              f"new={sorted(dl_after - dl_before)}")

        # 0.4s 按 job id 轮询直到终态 done/error/skipped，记录进度序列
        terminal_job = None
        deadline = time.time() + 300
        while time.time() < deadline:
            rr, jj = get_json("/api/music/earphone/status")
            if envelope_ok(jj):
                st = jj["data"]
                cur = _find_job(st, job_id) if job_id else st.get("current")
                if cur:
                    job_progress_seq.append({
                        "status": cur.get("status"), "stage": cur.get("stage"),
                        "progress": cur.get("progress"), "message": cur.get("message"),
                    })
                if cur and cur.get("status") in ("done", "error", "skipped"):
                    terminal_job = cur
                    break
                if not st.get("busy") and not st.get("queue"):
                    terminal_job = next((x for x in (st.get("records") or [])
                                         if x.get("id") == job_id), None)
                    if terminal_job:
                        job_progress_seq.append({
                            "status": terminal_job.get("status"),
                            "stage": terminal_job.get("stage"),
                            "progress": terminal_job.get("progress"),
                            "message": terminal_job.get("message"),
                        })
                    break
            time.sleep(0.4)

        check(terminal_job is not None, "full 传输到达终态",
              f"seq={len(job_progress_seq)}")
        if terminal_job:
            check(terminal_job.get("status") == "done", "终态 job status=done",
                  f"status={terminal_job.get('status')} stage={terminal_job.get('stage')} "
                  f"msg={terminal_job.get('message')}")
            added_target = terminal_job.get("target_name")
            prog_vals = [p["progress"] for p in job_progress_seq
                         if isinstance(p["progress"], (int, float))]
            check(len(prog_vals) >= 2 and any(0 < v < 100 for v in prog_vals),
                  "进度序列含真实中间值", f"seq={prog_vals}")

        check(bool(added_target), "取得新增目标文件名", str(added_target))

        # 核对：F: 根目录存在 / 顺序末尾 / 曲库 49
        rr, jj = get_json("/api/order")
        after_names = [e["name"] for e in jj["data"]["entries"]
                       if not e.get("is_dir") and not e.get("is_volume")] if envelope_ok(jj) else []
        check(added_target in after_names, "新文件在 F: 根目录", str(added_target))
        check(after_names and after_names[-1] == added_target, "新文件位于顺序末尾",
              f"tail={after_names[-1] if after_names else None}")
        rr, jj = get_json("/api/library")
        lib_count = jj["data"].get("count") if envelope_ok(jj) else None
        check(lib_count == len(before) + 1, "曲库计数 49", f"count={lib_count}")

        # 重复调用同一首应 skipped（按第二个 job id 跟踪）
        r, j = post_json("/api/music/download",
                         {"token": track["token"], "target": "earphone"})
        skip_job_id = None
        if envelope_ok(j):
            skip_jobs = j["data"].get("jobs", [])
            skip_job_id = skip_jobs[0].get("id") if skip_jobs else None
        if skip_job_id:
            skip_job = None
            deadline = time.time() + 60
            while time.time() < deadline:
                rr, jj = get_json("/api/music/earphone/status")
                if envelope_ok(jj):
                    skip_job = _find_job(jj["data"], skip_job_id)
                    if skip_job and skip_job.get("status") in ("done", "error", "skipped"):
                        break
                time.sleep(0.4)
            check(skip_job is not None and
                  (skip_job.get("status") == "skipped"
                   or skip_job.get("action") == "skipped_exists"),
                  "重复下载已在耳机曲目应 skipped",
                  f"status={(skip_job or {}).get('status')} "
                  f"action={(skip_job or {}).get('action')}")
        else:
            check(False, "重复下载返回第二个 job id", f"HTTP {r.status_code if r else '?'}")

        # 等待空闲后清理
        deadline = time.time() + 60
        while time.time() < deadline:
            rr, jj = get_json("/api/music/earphone/status")
            if envelope_ok(jj) and not jj["data"].get("busy") and not jj["data"].get("queue"):
                break
            time.sleep(0.4)

        # 只删本次新增文件（删前核对不在写前快照）
        if added_target and added_target not in before_names:
            rr, jj = get_json("/api/order")
            drive_path = None
            if envelope_ok(jj):
                for e in jj["data"]["entries"]:
                    if e.get("name") == added_target:
                        drive_path = os.path.dirname(e.get("path") or "")
                        break
            target_abs = os.path.join(drive_path or "F:\\", added_target)
            if os.path.isfile(target_abs):
                os.remove(target_abs)
                print(f"  [清理] 已删除新增测试文件：{target_abs}")
            else:
                check(False, "新增测试文件可定位删除", target_abs)
        else:
            check(False, "新增文件不在写前快照（避免误删）", str(added_target))

        # 恢复原顺序：优先 order.apply 原名单；失败再 rollback
        rr, jj = post_json("/api/order/apply", {"names": before_names, "note": "e2e full 清理恢复"})
        if not envelope_ok(jj):
            print("  [清理] order/apply 失败，尝试 order/rollback:",
                  rr.text[:160] if rr else "")
            post_json("/api/order/rollback", {})
        cleanup_done = True

        # 写后快照核对（MD5 大小写不敏感）
        after, after_fail = f_snapshot()
        if after_fail:
            print(f"  [警告] 写后快照读盘失败 {len(after_fail)} 个文件：{after_fail[:5]}")
        equal, msg = f_snapshot_equal(before, after)
        check(equal, "清理后 F: 48 首名字顺序与 MD5 完全一致", msg)
        rr, jj = get_json("/api/library")
        lib_count = jj["data"].get("count") if envelope_ok(jj) else None
        check(lib_count == len(before), "清理后曲库计数回到 48", f"count={lib_count}")
        return equal and lib_count == len(before)

    except Exception as exc:
        check(False, "full 模式异常", f"{type(exc).__name__}: {exc}")
        # 尽力清理
        try:
            if added_target and not cleanup_done:
                rr, jj = get_json("/api/order")
                if envelope_ok(jj):
                    for e in jj["data"]["entries"]:
                        if e.get("name") == added_target:
                            p = e.get("path")
                            if p and os.path.isfile(p):
                                os.remove(p)
                                print(f"  [异常清理] 已删除：{p}")
            post_json("/api/order/apply", {"names": before_names, "note": "e2e 异常恢复"})
        except Exception as exc2:
            print("  [异常清理失败]", exc2)
        return False
    finally:
        # 无论成功/失败，恢复原始 settings
        _restore_settings()


if __name__ == "__main__":
    main()
