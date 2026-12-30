# -*- coding: utf-8 -*-
"""伽声管家 · 在线音乐功能 UI E2E（Selenium 无头 Chrome）。

依据契约：docs/音乐功能约定.md（§0 红线 / §6 API / §7 前端契约 / §8 自测边界）。

运行：
    python tests/music_e2e_ui.py [--base-url http://127.0.0.1:5002] [--q 晴天]

边界（红线）：
- 不写 F:（只校验 `.mt-earphone` 按钮存在，不点击真实入队）；
- 不删除/修改 F: 文件；不修改 5000 项目；不重启/不杀 5002 进程；
- 收藏 / 搜索历史测试后清理本次新增，不污染用户既有数据；
- 仅生成本文件与 docs/screenshots/music_*.png。

退出码：FAIL>0 → 1；全部通过 → 0。
"""
import argparse
import json
import os
import sys
import time
import warnings

import requests
from selenium import webdriver
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

warnings.filterwarnings("ignore")
try:
    import urllib3
    urllib3.disable_warnings()
except Exception:
    pass

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHOTS = os.path.join(ROOT, "docs", "screenshots")
os.makedirs(SHOTS, exist_ok=True)

# 浏览器 SEVERE 日志中允许忽略的已知噪音（仅 favicon 404）；被忽略项会在输出中列明
IGNORE_PATTERNS = [
    "favicon.ico",
    "favicon",
]

passed = 0
failed = []
skipped = []


def check(cond, label, extra=""):
    global passed
    if cond:
        passed += 1
        print(f"[PASS] {label}" + (f" | {extra}" if extra else ""))
    else:
        failed.append(label)
        print(f"[FAIL] {label}" + (f" | {extra}" if extra else ""))


def skip(label, reason=""):
    skipped.append(label)
    print(f"[SKIP] {label}" + (f" | {reason}" if reason else ""))


def shot(driver, name):
    p = os.path.join(SHOTS, name)
    driver.save_screenshot(p)
    print(f"    截图: {p}")
    return p


def els(driver, css):
    return driver.find_elements(By.CSS_SELECTOR, css)


def wait_present(driver, css, timeout=10):
    return WebDriverWait(driver, timeout).until(
        lambda d: d.find_elements(By.CSS_SELECTOR, css)
    )


def panel_id(mtab):
    return f"#music-panel-{mtab}"


# --------------------------------------------------------------------------
# v2 增量（§10–§13）：下载位置（本机 / 耳机 U 盘）
# --------------------------------------------------------------------------
def fetch_settings(base_url):
    """返回 (settings_dict|None, status_code|str)。"""
    try:
        r = requests.get(base_url + "/api/music/settings", timeout=8, verify=False)
        if r.status_code == 200:
            return (r.json().get("data") or {}), r.status_code
        return None, r.status_code
    except Exception as exc:
        return None, f"ERR {type(exc).__name__}: {exc}"


def _seg_state(driver, el_id):
    els_ = driver.find_elements(By.CSS_SELECTOR, f"#{el_id}")
    if not els_:
        return None
    el = els_[0]
    cls = el.get_attribute("class") or ""
    return {
        "active": "active" in cls,
        "aria_checked": el.get_attribute("aria-checked"),
        "title": el.get_attribute("title") or "",
    }


def _current_dl_title(driver):
    rows = driver.find_elements(By.CSS_SELECTOR, "#music-results .music-track")
    if not rows:
        return None
    btn = rows[0].find_elements(By.CSS_SELECTOR, ".mt-download")
    return btn[0].get_attribute("title") if btn else None


def _ensure_results(driver, keyword):
    """确保搜索结果行存在；返回可见行列表。"""
    sb = els(driver, '[data-mtab="search"]')
    if sb:
        sb[0].click()
        time.sleep(0.4)
    rows = [r for r in els(driver, "#music-results .music-track") if r.is_displayed()]
    if rows:
        return rows
    inp = els(driver, "#music-search-input")
    btn = els(driver, "#music-search-btn")
    if inp and btn:
        inp[0].clear()
        inp[0].send_keys(keyword)
        btn[0].click()
        try:
            wait_present(driver, "#music-results .music-track", timeout=45)
            return [r for r in els(driver, "#music-results .music-track") if r.is_displayed()]
        except TimeoutException:
            return []
    return []


# 伪 fetch：拦截 /api/music/download（精确匹配）与本机轮询占位，其余 URL 透传原 fetch。
# 仅记录调用 URL/body，不触达真实入队、不写 F:。
FAKE_FETCH_JS = """
window.__dlCalls = [];
window.__origFetch = window.fetch;
function __bodyString(b) { return (typeof b === 'string') ? b : String(b || ''); }
window.fetch = function (input, init) {
  var url = typeof input === 'string' ? input : (input && input.url) || '';
  var bodyStr = __bodyString(init && init.body);
  window.__dlCalls.push({ url: url, body: bodyStr });
  if (url === '/api/music/download') {
    var parsed = null;
    try { parsed = JSON.parse(bodyStr); } catch (e) {}
    var payload;
    if (parsed && parsed.target === 'earphone') {
      payload = { ok: true, data: {
        mode: 'earphone', jobs: [], queued: 0,
        rejected: [{ name: 'x', reason: '未检测到耳机' }],
        error: '未检测到伽声耳机，请先到「设备连接」页扫描设备'
      } };
    } else {
      payload = { ok: true, data: { download_id: 'stub-local', mode: 'local', status: 'done' } };
    }
    return Promise.resolve(new Response(JSON.stringify(payload),
      { status: 200, headers: { 'Content-Type': 'application/json' } }));
  }
  if (url.indexOf('/api/music/download/') === 0) {
    return Promise.resolve(new Response(JSON.stringify(
      { ok: true, data: { status: 'error', message: 'stub' } }),
      { status: 200, headers: { 'Content-Type': 'application/json' } }));
  }
  return window.__origFetch.apply(this, arguments);
};
"""

RESTORE_FETCH_JS = "window.fetch = window.__origFetch;"


def run_v2_hint_flow(driver, keyword):
    """耳机模式未连接引导条：伪 fetch 拦截后点首行下载，断言引导条/请求参数/无本机轮询。"""
    ear = els(driver, "#music-dl-target-earphone")
    if not ear:
        skip("v2: 未连接引导条", "earphone 控件缺失")
        return
    ear[0].click()
    time.sleep(1.0)

    rows = _ensure_results(driver, keyword)
    if not rows:
        skip("v2: 未连接引导条", "搜索无结果，无法点击下载")
        loc = els(driver, "#music-dl-target-local")
        if loc:
            loc[0].click()
        return

    driver.execute_script(FAKE_FETCH_JS)

    dl_btn = rows[0].find_elements(By.CSS_SELECTOR, ".mt-download")
    check(bool(dl_btn), "v2: 引导条场景首行存在 .mt-download")
    if not dl_btn:
        driver.execute_script(RESTORE_FETCH_JS)
        loc = els(driver, "#music-dl-target-local")
        if loc:
            loc[0].click()
        return
    dl_btn[0].click()

    # 引导条出现
    hint = els(driver, "#music-dl-hint")
    try:
        wait_present(driver, "#music-dl-hint", timeout=5)
        hint = els(driver, "#music-dl-hint")
        check(bool(hint), "v2: 未连接时出现 #music-dl-hint 引导条")
        hint_txt = hint[0].text.strip() if hint else ""
        check("未检测到耳机 U 盘" in hint_txt,
              "v2: 引导条文案含「未检测到耳机 U 盘」", hint_txt[:40])
        check(len(els(driver, "#music-dl-hint-retry")) == 1,
              "v2: 引导条含 #music-dl-hint-retry")
        check(len(els(driver, "#music-dl-hint-local")) == 1,
              "v2: 引导条含 #music-dl-hint-local")
        shot(driver, "music_07_dl_hint.png")
    except TimeoutException:
        check(False, "v2: 未连接时出现 #music-dl-hint 引导条", "超时")

    # 调用记录断言
    calls = driver.execute_script("return window.__dlCalls || []")
    post_calls = [c for c in calls if c.get("url") == "/api/music/download"]
    poll_calls = [c for c in calls if (c.get("url") or "").startswith("/api/music/download/")]
    check(len(post_calls) >= 1, "v2: 拦截到 POST /api/music/download",
          f"次数={len(post_calls)}")
    target_ok = options_ok = False
    body = None
    if post_calls:
        try:
            body = json.loads(post_calls[0].get("body") or "null")
            target_ok = body.get("target") == "earphone"
            options_ok = isinstance(body.get("options"), dict)
        except Exception:
            body = None
        check(target_ok, "v2: POST download body target==='earphone'", str(body)[:120])
        check(options_ok, "v2: POST download body 携带 options", str(body)[:120])
    check(len(poll_calls) == 0, "v2: 未发起 /api/music/download/<id> 本机轮询",
          f"poll={[c['url'] for c in poll_calls]}")

    # 可选：点「改存本机」→ 应 POST /api/music/settings 切 local（伪 fetch 下 download 走 stub）
    local_btn = els(driver, "#music-dl-hint-local")
    if local_btn:
        local_btn[0].click()
        time.sleep(1.0)
        calls2 = driver.execute_script("return window.__dlCalls || []")
        settings_calls = [c for c in calls2 if c.get("url") == "/api/music/settings"]
        check(len(settings_calls) >= 1,
              "v2(可选): 改存本机触发 POST /api/music/settings",
              f"次数={len(settings_calls)}")
        loc_mode = None
        if settings_calls:
            try:
                b = json.loads(settings_calls[-1].get("body") or "null")
                loc_mode = b.get("download_mode")
            except Exception:
                pass
        check(loc_mode == "local", "v2(可选): 改存本机 settings download_mode=local",
              str(loc_mode))

    # 恢复 fetch 与 local 模式（本次拦截不产生真实请求，不污染 settings）
    driver.execute_script(RESTORE_FETCH_JS)
    loc = els(driver, "#music-dl-target-local")
    if loc:
        loc[0].click()
        time.sleep(0.8)


def run_v2_dl_target_flow(driver, base_url, keyword):
    """v2 下载位置控件：默认态、持久化、title、未连接引导条。"""
    settings, status = fetch_settings(base_url)
    if settings is None:
        print(f"\n[提示] GET /api/music/settings 状态={status}，v2 下载位置功能尚未加载。")
        check(False, "v2: GET /api/music/settings 已就绪", f"status={status}")
        check(False, "v2: #music-download-target 控件存在", "settings 未就绪时无法进入交互")
        return

    nav = els(driver, '.nav-item[data-page="music"]')
    if nav:
        nav[0].click()
        time.sleep(1.5)

    target_el = els(driver, "#music-download-target")
    local_el = els(driver, "#music-dl-target-local")
    ear_el = els(driver, "#music-dl-target-earphone")
    note_el = els(driver, "#music-dl-target-note")

    check(len(target_el) == 1, "v2: 存在 #music-download-target")
    check(len(local_el) == 1, "v2: 存在 #music-dl-target-local")
    check(len(ear_el) == 1, "v2: 存在 #music-dl-target-earphone")
    check(bool(note_el) and bool(note_el[0].text.strip()),
          "v2: #music-dl-target-note 有文案",
          note_el[0].text.strip()[:30] if note_el else "")

    if not (local_el and ear_el):
        return

    lstate = _seg_state(driver, "music-dl-target-local")
    check(lstate and lstate["active"] and lstate["aria_checked"] == "true",
          "v2: 默认 local 选中(active + aria-checked=true)", str(lstate))

    # 截图：下载位置切换控件
    shot(driver, "music_06_dl_target.png")

    _ensure_results(driver, keyword)

    # ---- 切到 earphone ----
    ear_el[0].click()
    time.sleep(1.0)
    try:
        WebDriverWait(driver, 5).until(
            lambda d: bool(els(d, "#music-dl-target-earphone")) and
            "active" in (els(d, "#music-dl-target-earphone")[0].get_attribute("class") or ""))
    except TimeoutException:
        pass
    estate = _seg_state(driver, "music-dl-target-earphone")
    check(estate and estate["active"] and estate["aria_checked"] == "true",
          "v2: 切到 earphone 后选中态生效", str(estate))

    settings2, _ = fetch_settings(base_url)
    check(bool(settings2) and settings2.get("download_mode") == "earphone",
          "v2: GET settings 持久化为 earphone", str(settings2))

    t_ear = _current_dl_title(driver)
    check(t_ear == "下载到耳机 U 盘",
          "v2: earphone 下 .mt-download title=下载到耳机 U 盘", t_ear or "无结果行")

    # ---- 刷新后持久化 ----
    driver.refresh()
    time.sleep(2.0)
    nav = els(driver, '.nav-item[data-page="music"]')
    if nav:
        nav[0].click()
        time.sleep(1.8)
    try:
        wait_present(driver, "#music-download-target", timeout=8)
    except TimeoutException:
        pass
    estate2 = _seg_state(driver, "music-dl-target-earphone")
    check(estate2 and estate2["active"] and estate2["aria_checked"] == "true",
          "v2: 刷新后 earphone 仍 active（持久化生效）", str(estate2))
    lstate2 = _seg_state(driver, "music-dl-target-local")
    check(lstate2 and not lstate2["active"], "v2: 刷新后 local 未选中")

    # ---- 切回 local ----
    local_el2 = els(driver, "#music-dl-target-local")
    if local_el2:
        local_el2[0].click()
        time.sleep(1.0)
    settings3, _ = fetch_settings(base_url)
    check(bool(settings3) and settings3.get("download_mode") == "local",
          "v2: 切回 local 后 GET settings=local", str(settings3))
    lstate3 = _seg_state(driver, "music-dl-target-local")
    check(lstate3 and lstate3["active"], "v2: 切回 local 后选中态生效", str(lstate3))

    _ensure_results(driver, keyword)
    t_local = _current_dl_title(driver)
    check(t_local == "下载到本机",
          "v2: local 下 .mt-download title=下载到本机", t_local or "无结果行")

    # ---- 未连接引导条（伪 fetch 拦截，不触达真实入队）----
    run_v2_hint_flow(driver, keyword)


# --------------------------------------------------------------------------
# 服务可达性 / 模块注册探测
# --------------------------------------------------------------------------
def probe_service(base_url):
    """返回 dict：ping 内容、在线音乐模块是否已注册、sources 状态。"""
    info = {"ping": None, "music_loaded": False, "labels": [],
            "sources_status": None, "note": ""}
    try:
        r = requests.get(base_url + "/api/ping", timeout=8, verify=False)
        info["ping"] = r.json()
        data = info["ping"].get("data") or {}
        mods = data.get("modules") or []
        info["labels"] = [m.get("label", "") for m in mods]
        info["music_loaded"] = any("在线音乐" in lab for lab in info["labels"])
    except Exception as exc:
        info["note"] = f"/api/ping 请求失败：{type(exc).__name__}: {exc}"
    try:
        s = requests.get(base_url + "/api/music/sources", timeout=8, verify=False)
        info["sources_status"] = s.status_code
    except Exception as exc:
        info["sources_status"] = f"ERR {type(exc).__name__}: {exc}"
    return info


# --------------------------------------------------------------------------
# 浏览器错误收集（window.onerror / unhandledrejection 注入）
# --------------------------------------------------------------------------
ERR_COLLECTOR_JS = """
window.__capturedErrors = window.__capturedErrors || [];
window.addEventListener('error', function (ev) {
    try {
        window.__capturedErrors.push({
            msg: String(ev.message || ''),
            src: String(ev.filename || ''),
            line: ev.lineno || 0,
            col: ev.colno || 0
        });
    } catch (e) {}
});
window.addEventListener('unhandledrejection', function (ev) {
    try {
        var reason = ev.reason;
        window.__capturedErrors.push({
            msg: 'unhandledrejection: ' + (reason && reason.message ? reason.message : String(reason)),
            src: '', line: 0, col: 0
        });
    } catch (e) {}
});
"""


def classify_severe(log_message):
    """返回 (is_ignored, reason)。"""
    msg = log_message or ""
    for pat in IGNORE_PATTERNS:
        if pat in msg:
            return True, f"匹配已知噪音模式「{pat}」"
    return False, ""


def collect_console_errors(driver):
    """返回 (real_severe, ignored)，均为列表 [(label, message)]。"""
    real, ignored = [], []
    try:
        logs = driver.get_log("browser")
    except Exception:
        logs = []
    for log in logs:
        if log.get("level") != "SEVERE":
            continue
        msg = log.get("message", "")
        is_ignored, reason = classify_severe(msg)
        if is_ignored:
            ignored.append((reason, msg[:160]))
        else:
            real.append(("SEVERE", msg[:200]))
    # 注入脚本捕获的未捕获错误
    try:
        errs = driver.execute_script("return window.__capturedErrors || []")
    except Exception:
        errs = []
    for e in errs:
        real.append(("window.onerror", f"{e.get('msg','')} @ {e.get('src','')}:{e.get('line','')}"))
    return real, ignored


# --------------------------------------------------------------------------
# 在线音乐页交互主流程（仅后端模块已注册时执行）
# --------------------------------------------------------------------------
def run_interactive_flow(driver, base_url, keyword):
    # 2) 进入在线音乐页
    nav_music = els(driver, '.nav-item[data-page="music"]')
    if nav_music:
        nav_music[0].click()
        time.sleep(1.8)

    check(len(els(driver, "#music-search-input")) == 1, "存在 #music-search-input")
    check(len(els(driver, "#music-search-btn")) == 1, "存在 #music-search-btn")

    chips = els(driver, "#music-sources .music-source-chip")
    active_chips = [c for c in chips if "active" in (c.get_attribute("class") or "")]
    check(len(chips) == 13, "音源 chip 数量为 13", f"数量={len(chips)}")
    check(len(active_chips) == 1, "默认仅一个音源选中", f"active={len(active_chips)}")
    if active_chips:
        check(active_chips[0].get_attribute("data-source") == "MiguMusicClient",
              "默认选中音源为咪咕(MiguMusicClient)",
              active_chips[0].get_attribute("data-source"))

    mtab_ids = ["search", "favorites", "recent", "history", "queue"]
    for m in mtab_ids:
        check(len(els(driver, f'[data-mtab="{m}"]')) == 1, f"存在 tab {m}")
    shot(driver, "music_01_page.png")

    # 3) 切换各 tab，检查面板 active 且内容加载（空态或列表存在）
    panel_list_css = {
        "search": "#music-results",
        "favorites": "#music-favorites-list",
        "recent": "#music-recent-list",
        "history": "#music-history-list",
        "queue": "#music-queue-list",
    }
    for m in mtab_ids:
        tab = els(driver, f'[data-mtab="{m}"]')
        if not tab:
            check(False, f"tab {m} 可点击", "未找到按钮")
            continue
        tab[0].click()
        time.sleep(1.2)
        panel = els(driver, panel_id(m))
        panel_active = any("active" in (p.get_attribute("class") or "") for p in panel)
        check(panel_active, f"面板 {m} 处于 active 状态")
        content_ok = (els(driver, panel_list_css[m]) or els(driver, ".music-empty"))
        check(bool(content_ok), f"面板 {m} 已加载内容（列表或空态）")

    # 队列页专属控件
    queue_tab = els(driver, '[data-mtab="queue"]')
    if queue_tab:
        queue_tab[0].click()
        time.sleep(1.2)
    for css, label in [
        ("#music-force-select", "传输格式下拉"),
        ("#music-overwrite-check", "覆盖同名复选框"),
        ("#music-queue-status", "队列状态文案"),
        ("#music-queue-list", "队列列表"),
        ("#music-queue-cancel", "取消排队按钮"),
    ]:
        check(len(els(driver, css)) == 1, f"队列页存在 {label} ({css})")
    shot(driver, "music_02_queue.png")

    # 4) 真实搜索
    search_tab = els(driver, '[data-mtab="search"]')
    if search_tab:
        search_tab[0].click()
        time.sleep(0.8)

    # 记录搜索前已有历史关键词（清理阶段只删本次新增，不误删既有历史）
    pre_history = set()
    try:
        h = requests.get(base_url + "/api/music/history/search", timeout=8, verify=False)
        if h.ok:
            for it in (h.json().get("data") or {}).get("items") or []:
                if it.get("keyword"):
                    pre_history.add(it["keyword"])
    except Exception as exc:
        print(f"    [提示] 读取既有搜索历史失败（不阻断）: {exc}")

    inp = els(driver, "#music-search-input")
    btn = els(driver, "#music-search-btn")
    check(bool(inp) and bool(btn), "搜索输入框与按钮可用")
    rows = []
    if inp and btn:
        inp[0].clear()
        inp[0].send_keys(keyword)
        btn[0].click()
        # 等待结果出现（最多 45s）
        try:
            wait_present(driver, "#music-results .music-track", timeout=45)
            rows = els(driver, "#music-results .music-track")
            check(len(rows) > 0, "真实搜索返回结果曲目", f"条数={len(rows)}")
            if rows:
                first = rows[0]
                for css, label in [
                    (".mt-name", "歌名"),
                    (".mt-play", "试听按钮"),
                    (".mt-fav", "收藏按钮"),
                    (".mt-download", "下载按钮"),
                    (".mt-earphone", "存到耳机按钮(仅校验存在)"),
                ]:
                    check(len(first.find_elements(By.CSS_SELECTOR, css)) >= 1,
                          f"首行包含 {label} ({css})")
                status_txt = (els(driver, "#music-search-status")[0].text or "").strip() \
                    if els(driver, "#music-search-status") else ""
                check(bool(status_txt), "搜索状态文案有内容", status_txt[:40])
            shot(driver, "music_03_results.png")
        except TimeoutException:
            check(False, "45s 内搜索结果出现", "超时")

    # 5) 收藏闭环：收藏 → 我喜欢出现 → 取消收藏 → 恢复原状
    fav_target_name = ""
    fav_target_key = ""
    if rows:
        first = rows[0]
        fav_btn = first.find_elements(By.CSS_SELECTOR, ".mt-fav")
        name_el = first.find_elements(By.CSS_SELECTOR, ".mt-name")
        fav_target_name = name_el[0].text.strip() if name_el else ""
        fav_target_key = first.get_attribute("data-track-key") or ""
        check(bool(fav_btn), "首行存在收藏按钮")
        if fav_btn:
            before_cls = fav_btn[0].get_attribute("class") or ""
            before_title = fav_btn[0].get_attribute("title") or ""
            fav_btn[0].click()
            # 等接口返回后按钮状态变化（active 类或 title 变化），最多 5s
            deadline = time.time() + 5.0
            changed = False
            while time.time() < deadline:
                time.sleep(0.3)
                cur_list = els(driver, "#music-results .music-track")
                if cur_list:
                    cur_btn = cur_list[0].find_elements(By.CSS_SELECTOR, ".mt-fav")
                    if cur_btn:
                        cls = cur_btn[0].get_attribute("class") or ""
                        title = cur_btn[0].get_attribute("title") or ""
                        if "active" in cls or title != before_title:
                            changed = True
                            break
            check(changed, "收藏点击后按钮状态变化(active/title)",
                  f"before={before_cls} | title={before_title}")

            # 切到我喜欢，确认该曲出现
            fav_tab = els(driver, '[data-mtab="favorites"]')
            if fav_tab:
                fav_tab[0].click()
                time.sleep(1.5)
            fav_rows = els(driver, "#music-favorites-list .music-track")
            hit = None
            for r in fav_rows:
                rk = r.get_attribute("data-track-key") or ""
                rn = (r.find_elements(By.CSS_SELECTOR, ".mt-name")[0].text.strip()
                      if r.find_elements(By.CSS_SELECTOR, ".mt-name") else "")
                if (fav_target_key and rk == fav_target_key) or (fav_target_name and rn == fav_target_name):
                    hit = r
                    break
            check(hit is not None, "我喜欢列表出现刚收藏的曲目",
                  fav_target_name[:24])

            # 取消收藏，恢复原状
            if hit is not None:
                unfav = hit.find_elements(By.CSS_SELECTOR, ".mt-fav")
                if unfav:
                    unfav[0].click()
                    time.sleep(1.5)
                fav_tab = els(driver, '[data-mtab="favorites"]')
                if fav_tab:
                    fav_tab[0].click()
                    time.sleep(1.2)
                fav_rows_after = els(driver, "#music-favorites-list .music-track")
                still = None
                for r in fav_rows_after:
                    rk = r.get_attribute("data-track-key") or ""
                    rn = (r.find_elements(By.CSS_SELECTOR, ".mt-name")[0].text.strip()
                          if r.find_elements(By.CSS_SELECTOR, ".mt-name") else "")
                    if (fav_target_key and rk == fav_target_key) or (fav_target_name and rn == fav_target_name):
                        still = r
                        break
                check(still is None, "取消收藏后我喜欢列表已恢复原状",
                      fav_target_name[:24])
            shot(driver, "music_04_favorites.png")

    # 6) 搜索历史：本次关键词应出现；只删本次新增，不盲清既有历史
    hist_tab = els(driver, '[data-mtab="history"]')
    if hist_tab:
        hist_tab[0].click()
        time.sleep(1.5)
    hist_items = els(driver, "#music-history-list .mh-item")
    our_item = None
    for it in hist_items:
        kw = it.get_attribute("data-keyword") or ""
        kw_txt = (it.find_elements(By.CSS_SELECTOR, ".mh-keyword")[0].text.strip()
                  if it.find_elements(By.CSS_SELECTOR, ".mh-keyword") else "")
        if kw == keyword or keyword in kw_txt:
            our_item = it
            break
    check(our_item is not None, "搜索历史出现本次关键词", keyword)

    if our_item is not None:
        if keyword in pre_history:
            skip("删除本次搜索历史", f"关键词「{keyword}」在测试前已存在，保留以避免误删既有历史")
        else:
            del_btn = our_item.find_elements(By.CSS_SELECTOR, ".mh-del")
            if del_btn:
                del_btn[0].click()
                time.sleep(1.2)
            else:
                clear_btn = els(driver, "#music-history-clear")
                print(f"    [提示] 未找到单条删除按钮，将走「清空历史」；测试前既有历史 {len(pre_history)} 条")
                if clear_btn:
                    clear_btn[0].click()
                    time.sleep(1.2)
            # 复核本次关键词已移除
            hist_after = els(driver, "#music-history-list .mh-item")
            gone = True
            for it in hist_after:
                kw = it.get_attribute("data-keyword") or ""
                kw_txt = (it.find_elements(By.CSS_SELECTOR, ".mh-keyword")[0].text.strip()
                          if it.find_elements(By.CSS_SELECTOR, ".mh-keyword") else "")
                if kw == keyword or keyword in kw_txt:
                    gone = False
                    break
            check(gone, "本次搜索历史已清理", keyword)

    # 7) 播放条：先播一首 F: 曲库曲目，再播在线曲目
    # 7a) F: 曲库
    lib_nav = els(driver, '.nav-item[data-page="library"]')
    check(bool(lib_nav), "可回到曲库页播放 F: 曲目")
    if lib_nav:
        lib_nav[0].click()
        time.sleep(1.8)
        lib_rows = els(driver, "#page-library .song-row")
        preview = None
        if lib_rows:
            preview = lib_rows[0].find_elements(By.CSS_SELECTOR, '[data-act="preview"]')
        if preview:
            preview[0].click()
            time.sleep(2.0)
            bar = els(driver, "#player-bar")
            bar_cls = bar[0].get_attribute("class") if bar else ""
            pb_name = (els(driver, "#pb-name")[0].text.strip()
                       if els(driver, "#pb-name") else "")
            audio_state = driver.execute_script(
                "const a=document.getElementById('audio');"
                "return {paused:a.paused, t:a.currentTime,"
                "err:a.error?a.error.code:null};")
            check("hidden" not in bar_cls, "F: 曲目试听：播放条可见", pb_name[:30])
            check(bool(pb_name), "F: 曲目试听：#pb-name 有内容", pb_name[:30])
            check(audio_state["err"] is None, "F: 曲目试听：<audio> 无报错",
                  f"err={audio_state['err']} t={audio_state['t']:.2f}")
            # 关闭试听
            close_btn = els(driver, "#pb-close")
            if close_btn:
                close_btn[0].click()
                time.sleep(0.6)
        else:
            skip("F: 曲目试听", f"曲库行={len(lib_rows)}，未找到试听按钮（设备可能未扫描）")

    # 7b) 在线曲目播放
    music_nav = els(driver, '.nav-item[data-page="music"]')
    if music_nav:
        music_nav[0].click()
        time.sleep(1.2)

    # 先切回 search 面板：此前可能停留在 favorites/history 面板，
    # 隐藏面板（display:none）里的结果行仍在 DOM 中，直接点击会 ElementNotInteractable。
    sb = els(driver, '[data-mtab="search"]')
    if sb:
        sb[0].click()
        time.sleep(0.6)
    try:
        WebDriverWait(driver, 5).until(
            lambda d: any("active" in (p.get_attribute("class") or "")
                          for p in els(d, "#music-panel-search")))
    except TimeoutException:
        pass

    # 回到搜索结果（若结果已被刷新则重新搜索）；只取可见面板内的行
    online_rows = [r for r in els(driver, "#music-results .music-track") if r.is_displayed()]
    if not online_rows:
        inp2 = els(driver, "#music-search-input")
        btn2 = els(driver, "#music-search-btn")
        if inp2 and btn2:
            inp2[0].clear()
            inp2[0].send_keys(keyword)
            btn2[0].click()
            try:
                wait_present(driver, "#music-results .music-track", timeout=45)
                online_rows = [r for r in els(driver, "#music-results .music-track") if r.is_displayed()]
            except TimeoutException:
                online_rows = []
    if online_rows:
        play_btn = online_rows[0].find_elements(By.CSS_SELECTOR, ".mt-play")
        check(bool(play_btn), "在线结果存在试听按钮")
        visible_play = play_btn[0] if play_btn else None
        if visible_play is not None and not visible_play.is_displayed():
            visible_play = None
        check(visible_play is not None, "在线试听按钮处于可见面板内")
        if visible_play is not None:
            visible_play.click()
            time.sleep(2.0)
            pb_name = (els(driver, "#pb-name")[0].text.strip()
                       if els(driver, "#pb-name") else "")
            pb_artist = (els(driver, "#pb-artist")[0].text.strip()
                         if els(driver, "#pb-artist") else "")
            src = driver.execute_script(
                "return document.getElementById('audio').src || ''")
            audio_state = driver.execute_script(
                "const a=document.getElementById('audio');"
                "return {paused:a.paused, t:a.currentTime,"
                "err:a.error?a.error.code:null};")
            check(bool(pb_name), "在线曲目：#pb-name 已更新", pb_name[:30])
            check(bool(pb_artist), "在线曲目：#pb-artist 显示歌手/来源", pb_artist[:30])
            check("/api/music/stream/" in src or "/api/music/local/" in src,
                  "在线曲目：audio.src 走 music stream/local", src[:60])
            check(audio_state["err"] is None, "在线曲目：<audio> 无报错",
                  f"err={audio_state['err']} t={audio_state['t']:.2f}")
            shot(driver, "music_05_playing.png")
    else:
        skip("在线曲目播放", "搜索结果为空，无法点击在线试听")

    # 7c) 队列页无横向溢出
    qtab = els(driver, '[data-mtab="queue"]')
    if qtab:
        qtab[0].click()
        time.sleep(1.0)
        dims = driver.execute_script(
            "return {sw: document.documentElement.scrollWidth,"
            " iw: window.innerWidth};")
        check(dims["sw"] <= dims["iw"] + 2, "队列页无横向溢出",
              f"scrollWidth={dims['sw']} innerWidth={dims['iw']}")

    # 8) v2 增量：下载位置（本机 / 耳机 U 盘）
    run_v2_dl_target_flow(driver, base_url, keyword)


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="伽声管家 在线音乐 UI E2E")
    ap.add_argument("--base-url", default="http://127.0.0.1:5002")
    ap.add_argument("--q", default="晴天", help="真实搜索关键词，默认「晴天」")
    args = ap.parse_args()
    base_url = args.base_url.rstrip("/")
    keyword = args.q

    print("=" * 60)
    print(f" 在线音乐 UI E2E  base-url={base_url}  q={keyword}")
    print("=" * 60)

    # 1) 先探活后端模块注册状态
    info = probe_service(base_url)
    print(f"[探测] ping 模块标签: {info['labels']}")
    print(f"[探测] /api/music/sources 状态: {info['sources_status']}")
    if info["note"]:
        print(f"[探测] {info['note']}")

    # v2 增量探测：/api/music/settings 是否就绪（404 表示 v2 尚未随 5002 加载）
    v2_not_ready = False
    try:
        sr = requests.get(base_url + "/api/music/settings", timeout=8, verify=False)
        v2_not_ready = sr.status_code != 200
        print(f"[探测] /api/music/settings 状态: {sr.status_code}")
    except Exception as exc:
        v2_not_ready = True
        print(f"[探测] /api/music/settings 请求失败: {type(exc).__name__}: {exc}")

    opts = webdriver.ChromeOptions()
    opts.add_argument("--headless=new")
    opts.add_argument("--window-size=1440,1000")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--autoplay-policy=no-user-gesture-required")
    opts.add_argument("--lang=zh-CN")
    opts.set_capability("goog:loggingPrefs", {"browser": "ALL"})
    driver = webdriver.Chrome(options=opts)

    service_not_ready = False
    try:
        driver.get(base_url)
        time.sleep(3.0)
        driver.execute_script(ERR_COLLECTOR_JS)

        # 骨架可达性：无论后端是否就绪，都先确认首页可打开、导航与音乐页容器存在
        title = driver.title or ""
        check(title.startswith("伽声管家"), "首页可打开且标题正确", title)
        nav_music = els(driver, '.nav-item[data-page="music"]')
        check(len(nav_music) == 1, "导航存在「在线音乐」入口", f"数量={len(nav_music)}")
        page_music = els(driver, "#page-music")
        check(len(page_music) == 1, "DOM 存在 #page-music 容器", f"数量={len(page_music)}")
        check(len(els(driver, "#pb-artist")) == 1, "DOM 存在 #pb-artist 播放条歌手位")

        if not info["music_loaded"]:
            service_not_ready = True
            print("\n[警告] /api/ping 未包含「在线音乐」模块：5002 尚未重启加载新模块。")
            print("       按契约 §8 仅做页面骨架可达性检查，以下在线音乐交互步骤不执行。")
            check(False, "服务已重启并注册「在线音乐」模块",
                  f"ping 模块={info['labels']}；sources={info['sources_status']}")
            shot(driver, "music_01_page.png")
        else:
            run_interactive_flow(driver, base_url, keyword)

        # 收尾：防御性还原 download_mode=local（若 v2 已就绪），避免污染用户设置
        try:
            r = requests.get(base_url + "/api/music/settings", timeout=8, verify=False)
            if r.ok:
                data = r.json().get("data") or {}
                if data.get("download_mode") != "local":
                    requests.post(base_url + "/api/music/settings",
                                  json={"download_mode": "local"},
                                  timeout=8, verify=False)
                    print("[收尾] 已将 download_mode 还原为 local")
        except Exception as exc:
            print(f"[收尾] 还原 settings 失败（不阻断）: {exc}")

        # 控制台错误（未就绪 / 交互场景均统计一次）
        real, ignored = collect_console_errors(driver)
        print("\n--- 控制台噪音（已忽略） ---")
        if ignored:
            for reason, msg in ignored:
                print(f"    [忽略] {reason} | {msg}")
        else:
            print("    无")
        check(not real, "浏览器控制台 0 个真实 SEVERE / 未捕获错误",
              str(real)[:400])

    finally:
        driver.quit()

    print(f"\n===== PASS={passed}  FAIL={len(failed)}  SKIP={len(skipped)} =====")
    if failed:
        print("FAILED:")
        for f in failed:
            print("  - " + f)
    if service_not_ready:
        print("\n[结论] 5002 尚未重启加载在线音乐模块；请由 Organizer 重启 5002 后重跑本脚本。")
    elif v2_not_ready:
        print("\n[结论] /api/music/settings 404 或前端 v2 控件缺失：5002 尚未加载 v2 下载位置增量；")
        print("       请由 Organizer 重启 5002 后重跑本脚本（脚本未自行重启/杀进程）。")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
