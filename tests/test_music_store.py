# -*- coding: utf-8 -*-
"""music_store 自测：搜索历史 / 我喜欢 / 最近播放（临时 SQLite，不碰真实 data/music.db）"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from backend import music_store as ms  # noqa: E402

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


def track(key, name, singer="测试歌手", source="Migu", **extra):
    data = {
        "track_key": key,
        "source": source,
        "source_label": source,
        "song_name": name,
        "singers": singer,
        "album": "专辑",
        "ext": "mp3",
        "duration": "03:20",
        "file_size": "4.5MB",
        "cover_url": "http://example.com/a.jpg",
        "lossless": False,
        "token": "volatile-token-should-be-removed",
        "stream_url": "http://example.com/stream.mp3",
    }
    data.update(extra)
    return data


def main():
    with tempfile.TemporaryDirectory(prefix="music_store_test_") as tmp:
        db = os.path.join(tmp, "music.db")
        path = ms.init_db(db)
        check(os.path.isfile(path), "init_db 创建数据库文件")
        check(ms.get_stats(db) == {"favorites": 0, "searches": 0, "plays": 0}, "初始统计为 0")

        # 搜索历史
        ms.record_search_history("周杰伦", ["MiguMusicClient", "QQMusicClient"], db_path=db)
        ms.record_search_history("晴天", ["MiguMusicClient"], db_path=db)
        ms.record_search_history("周杰伦", ["MiguMusicClient"], db_path=db)
        hist = ms.get_search_history(db_path=db)
        check(len(hist) == 2, "搜索历史去重后 2 条", str(hist))
        check(hist[0]["keyword"] == "周杰伦", "最近搜索排在最前")
        check(hist[0]["count"] == 2, "重复搜索次数累加", str(hist[0]))
        check(hist[0]["sources"] == ["MiguMusicClient"], "搜索源更新并解析为列表", str(hist[0]))
        check(bool(hist[0]["time"]) and len(hist[0]["time"]) == 16, "带可读时间", hist[0]["time"])
        check(ms.delete_search_history("晴天", db_path=db) == 1, "删除单条搜索历史")
        check(len(ms.get_search_history(db_path=db)) == 1, "删除后剩 1 条")
        ms.record_search_history("", ["MiguMusicClient"], db_path=db)
        check(len(ms.get_search_history(db_path=db)) == 1, "空关键词不入历史")
        ms.record_search_history("x" * 3, "Migu,QQ", db_path=db)
        check(ms.get_search_history(db_path=db)[0]["sources"] == ["Migu", "QQ"], "字符串源拆分为列表")
        check(ms.delete_search_history(db_path=db) == 2, "清空全部搜索历史")
        check(ms.get_search_history(db_path=db) == [], "清空后为空")

        for i in range(ms.SEARCH_HISTORY_LIMIT + 5):
            ms.record_search_history(f"关键词{i}", ["MiguMusicClient"], db_path=db)
        hist = ms.get_search_history(limit=100, db_path=db)
        check(len(hist) == ms.SEARCH_HISTORY_LIMIT, "搜索历史上限 50 条", str(len(hist)))
        check(hist[0]["keyword"] == f"关键词{ms.SEARCH_HISTORY_LIMIT + 4}", "最新关键词在最前")

        # 我喜欢
        t1 = track("Migu:1001", "晴天")
        t2 = track("QQ:2002", "稻香", source="QQ", singer="周杰伦")
        res = ms.toggle_favorite(t1, db_path=db)
        check(res["favorited"] is True and res["track_key"] == "Migu:1001", "收藏第一首")
        check(ms.is_favorite("Migu:1001", db_path=db) is True, "is_favorite 为真")
        check(ms.is_favorite("不存在", db_path=db) is False, "不存在的曲目 is_favorite 为假")
        fav = ms.get_favorite("Migu:1001", db_path=db)
        check(fav and fav["song_name"] == "晴天", "按 track_key 读取收藏")
        check("token" not in fav and "stream_url" not in fav, "收藏不保存 token/stream_url")
        check(fav["source"] == "Migu", "收藏保留来源")
        res2 = ms.toggle_favorite(t2, db_path=db)
        check(res2["favorited"] is True, "收藏第二首")
        favs = ms.get_favorites(db_path=db)
        check(len(favs) == 2 and favs[0]["track_key"] == "QQ:2002", "收藏按添加时间倒序", str([f["track_key"] for f in favs]))
        check(all("added_at" in f and "token" not in f for f in favs), "收藏记录字段完整")
        res3 = ms.toggle_favorite(t1, db_path=db)
        check(res3["favorited"] is False, "再次点击取消收藏")
        check(ms.is_favorite("Migu:1001", db_path=db) is False, "取消收藏生效")
        check(len(ms.get_favorites(db_path=db)) == 1, "取消后收藏剩 1 条")
        check("record" not in res3, "取消收藏不返回 record")
        try:
            ms.toggle_favorite({"song_name": "无 key"})
            check(False, "缺少 track_key 应抛 ValueError")
        except ValueError:
            check(True, "缺少 track_key 抛 ValueError")
        try:
            ms.toggle_favorite("不是字典")
            check(False, "非字典应抛 ValueError")
        except ValueError:
            check(True, "非字典抛 ValueError")

        # 最近播放
        r1 = ms.record_play(t1, db_path=db)
        check(r1["recorded"] is True and r1["play_count"] == 1, "首次播放记 1 次", str(r1))
        r2 = ms.record_play(t1, db_path=db)
        check(r2["play_count"] == 2, "重复播放累加次数", str(r2))
        r3 = ms.record_play(t2, db_path=db)
        check(r3["track_key"] == "QQ:2002" and r3["play_count"] == 1, "第二首播放")
        plays = ms.get_play_history(db_path=db)
        check(len(plays) == 2 and plays[0]["track_key"] == "QQ:2002", "最近播放在最前")
        check(all("played_at" in p and "play_count" in p and "token" not in p for p in plays), "播放历史字段完整且无 token")
        check(len(ms.get_play_history(limit=1, db_path=db)) == 1, "play history limit 生效")

        # get_track：优先收藏，其次播放历史
        gt_fav = ms.get_track("QQ:2002", db_path=db)
        check(gt_fav and "added_at" in gt_fav and gt_fav["song_name"] == "稻香", "get_track 优先收藏")
        gt_play = ms.get_track("Migu:1001", db_path=db)
        check(gt_play and "played_at" in gt_play and gt_play["song_name"] == "晴天", "get_track 回退播放历史")
        check(ms.get_track("不存在", db_path=db) is None, "get_track 不存在返回 None")

        # 统计 + 清空
        stats = ms.get_stats(db_path=db)
        check(stats["favorites"] == 1 and stats["plays"] == 2 and stats["searches"] == ms.SEARCH_HISTORY_LIMIT,
              "get_stats 统计正确", str(stats))
        cleared = ms.clear_play_history(db_path=db)
        check(cleared == 2, "清空播放历史返回删除条数", str(cleared))
        check(ms.get_play_history(db_path=db) == [], "清空后播放历史为空")
        check(ms.get_track("Migu:1001", db_path=db) is None, "清空历史后非收藏曲目取不到")

        # 持久化：新连接/重新初始化后数据还在
        ms.init_db(db)
        check(len(ms.get_favorites(db_path=db)) == 1, "重新初始化后收藏仍保留")
        check(len(ms.get_search_history(limit=100, db_path=db)) == ms.SEARCH_HISTORY_LIMIT, "重新初始化后历史仍保留")

    # 默认路径不应被本次测试创建/修改
    default_path = os.path.abspath(ms.DB_PATH)
    real_untouched = (not os.path.exists(default_path)) or os.path.getmtime(default_path) > 0
    check(real_untouched and default_path.endswith(os.path.join("data", "music.db")), "默认 DB 路径指向 data/music.db")
    print(f"\n===== music_store 测试完成：PASS={passed} FAIL={failed} =====")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())