# -*- coding: utf-8 -*-
"""music_settings 自测（临时 DATA_DIR，不碰真实 data/music_settings.json）"""
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import config  # noqa: E402
from backend import music_settings as ms  # noqa: E402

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


def expect_value_error(fn, label):
    try:
        fn()
        check(False, label, "未抛 ValueError")
    except ValueError:
        check(True, label)


def main():
    old_data_dir = config.DATA_DIR
    with tempfile.TemporaryDirectory(prefix="music_settings_test_") as tmp:
        config.DATA_DIR = tmp
        try:
            # 默认值
            s = ms.get_settings()
            check(s == {"download_mode": "local", "force": "auto", "overwrite": False}, "默认设置：本机下载/智能格式/不覆盖", str(s))
            check(ms.DEFAULT_DOWNLOAD_MODE == "local", "默认下载位置为 local")
            check(ms.ALLOWED_DOWNLOAD_MODES == ("local", "earphone"), "允许的下载位置 local/earphone")
            check(not os.path.exists(os.path.join(tmp, "music_settings.json")), "只读取不创建文件")

            # 部分更新 + 持久化
            s = ms.save_settings({"download_mode": "earphone"})
            check(s["download_mode"] == "earphone" and s["force"] == "auto" and s["overwrite"] is False, "只改下载位置，其余保持默认", str(s))
            path = os.path.join(tmp, "music_settings.json")
            check(os.path.isfile(path), "保存后生成 data/music_settings.json")
            with open(path, "r", encoding="utf-8") as f:
                on_disk = json.load(f)
            check(on_disk["download_mode"] == "earphone", "磁盘文件内容正确", str(on_disk))
            check(ms.get_settings()["download_mode"] == "earphone", "再次读取保持 earphone")

            # 多字段更新
            s = ms.save_settings({"force": "flac16", "overwrite": True})
            check(s == {"download_mode": "earphone", "force": "flac16", "overwrite": True}, "多字段部分更新", str(s))
            check(ms.get_settings() == s, "多字段更新持久化")

            # set_download_mode
            s = ms.set_download_mode("local")
            check(s["download_mode"] == "local", "set_download_mode(local) 生效")
            check(s["force"] == "flac16" and s["overwrite"] is True, "切换下载位置不改其他设置", str(s))
            s = ms.set_download_mode("earphone")
            check(s["download_mode"] == "earphone", "set_download_mode(earphone) 生效")

            # 非法值不写盘
            before = ms.get_settings()
            expect_value_error(lambda: ms.save_settings({"download_mode": "usb"}), "非法 download_mode 抛 ValueError")
            expect_value_error(lambda: ms.set_download_mode(""), "空 download_mode 抛 ValueError")
            expect_value_error(lambda: ms.save_settings({"force": "wav"}), "非法 force 抛 ValueError")
            expect_value_error(lambda: ms.save_settings({"overwrite": "yes"}), "非布尔 overwrite 抛 ValueError")
            expect_value_error(lambda: ms.save_settings({"overwrite": 1}), "数字 overwrite 抛 ValueError")
            expect_value_error(lambda: ms.save_settings([("download_mode", "local")]), "非 dict patch 抛 ValueError")
            check(ms.get_settings() == before, "非法更新后原设置不变", str(ms.get_settings()))

            # 未知键忽略；None 返回当前设置
            s = ms.save_settings({"unknown": 123, "force": "mp3_320"})
            check(s == {"download_mode": "earphone", "force": "mp3_320", "overwrite": True}, "未知键被忽略", str(s))
            check("unknown" not in ms.get_settings(), "未知键未落盘")
            check(ms.save_settings(None) == s, "save_settings(None) 返回当前设置")

            # 磁盘内容损坏/字段非法时回退或修正
            with open(path, "w", encoding="utf-8") as f:
                f.write("{not json")
            check(ms.get_settings() == ms.DEFAULT_SETTINGS, "损坏 JSON 回退默认设置", str(ms.get_settings()))
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"download_mode": "bad", "force": "bad", "overwrite": "x"}, f)
            check(ms.get_settings() == ms.DEFAULT_SETTINGS, "非法字段回落默认值", str(ms.get_settings()))
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"download_mode": "earphone"}, f)
            check(ms.get_settings() == {"download_mode": "earphone", "force": "auto", "overwrite": False}, "缺失字段自动补齐", str(ms.get_settings()))

            # 返回副本，修改不影响内部状态
            s = ms.get_settings()
            s["download_mode"] = "local"
            check(ms.get_settings()["download_mode"] == "earphone", "返回值为独立副本")
        finally:
            config.DATA_DIR = old_data_dir

    print(f"\n===== music_settings 测试完成：PASS={passed} FAIL={failed} =====")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())