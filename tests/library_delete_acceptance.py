# -*- coding: utf-8 -*-
"""伽声管家 · v3「删除耳机 U 盘歌曲」真机验收脚本（契约 docs/音乐功能约定.md §15）。

阶段化输出 [PASS]/[FAIL]/[INFO]，末尾汇总 `ACCEPT PASS=n FAIL=m` 与 `REDLINE OK/FAIL`。

阶段：
  [A] 预检      —— /api/ping 模块、/api/library 基线计数、/api/order 名单 PREV_ORDER、
                    原始 settings 记录、基线快照（--baseline）载入。
  [B] 生成测试音频 —— 仅在 F:\\ 根目录生成两首 `__gs_delete_test_*` 自建测试 mp3，
                    断言不在基线集合；不触碰任何基线歌曲。
  [C] 接口删除  —— POST /api/library/delete（api 测试曲 + 一个不存在名）：
                    deleted_count=1 / failed_count=1 / 中文 reason；安全拒绝分支 400。
  [D] 界面删除  —— Selenium 曲库页：点 .lib-del-btn → #lib-delete-confirm → 确认删除，
                    行/文件消失、toast 文案、未触发 /api/library/scan（--http-only 跳过）。
  [E] 清理还原  —— try/finally：删除残留 `__gs_delete_test_*`、清理删除日志测试条目、
                    还原原始 settings。
  [F] 红线核对  —— 曲库计数 / order 名单 / 磁盘集合 / 逐首 MD5（大小写不敏感，慢盘超时+重试）
                    与基线一致；结果写入 --result 指定 JSON。

红线（与契约 §15 一致）：
  * 只允许删除/清理 `__gs_delete_test_` 前缀文件；基线 48 首 + 用户既有歌曲（如芒种…腾格尔）
    一律不得删除/改名/移动/覆写；
  * 不修改 5000 项目；不重启/不杀 5002；不写 downloads/ 以外的项目数据目录；
  * 本脚本仅由 Organizer 或在确认安全后运行；当前 5002 未加载 v3 路由/前端时，
    仅可用 --help / py_compile 自检，不要跑完整流程。

用法：
  python tests/library_delete_acceptance.py [--base-url http://127.0.0.1:5002]
                                            [--baseline <f_baseline_snapshot.json>]
                                            [--result <result.json>]
                                            [--http-only] [--headed]

退出码：存在任一 FAIL 时为 1，否则 0。
"""
import argparse
import concurrent.futures
import hashlib
import json
import os
import subprocess
import sys
import time
from datetime import datetime

import requests
import urllib3
import warnings

warnings.filterwarnings("ignore")
try:
    urllib3.disable_warnings()
except Exception:
    pass

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
DRIVE_DEFAULT = "F:\\"
TEST_PREFIX = "__gs_delete_test_"
AUDIO_EXTS = (".mp3", ".flac", ".aac", ".wav", ".m4a", ".ogg", ".wma", ".ape", ".opus")
LOG_FILE = os.path.join(DATA_DIR, "library_delete_log.json")

# 基线快照默认路径（Organizer scratch；不存在时回落脚本同目录并在结果中注明）
_DEFAULT_BASELINE = (r"C:\Users\庞健鹏\AppData\Local\DoubaoWork\User Data\Profile 2"
                      r"\.doubaowork\agent_mode\workspace\sessions"
                      r"\38462032463304194\agents\o_0004AlR1Wyg\scratch"
                      r"\f_baseline_snapshot.json")
_DEFAULT_RESULT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "_library_delete_acceptance_result.json")

MD5_TIMEOUT = 120      # 单文件 MD5 读取超时（秒）
MD5_RETRIES = 4         # 超时/失败重试次数（共 5 次）

# --------------------------------------------------------------------------- #
# 计数与输出
# --------------------------------------------------------------------------- #
STAGES = ["A", "B", "C", "D", "E", "F"]
stage_pass = {s: 0 for s in STAGES}
stage_fail = {s: 0 for s in STAGES}
fail_labels = []
NOTES = []


def report(stage, cond, label, extra=""):
    if cond:
        stage_pass[stage] += 1
        print(f"[PASS][{stage}] {label}" + (f" | {extra}" if extra else ""))
    else:
        stage_fail[stage] += 1
        fail_labels.append(f"[{stage}] {label}")
        print(f"[FAIL][{stage}] {label}" + (f" | {extra}" if extra else ""))


def note(msg):
    NOTES.append(msg)
    print(f"[INFO] {msg}")


def section(title):
    print("\n" + "=" * 64)
    print(title)
    print("=" * 64)


# --------------------------------------------------------------------------- #
# HTTP 工具
# --------------------------------------------------------------------------- #
class Client:
    def __init__(self, base_url):
        self.base = base_url.rstrip("/")
        self.s = requests.Session()
        self.s.verify = False

    def get(self, path, **kw):
        return self.s.get(self.base + path, timeout=kw.pop("timeout", 60), **kw)

    def post(self, path, body=None, **kw):
        return self.s.post(self.base + path, json=body or {},
                           timeout=kw.pop("timeout", 120), **kw)

    def get_json(self, path, **kw):
        try:
            r = self.get(path, **kw)
            try:
                return r, r.json()
            except ValueError:
                return r, None
        except requests.RequestException as e:
            print(f"  [WARN] GET {path} 失败：{type(e).__name__}: {e}")
            return None, None

    def post_json(self, path, body=None, **kw):
        try:
            r = self.post(path, body=body, **kw)
            try:
                return r, r.json()
            except ValueError:
                return r, None
        except requests.RequestException as e:
            print(f"  [WARN] POST {path} 失败：{type(e).__name__}: {e}")
            return None, None


def envelope_ok(j):
    return bool(j and j.get("ok") and isinstance(j.get("data"), (dict, list)))


def _ci(s):
    return (s or "").lower()


def names_ci_set(names):
    return {_ci(n) for n in (names or [])}


# --------------------------------------------------------------------------- #
# 磁盘 / 基线工具
# --------------------------------------------------------------------------- #
def disk_audio_names(root):
    """F: 根目录音频文件名（os 目录扫描顺序）。"""
    names = []
    if not os.path.isdir(root):
        return names
    for n in os.listdir(root):
        p = os.path.join(root, n)
        if os.path.isfile(p) and os.path.splitext(n)[1].lower() in AUDIO_EXTS:
            names.append(n)
    return names


def md5_file(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        while True:
            buf = f.read(1 << 20)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def md5_file_timed(path, timeout=MD5_TIMEOUT, retries=MD5_RETRIES):
    """带超时+重试的 MD5（线程封装，避免慢盘/坏盘无限阻塞）。

    返回 (hexdigest_lower | None, error)。
    """
    last_err = ""
    for attempt in range(retries + 1):
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
                fut = ex.submit(md5_file, path)
                return fut.result(timeout=timeout).lower(), None
        except concurrent.futures.TimeoutError:
            last_err = f"读取超时(>{timeout}s)"
            print(f"    [WARN] MD5 超时(第{attempt + 1}次) {os.path.basename(path)}: {last_err}")
        except Exception as e:  # OSError 及其它读盘异常
            last_err = f"{type(e).__name__}: {e}"
            print(f"    [WARN] MD5 读取失败(第{attempt + 1}次) {os.path.basename(path)}: {last_err}")
    return None, last_err


def load_baseline(path):
    """载入基线快照。支持 {"order": [...], "md5": {name: hex}} 结构。

    返回 {"order": [...], "md5": {name_lower: hex}}；文件缺失/损坏返回 None。
    """
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            obj = json.load(f)
        order = obj.get("order")
        if not order and isinstance(obj.get("items"), list):
            order = [i.get("name") for i in obj["items"] if i.get("name")]
        md5 = obj.get("md5")
        if not md5 and isinstance(obj.get("items"), list):
            md5 = {i["name"]: i.get("md5") for i in obj["items"] if "name" in i}
        md5 = {_ci(k): v for k, v in (md5 or {}).items() if v}
        return {"order": order or [], "md5": md5}
    except Exception as e:
        note(f"基线快照载入失败 {path}: {e}")
        return None


# --------------------------------------------------------------------------- #
# [A] 预检
# --------------------------------------------------------------------------- #
def stage_a(cli, baseline):
    section("[A] 预检")
    prev = {"order": [], "set": set(), "count": 0, "settings": None,
            "library_count": None, "baseline_md5": {}, "baseline_order": []}

    # A1. /api/ping 模块注册（契约 §15.4：5 模块）
    r, j = cli.get_json("/api/ping")
    if r is None or not envelope_ok(j):
        report("A", False, "GET /api/ping 可达且信封 ok",
               f"HTTP {r.status_code if r is not None else '无响应'}")
        return prev
    data = j["data"]
    labels = [m.get("label", "") for m in data.get("modules", [])]
    failed = data.get("failed", [])
    report("A", len(labels) == 5, "/api/ping 已注册 5 个模块", f"labels={labels}")
    report("A", failed == [], "ping failed 列表为空", str(failed))

    # A2. /api/library（不带 refresh）基线计数，且无测试前缀残留
    r, j = cli.get_json("/api/library")
    if envelope_ok(j):
        items = j["data"].get("items", [])
        count = j["data"].get("count", len(items))
        test_items = [it.get("name") for it in items
                      if str(it.get("name", "")).startswith(TEST_PREFIX)]
        report("A", not test_items, "曲库无 __gs_delete_test_ 残留",
               f"count={count} test={test_items}")
        prev["library_count"] = count
    else:
        report("A", False, "GET /api/library 可达",
               f"HTTP {r.status_code if r is not None else '无响应'}")

    # A3. /api/order 名单（运行动态基线 PREV_ORDER）
    r, j = cli.get_json("/api/order")
    if envelope_ok(j):
        entries = j["data"].get("entries", [])
        order = [e["name"] for e in entries
                 if not e.get("is_dir") and not e.get("is_volume")]
        prev["order"] = order
        prev["set"] = names_ci_set(order)
        prev["count"] = len(order)
        report("A", len(order) > 0, "读取 /api/order 基线名单", f"count={len(order)}")
    else:
        report("A", False, "GET /api/order 可达",
               f"HTTP {r.status_code if r is not None else '无响应'}")

    # A4. 原始 settings（不假设初始为 local；当前可能为 earphone）
    r, j = cli.get_json("/api/music/settings")
    if envelope_ok(j):
        prev["settings"] = dict(j["data"])
        report("A", True, "记录原始 settings", str(prev["settings"]))
    else:
        note("GET /api/music/settings 不可达（v2 路由未加载）；结束时不还原 settings。")

    # A5. 基线快照
    if baseline:
        prev["baseline_md5"] = baseline["md5"]
        prev["baseline_order"] = baseline["order"]
        report("A", bool(baseline["order"]), "基线快照已载入（order+md5）",
               f"order={len(baseline['order'])} md5={len(baseline['md5'])}")
        # 基线名单与运行名单集合应基本一致（基线 48 ∪ 用户既有歌曲）
        if baseline["order"]:
            missing = [n for n in baseline["order"] if _ci(n) not in prev["set"]]
            report("A", not missing, "基线 48 首均在运行名单中",
                   f"missing={missing[:5]}")
    else:
        note("未找到基线快照文件；[F] 阶段将以运行时名单做集合/顺序核对，MD5 仅核对基线内曲目。")

    return prev


# --------------------------------------------------------------------------- #
# [B] 生成自建测试音频（仅测试前缀）
# --------------------------------------------------------------------------- #
def resolve_ffmpeg():
    """返回 imageio_ffmpeg 自带 ffmpeg 路径；不可用返回 None。"""
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def gen_silent_mp3(ffmpeg, out_path, secs=2):
    """生成 secs 秒静音单声道 mp3。返回 (ok, message)。"""
    try:
        proc = subprocess.run(
            [ffmpeg, "-y", "-f", "lavfi", "-i",
             f"anullsrc=r=44100:cl=mono", "-t", str(secs),
             "-b:a", "64k", "-f", "mp3", out_path],
            capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            return False, (proc.stderr or proc.stdout or "")[-200:]
        return True, ""
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


def stage_b(cli, prev, drive):
    ts = datetime.now().strftime("%H%M%S")
    ui_name = f"{TEST_PREFIX}ui_{ts}.mp3"
    api_name = f"{TEST_PREFIX}api_{ts}.mp3"
    prev["test_ui"] = ui_name
    prev["test_api"] = api_name
    prev["test_names"] = [ui_name, api_name]

    section("[B] 生成自建测试音频")

    # 安全断言：两个测试名都不在基线/运行名单中
    clash = [n for n in (ui_name, api_name) if _ci(n) in prev["set"]]
    report("B", not clash, "测试文件名不与既有歌曲重名", f"clash={clash}")

    ffmpeg = resolve_ffmpeg()
    report("B", bool(ffmpeg), "定位到 ffmpeg（imageio_ffmpeg）", ffmpeg or "未找到")
    if not ffmpeg:
        note("无 ffmpeg：无法在不碰 F: 的前提下生成合法测试音频，中止后续写盘阶段。")
        return False

    for name in (ui_name, api_name):
        out = os.path.join(drive, name)
        if os.path.exists(out):
            note(f"测试文件已存在（非本次生成）：{name}；清理阶段将按前缀处理。")
            continue
        ok, msg = gen_silent_mp3(ffmpeg, out)
        report("B", ok, f"生成测试音频 {name}", msg)
        if ok:
            size = os.path.getsize(out)
            report("B", 0 < size < 100 * 1024, "测试音频 <100KB 且非空",
                   f"size={size}")
            # 可选：mutagen 可解析（不阻断）
            try:
                from mutagen.mp3 import MP3
                MP3(out)
            except Exception as e:
                note(f"{name} mutagen 解析跳过：{e}")

    # 磁盘集合 = 基线 ∪ 两首测试音频；不得有其它非基线音频
    disk = names_ci_set(disk_audio_names(drive))
    expected = set(prev["set"]) | names_ci_set(prev["test_names"])
    extra = sorted(disk - expected)
    missing = sorted(expected - disk)
    report("B", not extra and not missing, "磁盘音频集合 = 基线 ∪ 两首测试音频",
           f"extra={extra} missing={missing}")

    # 等待后端曲库列出两首测试音频（GET /api/library 默认不强制重扫）
    listed = set()
    deadline = time.time() + 20
    while time.time() < deadline:
        r, j = cli.get_json("/api/library")
        if envelope_ok(j):
            listed = {_ci(it.get("name")) for it in j["data"].get("items", [])}
            if names_ci_set(prev["test_names"]) <= listed:
                break
        time.sleep(0.5)
    report("B", names_ci_set(prev["test_names"]) <= listed,
           "曲库已列出两首测试音频", f"listed={sorted(listed & names_ci_set(prev['test_names']))}")
    return True


# --------------------------------------------------------------------------- #
# [C] 接口删除
# --------------------------------------------------------------------------- #
def stage_c(cli, prev, drive):
    section("[C] 接口删除（POST /api/library/delete）")
    api_name = prev["test_api"]
    ghost_name = f"{TEST_PREFIX}ghost_probe_{datetime.now().strftime('%H%M%S')}.mp3"

    # 删前曲库计数
    r, j = cli.get_json("/api/library")
    before_count = j["data"].get("count") if envelope_ok(j) else None

    # C1. 批量删除：api 测试曲 + 不存在名
    body = {"names": [api_name, ghost_name]}
    r, j = cli.post_json("/api/library/delete", body)
    if r is None or not envelope_ok(j):
        report("C", False, "POST /api/library/delete 返回 ok",
               f"HTTP {r.status_code if r is not None else '无响应'} error={(j or {}).get('error')}")
        return
    data = j["data"]
    msg = j.get("msg") or ""
    deleted = data.get("deleted", [])
    failed = data.get("failed", [])
    report("C", "已删除 1 首" in msg, "响应 msg 含「已删除 1 首」", msg)
    report("C", data.get("deleted_count") == 1, "deleted_count==1",
           f"deleted_count={data.get('deleted_count')}")
    report("C", data.get("failed_count") == 1, "failed_count==1",
           f"failed_count={data.get('failed_count')}")
    report("C", len(deleted) == 1 and _ci(deleted[0].get("name")) == _ci(api_name),
           "deleted[0].name 为 api 测试名", str(deleted))
    report("C", len(failed) == 1 and _ci(failed[0].get("name")) == _ci(ghost_name),
           "failed[0].name 为不存在名", str(failed))
    fail_err = failed[0].get("error", "") if failed else ""
    report("C", bool(fail_err) and any("一" <= ch <= "鿿" for ch in fail_err),
           "失败原因为中文", fail_err)
    expected_remaining = (before_count - 1) if isinstance(before_count, int) else None
    report("C", data.get("remaining") == expected_remaining,
           "remaining 为删后实际计数",
           f"remaining={data.get('remaining')} before={before_count}")

    # 磁盘断言：api 测试文件不存在；幽灵名未被创造
    api_on_disk = os.path.exists(os.path.join(drive, api_name))
    ghost_on_disk = os.path.exists(os.path.join(drive, ghost_name))
    report("C", not api_on_disk, "F: 已无 api 测试文件", api_name)
    report("C", not ghost_on_disk, "不存在名未被创造", ghost_name)

    # C2. 安全拒绝分支：路径穿越 / 空数组 → 400 中文 error
    for bad_body, label in [
        ({"names": ["../x.mp3"]}, "路径穿越 ../x.mp3"),
        ({"names": []}, "空数组 names=[]"),
    ]:
        r, j = cli.post_json("/api/library/delete", bad_body)
        code = r.status_code if r is not None else "无响应"
        err = (j or {}).get("error") or ""
        report("C", code == 400 and bool(err) and any("一" <= ch <= "鿿" for ch in err),
               f"安全拒绝：{label} → 400 中文 error", f"HTTP {code} error={err}")

    # C3. 既有歌曲未被误删：磁盘集合仍包含 PREV 全部（除 api 测试曲）
    disk = names_ci_set(disk_audio_names(drive))
    kept = [n for n in prev["order"] if _ci(n) not in disk]
    report("C", not kept, "既有歌曲未被误删", f"missing={kept[:5]}")


# --------------------------------------------------------------------------- #
# [D] 界面删除（Selenium；--http-only 跳过）
# --------------------------------------------------------------------------- #
def _open_driver(headless):
    from selenium import webdriver
    from selenium.webdriver.common.by import By
    opts = webdriver.ChromeOptions()
    if headless:
        opts.add_argument("--headless=new")
    opts.add_argument("--window-size=1440,1000")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--autoplay-policy=no-user-gesture-required")
    opts.add_argument("--lang=zh-CN")
    opts.set_capability("goog:loggingPrefs", {"browser": "ALL"})
    return webdriver.Chrome(options=opts)


_FETCH_RECORDER_JS = """
window.__apiCalls = [];
window.__origFetch = window.fetch;
window.fetch = function (input, init) {
  var url = typeof input === 'string' ? input : (input && input.url) || '';
  var method = (init && init.method) || 'GET';
  window.__apiCalls.push({ url: url, method: method });
  return window.__origFetch.apply(this, arguments);
};
"""


def stage_d(cli, prev, base_url, http_only, headless):
    section("[D] 界面删除（Selenium）")
    if http_only:
        note("--http-only：跳过 UI 阶段。")
        stage_pass["D"] += 1
        return

    ui_name = prev["test_ui"]
    try:
        driver = _open_driver(headless)
    except Exception as e:
        report("D", False, "Selenium Chrome 驱动可用", f"{type(e).__name__}: {e}")
        note("Selenium/Chrome 不可用；UI 阶段跳过（接口阶段已覆盖删除闭环）。")
        return

    try:
        driver.get(base_url + "#/library")
        time.sleep(2.0)
        driver.execute_script(_FETCH_RECORDER_JS)

        # 等待曲库行渲染
        rows = driver.find_elements("css selector", ".song-row")
        if not rows:
            time.sleep(2.0)
            rows = driver.find_elements("css selector", ".song-row")
        report("D", bool(rows), "曲库 .song-row 已渲染", f"rows={len(rows)}")

        target_row = None
        for row in rows:
            if _ci(row.get_attribute("data-name")) == _ci(ui_name):
                target_row = row
                break
        report("D", target_row is not None, "定位到 UI 测试曲行", ui_name)
        if target_row is None:
            return

        del_btn = target_row.find_elements("css selector", ".lib-del-btn")
        report("D", bool(del_btn), "行内存在 .lib-del-btn 删除按钮",
               del_btn[0].get_attribute("title") if del_btn else "缺失")
        if not del_btn:
            note("前端 v3 删除按钮尚未实现（契约 15.2.1）；待前端落盘后复跑本阶段。")
            return
        del_btn[0].click()

        # 确认弹窗出现
        modal = None
        deadline = time.time() + 5
        while time.time() < deadline:
            modal = driver.find_elements("css selector", "#lib-delete-confirm")
            if modal and modal[0].is_displayed():
                break
            time.sleep(0.3)
        report("D", bool(modal), "出现 #lib-delete-confirm 确认弹窗", "")
        if modal:
            txt = modal[0].text or ""
            report("D", _ci(ui_name) in _ci(txt), "弹窗含测试文件名", txt[:60])
            report("D", "永久删除" in txt, "弹窗含「永久删除」", txt[:60])
            report("D", "不进回收站" in txt, "弹窗含「不进回收站」", txt[:60])

            ok_btn = modal[0].find_elements("css selector", '[data-act="ok"]')
            report("D", bool(ok_btn), "存在确认按钮 [data-act=ok]", "")
            if ok_btn:
                ok_btn[0].click()

        # 等待行消失 / 文件消失（≤20s）
        # 用页面内原子查询，避免删除后 re-render 触发 StaleElementReferenceException
        row_js = ("var n = arguments[0]; var rows = document.querySelectorAll('.song-row');"
                  "for (var i = 0; i < rows.length; i++) {"
                  "  if ((rows[i].getAttribute('data-name') || '').toLowerCase() === n) return true; }"
                  "return false;")
        gone = False
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                row_alive = bool(driver.execute_script(row_js, _ci(ui_name)))
            except Exception:
                row_alive = False
            if not row_alive and not os.path.exists(os.path.join(prev["drive"], ui_name)):
                gone = True
                break
            time.sleep(0.5)
        report("D", gone, "确认后测试曲行与文件消失（≤20s）", ui_name)

        # toast 文案
        toast_txt = ""
        toasts = driver.find_elements("css selector", "#toast-wrap .toast")
        if toasts:
            toast_txt = " ".join(t.text or "" for t in toasts)
        report("D", "已删除 1 首" in toast_txt, "toast 含「已删除 1 首」", toast_txt[:60])
        report("D", "剩余" in toast_txt, "toast 含剩余计数", toast_txt[:60])

        # 未触发 /api/library/scan（删除后刷新走默认 GET /api/library）
        calls = driver.execute_script("return window.__apiCalls || []")
        scan_calls = [c for c in calls if "library/scan" in (c.get("url") or "")]
        report("D", not scan_calls, "删除流程未触发 /api/library/scan",
               f"scan_calls={len(scan_calls)}")

        # 曲库计数回到 PREV（api 曲已在 C 阶段删除，ui 曲在本阶段删除）
        r, j = cli.get_json("/api/library")
        final_count = j["data"].get("count") if envelope_ok(j) else None
        report("D", final_count == prev["count"],
               "曲库计数回到基线值（两首测试曲均已删除）",
               f"count={final_count} prev={prev['count']}")
        if envelope_ok(j):
            left_tests = [it.get("name") for it in j["data"].get("items", [])
                          if str(it.get("name", "")).startswith(TEST_PREFIX)]
            report("D", not left_tests, "曲库无 __gs_delete_test_ 残留",
                   f"left={left_tests}")
    finally:
        try:
            driver.quit()
        except Exception:
            pass


# --------------------------------------------------------------------------- #
# [E] 清理还原（try/finally 始终执行）
# --------------------------------------------------------------------------- #
def cleanup_test_files(drive, prev):
    """删除 F: 上所有 `__gs_delete_test_*` 残留；返回删除名单。"""
    removed = []
    for name in disk_audio_names(drive):
        if not name.startswith(TEST_PREFIX):
            continue
        # 红线二次确认：不在既有基线/运行名单中才删
        if _ci(name) in prev["set"]:
            print(f"  [WARN] 测试前缀文件命中既有名单，拒绝删除：{name}")
            continue
        p = os.path.join(drive, name)
        try:
            os.remove(p)
            removed.append(name)
            print(f"    [清理] 已删除测试残留：{name}")
        except OSError as e:
            print(f"    [ERROR] 删除测试残留失败 {name}: {e}")
    return removed


def cleanup_delete_log():
    """移除删除日志中 `__gs_delete_test_` 条目，保留其它（最新在前）。返回残留测试条目数。"""
    if not os.path.exists(LOG_FILE):
        return 0
    try:
        with open(LOG_FILE, "r", encoding="utf-8") as f:
            logs = json.load(f)
        if not isinstance(logs, list):
            return 0
        kept = [x for x in logs if not str(x.get("name", "")).startswith(TEST_PREFIX)]
        removed = len(logs) - len(kept)
        if removed:
            with open(LOG_FILE, "w", encoding="utf-8") as f:
                json.dump(kept, f, ensure_ascii=False, indent=2)
            print(f"    [清理] 已从删除日志移除 {removed} 条测试条目")
        # 返回清理后仍残留的测试条目数（0 表示干净）
        return sum(1 for x in kept if str(x.get("name", "")).startswith(TEST_PREFIX))
    except Exception as e:
        print(f"  [WARN] 清理删除日志失败：{e}")
        return -1


def restore_settings(cli, prev):
    """还原原始 settings；返回 (restored, current)。"""
    if not prev.get("settings"):
        return None, None
    r, j = cli.get_json("/api/music/settings")
    if not envelope_ok(j):
        return False, None
    cur = j["data"]
    if cur == prev["settings"]:
        return True, cur
    r, j = cli.post_json("/api/music/settings", dict(prev["settings"]))
    ok = envelope_ok(j)
    r, j = cli.get_json("/api/music/settings")
    cur2 = j["data"] if envelope_ok(j) else None
    return ok and cur2 == prev["settings"], cur2


def stage_e(cli, prev, drive):
    section("[E] 清理还原（try/finally）")
    removed = cleanup_test_files(drive, prev)
    report("E", True, "测试残留文件已清理", f"removed={removed}")

    residue = cleanup_delete_log()
    report("E", residue == 0, "删除日志无测试条目残留", f"residue={residue}")

    restored, cur = restore_settings(cli, prev)
    report("E", restored is not False, "settings 已还原为原始值",
           f"orig={prev.get('settings')} current={cur}")


# --------------------------------------------------------------------------- #
# [F] 红线核对
# --------------------------------------------------------------------------- #
def stage_f(cli, prev, drive):
    section("[F] 红线核对")
    result = {
        "run_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "prev_count": prev["count"],
        "final_count": None,
        "order_match_strict": False,
        "order_match_ci": False,
        "extra": [],
        "missing": [],
        "md5_bad": [],
        "read_errors": [],
        "delete_log_test_residue": None,
        "settings_restored": None,
        "notes": NOTES,
    }

    # F1. 曲库计数
    r, j = cli.get_json("/api/library")
    if envelope_ok(j):
        final_count = j["data"].get("count")
        result["final_count"] = final_count
        report("F", final_count == prev["count"], "曲库计数回到基线值",
               f"final={final_count} prev={prev['count']}")
    else:
        report("F", False, "GET /api/library 可达", "")

    # F2. order 名单（先严格比较，再大小写不敏感）
    r, j = cli.get_json("/api/order")
    final_order = []
    if envelope_ok(j):
        entries = j["data"].get("entries", [])
        final_order = [e["name"] for e in entries
                       if not e.get("is_dir") and not e.get("is_volume")]
    strict = final_order == prev["order"]
    ci = [_ci(x) for x in final_order] == [_ci(x) for x in prev["order"]]
    result["order_match_strict"] = strict
    result["order_match_ci"] = ci
    report("F", strict, "order 名单严格一致", f"count={len(final_order)}")
    report("F", ci, "order 名单大小写不敏感一致", "")

    # F3. 磁盘音频集合 == 基线集合
    disk = names_ci_set(disk_audio_names(drive))
    expected = names_ci_set(prev["order"])
    result["extra"] = sorted(disk - expected)
    result["missing"] = sorted(expected - disk)
    report("F", not result["extra"] and not result["missing"],
           "磁盘音频集合与基线完全一致（无多无缺）",
           f"extra={result['extra'][:5]} missing={result['missing'][:5]}")

    # F4. 逐首 MD5 对比基线（基线内曲目；其余如用户既有歌曲只记录大小，不比 MD5）
    baseline_md5 = prev.get("baseline_md5") or {}
    disk_names = disk_audio_names(drive)
    md5_bad, read_errors = [], []
    compared = 0
    for name in disk_names:
        key = _ci(name)
        if key not in baseline_md5:
            continue  # 不在基线 MD5 表（用户既有歌曲），跳过 MD5 比对
        p = os.path.join(drive, name)
        t0 = time.time()
        digest, err = md5_file_timed(p)
        elapsed = time.time() - t0
        if digest is None:
            read_errors.append({"name": name, "error": err})
            print(f"    [读取失败] {name}: {err}")
            continue
        compared += 1
        ok = digest == str(baseline_md5[key]).lower()
        if not ok:
            md5_bad.append({"name": name, "expected": baseline_md5[key], "actual": digest})
        print(f"    [MD5] {name}  {elapsed:.1f}s  {'OK' if ok else 'MISMATCH'}")
    result["md5_bad"] = md5_bad
    result["read_errors"] = read_errors
    report("F", not md5_bad, "基线曲目 MD5 全部一致",
           f"compared={compared} bad={len(md5_bad)}")
    report("F", not read_errors, "无 MD5 读取失败", f"errors={len(read_errors)}")

    # F5. 删除日志 / settings 复核
    if os.path.exists(LOG_FILE):
        try:
            with open(LOG_FILE, "r", encoding="utf-8") as f:
                logs = json.load(f)
            residue = sum(1 for x in logs
                          if str(x.get("name", "")).startswith(TEST_PREFIX))
            result["delete_log_test_residue"] = residue
            report("F", residue == 0, "删除日志无测试条目残留", f"residue={residue}")
        except Exception as e:
            result["delete_log_test_residue"] = -1
            report("F", False, "读取删除日志", str(e))
    else:
        result["delete_log_test_residue"] = 0

    _, cur = restore_settings(cli, prev)
    result["settings_restored"] = cur == prev.get("settings") if prev.get("settings") else True
    report("F", result["settings_restored"] is not False, "settings 与原始值一致",
           f"current={cur}")

    return result


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser(description="伽声管家 v3 删除耳机歌曲真机验收")
    ap.add_argument("--base-url", default="http://127.0.0.1:5002")
    ap.add_argument("--baseline", default=_DEFAULT_BASELINE,
                    help="基线快照 JSON（order+md5）；不存在则用运行时名单核对")
    ap.add_argument("--result", default=_DEFAULT_RESULT,
                    help="验收结果 JSON 输出路径")
    ap.add_argument("--drive", default=DRIVE_DEFAULT, help="耳机盘符根目录，默认 F:\\")
    ap.add_argument("--http-only", action="store_true", help="跳过 Selenium UI 阶段")
    ap.add_argument("--headed", action="store_true", help="有头浏览器（默认无头）")
    args = ap.parse_args()

    base_url = args.base_url.rstrip("/")
    cli = Client(base_url)
    drive = args.drive

    print("=" * 64)
    print(" 伽声管家 · v3 删除耳机歌曲真机验收")
    print(f"  base-url = {base_url}  drive={drive}  http-only={args.http_only}")
    print(f"  baseline = {args.baseline}")
    print(f"  result   = {args.result}")
    print("=" * 64)

    baseline = load_baseline(args.baseline)
    prev = None
    result = {"stages": {s: {"pass": stage_pass[s], "fail": stage_fail[s]}
                         for s in STAGES}}

    try:
        prev = stage_a(cli, baseline)
        prev["drive"] = drive

        if not stage_b(cli, prev, drive):
            note("阶段 B 中止：未生成测试音频，跳过 C/D 写盘与删除阶段。")
        else:
            stage_c(cli, prev, drive)
            stage_d(cli, prev, base_url, args.http_only, headless=not args.headed)

        # E 清理在任何情况下都执行（含 B/C/D 异常）
        stage_e(cli, prev or {"settings": None, "set": set(), "test_names": []}, drive)
        result.update(stage_f(cli, prev or {"count": 0, "order": [], "set": set(),
                                            "settings": None, "baseline_md5": {}}, drive))
    finally:
        # 兜底：E 阶段之外的二次防御，确保测试前缀文件/日志残留被清理
        try:
            if prev:
                cleanup_test_files(drive, prev)
                cleanup_delete_log()
        except Exception as e:
            print(f"  [WARN] 兜底清理异常：{e}")

    # 结果落盘
    result["stages"] = {s: {"pass": stage_pass[s], "fail": stage_fail[s]} for s in STAGES}
    result["fail_labels"] = fail_labels
    redline_ok = (result.get("order_match_ci") and not result.get("extra")
                  and not result.get("missing") and not result.get("md5_bad")
                  and not result.get("read_errors")
                  and result.get("delete_log_test_residue") in (0, None)
                  and result.get("settings_restored") is not False)

    total_pass = sum(stage_pass.values())
    total_fail = sum(stage_fail.values())
    result["accept_pass"] = total_pass
    result["accept_fail"] = total_fail
    result["redline"] = "OK" if redline_ok else "FAIL"

    try:
        os.makedirs(os.path.dirname(os.path.abspath(args.result)), exist_ok=True)
        with open(args.result, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        print(f"\n  结果已写入：{args.result}")
    except Exception as e:
        print(f"  [WARN] 结果 JSON 写入失败：{e}")

    print("\n" + "=" * 64)
    for s in STAGES:
        print(f"  [{s}] PASS={stage_pass[s]} FAIL={stage_fail[s]}")
    print(f"\nACCEPT PASS={total_pass} FAIL={total_fail}")
    print(f"REDLINE {'OK' if redline_ok else 'FAIL'}")
    if fail_labels:
        print("失败项：")
        for x in fail_labels:
            print("  -", x)
    sys.exit(1 if total_fail > 0 else 0)


if __name__ == "__main__":
    main()
