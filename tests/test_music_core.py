# -*- coding: utf-8 -*-
"""backend/music.py 自测脚本（python 直接运行）。

用法：
    C:\\Users\\庞健鹏\\AppData\\Local\\Programs\\Python\\Python310\\python.exe tests/test_music_core.py

覆盖：payload 字段、track_key、search_stream 事件格式（真实网络搜索咪咕「晴天」）、
stream URL 可下载（Range 小段验证）、下载到本机、local_download_path、
start_replay（local / stream 两种）、pick_match 纯逻辑。
测完清理 downloads/ 下本次测试产生的文件，并在结尾列出残留。
"""
import os
import sys
import time
import threading
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import requests  # noqa: E402

import config  # noqa: E402
import backend.music as M  # noqa: E402

requests.packages.urllib3.disable_warnings()

PASS = 0
FAIL = 0
FAIL_MSGS = []
DL_DIR = config.MUSIC_DOWNLOAD_DIR


def check(name, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        FAIL_MSGS.append(f"{name}: {detail}")
        print(f"  [FAIL] {name} -- {detail}")


def parse_sse(messages):
    """把 search_stream 产出的文本块解析成 [(event, data), ...]。"""
    events = []
    for msg in messages:
        event, data = None, None
        for line in msg.split("\n"):
            if line.startswith("event:"):
                event = line[len("event:"):].strip()
            elif line.startswith("data:"):
                import json
                raw = line[len("data:"):].strip()
                try:
                    data = json.loads(raw)
                except Exception:
                    data = raw
        if event:
            events.append((event, data))
    return events


def snapshot_downloads():
    files = set()
    if os.path.isdir(DL_DIR):
        for short in os.listdir(DL_DIR):
            sub = os.path.join(DL_DIR, short)
            if os.path.isdir(sub):
                for f in os.listdir(sub):
                    files.add(os.path.join(sub, f))
    return files


def main():
    print("=" * 64)
    print("backend.music 核心模块自测")
    print("=" * 64)

    M.reset_state()

    # ---- 0. 常量 ----------------------------------------------------------
    print("\n[1] 音源常量")
    check("DEFAULT_SOURCES == [MiguMusicClient]",
          M.DEFAULT_SOURCES == ["MiguMusicClient"], str(M.DEFAULT_SOURCES))
    check("SOURCE_ORDER 与 SUPPORTED_SOURCES 一致",
          set(M.SOURCE_ORDER) == set(M.SUPPORTED_SOURCES.keys()) and len(M.SOURCE_ORDER) == 13,
          f"{len(M.SOURCE_ORDER)} / {len(M.SUPPORTED_SOURCES)}")

    # ---- 1. track_key 纯逻辑 ---------------------------------------------
    print("\n[2] track_key")
    s1 = SimpleNamespace(identifier="12345", song_name="晴天", singers="周杰伦")
    k1 = M.track_key(s1, "MiguMusicClient")
    check("带 identifier 的 track_key", k1 == "MiguMusicClient:12345", k1)
    s2 = SimpleNamespace(identifier="", song_name="晴天", singers="周杰伦")
    k2 = M.track_key(s2, "MiguMusicClient")
    check("无 identifier 的 track_key", k2 == "MiguMusicClient:晴天|周杰伦", k2)

    # ---- 2. 真实搜索流 ----------------------------------------------------
    print("\n[3] search_stream 真实网络搜索（咪咕 · 晴天）")
    t0 = time.time()
    messages = list(M.search_stream("晴天", ["MiguMusicClient"]))
    elapsed = time.time() - t0
    events = parse_sse(messages)
    results = [d for e, d in events if e == "result"]
    starts = [d for e, d in events if e == "source_start"]
    dones = [d for e, d in events if e == "source_done"]
    final = [d for e, d in events if e == "done"]
    errors = [d for e, d in events if e == "source_error"]
    print(f"  探测：关键词=晴天，结果条数={len(results)}，耗时={elapsed:.2f}s，"
          f"source_start={len(starts)} source_done={len(dones)} done={len(final)} error={len(errors)}")
    check("至少 1 条 result", len(results) >= 1, f"count={len(results)} errors={errors}")
    check("存在 source_done", len(dones) >= 1, str(dones))
    check("存在 done 收尾事件", len(final) == 1, str(final))
    check("done.count 与 result 条数一致",
          len(final) == 1 and final[0].get("count") == len(results),
          f"done={final} results={len(results)}")

    first = results[0] if results else None
    if first:
        print("\n[4] payload 字段（首条结果）")
        required = ["token", "track_key", "identifier", "source", "source_id", "source_label",
                    "song_name", "singers", "album", "ext", "file_size", "duration",
                    "cover_url", "has_lyric", "lossless"]
        missing = [k for k in required if k not in first]
        check("字段齐全", not missing, f"missing={missing}")
        check("token 非空", bool(first.get("token")), str(first.get("token")))
        check("track_key 含 source_id 前缀",
              str(first.get("track_key", "")).startswith("MiguMusicClient:"),
              first.get("track_key"))
        check("source_id 为咪咕类名", first.get("source_id") == "MiguMusicClient",
              str(first.get("source_id")))
        check("ext 为小写无点", first.get("ext") == "" or first["ext"].lower() == first["ext"]
              and "." not in str(first.get("ext")), str(first.get("ext")))
        print(f"  首条：《{first.get('song_name')}》- {first.get('singers')} "
              f"ext={first.get('ext')} size={first.get('file_size')} duration={first.get('duration')}")

    # ---- 3. stream URL 可下载（Range 小段） -------------------------------
    print("\n[5] stream URL Range 小段验证")
    stream_ok = False
    if first:
        entry = M.REGISTRY.get(first["token"])
        url = getattr(entry["song_info"], "download_url", None) if entry else None
        check("token 可在 REGISTRY 查到", entry is not None, first.get("token"))
        if isinstance(url, str) and url.startswith("http"):
            try:
                resp = requests.get(
                    url, headers={**entry["headers"], "Range": "bytes=0-1023"},
                    cookies=entry["cookies"],
                    stream=True, timeout=(10, 20), verify=False)
                chunk = next(resp.iter_content(256 * 1024), b"")
                stream_ok = resp.status_code in (200, 206) and len(chunk) > 0
                print(f"  探测：status={resp.status_code}，收到字节={len(chunk)}，url={url[:80]}...")
                resp.close()
            except Exception as exc:
                print(f"  探测：拉流异常 {type(exc).__name__}: {exc}")
        else:
            print(f"  探测：download_url 无效 -> {url}")
    check("Range 拉到音频数据", stream_ok, "未拿到有效音频字节")

    # ---- 4. 下载到本机 ----------------------------------------------------
    print("\n[6] 下载到本机")
    before = snapshot_downloads()
    dl_path = None
    dl_status = None
    if first:
        try:
            info = M.start_download(first["token"])
            dl_id = info["download_id"]
            print(f"  download_id={dl_id}")
            deadline = time.time() + 90
            while time.time() < deadline:
                rec = M.get_download(dl_id)
                dl_status = rec.get("status") if rec else None
                if dl_status in ("done", "error"):
                    break
                time.sleep(0.3)
            print(f"  下载状态={dl_status}，downloaded={rec.get('downloaded')} total={rec.get('total')} "
                  f"speed={rec.get('speed')} path={rec.get('path')}")
            check("下载完成", dl_status == "done",
                  f"status={dl_status} message={rec.get('message')}")
            if dl_status == "done":
                dl_path = rec.get("path")
                check("本地文件存在且非空",
                      bool(dl_path) and os.path.isfile(dl_path) and os.path.getsize(dl_path) > 0,
                      str(dl_path))
                check("rel_path/rel_url 已生成",
                      bool(rec.get("rel_path")) and bool(rec.get("rel_url")),
                      f"{rec.get('rel_path')} | {rec.get('rel_url')}")

                # ---- 5. local_download_path --------------------------------
                print("\n[7] local_download_path")
                local = M.local_download_path(first, first["source_id"])
                check("本地副本路径命中", local == dl_path, f"{local} != {dl_path}")
        except ValueError as exc:
            check("下载流程未抛中文异常", False, str(exc))

    # ---- 6. start_replay · local ------------------------------------------
    print("\n[8] start_replay（local 模式）")
    rep = None
    if dl_path:
        try:
            rep = M.start_replay(first["track_key"])
            check("local 模式命中", rep.get("mode") == "local", str(rep))
            check("local url 指向 /api/music/local/",
                  str(rep.get("url", "")).startswith("/api/music/local/"), str(rep.get("url")))
            check("replay track 带回歌名", rep.get("track", {}).get("song_name") == first["song_name"],
                  str(rep.get("track", {}).get("song_name")))
        except ValueError as exc:
            check("local 模式 replay 成功", False, f"ValueError: {exc}")

    # ---- 7. start_replay · stream（未下载的另一条结果） -------------------
    print("\n[9] start_replay（stream 模式）")
    stream_rep = None
    other = next((r for r in results[1:] if r), None)
    if other:
        try:
            stream_rep = M.start_replay(other["track_key"])
            print(f"  探测：replay=mode={stream_rep.get('mode')} token={stream_rep.get('token')}")
            check("stream 模式重新搜索成功", stream_rep.get("mode") == "stream",
                  f"mode={stream_rep.get('mode')}")
            check("stream 结果带新 token", bool(stream_rep.get("token")), str(stream_rep.get("token")))
        except ValueError as exc:
            check("stream 模式重新搜索成功", False, f"ValueError: {exc}")
    else:
        print("  仅 1 条结果，跳过 stream 模式 replay 实测")

    # ---- 8. pick_match 纯逻辑 --------------------------------------------
    print("\n[10] pick_match 纯逻辑")
    cands = [
        SimpleNamespace(identifier="1", song_name="晴天", singers="周杰伦"),
        SimpleNamespace(identifier="2", song_name="晴天 (Live)", singers="周杰伦"),
        SimpleNamespace(identifier="3", song_name="七里香", singers="周杰伦"),
    ]
    best = M.pick_match(cands, "晴天", "周杰伦", "1")
    check("按 identifier 命中第一首", best is not None and best.identifier == "1",
          getattr(best, "identifier", None))
    best2 = M.pick_match(cands, "不存在的歌", "不存在歌手", "")
    check("不匹配返回 None", best2 is None, str(best2))

    # ---- 9. list_downloads ------------------------------------------------
    print("\n[11] list_downloads")
    items = M.list_downloads()
    check("返回列表类型", isinstance(items, list), type(items).__name__)
    if dl_path:
        hit = [x for x in items if x.get("path" if "path" in x else "rel_path") == dl_path
               or os.path.basename(x.get("name", "")) == os.path.basename(dl_path)]
        check("已下载曲目出现在列表中", bool(hit), str(items))

    # ---- 10. 清理本次测试产生的文件 --------------------------------------
    print("\n[12] 清理测试文件")
    after = snapshot_downloads()
    new_files = sorted(after - before)
    removed = []
    for f in new_files:
        try:
            os.remove(f)
            removed.append(f)
        except OSError as exc:
            print(f"  删除失败 {f}: {exc}")
    if dl_path and os.path.isfile(dl_path):
        try:
            os.remove(dl_path)
            removed.append(dl_path)
        except OSError:
            pass
    # 兜底清理 .part 残留
    if os.path.isdir(DL_DIR):
        for short in os.listdir(DL_DIR):
            sub = os.path.join(DL_DIR, short)
            if os.path.isdir(sub):
                for f in os.listdir(sub):
                    if f.endswith(".part"):
                        try:
                            os.remove(os.path.join(sub, f))
                            removed.append(os.path.join(sub, f))
                        except OSError:
                            pass
    print(f"  已删除：{removed if removed else '无'}")
    leftover = sorted(snapshot_downloads() - before)
    print(f"  downloads/ 残留（相对本次基线）：{leftover if leftover else '无'}")

    # ---- 汇总 -------------------------------------------------------------
    print("\n" + "=" * 64)
    print(f"PASS={PASS} FAIL={FAIL}")
    if FAIL_MSGS:
        print("失败明细：")
        for m in FAIL_MSGS:
            print(f"  - {m}")
    print("=" * 64)
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
