# -*- coding: utf-8 -*-
"""伽声管家 · 在线音乐本地数据（搜索历史 / 我喜欢 / 最近播放）

独立 SQLite 数据库（默认 data/music.db），与声轨播放器的 data/musicdl.db 互不影响。
所有公开函数都支持可选 db_path 参数，便于测试使用临时数据库。
"""
import json
import os
import sqlite3
import threading
import time

import config

DB_PATH = os.path.join(config.DATA_DIR, "music.db")
SEARCH_HISTORY_LIMIT = 50
PLAY_HISTORY_LIMIT = 200
FAVORITES_LIMIT = 500

_INIT_LOCK = threading.Lock()
_INITIALIZED = set()


def _resolve(db_path=None):
    return os.path.abspath(db_path or DB_PATH)


def _fmt_time(ts):
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(ts)))
    except Exception:
        return ""


def _connect(db_path=None):
    path = _resolve(db_path)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA busy_timeout=10000")
    except Exception:
        pass
    if path not in _INITIALIZED:
        with _INIT_LOCK:
            if path not in _INITIALIZED:
                _ensure_schema(conn)
                _INITIALIZED.add(path)
    return conn


def _ensure_schema(conn):
    conn.execute(
        """CREATE TABLE IF NOT EXISTS search_history (
            keyword TEXT PRIMARY KEY COLLATE NOCASE,
            sources TEXT NOT NULL DEFAULT '',
            searched_at REAL NOT NULL,
            count INTEGER NOT NULL DEFAULT 1
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS favorites (
            track_key TEXT PRIMARY KEY,
            source TEXT NOT NULL DEFAULT '',
            payload TEXT NOT NULL,
            added_at REAL NOT NULL
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS play_history (
            track_key TEXT PRIMARY KEY,
            source TEXT NOT NULL DEFAULT '',
            payload TEXT NOT NULL,
            played_at REAL NOT NULL,
            play_count INTEGER NOT NULL DEFAULT 1
        )"""
    )
    conn.commit()


def init_db(db_path=None):
    """显式初始化数据库（幂等）；公开函数内部也会自动建表。"""
    path = _resolve(db_path)
    conn = _connect(db_path)
    try:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.commit()
        except Exception:
            pass
    finally:
        conn.close()
    return path


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------
def _clean_sources(sources):
    if sources is None:
        return []
    if isinstance(sources, str):
        raw = sources.split(",")
    elif isinstance(sources, (list, tuple, set)):
        raw = []
        for item in sources:
            if item is None:
                continue
            raw.extend(str(item).split(","))
    else:
        raw = [str(sources)]
    out = []
    for item in raw:
        text = str(item).strip()
        if text and text not in out:
            out.append(text)
    return out


def _normalize_track(track):
    """清洗曲目快照：去掉易过期的 token/stream_url，保留可持久化的展示字段。"""
    if not isinstance(track, dict):
        raise ValueError("曲目信息格式错误")
    payload = {}
    for key, value in track.items():
        if key in ("token", "stream_url", "added_at", "played_at", "play_count"):
            continue
        if key == "track_key":
            continue
        if value is None or isinstance(value, (str, int, float, bool)):
            payload[key] = value
        elif isinstance(value, (list, dict)):
            payload[key] = value
        else:
            payload[key] = str(value)
    track_key = str(track.get("track_key") or "").strip()
    if not track_key:
        raise ValueError("缺少 track_key")
    source = str(track.get("source") or payload.get("source") or "").strip()
    if not source and ":" in track_key:
        source = track_key.split(":", 1)[0]
    payload["source"] = source
    payload["track_key"] = track_key
    return track_key, source, payload


def _dumps(payload):
    return json.dumps(payload, ensure_ascii=False, default=str)


def _loads(text):
    try:
        data = json.loads(text) if text else {}
    except Exception:
        data = {}
    return data if isinstance(data, dict) else {}


# ---------------------------------------------------------------------------
# 搜索历史
# ---------------------------------------------------------------------------
def record_search_history(keyword, sources=None, db_path=None):
    keyword = str(keyword or "").strip()
    if not keyword:
        return None
    srcs = ",".join(_clean_sources(sources))
    now = time.time()
    conn = _connect(db_path)
    try:
        conn.execute(
            """INSERT INTO search_history(keyword, sources, searched_at, count) VALUES(?,?,?,1)
               ON CONFLICT(keyword) DO UPDATE SET
                   sources=excluded.sources,
                   searched_at=excluded.searched_at,
                   count=search_history.count + 1""",
            (keyword, srcs, now),
        )
        conn.execute(
            """DELETE FROM search_history WHERE keyword NOT IN
               (SELECT keyword FROM search_history ORDER BY searched_at DESC LIMIT ?)""",
            (SEARCH_HISTORY_LIMIT,),
        )
        conn.commit()
    finally:
        conn.close()
    return None


def get_search_history(limit=20, db_path=None):
    try:
        limit = max(0, int(limit))
    except Exception:
        limit = 20
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT keyword, sources, searched_at, count FROM search_history "
            "ORDER BY searched_at DESC, rowid DESC LIMIT ?",
            (limit,),
        ).fetchall()
    finally:
        conn.close()
    out = []
    for row in rows:
        ts = float(row["searched_at"] or 0)
        out.append({
            "keyword": row["keyword"],
            "sources": _clean_sources(row["sources"]),
            "searched_at": ts,
            "time": _fmt_time(ts),
            "count": int(row["count"] or 1),
        })
    return out


def delete_search_history(keyword=None, db_path=None):
    keyword = str(keyword or "").strip()
    conn = _connect(db_path)
    try:
        if keyword:
            cur = conn.execute("DELETE FROM search_history WHERE keyword = ? COLLATE NOCASE", (keyword,))
        else:
            cur = conn.execute("DELETE FROM search_history")
        conn.commit()
        return int(cur.rowcount or 0)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 我喜欢
# ---------------------------------------------------------------------------
def is_favorite(track_key, db_path=None):
    key = str(track_key or "").strip()
    if not key:
        return False
    conn = _connect(db_path)
    try:
        row = conn.execute("SELECT 1 FROM favorites WHERE track_key = ?", (key,)).fetchone()
        return row is not None
    finally:
        conn.close()


def get_favorite(track_key, db_path=None):
    key = str(track_key or "").strip()
    if not key:
        return None
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT track_key, source, payload, added_at FROM favorites WHERE track_key = ?",
            (key,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    rec = _loads(row["payload"])
    rec["track_key"] = row["track_key"]
    rec["source"] = row["source"] or rec.get("source", "")
    rec["added_at"] = float(row["added_at"] or 0)
    return rec


def toggle_favorite(track, db_path=None):
    key, source, payload = _normalize_track(track)
    now = time.time()
    conn = _connect(db_path)
    try:
        exists = conn.execute("SELECT 1 FROM favorites WHERE track_key = ?", (key,)).fetchone()
        if exists:
            conn.execute("DELETE FROM favorites WHERE track_key = ?", (key,))
            conn.commit()
            return {"favorited": False, "track_key": key}
        conn.execute(
            "INSERT OR REPLACE INTO favorites(track_key, source, payload, added_at) VALUES(?,?,?,?)",
            (key, source, _dumps(payload), now),
        )
        conn.execute(
            """DELETE FROM favorites WHERE track_key NOT IN
               (SELECT track_key FROM favorites ORDER BY added_at DESC LIMIT ?)""",
            (FAVORITES_LIMIT,),
        )
        conn.commit()
    finally:
        conn.close()
    rec = dict(payload)
    rec["added_at"] = now
    return {"favorited": True, "track_key": key, "record": rec}


def get_favorites(db_path=None):
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT track_key, source, payload, added_at FROM favorites "
            "ORDER BY added_at DESC, rowid DESC"
        ).fetchall()
    finally:
        conn.close()
    out = []
    for row in rows:
        rec = _loads(row["payload"])
        rec["track_key"] = row["track_key"]
        rec["source"] = row["source"] or rec.get("source", "")
        rec["added_at"] = float(row["added_at"] or 0)
        out.append(rec)
    return out


# ---------------------------------------------------------------------------
# 最近播放
# ---------------------------------------------------------------------------
def record_play(track, db_path=None):
    key, source, payload = _normalize_track(track)
    now = time.time()
    conn = _connect(db_path)
    try:
        conn.execute(
            """INSERT INTO play_history(track_key, source, payload, played_at, play_count)
               VALUES(?,?,?,?,1)
               ON CONFLICT(track_key) DO UPDATE SET
                   source=excluded.source,
                   payload=excluded.payload,
                   played_at=excluded.played_at,
                   play_count=play_history.play_count + 1""",
            (key, source, _dumps(payload), now),
        )
        conn.execute(
            """DELETE FROM play_history WHERE track_key NOT IN
               (SELECT track_key FROM play_history ORDER BY played_at DESC LIMIT ?)""",
            (PLAY_HISTORY_LIMIT,),
        )
        row = conn.execute(
            "SELECT play_count FROM play_history WHERE track_key = ?", (key,)
        ).fetchone()
        conn.commit()
        count = int(row["play_count"] if row else 1)
    finally:
        conn.close()
    return {"recorded": True, "track_key": key, "play_count": count}


def get_play_history(limit=PLAY_HISTORY_LIMIT, db_path=None):
    try:
        limit = max(0, int(limit))
    except Exception:
        limit = PLAY_HISTORY_LIMIT
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT track_key, source, payload, played_at, play_count FROM play_history "
            "ORDER BY played_at DESC, rowid DESC LIMIT ?",
            (limit,),
        ).fetchall()
    finally:
        conn.close()
    out = []
    for row in rows:
        rec = _loads(row["payload"])
        rec["track_key"] = row["track_key"]
        rec["source"] = row["source"] or rec.get("source", "")
        rec["played_at"] = float(row["played_at"] or 0)
        rec["play_count"] = int(row["play_count"] or 1)
        out.append(rec)
    return out


def clear_play_history(db_path=None):
    conn = _connect(db_path)
    try:
        cur = conn.execute("DELETE FROM play_history")
        conn.commit()
        return int(cur.rowcount or 0)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 综合查询
# ---------------------------------------------------------------------------
def get_track(track_key, db_path=None):
    """按 track_key 取回已保存的曲目快照：优先收藏，其次播放历史。"""
    rec = get_favorite(track_key, db_path=db_path)
    if rec is not None:
        return rec
    key = str(track_key or "").strip()
    if not key:
        return None
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT track_key, source, payload, played_at, play_count FROM play_history "
            "WHERE track_key = ?",
            (key,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    rec = _loads(row["payload"])
    rec["track_key"] = row["track_key"]
    rec["source"] = row["source"] or rec.get("source", "")
    rec["played_at"] = float(row["played_at"] or 0)
    rec["play_count"] = int(row["play_count"] or 1)
    return rec


def get_stats(db_path=None):
    conn = _connect(db_path)
    try:
        fav = conn.execute("SELECT COUNT(*) AS n FROM favorites").fetchone()["n"]
        search = conn.execute("SELECT COUNT(*) AS n FROM search_history").fetchone()["n"]
        plays = conn.execute("SELECT COUNT(*) AS n FROM play_history").fetchone()["n"]
    finally:
        conn.close()
    return {"favorites": int(fav or 0), "searches": int(search or 0), "plays": int(plays or 0)}