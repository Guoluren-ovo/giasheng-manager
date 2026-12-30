# -*- coding: utf-8 -*-
"""伽声管家 · 在线音乐功能 真机验收脚本（契约 docs/音乐功能约定.md §8/§9；v2 增量 §10–§14）。

阶段化输出：
  [A] 环境探测   —— musicdl 可导入、/api/ping 模块注册、sources/options/status、
                    本地数据目录、参考声轨库未被改动（脚本运行期前后对比）
  [A2] 下载设置   —— GET /api/music/settings 默认字段与合法值；切 earphone 持久化
                    （data/music_settings.json 落盘核对）；非法值 400 中文且 settings
                    不变；force/overwrite 生效；try/finally 还原原始 settings。
  [B] 真实搜索   —— SSE 咪咕搜索、字段完整率、试听流 Range 206/200、封面/歌词、
                    播放记录可见（不提供精准删除，结束后明确提示是否污染）
  [C] 真机存到耳机闭环（仅 --write-f 开启才执行；默认跳过）
                    —— 48 首快照(名字顺序+MD5) → 入队传输 → 进度序列/顺序末尾/
                    曲库刷新/重名跳过 → 清理新增文件并恢复原顺序 → 复核 48 首
  [F] v2 直存耳机闭环（仅 --write-f 开启才执行；默认跳过）
                    —— settings=earphone → POST /api/music/download target=earphone
                    → 进度终态 done / F: 末尾追加 / 顺序不变 / 曲库 49 / check 命中
                    / 重复调用 skipped → 清理还原 48 首 MD5 与顺序、settings 还原
  [D] 重启验证   —— 仅 --restart 才自动杀 5002 重启；否则只打印建议命令。
                    任何模式都不得触碰 5000 端口进程。

红线：
  * 未传 --write-f 绝不写 F:；
  * 不修改 5000（声轨）项目；不读写其 data/musicdl.db（本脚本仅做只读 mtime/size 对比）；
  * 除本文件外不修改任何项目文件；自测阶段不主动重启 5002。

用法：
  python tests/music_acceptance.py [--base-url http://127.0.0.1:5002]
                                   [--keyword 晴天] [--download]
                                   [--write-f] [--restart]

退出码：存在任一 FAIL 时为 1，否则 0。
"""
import argparse
import hashlib
import importlib.metadata
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutTimeout

import requests
import urllib3

urllib3.disable_warnings()

# --------------------------------------------------------------------------- #
# 常量与路径
# --------------------------------------------------------------------------- #
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
PROJECT_DB = os.path.join(DATA_DIR, "music.db")
DOWNLOAD_DIR = os.path.join(ROOT, "downloads")
LOG_OUT = os.path.join(DATA_DIR, "server.out.log")
LOG_ERR = os.path.join(DATA_DIR, "server.err.log")
SETTINGS_FILE = os.path.join(DATA_DIR, "music_settings.json")

# v2 下载设置合法值（与 backend/music_settings.py 对齐）
ALLOWED_DOWNLOAD_MODES = ("local", "earphone")
ALLOWED_FORCE_MODES = ("auto", "flac16", "mp3_320")
DEFAULT_SETTINGS = {"download_mode": "local", "force": "auto", "overwrite": False}

# F: 单文件 MD5 读取：单文件 120s 上限，失败重试 2 次（共 3 次），仍失败列出文件名判 FAIL
MD5_FILE_TIMEOUT = 120
MD5_RETRIES = 2

# 5000 端口「声轨」参考项目：只读红线对象，禁止修改其任何文件
REF_PROJECT = r"C:\Users\庞健鹏\Desktop\musicdl-web-player"
REF_DB = os.path.join(REF_PROJECT, "data", "musicdl.db")

PYTHON_EXE = sys.executable  # 契约 config.PYTHON_EXE = sys.executable

AUDIO_EXTS = (".mp3", ".flac", ".m4a", ".aac", ".wav", ".ogg", ".wma", ".ape",
              ".opus", ".m4b")

# §3 扁平 payload 必填字段
PAYLOAD_REQUIRED = [
    "token", "track_key", "identifier", "source", "source_id", "source_label",
    "song_name", "singers", "album", "ext", "file_size", "duration",
    "cover_url", "has_lyric", "lossless",
]

# §6.10 status 对象必填字段
STATUS_REQUIRED = [
    "busy", "current", "queue", "records", "counts", "total_count",
    "done_count", "failed_count", "skipped_count", "overall_progress", "earphone",
]
EARPHONE_REQUIRED = ["connected", "drive", "free_bytes", "total_bytes", "count"]

# --------------------------------------------------------------------------- #
# 计数与输出
# --------------------------------------------------------------------------- #
STAGES = ["A", "A2", "B", "C", "D", "F"]
stage_pass = {s: 0 for s in STAGES}
stage_fail = {s: 0 for s in STAGES}
fail_labels = []


def report(stage, cond, label, extra=""):
    """记录一条 PASS/FAIL。"""
    if cond:
        stage_pass[stage] += 1
        print(f"  [PASS][{stage}] {label}" + (f" | {extra}" if extra else ""))
    else:
        stage_fail[stage] += 1
        fail_labels.append(f"[{stage}] {label}")
        print(f"  [FAIL][{stage}] {label}" + (f" | {extra}" if extra else ""))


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

    def _url(self, path):
        return self.base + path

    def get(self, path, **kw):
        return self.s.get(self._url(path), timeout=kw.pop("timeout", 60), **kw)

    def post(self, path, body=None, **kw):
        return self.s.post(self._url(path), json=body or {},
                           timeout=kw.pop("timeout", 120), **kw)

    def get_json(self, path, **kw):
        """返回 (resp, envelope_data)；网络异常返回 (None, None)。"""
        try:
            r = self.get(path, **kw)
            try:
                j = r.json()
            except ValueError:
                return r, None
            return r, j
        except requests.RequestException as e:
            print(f"  [WARN] 请求 {path} 失败：{type(e).__name__}: {e}")
            return None, None

    def post_json(self, path, body=None, **kw):
        try:
            r = self.post(path, body=body, **kw)
            try:
                j = r.json()
            except ValueError:
                return r, None
            return r, j
        except requests.RequestException as e:
            print(f"  [WARN] POST {path} 失败：{type(e).__name__}: {e}")
            return None, None


def envelope_ok(j):
    return bool(j and j.get("ok") and isinstance(j.get("data"), (dict, list)))


# --------------------------------------------------------------------------- #
# 文件快照工具（内联；若 tests/music_f_guard.py 存在则优先复用其函数）
# --------------------------------------------------------------------------- #
def _try_load_guard():
    """存在 tests/music_f_guard.py 时尝试导入，返回模块或 None。"""
    guard_path = os.path.join(ROOT, "tests", "music_f_guard.py")
    if not os.path.exists(guard_path):
        return None
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("music_f_guard", guard_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception as e:
        print(f"  [WARN] music_f_guard.py 存在但复用失败，改用内联快照：{e}")
        return None


GUARD = _try_load_guard()


def md5_file(path, chunk=1 << 20):
    h = hashlib.md5()
    with open(path, "rb") as f:
        while True:
            buf = f.read(chunk)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def list_drive_audio(drive_path):
    """返回 F: 根目录音频文件名列表（os 目录扫描顺序）。"""
    names = []
    for name in os.listdir(drive_path):
        p = os.path.join(drive_path, name)
        if os.path.isfile(p) and name.lower().endswith(AUDIO_EXTS):
            names.append(name)
    return names


def snapshot_drive(drive_path):
    """{name: md5} 快照。优先复用 guard，否则内联。"""
    if GUARD is not None and hasattr(GUARD, "snapshot_drive"):
        try:
            return GUARD.snapshot_drive(drive_path)
        except Exception as e:
            print(f"  [WARN] guard.snapshot_drive 失败，内联：{e}")
    snap = {}
    for name in list_drive_audio(drive_path):
        p = os.path.join(drive_path, name)
        try:
            snap[name] = md5_file(p)
        except OSError as e:
            snap[name] = f"<读取失败: {e}>"
    return snap


def md5_file_timed(path, timeout=MD5_FILE_TIMEOUT, retries=MD5_RETRIES):
    """带超时+重试读取单文件 MD5（线程封装，避免坏盘/慢读无限阻塞）。

    返回 (hexdigest_lower | None, error)；重试次数耗尽仍失败时 error 为最后异常描述。
    """
    last_err = ""
    for attempt in range(retries + 1):
        try:
            with ThreadPoolExecutor(max_workers=1) as ex:
                fut = ex.submit(md5_file, path)
                digest = fut.result(timeout=timeout)
            return (digest or "").lower(), None
        except FutTimeout:
            last_err = f"读取超时(>{timeout}s)"
            print(f"    [WARN] MD5 读取超时(第{attempt + 1}次) {os.path.basename(path)}: {last_err}")
        except Exception as e:  # OSError / 其他读盘异常
            last_err = f"{type(e).__name__}: {e}"
            print(f"    [WARN] MD5 读取失败(第{attempt + 1}次) {os.path.basename(path)}: {last_err}")
    return None, last_err


def snapshot_drive_timed(drive_path, timeout=MD5_FILE_TIMEOUT, retries=MD5_RETRIES):
    """{name: md5_lower} 快照 + 读取失败文件名列表。

    返回 (snap, failed_names)；失败项 MD5 记为 `<读取失败: err>`，不抛异常。
    """
    snap = {}
    failed = []
    for name in list_drive_audio(drive_path):
        p = os.path.join(drive_path, name)
        digest, err = md5_file_timed(p, timeout=timeout, retries=retries)
        if digest is None:
            failed.append(name)
            snap[name] = f"<读取失败: {err}>"
        else:
            snap[name] = digest
    return snap, failed


def _ci(s):
    """大小写不敏感键（兼容 STAN.MP3 / stan.mp3 8.3 名差异）。"""
    return (s or "").lower()


def names_equal(a, b):
    """名字集合比较（大小写不敏感）。"""
    return {_ci(x) for x in (a or [])} == {_ci(x) for x in (b or [])}


def order_equal(a, b):
    """名字顺序比较（大小写不敏感，逐项对齐）。"""
    return [_ci(x) for x in (a or [])] == [_ci(x) for x in (b or [])]


def md5_equal(a, b):
    """MD5 比较（大小写不敏感）。"""
    return (a or "").lower() == (b or "").lower()


def settings_from_file():
    """读取 data/music_settings.json 原始内容；不存在/损坏返回 None。"""
    if not os.path.exists(SETTINGS_FILE):
        return None
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError) as e:
        print(f"  [WARN] 读取 settings 文件失败：{SETTINGS_FILE} {e}")
        return None


def stat_ref_db():
    """参考声轨库只读 stat；不存在返回 None。"""
    if not os.path.exists(REF_DB):
        return None
    st = os.stat(REF_DB)
    return {"size": st.st_size, "mtime": st.st_mtime}


# --------------------------------------------------------------------------- #
# [A] 环境探测
# --------------------------------------------------------------------------- #
def stage_a(cli, args):
    section("[A] 环境探测")

    # A1. musicdl 可导入（子进程 sys.executable）+ 版本号
    print("  -- musicdl 导入探测（子进程）")
    code = "import importlib.metadata as m; print(m.version('musicdl'))"
    try:
        proc = subprocess.run([PYTHON_EXE, "-c", code], capture_output=True,
                             text=True, timeout=30)
        rc = proc.returncode
        version = ""
        if rc == 0:
            version = (proc.stdout or "").strip().splitlines()[-1] if proc.stdout.strip() else ""
        report("A", rc == 0, "子进程 `import musicdl` 成功",
               f"python={PYTHON_EXE} rc={rc}" + (f" version={version}" if version else ""))
        if rc != 0:
            print("    stderr:", (proc.stderr or "").strip()[:300])
        # 进程内再探一次版本（仅记录，不影响判定）
        try:
            in_proc_version = importlib.metadata.version("musicdl")
            report("A", True, "进程内读取 musicdl 元数据版本", in_proc_version)
        except Exception:
            report("A", False, "进程内读取 musicdl 元数据版本", "未安装或无元数据")
    except Exception as e:
        report("A", False, "子进程 import musicdl", f"{type(e).__name__}: {e}")

    # A2. /api/ping：两音乐模块已注册且 failed 为空
    print("  -- /api/ping 模块注册")
    r, j = cli.get_json("/api/ping")
    if r is None or not envelope_ok(j):
        report("A", False, "GET /api/ping 可达且信封 ok", "服务未启动或返回异常")
    else:
        data = j["data"]
        labels = [m.get("label", "") for m in data.get("modules", [])]
        mods = [m.get("module", "") for m in data.get("modules", [])]
        failed = data.get("failed", [])
        report("A", "在线音乐" in labels, "模块「在线音乐」已注册", str(labels))
        report("A", "在线音乐传输" in labels, "模块「在线音乐传输」已注册", str(labels))
        report("A", failed == [], "/api/ping failed 列表为空", str(failed))
        if "backend.music_api" not in mods:
            print("    [提示] music_api 尚未落盘/加载属预期，待 Organizer 重启 5002 后复跑")

    # A3. /api/music/sources
    print("  -- /api/music/sources")
    r, j = cli.get_json("/api/music/sources")
    if r is None or not envelope_ok(j):
        report("A", False, "GET /api/music/sources 可达",
               f"HTTP {r.status_code if r is not None else '无响应'}")
    else:
        d = j["data"]
        srcs = d.get("sources", [])
        defaults = d.get("defaults", [])
        report("A", isinstance(srcs, list) and len(srcs) > 0, "音源列表非空",
               f"{len(srcs)} 个源")
        report("A", "MiguMusicClient" in defaults, "默认音源含咪咕", str(defaults))

    # A4. /api/music/earphone/options
    print("  -- /api/music/earphone/options")
    r, j = cli.get_json("/api/music/earphone/options")
    if r is None or not envelope_ok(j):
        report("A", False, "GET /api/music/earphone/options 可达",
               f"HTTP {r.status_code if r is not None else '无响应'}")
    else:
        d = j["data"]
        need = ["modes", "connected", "drive", "free_bytes", "total_bytes"]
        missing = [k for k in need if k not in d]
        report("A", not missing, "options 字段完整", f"missing={missing}")

    # A5. /api/music/earphone/status 字段完整
    print("  -- /api/music/earphone/status")
    r, j = cli.get_json("/api/music/earphone/status")
    if r is None or not envelope_ok(j):
        report("A", False, "GET /api/music/earphone/status 可达",
               f"HTTP {r.status_code if r is not None else '无响应'}")
    else:
        d = j["data"]
        missing = [k for k in STATUS_REQUIRED if k not in d]
        report("A", not missing, "status 顶层字段完整", f"missing={missing}")
        ear = d.get("earphone") or {}
        missing_e = [k for k in EARPHONE_REQUIRED if k not in ear]
        report("A", not missing_e, "status.earphone 字段完整", f"missing={missing_e}")

    # A6. 本地数据目录
    print("  -- 本地数据目录")
    if os.path.exists(PROJECT_DB):
        real = os.path.realpath(PROJECT_DB)
        ref_real = os.path.realpath(REF_DB)
        st = os.stat(PROJECT_DB)
        under_data = os.path.commonpath([real, os.path.realpath(DATA_DIR)]) == os.path.realpath(DATA_DIR)
        report("A", real != ref_real and under_data,
               "data/music.db 为本项目库（非声轨库）",
               f"size={st.st_size} mtime={time.strftime('%H:%M:%S', time.localtime(st.st_mtime))}")
    else:
        print("    [INFO] data/music.db 尚未生成（music_store 初始化后出现），不计 FAIL")
    report("A", os.path.isdir(DOWNLOAD_DIR), "downloads/ 目录存在", DOWNLOAD_DIR)
    for sub in ("music_tmp", "music_covers"):
        p = os.path.join(DATA_DIR, sub)
        report("A", os.path.isdir(p), f"data/{sub}/ 目录存在", p)


# --------------------------------------------------------------------------- #
# [A2] 下载设置探测（v2 settings，契约 §11.1–§11.2）
# --------------------------------------------------------------------------- #
def _settings_match(a, b):
    """settings 三字段逐项一致。"""
    return all(a.get(k) == b.get(k) for k in ("download_mode", "force", "overwrite"))


def stage_a2(cli, args):
    section("[A2] 下载设置探测（v2 /api/music/settings）")

    r, j = cli.get_json("/api/music/settings")
    if r is None or not envelope_ok(j):
        code = r.status_code if r is not None else "无响应"
        report("A2", False, "GET /api/music/settings 可达（v2 模块已加载）",
               f"HTTP {code}")
        print("    [提示] 5002 未重启加载 v2，由 Organizer 重启后复跑；"
              "本轮未对 settings 做任何改动。")
        return

    orig = dict(j["data"])
    report("A2", {"download_mode", "force", "overwrite"} <= set(orig.keys()),
           "settings 三字段完整", str(orig))
    report("A2", orig.get("download_mode") in ALLOWED_DOWNLOAD_MODES,
           "download_mode 为合法值", str(orig.get("download_mode")))
    report("A2", orig.get("force") in ALLOWED_FORCE_MODES,
           "force 为合法值", str(orig.get("force")))
    report("A2", isinstance(orig.get("overwrite"), bool),
           "overwrite 为布尔值", str(orig.get("overwrite")))

    try:
        # 1) 切 earphone → GET 持久化 → 落盘文件核对
        print("  -- 切 download_mode=earphone")
        r, j = cli.post_json("/api/music/settings", {"download_mode": "earphone"})
        report("A2", envelope_ok(j), "POST 切 earphone 返回 ok",
               f"HTTP {r.status_code if r is not None else '?'} data={(j or {}).get('data')}")
        r, j = cli.get_json("/api/music/settings")
        cur = j["data"] if envelope_ok(j) else {}
        report("A2", cur.get("download_mode") == "earphone",
               "GET 复核 download_mode=earphone（持久化生效）", str(cur))

        file_obj = settings_from_file()
        report("A2", file_obj is not None, "data/music_settings.json 已落盘",
               SETTINGS_FILE)
        if file_obj is not None:
            report("A2", file_obj.get("download_mode") == "earphone",
                   "落盘文件 download_mode=earphone", str(file_obj))

        # 2) 非法值 → 400 + 中文 error，settings 不变
        print("  -- 非法 download_mode=xxxx")
        r, j = cli.post_json("/api/music/settings", {"download_mode": "xxxx"})
        bad_status = r is not None and r.status_code == 400
        err = (j or {}).get("error") or ""
        bad_envelope = isinstance(j, dict) and j.get("ok") is False and bool(err)
        cjk = any("一" <= ch <= "鿿" for ch in err)
        report("A2", bad_status and bad_envelope and cjk,
               "非法值返回 400 + 中文 error",
               f"HTTP {r.status_code if r is not None else '?'} error={err!r}")
        r, j = cli.get_json("/api/music/settings")
        cur = j["data"] if envelope_ok(j) else {}
        report("A2", cur.get("download_mode") == "earphone",
               "非法值被拒绝后 settings 保持不变", str(cur))

        # 3) force / overwrite 部分更新生效
        print("  -- POST force=mp3_320, overwrite=true")
        r, j = cli.post_json("/api/music/settings",
                             {"force": "mp3_320", "overwrite": True})
        report("A2", envelope_ok(j), "POST force/overwrite 返回 ok",
               f"data={(j or {}).get('data')}")
        r, j = cli.get_json("/api/music/settings")
        cur = j["data"] if envelope_ok(j) else {}
        report("A2", cur.get("force") == "mp3_320" and cur.get("overwrite") is True,
               "force=mp3_320 / overwrite=true 已生效", str(cur))
    finally:
        # 4) 还原原始 settings（异常也必须执行）
        print("  -- 还原原始 settings（try/finally）")
        restore_body = dict(orig) if orig else dict(DEFAULT_SETTINGS)
        r, j = cli.post_json("/api/music/settings", restore_body)
        report("A2", envelope_ok(j), "POST 还原原始 settings 返回 ok",
               str(restore_body))
        r, j = cli.get_json("/api/music/settings")
        cur = j["data"] if envelope_ok(j) else {}
        report("A2", _settings_match(cur, orig),
               "GET 复核 settings 已还原为原始值", f"orig={orig} cur={cur}")
        file_obj = settings_from_file()
        if file_obj is not None:
            report("A2", _settings_match(file_obj, orig),
                   "落盘文件与原始 settings 一致", str(file_obj))


# --------------------------------------------------------------------------- #
# [B] 真实搜索
# --------------------------------------------------------------------------- #
def parse_sse(resp):
    """解析 text/event-stream，返回 [(event, data_obj), ...]。"""
    events = []
    cur_event = None
    buf = []
    for raw in resp.iter_lines(decode_unicode=True):
        if raw is None:
            continue
        line = raw.rstrip("\r")
        if line == "":
            if cur_event is not None and buf:
                payload = "\n".join(buf)
                try:
                    events.append((cur_event, json.loads(payload)))
                except ValueError:
                    events.append((cur_event, payload))
            cur_event, buf = None, []
            continue
        if line.startswith("event:"):
            cur_event = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            buf.append(line.split(":", 1)[1].strip())
    return events


def stage_b(cli, args):
    section("[B] 真实搜索（只读；不下载大文件、不写 F:）")
    results = []
    first_track = None

    # B1. SSE 搜索咪咕
    print(f"  -- SSE 搜索 keyword={args.keyword!r} source=MiguMusicClient")
    t0 = time.time()
    try:
        r = cli.get(f"/api/music/search?q={requests.utils.quote(args.keyword)}"
                    "&sources=MiguMusicClient", stream=True, timeout=40)
        report("B", r.status_code in (200,), "搜索 SSE 响应 200", f"HTTP {r.status_code}")
        events = parse_sse(r)
        elapsed = time.time() - t0
        for ev, d in events:
            if ev == "result" and isinstance(d, dict):
                results.append(d)
        done_ev = [d for ev, d in events if ev == "done"]
        report("B", len(results) >= 1, "咪咕搜索返回 ≥1 条结果",
               f"count={len(results)} elapsed={elapsed:.2f}s")
        if done_ev:
            print(f"    done 事件：{done_ev[-1]}")
    except requests.RequestException as e:
        report("B", False, "搜索 SSE 连通", f"{type(e).__name__}: {e}")
        elapsed = time.time() - t0

    # B2. 必填字段完整率
    if results:
        miss_per = []
        for tr in results:
            miss = [k for k in PAYLOAD_REQUIRED if k not in tr or tr.get(k) in (None, "")]
            miss_per.append(miss)
        full = sum(1 for m in miss_per if not m)
        rate = full / len(results)
        report("B", rate >= 0.8, "结果必填字段完整率 ≥80%",
               f"{full}/{len(results)} 完整，示例缺失={miss_per[0]}")
        first_track = results[0]
        print(f"    首条：{first_track.get('song_name')} - {first_track.get('singers')} "
              f"token={first_track.get('token')}")
    else:
        report("B", False, "可取到首条结果做流/封面/歌词校验", "无结果")

    token = (first_track or {}).get("token")

    # B3. 试听流 Range 206/200 且字节数 > 0
    if token:
        print("  -- 试听流 Range 拉取")
        try:
            r = cli.get(f"/api/music/stream/{token}",
                        headers={"Range": "bytes=0-65535"}, timeout=30)
            ok = r.status_code in (200, 206) and len(r.content) > 0
            report("B", ok, "stream 响应 200/206 且字节数>0",
                   f"HTTP {r.status_code} bytes={len(r.content)}")
        except requests.RequestException as e:
            report("B", False, "stream 连通", f"{type(e).__name__}: {e}")

        # B4. 封面 / 歌词不 500
        for name, path in (("cover", f"/api/music/cover/{token}"),
                           ("lyric", f"/api/music/lyric/{token}")):
            try:
                r = cli.get(path, timeout=20)
                report("B", r.status_code != 500, f"{name} 接口未 500",
                       f"HTTP {r.status_code}")
            except requests.RequestException as e:
                report("B", False, f"{name} 连通", f"{type(e).__name__}: {e}")
    else:
        report("B", False, "无 token，跳过流/封面/歌词校验", "")

    # B5. 播放记录闭环：POST /api/music/play → history/plays 可见
    print("  -- 播放记录闭环")
    if first_track:
        r, j = cli.get_json("/api/music/history/plays?limit=200")
        before = set()
        if envelope_ok(j):
            before = {it.get("track_key") for it in j["data"].get("items", [])}
        r, j = cli.post_json("/api/music/play", {"track": first_track})
        played_key = None
        if envelope_ok(j):
            played_key = j["data"].get("track_key")
        report("B", envelope_ok(j), "POST /api/music/play 返回 ok",
               f"recorded={(j or {}).get('data', {}).get('recorded') if j else None}")
        time.sleep(0.3)
        r, j = cli.get_json("/api/music/history/plays?limit=200")
        after_keys = set()
        if envelope_ok(j):
            after_keys = {it.get("track_key") for it in j["data"].get("items", [])}
        visible = (played_key in after_keys) if played_key else False
        report("B", visible, "history/plays 中可见本次播放记录",
               f"track_key={played_key}")
        # 契约 §6.7：plays 删除为全量清空，无精准删除；明确提示污染
        new_keys = after_keys - before
        if new_keys:
            print("    [提示] 本次验收写入 1 条最近播放记录："
                  f"{sorted(new_keys)}；后端无按条删除接口，脚本不做清理。"
                  "若需要干净基线，Organizer 可调用 DELETE /api/music/history/plays 全量清空。")
    else:
        report("B", False, "无首条曲目，跳过 play 记录校验", "")

    # B6. 可选下载到本机（--download），测后删除文件
    if args.download and token:
        print("  -- 可选下载到本机（--download，测后删除）")
        r, j = cli.post_json("/api/music/download", {"token": token})
        dl_id = (j or {}).get("data", {}).get("download_id") if envelope_ok(j) else None
        report("B", bool(dl_id), "POST /api/music/download 返回 download_id", str(dl_id))
        dl_path = None
        if dl_id:
            for _ in range(60):
                r, j = cli.get_json(f"/api/music/download/{dl_id}")
                d = (j or {}).get("data") or {}
                if d.get("status") in ("done", "error"):
                    break
                time.sleep(0.5)
            report("B", d.get("status") == "done", "本机下载完成",
                   f"status={d.get('status')} name={d.get('name')}")
            dl_path = d.get("path")
        if dl_path and os.path.exists(dl_path):
            try:
                os.remove(dl_path)
                print(f"    [清理] 已删除本机下载文件：{dl_path}")
            except OSError as e:
                report("B", False, "下载临时文件清理", f"{dl_path} {e}")
    else:
        print("  [INFO] 未传 --download，跳过本机下载测试（默认不下载大文件）")

    return first_track


# --------------------------------------------------------------------------- #
# [C] 真机存到耳机闭环（仅 --write-f）
# --------------------------------------------------------------------------- #
TERMINAL_STATUSES = ("done", "error", "skipped")


def _order_audio_names(cli):
    r, j = cli.get_json("/api/order")
    if not envelope_ok(j):
        return None
    entries = j["data"].get("entries", [])
    return [e["name"] for e in entries
            if not e.get("is_dir") and not e.get("is_volume")]


def _find_job(st, job_id):
    """在 current / queue / records 中按 job id 精确查找。"""
    pools = [st.get("current")] + (st.get("queue") or []) + (st.get("records") or [])
    for job in pools:
        if job and job.get("id") == job_id:
            return job
    return None


def _wait_job(cli, job_id, timeout=300):
    """按 job id 轮询直到终态；返回 (job, 进度序列)。

    终态判定：records/current/queue 中该 id 的 status ∈ done/error/skipped；
    队列空闲且 queue 中已无该 id 时，再从 records 兜底找一次。
    """
    seq = []
    deadline = time.time() + timeout
    job = None
    while time.time() < deadline:
        r, j = cli.get_json("/api/music/earphone/status")
        if envelope_ok(j):
            st = j["data"]
            job = _find_job(st, job_id)
            if job:
                seq.append({
                    "status": job.get("status"),
                    "stage": job.get("stage"),
                    "progress": job.get("progress"),
                    "message": job.get("message"),
                })
            if job and job.get("status") in TERMINAL_STATUSES:
                return job, seq
            if not st.get("busy") and not st.get("queue"):
                # 队列空闲：records 里再兜底找一次该 job
                job = next((x for x in (st.get("records") or [])
                            if x.get("id") == job_id), None)
                if job:
                    seq.append({
                        "status": job.get("status"), "stage": job.get("stage"),
                        "progress": job.get("progress"), "message": job.get("message"),
                    })
                break
        time.sleep(0.4)
    return job, seq


def _restore_order(cli, orig_names, note="music_acceptance 验收清理恢复"):
    """恢复写前 48 首顺序。

    顺序：HTTP order/apply 原始名单 → 回滚本次传输产生的指定 backup_id
    （note 含「在线音乐存入」）→ 子进程 apply_order 兜底。
    禁止空 body 调 rollback（避免回滚到旧 backup）。
    """
    # 1) 优先 apply 写前名单（后端先备份再写盘并回读校验）
    r, j = cli.post_json("/api/order/apply",
                         {"names": orig_names, "note": note})
    if envelope_ok(j):
        print("    [还原] /api/order/apply 成功", str(j["data"])[:160])
        return True, "order/apply"
    print("    [WARN] order/apply 失败：",
          (j or {}).get("error") or (r.status_code if r is not None else "无响应"))

    # 2) 定位本次传输产生的 apply 备份（note 含「在线音乐存入」），按指定 backup_id 回滚
    backup_id = None
    r, j = cli.get_json("/api/order/history")
    if envelope_ok(j):
        items = j["data"].get("items", [])
        applies = [x for x in items
                   if x.get("kind") == "apply" and "在线音乐存入" in (x.get("note") or "")]
        applies.sort(key=lambda x: x.get("time", ""), reverse=True)
        if applies:
            backup_id = applies[0].get("backup_id")
    if backup_id:
        r, j = cli.post_json("/api/order/rollback", {"backup_id": backup_id})
        if envelope_ok(j):
            print("    [还原] rollback 指定 backup 成功", backup_id)
            return True, f"rollback:{backup_id}"
        print("    [WARN] rollback 指定备份失败：",
              (j or {}).get("error") or (r.status_code if r is not None else "无响应"))
    else:
        print("    [WARN] 未在 order/history 中找到「在线音乐存入」apply 备份")

    # 3) 子进程导入 backend.order.apply_order(原始名单) 兜底
    code = (
        "import sys, json; sys.path.insert(0, %r);"
        "from backend.order import apply_order;"
        "apply_order(json.loads(%r), note=%r)"
        % (ROOT, json.dumps(orig_names, ensure_ascii=False), note)
    )
    proc = subprocess.run([PYTHON_EXE, "-c", code], cwd=ROOT,
                          capture_output=True, text=True, timeout=120)
    if proc.returncode == 0:
        print("    [还原] 子进程 apply_order 完成")
        return True, "apply_order"
    print("    [ERROR] apply_order 失败：", (proc.stderr or proc.stdout or "")[:300])
    return False, "apply_order"


def stage_c(cli, args, first_track):
    section("[C] 真机存到耳机闭环（--write-f 已开启）")
    if not first_track:
        report("C", False, "阶段 B 未取到真实曲目，无法入队", "")
        return False

    r, j = cli.get_json("/api/device/status")
    if not envelope_ok(j) or not j["data"].get("connected"):
        report("C", False, "耳机已连接（F:），可执行真机写入",
               f"j={j}")
        return False
    dev = j["data"]
    drive_path = dev.get("drive_path")
    report("C", bool(drive_path), "取得耳机盘符路径", f"drive={dev.get('drive')} path={drive_path}")

    orig_names = _order_audio_names(cli)
    if orig_names is None:
        report("C", False, "读取 /api/order 原始顺序", "")
        return False
    report("C", len(orig_names) == 48, "写前基线为 48 首", f"count={len(orig_names)}")

    orig_snap = snapshot_drive(drive_path)
    report("C", len(orig_snap) == len(orig_names), "写前快照（名字+MD5）完成",
           f"files={len(orig_snap)}")

    added_name = None
    cleanup_done = False
    redline_ok = True

    try:
        # C1. 入队（force=auto, overwrite=false）
        print("  -- 入队传输")
        body = {"tracks": [first_track],
                "options": {"force": "auto", "overwrite": False}}
        r, j = cli.post_json("/api/music/earphone/enqueue", body)
        if not envelope_ok(j):
            report("C", False, "enqueue 返回 ok",
                   f"error={(j or {}).get('error')}")
            return False
        d = j["data"]
        jobs = d.get("jobs", [])
        rejected = d.get("rejected", [])
        report("C", len(jobs) >= 1 and not rejected, "任务已入队且未被拒绝",
               f"queued={d.get('queued')} rejected={rejected}")
        first_job_id = jobs[0].get("id") if jobs else None
        report("C", bool(first_job_id), "首条 job 已返回 id", str(first_job_id))

        # C2. 按返回的 job id 轮询进度（0.4s 间隔，最多 300s），记录完整进度序列
        print("  -- 轮询传输进度")
        terminal_job = None
        progress_seq = []
        if first_job_id:
            terminal_job, progress_seq = _wait_job(cli, first_job_id, timeout=300)
        if terminal_job is None:
            report("C", False, "传输在 300s 内到达终态", f"seq={len(progress_seq)}")

        report("C", terminal_job is not None, "拿到终态 job（按 job id 匹配）",
               f"id={first_job_id} status={(terminal_job or {}).get('status')}")
        if terminal_job:
            added_name = terminal_job.get("target_name")
            stages_seen = [p["stage"] for p in progress_seq if p.get("stage")]
            progs = [p["progress"] for p in progress_seq
                     if isinstance(p.get("progress"), (int, float))]
            mid = [p for p in progs if 0 < p < 100]
            report("C", terminal_job.get("status") == "done", "终态为 done",
                   f"stage={terminal_job.get('stage')} action={terminal_job.get('action')}")
            report("C", len(mid) >= 1 or len(set(stages_seen)) >= 2,
                   "出现真实中间阶段/中间进度（非 0→100 一步）",
                   f"stages={list(dict.fromkeys(stages_seen))} mid_progress={mid[:5]}")
            print("    进度序列：")
            for p in progress_seq:
                print(f"      {p['status']:<8} {p['stage']} {p['progress']} {p['message']}")

        # C3. 核对 F: 根目录文件、顺序末尾、曲库 49
        if added_name:
            on_disk = os.path.exists(os.path.join(drive_path, added_name))
            report("C", on_disk, "F: 根目录存在新文件", added_name)

            new_names = _order_audio_names(cli)
            order_ok = (new_names is not None and len(new_names) == len(orig_names) + 1
                        and new_names[-1] == added_name
                        and new_names[:len(orig_names)] == orig_names)
            report("C", order_ok, "顺序末尾为新文件，原 48 首相对顺序不变",
                   f"new_count={len(new_names) if new_names else '?'}")

            r, j = cli.get_json("/api/library?refresh=1")
            lib_count = (j or {}).get("data", {}).get("count") if envelope_ok(j) else None
            report("C", lib_count == 49, "曲库刷新后 count=49", f"count={lib_count}")

            # C4. 同一首再次 enqueue → skipped（按第二个 job 的 id 跟踪，不取 records[0]）
            print("  -- 重名跳过校验（再次 enqueue）")
            r, j = cli.post_json("/api/music/earphone/enqueue", body)
            skip_job_id = None
            if envelope_ok(j):
                skip_recs = (j["data"].get("jobs") or [])
                skip_job_id = skip_recs[0].get("id") if skip_recs else None
            report("C", bool(skip_job_id), "重复入队 job 已返回 id", str(skip_job_id))
            skip_job = None
            if skip_job_id:
                skip_job, _ = _wait_job(cli, skip_job_id, timeout=60)
            skipped = (skip_job is not None
                        and skip_job.get("status") == "skipped"
                        and skip_job.get("action") == "skipped_exists")
            report("C", skipped, "重复入队被标记 skipped / skipped_exists（已在耳机）",
                   f"id={skip_job_id} status={(skip_job or {}).get('status')} "
                   f"action={(skip_job or {}).get('action')} "
                   f"message={(skip_job or {}).get('message')}")
        else:
            report("C", False, "取得新增 target_name", "")

    finally:
        # C5. 清理还原：仅删本次新增文件 → 恢复原顺序 → 复核 48 首
        print("  -- 清理还原（try/finally）")
        try:
            # 等待队列空闲（busy=false 且 queue 为空）
            for _ in range(60):
                r, j = cli.get_json("/api/music/earphone/status")
                if envelope_ok(j) and not j["data"].get("busy") \
                        and not j["data"].get("queue"):
                    break
                time.sleep(0.5)

            # 仅删除不在原快照中的新增文件（兼容 (2) 改名，以实际 target_name 为准）
            if added_name and added_name not in orig_snap:
                p = os.path.join(drive_path, added_name)
                if os.path.exists(p):
                    try:
                        os.remove(p)
                        print(f"    [清理] 已删除本次新增文件：{added_name}")
                    except OSError as e:
                        redline_ok = False
                        report("C", False, "新增文件删除成功", f"{added_name} {e}")
                else:
                    print(f"    [清理] 新增文件已不在盘上：{added_name}")
            elif added_name:
                print(f"    [WARN] {added_name} 命中原快照，拒绝删除（红线保护）")

            # 恢复原顺序
            restored, how = _restore_order(cli, orig_names)
            report("C", restored, "原顺序已恢复", how)

            # 复核：名字顺序 + 每个文件 MD5 完全一致；曲库回到 48
            time.sleep(0.5)
            after_names = _order_audio_names(cli)
            after_snap = snapshot_drive(drive_path)
            name_ok = after_names == orig_names
            md5_ok = all(after_snap.get(n) == orig_snap.get(n) for n in orig_names) \
                and set(after_snap.keys()) == set(orig_snap.keys())
            report("C", name_ok, "清理后 48 首名字顺序与基线完全一致",
                   f"count={len(after_names) if after_names else '?'}")
            report("C", md5_ok, "清理后每个文件 MD5 与基线完全一致",
                   f"files={len(after_snap)}")
            r, j = cli.get_json("/api/library?refresh=1")
            lib_count = (j or {}).get("data", {}).get("count") if envelope_ok(j) else None
            report("C", lib_count == 48, "曲库刷新后回到 count=48", f"count={lib_count}")

            cleanup_done = name_ok and md5_ok and lib_count == 48
            if not (name_ok and md5_ok):
                redline_ok = False
                diff_names = [n for n in orig_names
                              if after_names is None or n not in after_names]
                print("    [差异] 顺序/名字：", diff_names)
                diff_md5 = [n for n in orig_names
                            if after_snap.get(n) != orig_snap.get(n)]
                print("    [差异] MD5：", diff_md5)
        except Exception as e:
            redline_ok = False
            report("C", False, "清理还原过程无异常", f"{type(e).__name__}: {e}")

    return redline_ok and cleanup_done


# --------------------------------------------------------------------------- #
# [F] v2 直存耳机闭环（POST /api/music/download target=earphone；仅 --write-f）
# --------------------------------------------------------------------------- #
def _download_list_names(cli):
    """本机 downloads/ 清单文件名集合（大小写不敏感）；不可达返回 None。"""
    r, j = cli.get_json("/api/music/downloads")
    if not envelope_ok(j):
        return None
    return {_ci(it.get("name")) for it in j["data"].get("items", [])}


def stage_f(cli, args, first_track):
    section("[F] v2 下载位置 + 直存耳机闭环（--write-f 已开启）")

    if not first_track:
        report("F", False, "阶段 B 未取到真实曲目，无法直存耳机", "")
        return False
    token = first_track.get("token")
    if not token:
        report("F", False, "首条曲目带 token", "")
        return False

    # 写前：设备连接 + 盘符 + 48 首基线
    r, j = cli.get_json("/api/device/status")
    if not envelope_ok(j) or not j["data"].get("connected"):
        report("F", False, "耳机已连接（F:），可执行真机写入", f"j={j}")
        return False
    dev = j["data"]
    drive_path = dev.get("drive_path")
    report("F", bool(drive_path), "取得耳机盘符路径",
           f"drive={dev.get('drive')} path={drive_path}")

    orig_names = _order_audio_names(cli)
    if orig_names is None:
        report("F", False, "读取 /api/order 原始顺序", "")
        return False
    report("F", len(orig_names) == 48, "写前基线为 48 首", f"count={len(orig_names)}")

    orig_snap, read_failed = snapshot_drive_timed(drive_path)
    report("F", len(read_failed) == 0, "写前快照 48 首 MD5 全部读取成功",
           f"failed={read_failed}")
    report("F", len(orig_snap) == len(orig_names), "写前快照（名字+MD5）完成",
           f"files={len(orig_snap)}")
    if read_failed:
        report("F", False, "存在 MD5 读取失败文件，中止写盘（红线保护）",
               str(read_failed))
        return False

    # 记录原始 settings（清理阶段还原）
    r, j = cli.get_json("/api/music/settings")
    orig_settings = dict(j["data"]) if envelope_ok(j) else dict(DEFAULT_SETTINGS)

    added_name = None
    cleanup_done = False
    redline_ok = True

    try:
        # F1. 设置 download_mode=earphone / force=auto / overwrite=false
        print("  -- 设置 download_mode=earphone")
        r, j = cli.post_json("/api/music/settings",
                             {"download_mode": "earphone",
                              "force": "auto", "overwrite": False})
        report("F", envelope_ok(j), "POST settings=earphone/auto/false 返回 ok",
               f"data={(j or {}).get('data')}")

        # F2. 记录本机 downloads 清单（耳机模式不得写 downloads/）
        dl_before = _download_list_names(cli)

        # F3. 真实下载到耳机：POST /api/music/download target=earphone
        print("  -- POST /api/music/download {target: earphone}")
        body = {"token": token, "target": "earphone",
                "options": {"force": "auto", "overwrite": False}}
        r, j = cli.post_json("/api/music/download", body)
        if not envelope_ok(j):
            report("F", False, "POST download target=earphone 返回 ok",
                   f"HTTP {r.status_code if r is not None else '?'} "
                   f"body={(j or {}).get('error') or (r.text[:160] if r is not None else '')}")
            return False
        d = j["data"]
        jobs = d.get("jobs", [])
        report("F", d.get("mode") == "earphone", "data.mode=earphone",
               f"mode={d.get('mode')}")
        report("F", (d.get("queued") or 0) >= 1, "data.queued>=1",
               f"queued={d.get('queued')} rejected={d.get('rejected')}")
        first_job_id = jobs[0].get("id") if jobs else None
        report("F", bool(first_job_id), "jobs[0].id 存在", str(first_job_id))

        dl_after = _download_list_names(cli)
        if dl_before is not None and dl_after is not None:
            new_dl = dl_after - dl_before
            report("F", not new_dl, "earphone 模式未向 downloads/ 新增文件",
                   f"new={sorted(new_dl)}")
        else:
            print("    [WARN] downloads 清单不可达，跳过 downloads 增量核对")

        # F4. 按 job id 轮询至终态（0.4s 间隔，≤300s）
        print("  -- 轮询传输进度")
        terminal_job, progress_seq = (None, [])
        if first_job_id:
            terminal_job, progress_seq = _wait_job(cli, first_job_id, timeout=300)
        report("F", terminal_job is not None, "拿到终态 job（按 job id 匹配）",
               f"id={first_job_id} status={(terminal_job or {}).get('status')}")
        if terminal_job is None:
            report("F", False, "传输在 300s 内到达终态", f"seq={len(progress_seq)}")
            return False

        added_name = terminal_job.get("target_name")
        stages_seen = [p["stage"] for p in progress_seq if p.get("stage")]
        progs = [p["progress"] for p in progress_seq
                 if isinstance(p.get("progress"), (int, float))]
        mid = [p for p in progs if 0 < p < 100]
        report("F", terminal_job.get("status") == "done", "终态为 done",
               f"stage={terminal_job.get('stage')} action={terminal_job.get('action')}")
        report("F", len(mid) >= 1 or len(set(stages_seen)) >= 2,
               "出现真实中间阶段/中间进度（非 0→100 一步）",
               f"stages={list(dict.fromkeys(stages_seen))} mid_progress={mid[:5]}")
        print("    进度序列：")
        for p in progress_seq:
            print(f"      {p['status']:<8} {p['stage']} {p['progress']} {p['message']}")

        # F5. F: 根目录文件 / 顺序末尾 / 相对顺序不变 / 曲库 49 / check 命中
        if added_name:
            on_disk = os.path.exists(os.path.join(drive_path, added_name))
            report("F", on_disk, "F: 根目录存在新文件", added_name)
            report("F", _ci(added_name) not in {_ci(n) for n in orig_snap},
                   "新文件名不在写前快照中（红线保护）", added_name)

            new_names = _order_audio_names(cli)
            order_ok = (new_names is not None
                        and len(new_names) == len(orig_names) + 1
                        and _ci(new_names[-1]) == _ci(added_name)
                        and order_equal(new_names[:len(orig_names)], orig_names))
            report("F", order_ok, "顺序末尾为新文件，原 48 首相对顺序不变",
                   f"new_count={len(new_names) if new_names else '?'}")

            r, j = cli.get_json("/api/library?refresh=1")
            lib_count = (j or {}).get("data", {}).get("count") if envelope_ok(j) else None
            report("F", lib_count == 49, "曲库刷新后 count=49", f"count={lib_count}")

            check_track = {"track_key": first_track.get("track_key"),
                           "song_name": first_track.get("song_name"),
                           "singers": first_track.get("singers"),
                           "ext": first_track.get("ext")}
            r, j = cli.post_json("/api/music/earphone/check", {"tracks": [check_track]})
            existing_map = (j or {}).get("data", {}).get("existing") or {}
            hit = envelope_ok(j) and first_track.get("track_key") in existing_map
            report("F", hit, "earphone/check 对应该曲命中 existing",
                   f"existing={existing_map}")
        else:
            report("F", False, "取得新增 target_name", "")
            return False

        # F6. 重复调用同一 download → 新 job 终态应为 skipped（已在耳机）
        print("  -- 重复 download 校验（应 skipped）")
        r, j = cli.post_json("/api/music/download",
                             {"token": token, "target": "earphone"})
        skip_job_id = None
        if envelope_ok(j):
            skip_jobs = (j["data"].get("jobs") or [])
            skip_job_id = skip_jobs[0].get("id") if skip_jobs else None
        report("F", bool(skip_job_id), "重复调用返回新 job id", str(skip_job_id))
        skip_job = None
        if skip_job_id:
            skip_job, _ = _wait_job(cli, skip_job_id, timeout=60)
        skipped = (skip_job is not None
                   and skip_job.get("status") == "skipped"
                   and skip_job.get("action") == "skipped_exists")
        report("F", skipped, "重复调用被标记 skipped / skipped_exists（已在耳机）",
               f"id={skip_job_id} status={(skip_job or {}).get('status')} "
               f"action={(skip_job or {}).get('action')} "
               f"message={(skip_job or {}).get('message')}")
    finally:
        # F7. 清理还原（try/finally，尽力执行）：删新增文件 → 恢复顺序 → 复核 48 首
        print("  -- 清理还原（try/finally）")
        try:
            # 等待队列空闲
            for _ in range(60):
                r, j = cli.get_json("/api/music/earphone/status")
                if envelope_ok(j) and not j["data"].get("busy") \
                        and not j["data"].get("queue"):
                    break
                time.sleep(0.5)

            # 仅删除不在写前快照中的新增文件（兼容 (2) 改名，以 job.target_name 为准）
            if added_name and _ci(added_name) not in {_ci(n) for n in orig_snap}:
                p = os.path.join(drive_path, added_name)
                if os.path.exists(p):
                    try:
                        os.remove(p)
                        print(f"    [清理] 已删除本次新增文件：{added_name}")
                    except OSError as e:
                        redline_ok = False
                        report("F", False, "新增文件删除成功", f"{added_name} {e}")
                else:
                    print(f"    [清理] 新增文件已不在盘上：{added_name}")
            elif added_name:
                print(f"    [WARN] {added_name} 命中原快照，拒绝删除（红线保护）")

            # 恢复原顺序（apply → 指定 backup rollback → 子进程兜底）
            restored, how = _restore_order(cli, orig_names,
                                            note="music_acceptance v2 清理恢复")
            report("F", restored, "原顺序已恢复", how)

            # 复核：名字顺序 + 每个文件 MD5（大小写不敏感）；无额外音频文件；曲库 48
            time.sleep(0.5)
            after_names = _order_audio_names(cli)
            after_snap, after_failed = snapshot_drive_timed(drive_path)
            name_ok = order_equal(after_names, orig_names) and names_equal(after_names, orig_names)
            md5_ok = (not after_failed
                      and all(md5_equal(after_snap.get(n), orig_snap.get(n)) for n in orig_names)
                      and names_equal(after_snap.keys(), orig_snap.keys()))
            report("F", name_ok, "清理后 48 首名字顺序与基线完全一致",
                   f"count={len(after_names) if after_names else '?'}")
            report("F", md5_ok, "清理后每个文件 MD5 与基线完全一致（大小写不敏感）",
                   f"files={len(after_snap)} failed={after_failed}")
            r, j = cli.get_json("/api/library?refresh=1")
            lib_count = (j or {}).get("data", {}).get("count") if envelope_ok(j) else None
            report("F", lib_count == 48, "曲库刷新后回到 count=48", f"count={lib_count}")

            cleanup_done = name_ok and md5_ok and lib_count == 48
            if not (name_ok and md5_ok):
                redline_ok = False
                diff_names = [n for n in orig_names
                              if after_names is None or _ci(n) not in {_ci(x) for x in after_names}]
                print("    [差异] 顺序/名字：", diff_names)
                diff_md5 = [n for n in orig_names
                            if not md5_equal(after_snap.get(n), orig_snap.get(n))]
                print("    [差异] MD5：", diff_md5)

            # 还原原始 settings（默认 local）
            r, j = cli.post_json("/api/music/settings", dict(orig_settings))
            restored_settings = envelope_ok(j)
            report("F", restored_settings, "settings 已还原为原始值",
                   str(orig_settings))

            # 尽力清空本次测试产生的传输记录（非致命）
            try:
                cli.post_json("/api/music/earphone/records/clear")
            except Exception:
                pass
        except Exception as e:
            redline_ok = False
            report("F", False, "清理还原过程无异常", f"{type(e).__name__}: {e}")

    return redline_ok and cleanup_done
def _listening_pids(port):
    """netstat 解析监听指定端口的 PID 集合。"""
    pids = set()
    try:
        out = subprocess.run(["netstat", "-ano"], capture_output=True, text=True,
                             timeout=20).stdout
        for line in out.splitlines():
            if f":{port} " in line and "LISTENING" in line.upper():
                parts = line.split()
                if parts:
                    try:
                        pids.add(int(parts[-1]))
                    except ValueError:
                        pass
    except Exception as e:
        print(f"  [WARN] netstat 解析失败：{e}")
    return pids


def stage_d(cli, args):
    section("[D] 重启验证")

    if not args.restart:
        print("  [INFO] 未传 --restart，不自动重启 5002（契约红线：自测阶段不主动重启）。")
        print("  [建议命令] Organizer 最终整合后手动重启：")
        print(f"      cd /d {ROOT}")
        print("      python app.py   （监听 127.0.0.1:5002）")
        print("  重启后复跑：python tests/music_acceptance.py  预期 [A] 两音乐模块 PASS")
        stage_pass["D"] += 1
        return

    # 自动重启：只动 5002，严禁触碰 5000
    print("  -- --restart：自动重启 5002（不触碰 5000 端口进程）")
    pids_5002 = _listening_pids(5002)
    pids_5000 = _listening_pids(5000)
    killable = pids_5002 - pids_5000
    report("D", bool(killable), "定位到 5002 监听 PID（且不在 5000 集合内）",
           f"5002={sorted(pids_5002)} 5000={sorted(pids_5000)}")

    for pid in sorted(killable):
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], timeout=20)
            print(f"    [重启] 已终止 PID {pid}")
        except Exception as e:
            report("D", False, f"终止 PID {pid}", f"{type(e).__name__}: {e}")
    time.sleep(1.5)

    # 后台启动 app.py，日志追加到 data/server.*.log
    os.makedirs(DATA_DIR, exist_ok=True)
    out_f = open(LOG_OUT, "a", encoding="utf-8")
    err_f = open(LOG_ERR, "a", encoding="utf-8")
    try:
        subprocess.Popen([PYTHON_EXE, "app.py"], cwd=ROOT,
                         stdout=out_f, stderr=err_f, stdin=subprocess.DEVNULL,
                         close_fds=True)
    except Exception as e:
        report("D", False, "后台启动 app.py", f"{type(e).__name__}: {e}")
        return

    # 等待 /api/ping 200 且含两音乐模块
    up = False
    for _ in range(60):
        time.sleep(1)
        r, j = cli.get_json("/api/ping")
        if envelope_ok(j):
            labels = [m.get("label", "") for m in j["data"].get("modules", [])]
            if "在线音乐" in labels and "在线音乐传输" in labels and not j["data"].get("failed"):
                up = True
                break
    report("D", up, "重启后 /api/ping 200 且两音乐模块已加载、failed 为空", "")

    r, j = cli.get_json("/api/device/status")
    connected = envelope_ok(j) and j["data"].get("connected")
    report("D", connected, "重启后设备仍 connected",
           f"drive={(j or {}).get('data', {}).get('drive')}")

    r, j = cli.get_json("/api/library?refresh=1")
    lib_count = (j or {}).get("data", {}).get("count") if envelope_ok(j) else None
    report("D", lib_count == 48, "重启后曲库 count=48", f"count={lib_count}")


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def main():
    ap = argparse.ArgumentParser(description="伽声管家 在线音乐真机验收脚本")
    ap.add_argument("--base-url", default="http://127.0.0.1:5002", help="服务地址")
    ap.add_argument("--keyword", default="晴天", help="搜索关键词（默认 晴天）")
    ap.add_argument("--download", action="store_true", help="可选：测本机下载到 downloads/，测后删文件")
    ap.add_argument("--write-f", action="store_true",
                    help="真机写 F: 闭环测试（默认关；未开启绝不写 F:）")
    ap.add_argument("--restart", action="store_true",
                    help="自动重启 5002 验证（默认关；不触碰 5000）")
    args = ap.parse_args()

    print("伽声管家 · 在线音乐真机验收")
    print(f"  base_url = {args.base_url}")
    print(f"  keyword  = {args.keyword}")
    print(f"  write-f  = {args.write_f}    restart = {args.restart}    download = {args.download}")
    print(f"  project  = {ROOT}")

    ref_before = stat_ref_db()
    if ref_before:
        print(f"  参考声轨库（只读对比）：{REF_DB} size={ref_before['size']} "
              f"mtime={time.strftime('%H:%M:%S', time.localtime(ref_before['mtime']))}")
    else:
        print(f"  [INFO] 参考声轨库不存在：{REF_DB}")

    cli = Client(args.base_url)

    stage_a(cli, args)
    stage_a2(cli, args)
    first_track = stage_b(cli, args)

    if args.write_f:
        stage_c(cli, args, first_track)
        stage_f(cli, args, first_track)
    else:
        section("[C] 真机存到耳机闭环")
        print("  [跳过] 已跳过（--write-f 未开启）；未对 F: 执行任何写入。")
        stage_pass["C"] += 1
        section("[F] v2 下载位置 + 直存耳机闭环")
        print("  [跳过] 已跳过（--write-f 未开启）；未对 F: 执行任何写入/删除/改顺序。")
        stage_pass["F"] += 1

    stage_d(cli, args)

    # 参考声轨库运行期前后对比（红线 #2）
    ref_after = stat_ref_db()
    ref_unchanged = (ref_before == ref_after)
    if ref_before is None and ref_after is None:
        ref_unchanged = True
    report("A", ref_unchanged, "参考声轨库 musicdl.db 在脚本运行期未被修改",
           f"before={ref_before} after={ref_after}")

    # 汇总
    section("验收汇总")
    total_pass = sum(stage_pass.values())
    total_fail = sum(stage_fail.values())
    for s in STAGES:
        print(f"  [{s}] PASS={stage_pass[s]} FAIL={stage_fail[s]}")
    print()

    # REDLINE 只反映红线安全（与功能验收 PASS/FAIL 解耦）：
    #   * 参考声轨库运行期未被改动；
    #   * --write-f 未开启时未触碰 F:；开启时 C/F 阶段清理还原全部通过（无残留/MD5 差异）。
    residue_clean = (stage_fail["C"] == 0 and stage_fail["F"] == 0) if args.write_f else True
    redline_ok = ref_unchanged and residue_clean
    print(f"ACCEPT PASS={total_pass} FAIL={total_fail}")
    print(f"REDLINE {'OK' if redline_ok else 'FAIL'}")
    if not ref_unchanged:
        print("  [红线] 参考声轨库 musicdl.db 在运行期被改动！")
    if args.write_f and not residue_clean:
        print("  [红线] F: 清理还原未全部通过，可能存在残留文件/顺序或 MD5 差异，见 [C]/[F] 失败项")
    if fail_labels:
        print("失败项：")
        for x in fail_labels:
            print("  -", x)

    sys.exit(1 if total_fail > 0 else 0)


if __name__ == "__main__":
    main()
