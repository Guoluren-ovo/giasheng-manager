# -*- coding: utf-8 -*-
"""通用 JSON 状态存取（原子写 + 线程锁）"""
import json
import os
import tempfile
import threading

import config

_LOCK = threading.RLock()


def _path(name):
    if not name.endswith(".json"):
        name = name + ".json"
    return os.path.join(config.DATA_DIR, name)


def load_json(name, default=None):
    """读取 data/<name>.json；不存在或损坏时返回 default 的深拷贝。"""
    p = _path(name)
    with _LOCK:
        try:
            with open(p, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            if default is None:
                return None
            return json.loads(json.dumps(default, ensure_ascii=False))


def save_json(name, obj):
    """原子写 data/<name>.json。"""
    p = _path(name)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with _LOCK:
        fd, tmp = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=os.path.dirname(p))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(obj, f, ensure_ascii=False, indent=2)
            os.replace(tmp, p)
        except Exception:
            try:
                os.remove(tmp)
            except Exception:
                pass
            raise