# -*- coding: utf-8 -*-
"""library_delete 自测（临时 F: 根 + 临时 DATA_DIR，不接触真实耳机盘与真实 data/）"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import config  # noqa: E402
from backend import library, music_transfer, state  # noqa: E402
from backend import library_delete as ld  # noqa: E402

passed = 0
failed = 0


def check(cond, label, extra=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"[PASS] {label}")
    else:
        failed += 1
        print(f"[FAIL] {label} {extra}")


def expect_error(fn, code, keyword, label):
    try:
        fn()
        check(False, label, "未抛 DeleteError")
    except ld.DeleteError as exc:
        check(exc.code == code and keyword in exc.message, label,
              f"code={exc.code} msg={exc.message}")


def touch(folder, name, content=b"abc"):
    p = os.path.join(folder, name)
    with open(p, "wb") as f:
        f.write(content)
    return p


def main():
    old_root = library.ROOT_PATH
    old_data = config.DATA_DIR
    old_busy = music_transfer.is_busy
    old_remove = ld.os.remove

    with tempfile.TemporaryDirectory(prefix="ld_root_") as root_dir, \
            tempfile.TemporaryDirectory(prefix="ld_data_") as data_dir:
        library.ROOT_PATH = root_dir + os.sep
        config.DATA_DIR = data_dir
        try:
            # ---- 基本单删 ----
            a = touch(root_dir, "a.mp3", b"aaa")
            b = touch(root_dir, "b.flac", b"bbbb")
            c = touch(root_dir, "c.m4a", b"ccccc")
            touch(root_dir, "note.txt", b"txt")
            os.mkdir(os.path.join(root_dir, "folder.mp3"))
            os.mkdir(os.path.join(root_dir, "sub"))
            touch(os.path.join(root_dir, "sub"), "inside.mp3", b"in")

            # 预置 library_cache（应只移除被删项）
            state.save_json("library_cache", {
                "scanned_at": "old",
                "items": [{"name": n} for n in ("a.mp3", "b.flac", "c.m4a")],
            })

            res = ld.delete_tracks(["a.mp3"])
            check(res["deleted_count"] == 1 and res["failed_count"] == 0, "单删 a.mp3 成功", str(res))
            check(res["deleted"][0] == {"name": "a.mp3", "size": 3}, "返回删除文件名与大小", str(res["deleted"]))
            check(not os.path.exists(a), "a.mp3 已从盘上删除")
            check(res["remaining"] == 2, "remaining=2（忽略非音频/目录）", str(res["remaining"]))
            cache = state.load_json("library_cache", {})
            names = [it["name"] for it in cache.get("items", [])]
            check(names == ["b.flac", "c.m4a"], "library_cache 同步移除已删项", str(names))
            logs = state.load_json("library_delete_log", [])
            check(len(logs) == 1 and logs[0]["name"] == "a.mp3" and logs[0]["size"] == 3
                  and bool(logs[0].get("time")), "删除记录写入 library_delete_log", str(logs))

            # ---- 批量：存在 + 不存在 + 非音频（部分成功） ----
            res = ld.delete_tracks(["b.flac", "missing.mp3", "note.txt", "B.FLAC"])
            check(res["deleted_count"] == 1 and res["deleted"][0]["name"] == "b.flac",
                  "批量中有效项被删（重复项去重）", str(res))
            check(not os.path.exists(b), "b.flac 已删除")
            check(os.path.exists(c), "未请求的 c.m4a 保留")
            check(os.path.exists(os.path.join(root_dir, "note.txt")), "非音频文件未被删")
            check(res["failed_count"] == 2, "两条失败：不存在 + 非音频", str(res["failed"]))
            errs = {f["name"]: f["error"] for f in res["failed"]}
            check("不存在" in errs.get("missing.mp3", ""), "不存在文件报错中文正确", str(errs))
            check("仅支持删除音频文件" in errs.get("note.txt", ""), "非音频报错中文正确", str(errs))
            check(res["remaining"] == 1, "remaining=1", str(res["remaining"]))

            # ---- 目录 / 子目录 / 路径穿越 / 盘符 / 冒号 / 非法参数 ----
            res = ld.delete_tracks(["folder.mp3", "sub/inside.mp3"]) if False else None
            try:
                ld.delete_tracks(["folder.mp3"])
                res2 = None
            except ld.DeleteError as exc:
                res2 = exc
            check(res2 is None, "目录名 folder.mp3 不报请求错")
            # folder.mp3 未被当作文件删除
            check(os.path.isdir(os.path.join(root_dir, "folder.mp3")), "目录 folder.mp3 未被删除")
            # 子目录内文件不能被删
            try:
                ld.delete_tracks(["sub/inside.mp3"])
                r_sub = None
            except ld.DeleteError as exc:
                r_sub = exc
            check(r_sub is not None and r_sub.code == 400 and os.path.exists(os.path.join(root_dir, "sub", "inside.mp3")),
                  "拒绝子目录路径 sub/inside.mp3", str(getattr(r_sub, "message", "")))
            escape = os.path.join(root_dir, "..", "escape.mp3")
            expect_error(lambda: ld.delete_tracks(["../escape.mp3"]), 400, "不合法", "拒绝目录穿越 ../escape.mp3")
            expect_error(lambda: ld.delete_tracks(["..\\escape.mp3"]), 400, "不合法", "拒绝反斜杠穿越 ..\\escape.mp3")
            expect_error(lambda: ld.delete_tracks(["F:\\a.mp3"]), 400, "不合法", "拒绝带盘符路径 F:\\a.mp3")
            expect_error(lambda: ld.delete_tracks(["a.mp3:stream"]), 400, "不合法", "拒绝冒号文件名 a.mp3:stream")
            expect_error(lambda: ld.delete_tracks([""]), 400, "不合法", "拒绝空文件名")
            expect_error(lambda: ld.delete_tracks(["   "]), 400, "不合法", "拒绝纯空白文件名")
            expect_error(lambda: ld.delete_tracks([".."]), 400, "不合法", "拒绝 ..")
            expect_error(lambda: ld.delete_tracks([123]), 400, "字符串", "拒绝非字符串文件名")
            expect_error(lambda: ld.delete_tracks("c.m4a"), 400, "数组", "拒绝非数组 names")
            expect_error(lambda: ld.delete_tracks([]), 400, "请选择", "拒绝空数组")
            check(os.path.exists(escape) is False, "盘外 escape.mp3 本来就不存在（未被创建）")
            check(os.path.exists(c) and os.path.exists(os.path.join(root_dir, "note.txt"))
                  and os.path.exists(os.path.join(root_dir, "sub", "inside.mp3")),
                  "危险路径未造成根目录其他文件异常")

            # ---- 大小写 / FAT 8.3 短名实际名 ----
            touch(root_dir, "STAN.MP3", b"stan")
            res = ld.delete_tracks(["stan.mp3"])
            check(res["deleted_count"] == 1 and res["deleted"][0]["name"] == "STAN.MP3",
                  "大小写不敏感匹配并返回实际文件名", str(res))
            check(not os.path.exists(os.path.join(root_dir, "STAN.MP3")), "STAN.MP3 已删除")

            # ---- 批量上限 ----
            expect_error(lambda: ld.delete_tracks([f"x{i}.mp3" for i in range(ld.MAX_BATCH + 1)]),
                         400, "最多", "超过 MAX_BATCH 拒绝")

            # ---- 传输中 busy 拒绝（409）且不删除 ----
            touch(root_dir, "d.mp3", b"dddd")
            music_transfer.is_busy = lambda: True
            expect_error(lambda: ld.delete_tracks(["d.mp3"]), 409, "正在传输", "传输中拒绝删除")
            check(os.path.exists(os.path.join(root_dir, "d.mp3")), "传输中未删除任何文件")
            music_transfer.is_busy = lambda: False
            res = ld.delete_tracks(["d.mp3"])
            check(res["deleted_count"] == 1, "传输结束后可删除")

            # ---- 单首被占用：其余仍成功 ----
            touch(root_dir, "locked.mp3", b"lock")
            touch(root_dir, "free.mp3", b"free")

            def fake_remove(path):
                if os.path.basename(path) == "locked.mp3":
                    raise PermissionError(13, "拒绝访问")
                return old_remove(path)

            ld.os.remove = fake_remove
            try:
                res = ld.delete_tracks(["locked.mp3", "free.mp3"])
            finally:
                ld.os.remove = old_remove
            check(res["deleted_count"] == 1 and res["deleted"][0]["name"] == "free.mp3",
                  "占用文件失败时其他歌仍被删除", str(res))
            check(res["failed_count"] == 1 and "正在使用中" in res["failed"][0]["error"],
                  "占用文件返回中文占用提示", str(res["failed"]))
            check(os.path.exists(os.path.join(root_dir, "locked.mp3")), "占用文件原样保留")
            check(not os.path.exists(os.path.join(root_dir, "free.mp3")), "free.mp3 已删除")

            # ---- WinError 32 映射 ----
            def fake_remove32(path):
                err = OSError(13, "另一个程序正在使用此文件")
                err.winerror = 32
                raise err

            ld.os.remove = fake_remove32
            try:
                res = ld.delete_tracks(["locked.mp3"])
            finally:
                ld.os.remove = old_remove
            check(res["deleted_count"] == 0 and "正在使用中" in res["failed"][0]["error"],
                  "WinError 32 映射为占用提示", str(res["failed"]))

            # ---- 未连接耳机 U 盘 ----
            library.ROOT_PATH = os.path.join(root_dir, "no_such_drive") + os.sep
            expect_error(lambda: ld.delete_tracks(["a.mp3"]), 503, "未检测到耳机 U 盘", "F: 不存在返回 503 中文提示")
            library.ROOT_PATH = root_dir + os.sep

            # ---- 删除记录上限 LOG_LIMIT ----
            old_limit = ld.LOG_LIMIT
            ld.LOG_LIMIT = 3
            try:
                for i in range(4):
                    nm = f"log{i}.mp3"
                    touch(root_dir, nm, b"x")
                    ld.delete_tracks([nm])
            finally:
                ld.LOG_LIMIT = old_limit
            logs = state.load_json("library_delete_log", [])
            check(len(logs) == 3 and logs[0]["name"] == "log3.mp3" and logs[-1]["name"] == "log1.mp3",
                  "删除记录最多保留 LOG_LIMIT 条且最新在前", str([x["name"] for x in logs]))
        finally:
            library.ROOT_PATH = old_root
            config.DATA_DIR = old_data
            music_transfer.is_busy = old_busy
            ld.os.remove = old_remove

    print(f"\n===== library_delete 测试完成：PASS={passed} FAIL={failed} =====")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())