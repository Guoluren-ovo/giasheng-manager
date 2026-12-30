# -*- coding: utf-8 -*-
"""music_api 自测：Flask test_client() 覆盖 /api/music/*（不含 earphone）。

`backend/music.py` 由另一子 agent 并行实现，本脚本用 sys.modules 注入 fake
`backend.music`；`music_store` 指向临时 SQLite，封面缓存指向临时目录，不碰真实
data/music.db 与 data/music_covers。

直接运行：python tests/test_music_api.py
退出码：0 全部 PASS，1 存在 FAIL。
"""
import json
import os
import shutil
import sys
import tempfile
import types
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# ---------------------------------------------------------------------------
# 注入 fake backend.music（必须在 import music_api 之前）
# ---------------------------------------------------------------------------
SUPPORTED_SOURCES = {
    "MiguMusicClient": {"label": "咪咕音乐", "short": "Migu", "default": True},
    "NeteaseMusicClient": {"label": "网易云音乐", "short": "Netease", "default": False},
    "QQMusicClient": {"label": "QQ音乐", "short": "QQ", "default": False},
}
SOURCE_ORDER = ["MiguMusicClient", "NeteaseMusicClient", "QQMusicClient"]
DEFAULT_SOURCES = ["MiguMusicClient"]


class _FakeRegistry:
    def __init__(self):
        self._items = {}

    def add(self, song_info, source_id):
        token = f"tk_{len(self._items) + 1}"
        self._items[token] = {"song_info": song_info, "headers": {"User-Agent": "UA"},
                              "cookies": {}}
        return token

    def get(self, token):
        return self._items.get(token)


REGISTRY = _FakeRegistry()

FAKE_SONG = SimpleNamespace(
    song_name="晴天", singers="周杰伦", album="叶惠美", ext="mp3",
    download_url="http://example.com/audio.mp3",
    cover_url="http://example.com/cover.jpg",
    lyric="晴天歌词原文",
)
VALID_TOKEN = REGISTRY.add(FAKE_SONG, "MiguMusicClient")

DOWNLOAD_RECORDS = {}


def _fake_search_stream(keyword, sources):
    def gen():
        yield ("event: source_start\ndata: "
               + json.dumps({"source": sources[0], "label": "咪咕音乐"},
                            ensure_ascii=False) + "\n\n")
        payload = {"token": VALID_TOKEN, "track_key": "MiguMusicClient:12345",
                   "source": "Migu", "source_id": "MiguMusicClient",
                   "source_label": "咪咕音乐", "song_name": keyword,
                   "singers": "周杰伦", "ext": "mp3", "cover_url": "",
                   "has_lyric": True, "lossless": False}
        yield ("event: result\ndata: "
               + json.dumps(payload, ensure_ascii=False) + "\n\n")
        yield ("event: source_done\ndata: "
               + json.dumps({"source": sources[0], "count": 1, "timed_out": False},
                            ensure_ascii=False) + "\n\n")
        yield ("event: done\ndata: "
               + json.dumps({"count": 1}, ensure_ascii=False) + "\n\n")
    return gen()


def _fake_start_download(token):
    if token not in REGISTRY._items:
        raise ValueError("曲目已过期，请重新搜索")
    dl_id = "dl_test_001"
    DOWNLOAD_RECORDS[dl_id] = {
        "download_id": dl_id, "status": "done", "downloaded": 1024, "total": 1024,
        "speed": 0.0, "name": "晴天 - 周杰伦.mp3",
        "path": os.path.join(FAKE_DOWNLOAD_DIR, "Migu", "晴天 - 周杰伦.mp3"),
        "rel_path": os.path.join("downloads", "Migu", "晴天 - 周杰伦.mp3"),
        "message": "", "updated": 0,
    }
    return {"download_id": dl_id}


FAKE_DOWNLOAD_DIR = tempfile.mkdtemp(prefix="music_api_dl_")
LOCAL_RECORDS = [{
    "name": "晴天 - 周杰伦.mp3",
    "rel_path": os.path.join("downloads", "Migu", "晴天 - 周杰伦.mp3"),
    "rel_url": "/api/music/local/Migu/晴天 - 周杰伦.mp3",
    "size": 1024, "mtime": 1700000000, "source": "Migu",
}]

REPLAY_BEHAVIOR = {"mode": "stream"}


def _fake_start_replay(track_key):
    if track_key == "missing:key":
        raise ValueError("原音乐源暂时搜不到了，可手动搜索试试")
    if REPLAY_BEHAVIOR["mode"] == "local":
        return {"mode": "local",
                "url": "/api/music/local/Migu/晴天 - 周杰伦.mp3",
                "track": {"track_key": track_key, "song_name": "晴天",
                          "singers": "周杰伦", "source": "Migu"}}
    return {"mode": "stream", "token": VALID_TOKEN,
            "track": {"track_key": track_key, "token": VALID_TOKEN,
                      "song_name": "晴天", "singers": "周杰伦"}}


fake_music = types.ModuleType("backend.music")
fake_music.SUPPORTED_SOURCES = SUPPORTED_SOURCES
fake_music.SOURCE_ORDER = SOURCE_ORDER
fake_music.DEFAULT_SOURCES = DEFAULT_SOURCES
fake_music.REGISTRY = REGISTRY
fake_music.MANAGER = SimpleNamespace(client=lambda sid: None)
fake_music.search_stream = _fake_search_stream
fake_music.start_download = _fake_start_download
fake_music.get_download = lambda dl_id: DOWNLOAD_RECORDS.get(dl_id)
fake_music.list_downloads = lambda: list(LOCAL_RECORDS)
fake_music.start_replay = _fake_start_replay
sys.modules["backend.music"] = fake_music

# ---------------------------------------------------------------------------
# music_store 指向临时库；config 封面目录指向临时目录
# ---------------------------------------------------------------------------
from backend import music_store as store  # noqa: E402
import config  # noqa: E402

TMP_DIR = tempfile.mkdtemp(prefix="music_api_test_")
store.DB_PATH = os.path.join(TMP_DIR, "music.db")
config.MUSIC_COVER_DIR = os.path.join(TMP_DIR, "covers")
os.makedirs(config.MUSIC_COVER_DIR, exist_ok=True)
store.init_db(store.DB_PATH)

from backend import music_api  # noqa: E402
from flask import Flask  # noqa: E402

app = Flask(__name__)
app.register_blueprint(music_api.bp)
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


def _json(resp):
    try:
        return resp.get_json()
    except Exception:
        return None


def _track(key="MiguMusicClient:12345", name="晴天", singers="周杰伦", **extra):
    data = {
        "track_key": key, "source": "Migu", "source_id": "MiguMusicClient",
        "song_name": name, "singers": singers, "ext": "mp3",
        "cover_url": "http://example.com/cover.jpg", "token": "volatile",
    }
    data.update(extra)
    return data


def main():
    # ---- 6.1 sources ----
    resp = client.get("/api/music/sources")
    body = _json(resp)
    check(resp.status_code == 200 and body and body["ok"] is True,
          "sources 返回 200 且 ok=true")
    check(body and len(body["data"]["sources"]) == 3, "sources 列表含 3 个音源",
          str(body))
    check(body and body["data"]["defaults"] == ["MiguMusicClient"],
          "defaults 仅咪咕", str(body and body["data"]))

    # ---- 6.2 search：空参 400 ----
    resp = client.get("/api/music/search?q=")
    body = _json(resp)
    check(resp.status_code == 400 and body and body["ok"] is False
          and "关键词" in body["error"], "search 空参 400 信封", str(body))

    # ---- 6.2 search：SSE 帧格式 ----
    resp = client.get("/api/music/search?q=晴天&sources=MiguMusicClient")
    text = resp.get_data(as_text=True)
    check(resp.status_code == 200 and resp.mimetype == "text/event-stream",
          "search 返回 text/event-stream")
    check("retry: 10000" in text, "SSE 首帧 retry: 10000")
    check("event: source_start" in text and "event: result" in text
          and "event: source_done" in text and "event: done" in text,
          "SSE 含 source_start/result/source_done/done 帧", text[:200])
    hist = store.get_search_history(limit=10, db_path=store.DB_PATH)
    check(any(h["keyword"] == "晴天" for h in hist), "搜索历史已记录")

    # ---- 6.3 stream：token 无效 404 ----
    resp = client.get("/api/music/stream/not_exist_token")
    check(resp.status_code == 404, "stream 无效 token 返回 404")

    # ---- 6.4 cover：token 无效 404 ----
    resp = client.get("/api/music/cover/not_exist_token")
    check(resp.status_code == 404, "cover 无效 token 返回 404")

    # ---- 6.5 lyric ----
    resp = client.get(f"/api/music/lyric/{VALID_TOKEN}")
    body = _json(resp)
    check(resp.status_code == 200 and body["ok"] and body["data"]["lyric"] == "晴天歌词原文",
          "lyric 返回歌词原文", str(body))
    resp = client.get("/api/music/lyric/not_exist_token")
    body = _json(resp)
    check(resp.status_code == 200 and body["data"]["lyric"] == "",
          "lyric 无效 token 返回空串", str(body))

    # ---- 6.6 download：流程 ----
    resp = client.post("/api/music/download", json={"token": VALID_TOKEN})
    body = _json(resp)
    check(resp.status_code == 200 and body["ok"]
          and body["data"]["download_id"] == "dl_test_001",
          "download 启动返回 download_id", str(body))
    resp = client.post("/api/music/download", json={"token": "bad"})
    check(resp.status_code == 404 and _json(resp)["ok"] is False,
          "download 无效 token 404", str(_json(resp)))
    resp = client.post("/api/music/download", json={})
    check(resp.status_code == 400, "download 缺 token 400")

    resp = client.get("/api/music/download/dl_test_001")
    body = _json(resp)
    check(resp.status_code == 200 and body["ok"]
          and body["data"]["status"] == "done", "download 状态查询", str(body))
    resp = client.get("/api/music/download/no_such_id")
    check(resp.status_code == 404, "download 未知 id 404")

    resp = client.get("/api/music/downloads")
    body = _json(resp)
    item = body["data"]["items"][0] if body["data"]["items"] else {}
    check(resp.status_code == 200 and len(body["data"]["items"]) == 1,
          "downloads 列表 1 条", str(body))
    check(item.get("rel_url") == "/api/music/local/Migu/晴天 - 周杰伦.mp3",
          "downloads rel_url 透传 music.list_downloads", str(item))

    # local：short 白名单防穿越
    resp = client.get("/api/music/local/evil/../../etc/passwd")
    check(resp.status_code == 404, "local 非白名单 short 404")
    resp = client.get("/api/music/local/Migu/晴天 - 周杰伦.mp3")
    check(resp.status_code == 404, "local 白名单 short 但文件不存在 404（未穿越）")

    # ---- 6.7 favorites ----
    resp = client.get("/api/music/favorites")
    body = _json(resp)
    check(resp.status_code == 200 and body["data"]["items"] == [], "初始收藏为空")

    resp = client.post("/api/music/favorites/toggle", json={"track": _track()})
    body = _json(resp)
    check(resp.status_code == 200 and body["ok"] and body["data"]["favorited"] is True
          and body["data"]["track_key"] == "MiguMusicClient:12345",
          "toggle 收藏成功", str(body))
    resp = client.get("/api/music/favorites")
    check(len(_json(resp)["data"]["items"]) == 1, "收藏列表 1 条")

    resp = client.post("/api/music/favorites/toggle", json={"track": _track()})
    body = _json(resp)
    check(body["data"]["favorited"] is False, "再次 toggle 取消收藏", str(body))
    resp = client.post("/api/music/favorites/toggle", json={})
    check(resp.status_code == 400, "favorites/toggle 缺 track 400")

    # ---- 6.7 play / 历史 / 统计 ----
    resp = client.post("/api/music/play", json={"track": _track(name="晴天")})
    body = _json(resp)
    check(resp.status_code == 200 and body["ok"] and body["data"]["recorded"] is True
          and body["data"]["play_count"] == 1, "play 记录成功", str(body))
    resp = client.post("/api/music/play", json={})
    check(resp.status_code == 400, "play 缺 track 400")

    resp = client.get("/api/music/history/plays")
    body = _json(resp)
    check(resp.status_code == 200 and len(body["data"]["items"]) == 1,
          "最近播放 1 条", str(body))

    # 搜索历史：单条删除 / 清空
    store.record_search_history("删除我", ["Migu"], db_path=store.DB_PATH)
    resp = client.get("/api/music/history/search")
    check(len(_json(resp)["data"]["items"]) >= 2, "搜索历史多条", str(_json(resp)))
    resp = client.delete("/api/music/history/search?q=删除我")
    body = _json(resp)
    check(resp.status_code == 200 and body["data"]["deleted"] == 1,
          "DELETE history/search 单条删除", str(body))
    resp = client.delete("/api/music/history/search")
    body = _json(resp)
    check(body["data"]["deleted"] >= 1, "DELETE history/search 清空全部", str(body))

    resp = client.delete("/api/music/history/plays")
    body = _json(resp)
    check(resp.status_code == 200 and body["data"]["deleted"] == 1,
          "DELETE history/plays 清空", str(body))

    # stats
    resp = client.get("/api/music/stats")
    body = _json(resp)
    check(resp.status_code == 200 and set(body["data"].keys()) ==
          {"favorites", "searches", "plays"}, "stats 字段齐全", str(body))

    # ---- 6.8 replay ----
    resp = client.post("/api/music/replay", json={})
    check(resp.status_code == 400, "replay 缺 track_key 400")
    resp = client.post("/api/music/replay", json={"track_key": "missing:key"})
    body = _json(resp)
    check(resp.status_code == 404 and body["ok"] is False
          and "搜不到" in body["error"], "replay 找不到 404 中文信封", str(body))
    resp = client.post("/api/music/replay", json={"track_key": "MiguMusicClient:12345"})
    body = _json(resp)
    check(resp.status_code == 200 and body["data"]["mode"] == "stream"
          and body["data"]["token"] == VALID_TOKEN, "replay 成功返回 stream", str(body))

    # ---- 6.4 cover?key=：磁盘缓存命中（不打网络）----
    store.toggle_favorite(_track(), db_path=store.DB_PATH)
    key = "MiguMusicClient:12345"
    import hashlib
    base = os.path.join(config.MUSIC_COVER_DIR,
                        hashlib.sha1(key.encode("utf-8")).hexdigest())
    with open(base, "wb") as fp:
        fp.write(b"\x89PNG\r\n\x1a\nfake-png")
    with open(base + ".type", "w", encoding="utf-8") as fp:
        fp.write("image/png")
    resp = client.get(f"/api/music/cover?key={key}")
    check(resp.status_code == 200 and resp.mimetype == "image/png",
          "cover?key= 命中磁盘缓存", f"status={resp.status_code}")
    resp = client.get("/api/music/cover?key=no_such_key")
    check(resp.status_code == 404, "cover?key= 未知 key 404")

    # ---- 确保没有 earphone 路由被本蓝图注册 ----
    rules = [r.rule for r in app.url_map.iter_rules()]
    check(not any("/earphone" in rule for rule in rules),
          "本蓝图未注册 earphone 路由", str(rules))

    # 清理临时文件
    try:
        store.delete_search_history(db_path=store.DB_PATH)
        store.clear_play_history(db_path=store.DB_PATH)
    except Exception:
        pass
    shutil.rmtree(TMP_DIR, ignore_errors=True)
    shutil.rmtree(FAKE_DOWNLOAD_DIR, ignore_errors=True)

    print(f"\n===== music_api 测试完成：PASS={passed} FAIL={failed} =====")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
