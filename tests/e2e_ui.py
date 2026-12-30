# -*- coding: utf-8 -*-
"""整合联调：用无头 Chrome 打开 127.0.0.1:5002，逐页渲染、交互、截图并检查控制台错误。

运行：python tests/e2e_ui.py
截图输出：docs/screenshots/*.png
"""
import os
import sys
import time

import requests
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait

BASE = "http://127.0.0.1:5002"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHOTS = os.path.join(ROOT, "docs", "screenshots")
os.makedirs(SHOTS, exist_ok=True)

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


def shot(driver, name):
    p = os.path.join(SHOTS, name)
    driver.save_screenshot(p)
    return p


opts = webdriver.ChromeOptions()
opts.add_argument("--headless=new")
opts.add_argument("--window-size=1440,1000")
opts.add_argument("--disable-gpu")
opts.add_argument("--autoplay-policy=no-user-gesture-required")
opts.add_argument("--lang=zh-CN")
opts.set_capability("goog:loggingPrefs", {"browser": "ALL"})
driver = webdriver.Chrome(options=opts)
try:
    driver.get(BASE)
    time.sleep(3.0)

    def goto(page, wait=1.6):
        driver.find_element(By.CSS_SELECTOR, f'.nav-item[data-page="{page}"]').click()
        time.sleep(wait)

    # ---------- 总览 ----------
    overview = driver.find_element(By.ID, "page-overview").text
    check(driver.title.startswith("伽声管家"), "页面标题", driver.title)
    check("F:" in overview and "FAT32" in overview, "总览显示设备/FAT32 状态",
          overview.replace("\n", " ")[:80])
    check("USBAudio" in overview or "耳机" in overview, "总览显示耳机端点/USB 音频信息")
    shot(driver, "01_overview.png")

    # ---------- 扫描设备 / 重新连接设备 按钮 ----------
    scan_btns = driver.find_elements(By.CSS_SELECTOR, "#page-overview [data-scan]")
    scan_texts = [b.text.strip() for b in scan_btns]
    check(len(scan_btns) >= 2 and any("扫描设备" in t for t in scan_texts) and any("重新连接设备" in t for t in scan_texts),
          "总览存在「扫描设备」+「重新连接设备」按钮", f"数量={len(scan_btns)} 文案={scan_texts[:4]}")
    # 点击「扫描设备」：立即进入“正在扫描…”且按钮禁用
    target = [b for b in scan_btns if "扫描设备" in b.text][0]
    driver.execute_script("arguments[0].click();", target)
    time.sleep(0.25)
    busy_btns = driver.find_elements(By.CSS_SELECTOR, "#page-overview [data-scan]")
    busy_texts = [b.text.strip() for b in busy_btns]
    busy_disabled = all(b.get_attribute("disabled") is not None for b in busy_btns) if busy_btns else False
    check(any("正在扫描" in t for t in busy_texts), "点击后显示“正在扫描…”", str(busy_texts[:2]))
    check(busy_disabled, "扫描期间按钮禁用（防重复点击）", f"disabled={busy_disabled}")
    # 等待扫描完成（真实设备在线，约 0.6~1.5s）
    deadline = time.time() + 8.0
    while time.time() < deadline:
        cur = driver.find_elements(By.CSS_SELECTOR, "#page-overview [data-scan]")
        if cur and any("扫描设备" in b.text for b in cur):
            break
        time.sleep(0.15)
    time.sleep(0.6)
    ov_after = driver.find_element(By.ID, "page-overview").text
    check("已连接" in ov_after or "已找到" in ov_after or "扫码" in ov_after, "扫描完成后回到总览并显示设备信息", ov_after.replace("\n", " ")[:60])
    check("按键接口" in ov_after and "已连接" in ov_after, "设备卡显示「按键接口 · 已连接」", "")
    check("个条目" in ov_after or "49" in ov_after, "设备卡显示 49 个条目", "")
    check("上次扫描" in ov_after, "设备卡显示上次扫描时间/次数", "")
    toast_txt = driver.find_element(By.ID, "toast-wrap").text if driver.find_elements(By.ID, "toast-wrap") else ""
    check("已连接" in toast_txt and "F:" in toast_txt, "扫描成功 toast 显示设备信息与盘符", toast_txt.replace("\n", " ")[:60])
    shot(driver, "12_overview_after_scan.png")
    # 再点「重新连接设备」（同一套交互），等待完成
    rc = [b for b in driver.find_elements(By.CSS_SELECTOR, "#page-overview [data-scan]") if "重新连接设备" in b.text]
    # （注意：设备卡与顶栏均有按钮，取第一个）
    check(bool(rc), "扫描后「重新连接设备」按钮可用")
    if rc:
        driver.execute_script("arguments[0].click();", rc[0])
        time.sleep(0.25)
        rc_busy = [b.text.strip() for b in driver.find_elements(By.CSS_SELECTOR, "#page-overview [data-scan]")]
        check(any("正在重连" in t for t in rc_busy), "点击「重新连接设备」显示“正在重连…”", str(rc_busy[:2]))
        deadline = time.time() + 8.0
        while time.time() < deadline:
            cur = driver.find_elements(By.CSS_SELECTOR, "#page-overview [data-scan]")
            if cur and any("重新连接设备" in b.text for b in cur):
                break
            time.sleep(0.15)
        time.sleep(0.5)
        ks = requests.get(BASE + "/api/keys/status", timeout=10).json()["data"]
        check(ks.get("listening") is True and ks.get("connected") is True, "重新连接后按键监听仍在线",
              f"listening={ks.get('listening')} connected={ks.get('connected')}")
    # 扫描后切到曲库 / 顺序 / 音频 / 按键页均正常渲染
    goto("library", 1.6)
    check(len(driver.find_elements(By.CSS_SELECTOR, "#page-library .song-row")) == 48, "扫描后曲库仍渲染 48 行")
    goto("order", 1.6)
    check(len(driver.find_elements(By.CSS_SELECTOR, "#page-order .ord-row")) == 48, "扫描后顺序页仍渲染 48 行")
    goto("audio", 1.4)
    check("USBAudio1.0" in driver.find_element(By.ID, "page-audio").text, "扫描后音频页正常")
    goto("keys", 1.4)
    check("监听" in driver.find_element(By.ID, "page-keys").text, "扫描后按键页正常")
    goto("overview", 1.4)

    # ---------- 曲库 ----------
    goto("library", 2.0)
    rows = driver.find_elements(By.CSS_SELECTOR, "#page-library .song-row")
    check(len(rows) == 48, "曲库渲染 48 行", f"rows={len(rows)}")
    shot(driver, "02_library.png")

    # 点击第一行打开详情抽屉
    rows[0].click()
    time.sleep(1.0)
    drawer_text = driver.find_element(By.ID, "drawer").text if driver.find_elements(By.ID, "drawer") else ""
    check("兼容性" in drawer_text and "完整元数据" in drawer_text, "点击曲目打开详情抽屉",
          drawer_text.replace("\n", " ")[:70])
    shot(driver, "03_library_drawer.png")
    driver.find_element(By.ID, "drawer-close").click()
    time.sleep(0.6)

    # 收藏切换（点击 → 后端 PATCH → 再点还原）
    first_name = rows[0].get_attribute("data-name")
    fav_btn = rows[0].find_element(By.CSS_SELECTOR, '[data-act="fav"]')
    fav_btn.click()
    time.sleep(0.8)
    lib = requests.get(BASE + "/api/library", timeout=30).json()["data"]["items"]
    fav_state = [it for it in lib if it["name"] == first_name][0]["favorite"]
    check(fav_state is True, "点击收藏星标后端已持久化 favorite=True", first_name[:24])
    rows[0].find_element(By.CSS_SELECTOR, '[data-act="fav"]').click()
    time.sleep(0.8)
    lib = requests.get(BASE + "/api/library", timeout=30).json()["data"]["items"]
    check([it for it in lib if it["name"] == first_name][0]["favorite"] is False, "再点收藏星标已还原")

    # 试听
    rows[0].find_element(By.CSS_SELECTOR, '[data-act="preview"]').click()
    time.sleep(2.0)
    bar = driver.find_element(By.ID, "player-bar")
    bar_cls = bar.get_attribute("class") or ""
    pb_name = driver.find_element(By.ID, "pb-name").text
    audio_state = driver.execute_script(
        "const a=document.getElementById('audio');return {paused:a.paused, t:a.currentTime, src:a.currentSrc, dur:a.duration, err:a.error?a.error.code:null};")
    check("hidden" not in bar_cls and first_name[:10] in pb_name, "试听：底部播放条出现且曲名正确", pb_name[:36])
    check(audio_state["t"] > 0 or audio_state["paused"] is False, "试听：<audio> 真实开始播放（走 /api/library/stream）",
          f"t={audio_state['t']:.2f}s paused={audio_state['paused']} err={audio_state['err']}")
    shot(driver, "04_player_playing.png")
    driver.find_element(By.ID, "pb-toggle").click()   # 暂停
    time.sleep(0.5)
    driver.find_element(By.ID, "pb-close").click()    # 关闭试听
    time.sleep(0.6)

    # ---------- 播放顺序 ----------
    goto("order", 1.8)
    ord_rows = driver.find_elements(By.CSS_SELECTOR, "#page-order .ord-row")
    check(len(ord_rows) == 48, "播放顺序页渲染 48 行", f"rows={len(ord_rows)}")
    shot(driver, "05_order.png")

    # 点击"预览差异"→ 弹窗应显示 0 处变化
    preview_btn = [b for b in driver.find_elements(By.CSS_SELECTOR, "#page-order button") if "预览差异" in b.text]
    check(bool(preview_btn), "播放顺序页存在「预览差异」按钮")
    if preview_btn:
        preview_btn[0].click()
        time.sleep(1.2)
        modal_text = driver.find_element(By.ID, "modal-root").text
        check("预览" in modal_text or "变化" in modal_text or "0" in modal_text, "预览差异弹窗有内容",
              modal_text.replace("\n", " ")[:70])
        shot(driver, "06_order_preview_modal.png")
        # 关闭弹窗（信息框"知道了" / 确认框"取消"）
        btns = driver.find_elements(By.CSS_SELECTOR, '#modal-root [data-act="ok"], #modal-root [data-act="cancel"]')
        if btns:
            btns[-1].click()
            time.sleep(0.5)

    # 上移第 2 行 → 检查未保存改动提示 → 撤销
    if len(ord_rows) >= 2:
        up_btn = ord_rows[1].find_elements(By.CSS_SELECTOR, "button")
        # 找带 ↑ 文本或 aria-label 的按钮
        clicked = False
        for b in up_btn:
            t = (b.text or "") + (b.get_attribute("title") or "") + (b.get_attribute("aria-label") or "")
            if "↑" in t or "上移" in t:
                b.click(); clicked = True; break
        if not clicked and up_btn:
            up_btn[0].click()
        time.sleep(0.6)
        first_after = driver.find_elements(By.CSS_SELECTOR, "#page-order .ord-row")[0].text
        # 撤销按钮
        undo_btns = [b for b in driver.find_elements(By.CSS_SELECTOR, "#page-order button") if "撤销" in b.text]
        if undo_btns and not undo_btns[0].get_attribute("disabled"):
            undo_btns[0].click(); time.sleep(0.5)
        print("    上移后首行:", first_after.replace("\n", " ")[:40])

    # ---------- 导入与转码 ----------
    goto("import", 1.5)
    imp_text = driver.find_element(By.ID, "page-import").text
    check("MP3" in imp_text and "FLAC" in imp_text, "导入页显示目标格式卡片")
    check(driver.find_elements(By.CSS_SELECTOR, '#page-import input[type="file"]'), "导入页存在文件选择框")
    shot(driver, "07_import.png")

    # ---------- 音频输出 ----------
    goto("audio", 1.8)
    audio_text = driver.find_element(By.ID, "page-audio").text
    dev_cards = driver.find_elements(By.CSS_SELECTOR, "#page-audio .dev-card")
    check(len(dev_cards) >= 2, "音频输出页渲染设备卡", f"cards={len(dev_cards)}")
    check("USBAudio1.0" in audio_text and "伽声耳机" in audio_text, "识别并标注伽声耳机端点")
    shot(driver, "08_audio.png")

    # ---------- 按键映射 ----------
    goto("keys", 1.8)
    key_text = driver.find_element(By.ID, "page-keys").text
    selects = driver.find_elements(By.CSS_SELECTOR, "#page-keys select")
    check(len(selects) >= 6, "按键映射页渲染 6 个键位下拉", f"selects={len(selects)}")
    check("监听" in key_text, "按键页显示监听状态")
    shot(driver, "09_keys.png")
    # 模拟按键 → 最近事件列表应新增
    sim_btns = [b for b in driver.find_elements(By.CSS_SELECTOR, "#page-keys button") if "播放" in (b.text or "")]
    before_ev = driver.find_element(By.ID, "page-keys").text
    if sim_btns:
        sim_btns[0].click()
        time.sleep(1.5)
        after_ev = driver.find_element(By.ID, "page-keys").text
        check(after_ev != before_ev and "play_pause" in after_ev, "点击模拟按键后最近事件列表更新",
              "play_pause" if "play_pause" in after_ev else "未出现")
        shot(driver, "10_keys_after_sim.png")

    # ---------- 备份 ----------
    goto("backups", 1.5)
    bk_text = driver.find_element(By.ID, "page-backups").text
    check("备份" in bk_text, "备份页渲染", bk_text.replace("\n", " ")[:60])
    shot(driver, "11_backups.png")

    # ---------- 控制台错误 ----------
    logs = driver.get_log("browser")
    severe = [l for l in logs if l.get("level") == "SEVERE"]
    check(not severe, "浏览器控制台无 SEVERE 错误", str([l["message"][:120] for l in severe])[:300])
finally:
    driver.quit()

print(f"\n===== UI 联调完成：PASS={passed}  FAIL={len(failed)} =====")
if failed:
    print("FAILED:", failed)
sys.exit(1 if failed else 0)