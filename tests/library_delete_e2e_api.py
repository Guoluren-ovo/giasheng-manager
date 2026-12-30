# -*- coding: utf-8 -*-
"""伽声管家 · v3 曲库「删除耳机 U 盘歌曲」API E2E 测试脚本（非破坏性）。

契约：docs/音乐功能约定.md §15（15.1 后端接口 / 15.3 C1 API E2E）。

红线（本脚本严格遵守）：
  * 绝不传真实存在的歌曲名（含用户已下载的《芒种》等）；只使用 `__gs_ghost_*` 幽灵名；
  * 绝不删除任何真实文件；所有写入路径均为请求级 400 拒绝或「文件不存在」逐首失败；
  * 不重启/不杀 5002；不碰 5000 项目；除本脚本外不改动任何项目文件。

校验内容（对运行中的 5002，默认 http://127.0.0.1:5002，可 --base-url）：
  1. GET /api/ping：ok，模块 5 个且含「曲库 / 导入 / 备份」，failed 为空。
  2. 动态基线：GET /api/library 的 count 与名字集合、GET /api/order 条目名列表
     （不硬编码 48/49；测试前后均与该动态基线比较一致）。
  3. 安全拒绝分支（均 400 + ok:false + 非空中文 error，且随后 library count 不变）：
     空数组 / names 为字符串 / 含非字符串元素 / 目录穿越 / 子目录 / 盘符 F: / 盘符 C: /
     超 100 首 / 空 body。
  4. 幽灵文件不存在：POST 幽灵名 → 200、ok:true、deleted_count=0、failed_count=1、
     failed[0].name 一致、error 为中文；remaining 与基线一致。
  5. 批量混合（2 个幽灵名）→ deleted_count=0、failed_count=2；
     合法幽灵名 + `../evil.mp3` → 400（整体拒绝）。
  6. 收尾：library count/名字集合与基线一致；order 条目与基线完全一致；
     /api/music/settings 的 download_mode 前后不变（不要求 local；路由缺失则跳过）。

说明：若 `/api/library/delete` 返回 404/405，说明 5002 尚未重启加载 v3 路由，
本脚本记一条 FAIL 并打印提示，由 Organizer 重启后复跑。

用法：
  python tests/library_delete_e2e_api.py [--base-url http://127.0.0.1:5002]
退出码：FAIL>0 → 1，否则 0。
仅依赖 requests 与 Python 标准库。
"""
import argparse
import json
import re
import sys
import time

import requests
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ---------------------------------------------------------------------------
# 运行状态
# ---------------------------------------------------------------------------
BASE = "http://127.0.0.1:5002"
session = requests.Session()

passed = 0
failed = []

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

# ping 应包含的模块标签（共 5 个；v3 重点核对曲库模块在列）
EXPECTED_PING_LABELS = [
    "设备 / 播放顺序",
    "曲库 / 导入 / 备份",
    "音频输出 / 按键",
    "在线音乐",
    "在线音乐传输",
]


def check(cond, label, extra=""):
    global passed
    if cond:
        passed += 1
        print(f"[PASS] {label}" + (f" | {extra}" if extra else ""))
    else:
        failed.append(label)
        print(f"[FAIL] {label}" + (f" | {extra}" if extra else ""))


def has_cjk(s):
    """错误信息须为非空中文（含 CJK 字符）。"""
    return isinstance(s, str) and bool(_CJK_RE.search(s))


# ---------------------------------------------------------------------------
# HTTP 工具
# ---------------------------------------------------------------------------
def _request(method, path, **kw):
    kw.setdefault("timeout", 30)
    kw.setdefault("verify", False)
    try:
        return session.request(method, BASE + path, **kw)
    except requests.RequestException as exc:
        print(f"  [请求异常] {method} {path}: {type(exc).__name__}: {exc}")
        return None


def get_json(path, **kw):
    """返回 (resp, envelope_data)；连接异常或非 JSON 时 data=None。"""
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


def envelope_ok(data):
    return isinstance(data, dict) and data.get("ok") is True and "data" in data


# ---------------------------------------------------------------------------
# 基线读取（动态，不硬编码曲目数量）
# ---------------------------------------------------------------------------
def read_library():
    """返回 {"count": int|None, "names": set[str]}；不可读返回 None。"""
    r, j = get_json("/api/library")
    if not envelope_ok(j):
        return None
    items = j["data"].get("items", [])
    names = {str(it.get("name")) for it in items if it.get("name") is not None}
    return {"count": j["data"].get("count"), "names": names}


def read_order_names():
    """返回 order 条目音频文件名列表（顺序敏感）；不可读返回 None。"""
    r, j = get_json("/api/order")
    if not envelope_ok(j):
        return None
    return [e["name"] for e in j["data"]["entries"]
            if not e.get("is_dir") and not e.get("is_volume")]


def read_settings_mode():
    """返回 settings.download_mode；路由缺失/异常返回 None（不判 FAIL）。"""
    r, j = get_json("/api/music/settings")
    if envelope_ok(j):
        return j["data"].get("download_mode")
    return None


def main():
    parser = argparse.ArgumentParser(description="伽声管家 v3 曲库删除 API E2E（非破坏性）")
    parser.add_argument("--base-url", default="http://127.0.0.1:5002",
                        help="目标服务地址（默认 http://127.0.0.1:5002）")
    args = parser.parse_args()

    global BASE
    BASE = args.base_url.rstrip("/")

    print(f"===== v3 曲库删除 API E2E 开始 | 目标 {BASE} | 非破坏性（绝不删真实文件） =====")

    # ---- 1. ping：模块注册 ----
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
        check(len(labels) == 5, "ping 模块共 5 个", f"labels={labels}")
        missing = [lab for lab in EXPECTED_PING_LABELS if lab not in labels]
        check(not missing, "ping 含「曲库 / 导入 / 备份」等 5 个模块", f"missing={missing}")
        failed_mods = data.get("failed", [])
        check(not failed_mods, "ping failed 为空",
              f"failed={failed_mods}" if failed_mods else f"modules={labels}")

    if not service_up:
        print("\n===== 服务未就绪，跳过后续检查 =====")
        print(f"PASS={passed} FAIL={len(failed)}")
        if failed:
            print("FAILED:", failed)
        sys.exit(1 if failed else 0)

    # ---- 2. 动态基线（library count/名字集合 + order 列表 + settings 模式）----
    lib_base = read_library()
    order_base = read_order_names()
    if lib_base is None:
        check(False, "GET /api/library 读取基线", "信封异常")
        print("\n===== 无法读取曲库基线，终止后续删除分支检查 =====")
        print(f"PASS={passed} FAIL={len(failed)}")
        sys.exit(1 if failed else 0)
    check(True, "读取曲库动态基线", f"count={lib_base['count']} names={len(lib_base['names'])}")
    check(order_base is not None, "GET /api/order 读取基线",
          f"entries={len(order_base) if order_base is not None else '?'}")

    settings_mode_base = read_settings_mode()
    print(f"  [基线] library count={lib_base['count']}, "
          f"order entries={len(order_base) if order_base is not None else '?'}, "
          f"settings.download_mode={settings_mode_base}")

    def library_now_unchanged():
        """当前 library 与基线一致（count + 名字集合）；读取失败返回 False。"""
        cur = read_library()
        if cur is None:
            return False, "library 读取失败"
        if cur["count"] != lib_base["count"]:
            return False, f"count {cur['count']} != 基线 {lib_base['count']}"
        if cur["names"] != lib_base["names"]:
            return False, f"名字集合不一致：新增={sorted(cur['names'] - lib_base['names'])} " \
                          f"缺失={sorted(lib_base['names'] - cur['names'])}"
        return True, "library 与基线一致"

    # ---- 3. 探测 v3 路由是否已加载 ----
    ts = int(time.time())
    probe_ghost = f"__gs_ghost_probe_{ts}.mp3"
    r, j = post_json("/api/library/delete", {"names": [probe_ghost]})
    v3_available = True
    if r is not None and r.status_code in (404, 405):
        v3_available = False
        check(False, "/api/library/delete v3 路由已加载",
              f"HTTP {r.status_code}：5002 尚未重启加载 v3 路由，请由 Organizer 重启 5002 后复跑本脚本")
    elif r is None:
        v3_available = False
        check(False, "POST /api/library/delete 可连接", "请求异常")
    elif not envelope_ok(j):
        # 路由存在但返回请求级错误（如 400/503/409），仍视为 v3 已加载，继续后续分支
        print(f"  [探测] delete 路由存在，返回 HTTP {r.status_code} "
              f"error={(j or {}).get('error') if isinstance(j, dict) else r.text[:80]}")

    if not v3_available:
        print("\n[提示] /api/library/delete 返回 404/405，说明 5002 尚未重启加载 v3 路由；"
              "安全拒绝/不存在分支待重启后复跑。")
    else:
        # ---- 4. 安全拒绝分支（均 400 + ok:false + 中文 error；library 不变）----
        reject_cases = [
            ("空数组 names=[]", {"names": []}),
            ("names 为字符串", {"names": "x"}),
            ("含非字符串元素 [123]", {"names": [123]}),
            ("目录穿越 ../x.mp3", {"names": ["../x.mp3"]}),
            ("子目录 sub/x.mp3", {"names": ["sub/x.mp3"]}),
            ("盘符 F:\\x.mp3", {"names": ["F:\\x.mp3"]}),
            ("盘符 C:x.mp3", {"names": ["C:x.mp3"]}),
            ("超过 100 首（101）",
             {"names": [f"__gs_ghost_{i}.mp3" for i in range(101)]}),
            ("空 body {}", {}),
        ]
        for label, body in reject_cases:
            r, j = post_json("/api/library/delete", body)
            err = j.get("error") if isinstance(j, dict) else None
            ok_reject = (r is not None and r.status_code == 400
                         and isinstance(j, dict) and j.get("ok") is False
                         and has_cjk(err))
            check(ok_reject, f"拒绝分支 400：{label}",
                  f"HTTP {r.status_code if r else '?'} error={err}")
            # 每次拒绝后曲库必须与基线一致
            unchanged, msg = library_now_unchanged()
            check(unchanged, f"拒绝分支后曲库不变：{label}", msg)

        # ---- 5. 幽灵文件不存在：200 + ok:true，逐首失败，不删真实文件 ----
        ghost1 = f"__gs_ghost_nonexistent__{ts}.mp3"
        r, j = post_json("/api/library/delete", {"names": [ghost1]})
        if not envelope_ok(j):
            check(False, "幽灵文件删除受理（200 ok:true）",
                  f"HTTP {r.status_code if r else '?'} body={r.text[:160] if r else ''}")
        else:
            d = j["data"]
            check(d.get("deleted_count") == 0, "幽灵文件 deleted_count=0",
                  json.dumps(d, ensure_ascii=False)[:160])
            check(d.get("failed_count") == 1, "幽灵文件 failed_count=1",
                  f"failed={d.get('failed')}")
            failed_list = d.get("failed", [])
            f0 = failed_list[0] if failed_list else {}
            check(f0.get("name") == ghost1, "failed[0].name 与请求一致",
                  f"got={f0.get('name')} expect={ghost1}")
            check(has_cjk(f0.get("error")), "failed[0].error 为中文",
                  str(f0.get("error")))
            rem = d.get("remaining")
            if rem is not None:
                check(rem == lib_base["count"], "remaining 与基线 count 一致",
                      f"remaining={rem} base={lib_base['count']}")
        unchanged, msg = library_now_unchanged()
        check(unchanged, "幽灵文件分支后曲库不变", msg)

        # ---- 6. 批量：2 个幽灵名 → 全部失败 ----
        ghost2a = f"__gs_ghost_batch_a_{ts}.mp3"
        ghost2b = f"__gs_ghost_batch_b_{ts}.flac"
        r, j = post_json("/api/library/delete", {"names": [ghost2a, ghost2b]})
        if not envelope_ok(j):
            check(False, "批量幽灵删除受理（200 ok:true）",
                  f"HTTP {r.status_code if r else '?'} body={r.text[:160] if r else ''}")
        else:
            d = j["data"]
            check(d.get("deleted_count") == 0, "批量幽灵 deleted_count=0",
                  json.dumps(d, ensure_ascii=False)[:160])
            check(d.get("failed_count") == 2, "批量幽灵 failed_count=2",
                  f"failed={d.get('failed')}")
        unchanged, msg = library_now_unchanged()
        check(unchanged, "批量幽灵分支后曲库不变", msg)

        # ---- 7. 混合：合法幽灵规范名 + 路径穿越 → 整体 400 拒绝 ----
        r, j = post_json("/api/library/delete",
                         {"names": [ghost1, "../evil.mp3"]})
        err = j.get("error") if isinstance(j, dict) else None
        check(r is not None and r.status_code == 400
              and isinstance(j, dict) and j.get("ok") is False and has_cjk(err),
              "混合合法名+穿越名 → 整体 400 拒绝",
              f"HTTP {r.status_code if r else '?'} error={err}")
        unchanged, msg = library_now_unchanged()
        check(unchanged, "混合拒绝分支后曲库不变", msg)

    # ---- 8. 收尾核对：library / order / settings 前后一致 ----
    unchanged, msg = library_now_unchanged()
    check(unchanged, "收尾：曲库 count 与名字集合与基线一致", msg)

    order_now = read_order_names()
    if order_base is None:
        check(order_now is None, "收尾：order 基线读取失败时跳过", "")
    else:
        check(order_now == order_base, "收尾：order 条目名顺序与基线完全一致",
              f"base={len(order_base)} now={len(order_now) if order_now else '?'}")

    settings_mode_now = read_settings_mode()
    if settings_mode_base is None:
        print("  [提示] /api/music/settings 路由未加载（v2 未重启），跳过 settings 前后一致性核对")
    else:
        check(settings_mode_now == settings_mode_base,
              "收尾：settings.download_mode 前后不变",
              f"base={settings_mode_base} now={settings_mode_now}")

    print(f"\n===== API E2E 完成：PASS={passed} FAIL={len(failed)} =====")
    if failed:
        print("FAILED:", failed)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
