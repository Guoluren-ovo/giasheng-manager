# -*- coding: utf-8 -*-
"""library_api 路由自测：POST /api/library/delete（v3 §15.3 A）。

边界：临时目录替换 library.ROOT_PATH 与 config.DATA_DIR，try/finally 恢复原值；
不碰真实 F:、不碰真实 data/；不重启 5002。

直接运行：python tests/test_library_delete_api.py
退出码：0 全部 PASS，1 存在 FAIL。
"""
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import config  # noqa: E402
from backend import library, library_delete as ld, music_transfer  # noqa: E402
from backend import library_api  # noqa: E402

from flask import Flask  # noqa: E402

app = Flask(__name__)
app.register_blueprint(library_api.bp)
app.testing = True
client = app.test_client()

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


def touch(root, name, content=b"x"):
    p = os.path.join(root, name)
    with open(p, "wb") as f:
        f.write(content)
    return p


def main():
    old_root = library.ROOT_PATH
    old_data = config.DATA_DIR
    old_busy = music_transfer.is_busy

    tmp_root = tempfile.mkdtemp(prefix="ld_api_root_")
    tmp_data = tempfile.mkdtemp(prefix="ld_api_data_")

    try:
        library.ROOT_PATH = tmp_root + os.sep
        config.DATA_DIR = tmp_data
        music_transfer.is_busy = lambda: False

        # ---- 1. 200 单删成功：信封 / msg / data 字段 ----
        p1 = touch(tmp_root, "api_one.mp3")
        resp = client.post("/api/library/delete", json={"names": ["api_one.mp3"]})
        body = resp.get_json()
        check(resp.status_code == 200 and body["ok"] is True,
              "单删 200 ok:true", str(body))
        check(body.get("msg") == "已删除 1 首", "msg 为「已删除 1 首」", str(body))
        data = body["data"]
        check({"deleted", "failed", "deleted_count", "failed_count", "remaining"} <= set(data),
              "data 含 deleted/failed/deleted_count/failed_count/remaining", str(data))
        check(data["deleted_count"] == 1 and data["failed_count"] == 0
              and data["deleted"][0]["name"] == "api_one.mp3"
              and data["failed"] == [] and data["remaining"] == 0,
              "单删结果明细正确", str(data))
        check(not os.path.exists(p1), "单删后文件已从临时目录移除")

        # ---- 2. 批量 2 首成功 ----
        touch(tmp_root, "api_two_1.mp3", b"1")
        touch(tmp_root, "api_two_2.flac", b"22")
        resp = client.post("/api/library/delete",
                           json={"names": ["api_two_1.mp3", "api_two_2.flac"]})
        body = resp.get_json()
        check(resp.status_code == 200 and body["ok"] is True,
              "批量 2 首 200 ok:true", str(body))
        data = body["data"]
        check(data["deleted_count"] == 2 and data["failed_count"] == 0
              and len(data["deleted"]) == 2 and data["remaining"] == 0,
              "批量 2 首全部成功", str(data))
        check(not os.path.exists(os.path.join(tmp_root, "api_two_1.mp3"))
              and not os.path.exists(os.path.join(tmp_root, "api_two_2.flac")),
              "批量后两首文件均已移除")

        # ---- 3. 部分失败：存在 + 不存在，仍 ok:true + failed 明细 ----
        touch(tmp_root, "api_part.mp3")
        resp = client.post("/api/library/delete",
                           json={"names": ["api_part.mp3", "api_missing.mp3"]})
        body = resp.get_json()
        check(resp.status_code == 200 and body["ok"] is True,
              "部分失败仍 200 ok:true", str(body))
        data = body["data"]
        check(data["deleted_count"] == 1 and data["failed_count"] == 1,
              "部分失败计数 1 成功 1 失败", str(data))
        fail = data["failed"][0]
        check(fail["name"] == "api_missing.mp3" and bool(fail.get("error")),
              "failed 明细含文件名与中文原因", str(fail))

        # ---- 4. 400 请求级错误分支 ----
        bad_cases = [
            ("names 缺失", {}),
            ("空数组", {"names": []}),
            ("非数组字符串", {"names": "api_one.mp3"}),
            ("含非字符串元素", {"names": [123]}),
            ("目录穿越 ../x.mp3", {"names": ["../x.mp3"]}),
            ("子目录 sub/x.mp3", {"names": ["sub/x.mp3"]}),
            ("盘符 F:\\x.mp3", {"names": ["F:\\x.mp3"]}),
            ("超过 100 首", {"names": [f"x{i}.mp3" for i in range(101)]}),
        ]
        for label, payload in bad_cases:
            resp = client.post("/api/library/delete", json=payload)
            body = resp.get_json()
            check(resp.status_code == 400 and body["ok"] is False
                  and isinstance(body.get("error"), str) and body["error"],
                  f"400 分支：{label}", str(body))

        # ---- 5. 409：传输中拒绝删除，文件未被删 ----
        busy_path = touch(tmp_root, "api_busy.mp3")
        music_transfer.is_busy = lambda: True
        try:
            resp = client.post("/api/library/delete", json={"names": ["api_busy.mp3"]})
            body = resp.get_json()
            check(resp.status_code == 409 and body["ok"] is False
                  and "传输" in body["error"], "busy 时 409 中文信封", str(body))
            check(os.path.exists(busy_path), "busy 时文件未被删除")
        finally:
            music_transfer.is_busy = lambda: False

        # ---- 6. 503：ROOT_PATH 指向不存在目录 ----
        old_root_tmp = library.ROOT_PATH
        library.ROOT_PATH = os.path.join(tmp_root, "no_such_drive") + os.sep
        try:
            resp = client.post("/api/library/delete", json={"names": ["api_part.mp3"]})
            body = resp.get_json()
            check(resp.status_code == 503 and body["ok"] is False
                  and "耳机 U 盘" in body["error"], "ROOT_PATH 不存在 503 中文信封", str(body))
        finally:
            library.ROOT_PATH = old_root_tmp

        # ---- 7. 路由不自己删文件：mock delete_tracks 抛 DeleteError，文件仍在 ----
        guard_path = touch(tmp_root, "api_guard.mp3")
        old_fn = ld.delete_tracks

        def _raise_delete_error(names):
            raise ld.DeleteError("测试拒绝", 400)

        ld.delete_tracks = _raise_delete_error
        try:
            resp = client.post("/api/library/delete", json={"names": ["api_guard.mp3"]})
            body = resp.get_json()
            check(resp.status_code == 400 and body["ok"] is False,
                  "DeleteError 透传 400 信封", str(body))
            check(os.path.exists(guard_path), "底层拒绝时文件原样保留（路由不自行删除）")
        finally:
            ld.delete_tracks = old_fn

        # ---- 8. 500：其它未知异常分支 ----
        def _raise_runtime(names):
            raise RuntimeError("boom")

        ld.delete_tracks = _raise_runtime
        try:
            resp = client.post("/api/library/delete", json={"names": ["api_guard.mp3"]})
            body = resp.get_json()
            check(resp.status_code == 500 and body["ok"] is False
                  and body["error"].startswith("删除失败:"), "其它异常 500 信封", str(body))
        finally:
            ld.delete_tracks = old_fn

        check(os.path.exists(guard_path), "500 分支文件也未被删除")

    finally:
        library.ROOT_PATH = old_root
        config.DATA_DIR = old_data
        music_transfer.is_busy = old_busy
        shutil.rmtree(tmp_root, ignore_errors=True)
        shutil.rmtree(tmp_data, ignore_errors=True)

    print(f"\n===== library_delete_api 测试完成：PASS={passed} FAIL={failed} =====")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
