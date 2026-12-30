# -*- coding: utf-8 -*-
"""伽声管家 · 曲库页「删除耳机 U 盘歌曲」UI E2E（Selenium 无头 Chrome）。

依据契约：docs/音乐功能约定.md §15（v3：删除耳机 U 盘歌曲）。

运行：
    python tests/library_delete_e2e_ui.py [--base-url http://127.0.0.1:5002]

铁律（红线）：
- 绝不真实删除 F: 任何歌曲：全程用 `driver.execute_script` 包装 `window.fetch`，
  拦截 `POST /api/library/delete`、必要时的 `GET /api/library`、`GET /api/music/earphone/status`，
  其余 URL 透传原 fetch；被测文件名仅作为 mock 数据，请求绝不发到真实后端删除接口；
- 不修改 /api/music/settings，不改动 5000 项目，不重启/不杀 5002 进程；
- 仅生成本文件与 docs/screenshots/library_del_*.png。

退出码：FAIL>0 → 1；全部通过 → 0。
"""
import argparse
import copy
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

# 浏览器 SEVERE 日志中允许忽略的已知噪音（favicon 404 等）；被忽略项会在输出中列明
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


def wait_toast(driver, needle, timeout=5):
    """等待出现文本含 needle 的 toast；返回 toast 文本或 None。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        for t in els(driver, "#toast-wrap .toast"):
            txt = t.text or ""
            if needle in txt:
                return txt
        time.sleep(0.2)
    return None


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


def collect_console_errors(driver):
    real, ignored = [], []
    try:
        logs = driver.get_log("browser")
    except Exception:
        logs = []
    for log in logs:
        if log.get("level") != "SEVERE":
            continue
        msg = log.get("message", "")
        matched = next((p for p in IGNORE_PATTERNS if p in msg), None)
        if matched:
            ignored.append((f"匹配已知噪音模式「{matched}」", msg[:160]))
        else:
            real.append(("SEVERE", msg[:200]))
    try:
        errs = driver.execute_script("return window.__capturedErrors || []")
    except Exception:
        errs = []
    for e in errs:
        real.append(("window.onerror", f"{e.get('msg','')} @ {e.get('src','')}:{e.get('line','')}"))
    return real, ignored


# --------------------------------------------------------------------------
# 伪 fetch 拦截层（JS 注入浏览器；保存原 fetch，测后恢复）
# --------------------------------------------------------------------------
INSTALL_MOCK_JS = """
window.__calls = [];
window.__origFetch = window.fetch;
window.__mock = {
  deleteStatus: 200,
  deleteBody: null,
  deleteDelay: 0,
  libraryBody: null,
  statusBody: null,
  deleteCount: 0
};
function __resp(body, status) {
  return Promise.resolve(new Response(JSON.stringify(body), {
    status: status || 200,
    headers: { 'Content-Type': 'application/json' }
  }));
}
window.fetch = function (input, init) {
  var url = typeof input === 'string' ? input : (input && input.url) || '';
  var method = (init && init.method) || 'GET';
  var body = init && init.body;
  var bodyStr = (typeof body === 'string') ? body : String(body || '');
  window.__calls.push({ method: method, url: url, body: bodyStr });
  if (url === '/api/library/delete' && method === 'POST') {
    window.__mock.deleteCount++;
    return new Promise(function (resolve) {
      setTimeout(function () {
        resolve(__resp(window.__mock.deleteBody, window.__mock.deleteStatus));
      }, window.__mock.deleteDelay || 0);
    });
  }
  if (url === '/api/library' && method === 'GET') {
    if (window.__mock.libraryBody) return __resp(window.__mock.libraryBody, 200);
    return window.__origFetch.apply(this, arguments);
  }
  if (url === '/api/music/earphone/status') {
    if (window.__mock.statusBody) return __resp(window.__mock.statusBody, 200);
    return window.__origFetch.apply(this, arguments);
  }
  return window.__origFetch.apply(this, arguments);
};
"""

RESTORE_FETCH_JS = "window.fetch = window.__origFetch;"

STATUS_BUSY_TRUE = {
    "ok": True,
    "data": {
        "busy": True, "counts": {}, "current": None, "queue": [], "records": [],
        "total_count": 0, "done_count": 0, "failed_count": 0, "skipped_count": 0,
        "overall_progress": 0.0, "earphone": {"connected": True},
    },
}
STATUS_BUSY_FALSE = {
    "ok": True,
    "data": {
        "busy": False, "counts": {}, "current": None, "queue": [], "records": [],
        "total_count": 0, "done_count": 0, "failed_count": 0, "skipped_count": 0,
        "overall_progress": 0.0, "earphone": {"connected": True},
    },
}


def set_mock(driver, **kw):
    """更新浏览器内 mock 配置。kw: deleteStatus/deleteBody/deleteDelay/libraryBody/statusBody。"""
    driver.execute_script(
        "var m = arguments[0]; Object.keys(m).forEach(function(k){ window.__mock[k] = m[k]; });",
        kw,
    )


def delete_calls(driver):
    return [c for c in driver.execute_script("return window.__calls || []")
            if c.get("url") == "/api/library/delete" and c.get("method") == "POST"]


def parse_delete_body(call):
    try:
        return json.loads(call.get("body") or "null")
    except Exception:
        return None


def row_names(driver):
    return [r.get_attribute("data-name") or "" for r in els(driver, ".song-row")]


def wait_modal(driver, timeout=5):
    """等待确认弹窗出现；超时返回空列表（不抛异常）。"""
    try:
        wait_present(driver, "#lib-delete-confirm", timeout=timeout)
    except TimeoutException:
        pass
    return els(driver, "#lib-delete-confirm")


def mock_library_body(real_lib, removed):
    """基于真实 GET /api/library 载荷生成去掉 removed 名单后的 mock 响应。"""
    data = copy.deepcopy(real_lib)
    kept = [it for it in data.get("items", []) if it.get("name") not in removed]
    data["items"] = kept
    data["count"] = len(kept)
    return {"ok": True, "data": data}


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------
def run_flow(driver, base_url):
    # 先取真实曲库载荷（仅用于构造 mock GET /api/library；不写盘、不删真实文件）
    real_lib = None
    try:
        r = requests.get(base_url + "/api/library", timeout=10, verify=False)
        if r.ok:
            real_lib = (r.json().get("data") or {})
    except Exception as exc:
        print(f"    [提示] 读取真实 /api/library 失败（不阻断）: {exc}")

    driver.get(base_url + "/#/library")
    time.sleep(2.5)
    driver.execute_script(ERR_COLLECTOR_JS)

    rows = els(driver, ".song-row")
    check(len(rows) > 0, "曲库页渲染后 .song-row 数 > 0", f"行数={len(rows)}")
    if not rows:
        skip("曲库删除交互", "无歌曲行，无法继续断言")
        return

    del_btns = els(driver, ".lib-del-btn")
    checks = els(driver, ".lib-row-check")
    bar = els(driver, "#lib-delete-bar")
    select_all = els(driver, "#lib-select-all")
    sel_count = els(driver, "#lib-selected-count")
    batch_btn = els(driver, "#lib-batch-delete")
    tip = els(driver, ".lib-delete-tip")

    v3_ready = len(del_btns) == len(rows) and len(bar) == 1

    check(len(del_btns) == len(rows), "v3: .lib-del-btn 数量 == 行数",
          f"按钮={len(del_btns)} 行={len(rows)}")
    check(len(checks) == len(rows), "v3: .lib-row-check 数量 == 行数",
          f"勾选框={len(checks)} 行={len(rows)}")
    check(len(bar) == 1, "v3: #lib-delete-bar 存在")
    check(len(select_all) == 1, "v3: #lib-select-all 存在")
    check(len(sel_count) == 1, "v3: #lib-selected-count 存在")
    check(len(batch_btn) == 1, "v3: #lib-batch-delete 存在")
    check(len(tip) == 1, "v3: .lib-delete-tip 存在")

    if not v3_ready:
        check(False, "v3: 曲库删除控件已随 5002 前端加载",
              "新按钮/批量条缺失；当前 5002 可能尚未重启加载 v3，待 Organizer 重启后复跑")
        skip("单首/批量/busy/409 删除交互", "v3 控件未就绪")
        return

    # 行内按钮文案 / title 逐条核对
    title_ok = True
    text_ok = True
    for b in del_btns:
        if b.get_attribute("title") != "从耳机 U 盘永久删除":
            title_ok = False
        if (b.text or "").strip() != "删除":
            text_ok = False
    check(text_ok, "v3: 行内删除按钮文案为「删除」")
    check(title_ok, "v3: 行内删除按钮 title=从耳机 U 盘永久删除")

    cnt_txt = sel_count[0].text.strip()
    check("已选 0 首" in cnt_txt, "v3: #lib-selected-count 初始「已选 0 首」", cnt_txt)
    batch_disabled = batch_btn[0].get_attribute("disabled") is not None
    check(batch_disabled, "v3: #lib-batch-delete 初始禁用")
    check("删除所选（0）" in (batch_btn[0].text or ""),
          "v3: 批量按钮初始文案「删除所选（0）」", batch_btn[0].text.strip())

    # 安装伪 fetch 拦截层
    driver.execute_script(INSTALL_MOCK_JS)
    n0 = len(row_names(driver))
    removed_names = []

    # ---------- 2) 单首删除-取消：不发请求、列表不变 ----------
    first_name = row_names(driver)[0]
    els(driver, ".lib-del-btn")[0].click()
    confirm = wait_modal(driver)
    if not confirm:
        skip("取消场景: 确认弹窗", "未找到 #lib-delete-confirm")
    else:
        modal = confirm[0]
        modal_txt = modal.text or ""
        check(first_name in modal_txt, "取消场景: 弹窗文本含被删文件名", first_name)
        check("永久删除" in modal_txt, "取消场景: 弹窗含「永久删除」")
        check("不进回收站" in modal_txt, "取消场景: 弹窗含「不进回收站」")
        items = modal.find_elements(By.CSS_SELECTOR, ".lib-del-list .lib-del-item")
        check(len(items) >= 1, "取消场景: .lib-del-list 有 .lib-del-item", f"条数={len(items)}")
        shot(driver, "library_del_01_confirm.png")

        cancel = modal.find_elements(By.CSS_SELECTOR, '[data-act="cancel"]')
        if cancel:
            cancel[0].click()
            time.sleep(0.6)
        check(len(wait_modal(driver, timeout=3)) == 0, "取消场景: 弹窗已关闭")
        pre_calls = delete_calls(driver)
        check(len(pre_calls) == 0, "取消场景: 未发起任何 /api/library/delete 请求",
              f"calls={len(pre_calls)}")
        check(len(row_names(driver)) == n0, "取消场景: 列表行数不变", f"行数={len(row_names(driver))}")

    # ---------- 3) 单首删除-确认（mock 成功） ----------
    if real_lib is None:
        skip("单首删除-确认", "缺少真实曲库载荷，无法构造 mock GET /api/library")
    else:
        remaining1 = n0 - 1
        set_mock(driver,
                 deleteStatus=200,
                 deleteDelay=600,
                 deleteBody={
                     "ok": True, "msg": "已删除 1 首",
                     "data": {
                         "deleted": [{"name": first_name, "size": 0}],
                         "failed": [], "deleted_count": 1, "failed_count": 0,
                         "remaining": remaining1,
                     },
                 },
                 libraryBody=mock_library_body(real_lib, [first_name]),
                 statusBody=None)
        removed_names.append(first_name)

        btns = els(driver, ".lib-del-btn")
        if not btns:
            skip("单首删除-确认", "无删除按钮")
        else:
            btns[0].click()
            confirm = wait_modal(driver)
            check(bool(confirm), "单首场景: 确认框出现")
            ok_btn = els(driver, '#lib-delete-confirm [data-act="ok"]')
            check(bool(ok_btn), "单首场景: 确认框存在「永久删除」按钮")
            if ok_btn:
                ok_btn[0].click()

        # 等待期间：按钮 disabled 或 loading（防重复点击）
        loading_ok = False
        deadline = time.time() + 2.0
        while time.time() < deadline:
            b = els(driver, ".lib-del-btn")[0] if els(driver, ".lib-del-btn") else None
            if b and (b.get_attribute("disabled") is not None or "loading" in (b.get_attribute("class") or "")):
                loading_ok = True
                break
            time.sleep(0.1)
        check(loading_ok, "单首场景: 请求期间删除按钮 disabled/loading")

        calls = delete_calls(driver)
        body = parse_delete_body(calls[0]) if calls else None
        names = body.get("names") if isinstance(body, dict) else None
        check(names == [first_name], "单首场景: POST body names==[该文件名]", str(names))

        toast_txt = wait_toast(driver, f"已删除 1 首，剩余 {remaining1} 首", timeout=6)
        check(bool(toast_txt), "单首场景: toast 含「已删除 1 首，剩余 N 首」", toast_txt or "无")

        # 等待列表刷新
        deadline = time.time() + 6.0
        while time.time() < deadline:
            if len(row_names(driver)) == remaining1:
                break
            time.sleep(0.3)
        after_names = row_names(driver)
        check(len(after_names) == remaining1, "单首场景: 页面行数变为剩余数", f"行数={len(after_names)}")
        check(first_name not in after_names, "单首场景: 被删行已消失")
        foot = els(driver, "#lib-foot")
        foot_txt = foot[0].text if foot else ""
        check(str(remaining1) in foot_txt, "单首场景: #lib-foot 含剩余数量", foot_txt.strip())

        all_calls = driver.execute_script("return window.__calls || []")
        scan_calls = [c for c in all_calls if "/api/library/scan" in c.get("url", "")
                      or "refresh=1" in c.get("url", "")]
        check(len(scan_calls) == 0, "单首场景: 未调用 /api/library/scan 或 refresh=1",
              f"calls={[c['url'] for c in scan_calls]}")

    # ---------- 4) 批量：全选 / 取消全选 / 选 2 行 ----------
    m = len(row_names(driver))
    if m < 2:
        skip("批量删除", f"当前剩余行数={m}，不足 2 行")
    else:
        batch_btn = els(driver, "#lib-batch-delete")
        sel_count = els(driver, "#lib-selected-count")
        sa = els(driver, "#lib-select-all")[0]
        sa.click()
        time.sleep(0.5)
        row_checks = els(driver, ".lib-row-check")
        all_checked = all(c.get_attribute("checked") is not None for c in row_checks)
        check(all_checked, "批量场景: 全选后所有 .lib-row-check 选中", f"勾选={len(row_checks)}")
        batch_enabled = batch_btn[0].get_attribute("disabled") is None
        check(batch_enabled, "批量场景: 全选后 #lib-batch-delete 启用")
        check(f"删除所选（{m}）" in (batch_btn[0].text or ""),
              "批量场景: 批量按钮文案「删除所选（n）」", batch_btn[0].text.strip())
        check(f"已选 {m} 首" in (sel_count[0].text or ""),
              "批量场景: 已选计数「已选 n 首」", sel_count[0].text.strip())

        sa.click()  # 取消全选
        time.sleep(0.5)
        check(batch_btn[0].get_attribute("disabled") is not None,
              "批量场景: 取消全选后批量按钮禁用")

        # 只勾前 2 行
        two = row_checks[:2]
        two_names = [c.get_attribute("data-name") or "" for c in two]
        two[0].click(); two[1].click()
        time.sleep(0.5)
        check("删除所选（2）" in (batch_btn[0].text or ""),
              "批量场景: 选 2 行后文案「删除所选（2）」", batch_btn[0].text.strip())
        check("已选 2 首" in (sel_count[0].text or ""),
              "批量场景: 选 2 行后计数「已选 2 首」", sel_count[0].text.strip())
        shot(driver, "library_del_02_batch.png")

        batch_btn[0].click()
        confirm = wait_modal(driver)
        if not confirm:
            skip("批量场景: 确认弹窗", "未找到 #lib-delete-confirm")
        else:
            modal = confirm[0]
            items = modal.find_elements(By.CSS_SELECTOR, ".lib-del-list .lib-del-item")
            item_names = [it.text or "" for it in items]
            check(len(items) == 2, "批量场景: 确认框 .lib-del-item 为 2 条", f"条数={len(items)}")
            name_hit = all(any(n in x for x in item_names) for n in two_names)
            check(name_hit, "批量场景: 确认框含两个文件名", str(item_names))

            remaining2 = m - 2
            set_mock(driver,
                     deleteStatus=200,
                     deleteDelay=600,
                     deleteBody={
                         "ok": True, "msg": "已删除 2 首",
                         "data": {
                             "deleted": [{"name": n, "size": 0} for n in two_names],
                             "failed": [], "deleted_count": 2, "failed_count": 0,
                             "remaining": remaining2,
                         },
                     },
                     libraryBody=mock_library_body(real_lib, removed_names + two_names))
            removed_names += two_names

            ok_btn = els(driver, '#lib-delete-confirm [data-act="ok"]')
            if ok_btn:
                ok_btn[0].click()
            calls = delete_calls(driver)
            body = parse_delete_body(calls[-1]) if calls else None
            names = body.get("names") if isinstance(body, dict) else None
            check(names == two_names, "批量场景: POST body names 为这 2 项", str(names))

            toast_txt = wait_toast(driver, f"已删除 2 首，剩余 {remaining2} 首", timeout=6)
            check(bool(toast_txt), "批量场景: toast 含「已删除 2 首，剩余 N 首」", toast_txt or "无")
            deadline = time.time() + 6.0
            while time.time() < deadline:
                if len(row_names(driver)) == remaining2:
                    break
                time.sleep(0.3)
            check(len(row_names(driver)) == remaining2, "批量场景: 页面行数变为剩余数",
                  f"行数={len(row_names(driver))}")

    # ---------- 5) busy：传输中禁删 ----------
    set_mock(driver, statusBody=STATUS_BUSY_TRUE)
    busy_ok = False
    deadline = time.time() + 3.0
    while time.time() < deadline:
        btns = els(driver, ".lib-del-btn")
        batch_btn = els(driver, "#lib-batch-delete")
        all_disabled = btns and all(b.get_attribute("disabled") is not None for b in btns)
        titles_ok = btns and all(b.get_attribute("title") == "正在传输歌曲，请稍后再删" for b in btns)
        batch_off = bool(batch_btn) and batch_btn[0].get_attribute("disabled") is not None
        busy_note = els(driver, "#lib-busy-note")
        note_visible = bool(busy_note) and busy_note[0].is_displayed()
        if all_disabled and titles_ok and batch_off and note_visible:
            busy_ok = True
            break
        time.sleep(0.3)
    check(busy_ok, "busy: 传输中所有删除按钮/批量按钮禁用、title 提示、busy-note 可见")
    shot(driver, "library_del_03_busy.png")

    set_mock(driver, statusBody=STATUS_BUSY_FALSE)
    restored = False
    deadline = time.time() + 3.0
    while time.time() < deadline:
        btns = els(driver, ".lib-del-btn")
        enabled = btns and all(b.get_attribute("disabled") is None for b in btns)
        titles_ok = btns and all(b.get_attribute("title") == "从耳机 U 盘永久删除" for b in btns)
        busy_note = els(driver, "#lib-busy-note")
        note_hidden = not busy_note or not busy_note[0].is_displayed()
        if enabled and titles_ok and note_hidden:
            restored = True
            break
        time.sleep(0.3)
    check(restored, "busy: 非 busy 后按钮恢复可点、title 复原、busy-note 隐藏")

    # ---------- 6) 409 错误：toast 中文错误、按钮恢复、无重试 ----------
    if row_names(driver):
        before = driver.execute_script("return window.__mock.deleteCount || 0")
        set_mock(driver,
                 deleteStatus=409,
                 deleteBody={"ok": False, "error": "正在传输歌曲，请等待传输完成后再删除"},
                 statusBody=None)
        rows_now = els(driver, ".lib-del-btn")
        if rows_now:
            rows_now[0].click()
            wait_modal(driver)
            ok_btn = els(driver, '#lib-delete-confirm [data-act="ok"]')
            if ok_btn:
                ok_btn[0].click()
        toast_txt = wait_toast(driver, "正在传输歌曲，请等待传输完成后再删除", timeout=6)
        check(bool(toast_txt), "409: toast 显示中文错误", toast_txt or "无")
        time.sleep(0.6)
        after = driver.execute_script("return window.__mock.deleteCount || 0")
        check(after - before == 1, "409: 未重试（该次仅 1 次 POST）",
              f"before={before} after={after}")
        btn = els(driver, ".lib-del-btn")
        if btn:
            check(btn[0].get_attribute("disabled") is None, "409: 按钮恢复非 disabled")

    # ---------- 7) 失败明细（可选加分） ----------
    if row_names(driver):
        set_mock(driver,
                 deleteStatus=200,
                 deleteBody={
                     "ok": True,
                     "data": {
                         "deleted": [],
                         "failed": [{"name": "x.mp3", "error": "文件不存在于耳机 U 盘根目录"}],
                         "deleted_count": 0, "failed_count": 1,
                         "remaining": len(row_names(driver)),
                     },
                 })
        rows_now = els(driver, ".lib-del-btn")
        if rows_now:
            rows_now[0].click()
            wait_modal(driver)
            ok_btn = els(driver, '#lib-delete-confirm [data-act="ok"]')
            if ok_btn:
                ok_btn[0].click()
        toast_txt = wait_toast(driver, "x.mp3", timeout=6)
        check(bool(toast_txt) and "文件不存在" in (toast_txt or ""),
              "失败明细: toast 含失败文件名与原因", toast_txt or "无")

    # 恢复 fetch、关闭残留弹窗
    driver.execute_script(RESTORE_FETCH_JS)
    if els(driver, "#lib-delete-confirm"):
        close = els(driver, '#lib-delete-confirm [data-act="cancel"]')
        if close:
            close[0].click()
        time.sleep(0.3)


def main():
    ap = argparse.ArgumentParser(description="伽声管家 曲库删除耳机歌曲 UI E2E")
    ap.add_argument("--base-url", default="http://127.0.0.1:5002")
    args = ap.parse_args()
    base_url = args.base_url.rstrip("/")

    print("=" * 60)
    print(f" 曲库删除 UI E2E  base-url={base_url}")
    print("=" * 60)

    opts = webdriver.ChromeOptions()
    opts.add_argument("--headless=new")
    opts.add_argument("--window-size=1440,1000")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--autoplay-policy=no-user-gesture-required")
    opts.add_argument("--lang=zh-CN")
    opts.set_capability("goog:loggingPrefs", {"browser": "ALL"})
    driver = webdriver.Chrome(options=opts)

    try:
        run_flow(driver, base_url)

        real, ignored = collect_console_errors(driver)
        print("\n--- 控制台噪音（已忽略） ---")
        if ignored:
            for reason, msg in ignored:
                print(f"    [忽略] {reason} | {msg}")
        else:
            print("    无")
        check(not real, "浏览器控制台 0 个真实 SEVERE / 未捕获错误", str(real)[:400])
    finally:
        driver.quit()

    print(f"\n===== PASS={passed}  FAIL={len(failed)}  SKIP={len(skipped)} =====")
    if failed:
        print("FAILED:")
        for f in failed:
            print("  - " + f)
    if failed:
        print("\n[结论] 存在失败项；若为 v3 控件缺失导致，待 Organizer 重启 5002 加载 v3 前端后复跑。")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
