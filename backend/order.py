# -*- coding: utf-8 -*-
"""根目录真实顺序读取、预览、草稿、备份、写盘重排与回滚。

写盘流程（apply）：预览校验 → 备份根目录簇链原始字节 + JSON 清单 →
按 512 对齐只写变化扇区 → 回读校验（顺序 / 集合 / LFN 校验和 / Windows 侧目录）
→ 任一环节失败自动用备份字节写回并回读确认。所有写操作经线程锁串行化。
"""
import datetime
import hashlib
import os
import threading

import config
from backend import device
from backend import fat32
from backend import state


class OrderError(Exception):
    """顺序重排相关的可预期错误，API 层捕获后转中文 error。"""


_LOCK = threading.Lock()


def _now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _stamp():
    return datetime.datetime.now().strftime("%Y%m%d_%H%M%S")


# --------------------------------------------------------------------------- #
# 读取
# --------------------------------------------------------------------------- #
def _regular(entries):
    return [e for e in entries if not e.get("is_dir") and not e.get("is_volume")]


def get_order():
    """读取当前根目录顺序。优先 raw FAT32 解析，失败降级 os 目录扫描。"""
    dev = device.get_device_status()
    drive = dev["drive"] if dev["connected"] else ""
    drive_path = dev["drive_path"] if dev["connected"] else ""
    entries = []
    mode = "name_fallback"
    message = dev.get("message") or ""

    if drive and dev.get("raw_access"):
        h = None
        try:
            h = device.open_volume(drive)
            if h is not None:
                boot = h.read(0, 512)
                bpb = fat32.parse_bpb(boot)
                lay = fat32.layout(bpb)
                root_bytes, _chain = fat32.read_chain(h, lay, bpb["root_cluster"])
                parsed = fat32.parse_directory(root_bytes)
                for i, e in enumerate(parsed, 1):
                    entries.append({
                        "index": i,
                        "name": e["name"],
                        "short_name": e["short_name"],
                        "size": e["size"],
                        "path": drive_path + e["name"],
                        "is_dir": e["is_dir"],
                        "is_volume": e["is_volume"],
                    })
                mode = "fat32_raw"
        except OSError as e:
            message = f"raw 解析失败，降级目录扫描：{e}"
            entries = []
        finally:
            if h is not None:
                h.close()

    if not entries and drive_path:
        try:
            for i, name in enumerate(os.listdir(drive_path), 1):
                p = os.path.join(drive_path, name)
                entries.append({
                    "index": i,
                    "name": name,
                    "short_name": name,
                    "size": os.path.getsize(p) if os.path.isfile(p) else 0,
                    "path": p,
                    "is_dir": os.path.isdir(p),
                    "is_volume": False,
                })
            message = (message + "；" if message else "") + "使用目录扫描顺序（非 FAT 原始顺序）"
        except OSError as e:
            message = f"目录扫描失败：{e}"

    current = [e["name"] for e in _regular(entries)]
    plan = state.load_json("order_plan", None)
    backups = _list_backups()
    last_backup = backups[0]["time"] if backups else None
    up_to_date = plan is None or list(plan) == current

    return {
        "drive": drive,
        "mode": mode,
        "entries": entries,
        "backup_available": bool(backups),
        "last_backup": last_backup,
        "pending_plan": plan,
        "up_to_date": up_to_date,
        "message": message,
    }


# --------------------------------------------------------------------------- #
# 预览 / 草稿
# --------------------------------------------------------------------------- #
def _lcs_diff(a, b):
    """最小需要移动的条目数 = 总数 - 最长公共子序列长度。"""
    n, m = len(a), len(b)
    dp = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n):
        for j in range(m):
            if a[i] == b[j]:
                dp[i + 1][j + 1] = dp[i][j] + 1
            else:
                dp[i + 1][j + 1] = max(dp[i][j + 1], dp[i + 1][j])
    return n - dp[n][m]


def preview_order(names):
    """校验目标顺序，返回 valid / changed_count / errors / plan（不写盘）。"""
    order = get_order()
    current = [e["name"] for e in _regular(order["entries"])]
    errors = []
    if not isinstance(names, list):
        errors.append("names 必须为字符串数组")
        names = []
    else:
        dups = sorted({n for n in names if names.count(n) > 1})
        if dups:
            errors.append(f"存在重复条目：{', '.join(dups)}")
        missing = [n for n in current if n not in names]
        extra = [n for n in names if n not in current]
        if missing:
            errors.append(f"缺少文件：{', '.join(missing)}")
        if extra:
            errors.append(f"多出文件：{', '.join(extra)}")
    valid = not errors
    changed = _lcs_diff(current, list(names)) if valid else len(current)
    return {
        "valid": valid,
        "changed_count": changed,
        "errors": errors,
        "plan": list(names) if valid else [],
    }


def save_plan(names):
    prev = preview_order(names)
    if not prev["valid"]:
        raise OrderError("草稿校验未通过：" + "；".join(prev["errors"]))
    state.save_json("order_plan", list(names))
    return {"saved": True, "count": len(names)}


def clear_plan():
    state.save_json("order_plan", None)
    return {"cleared": True}


# --------------------------------------------------------------------------- #
# 备份
# --------------------------------------------------------------------------- #
def _list_backups():
    import json
    out = []
    try:
        for fn in os.listdir(config.BACKUP_DIR):
            if fn.startswith("rootdir_") and fn.endswith(".json"):
                try:
                    with open(os.path.join(config.BACKUP_DIR, fn),
                              "r", encoding="utf-8") as f:
                        out.append(json.load(f))
                except (OSError, ValueError):
                    pass
    except OSError:
        pass
    out.sort(key=lambda m: m.get("time", ""), reverse=True)
    return out


def _write_manifest(path, manifest):
    import json
    import tempfile
    fd, tmp = tempfile.mkstemp(prefix=".tmp_", suffix=".json",
                               dir=config.BACKUP_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _record_history(backup_id, time, note, kind, before, after, verified):
    history = state.load_json("order_history", [])
    history.append({
        "backup_id": backup_id, "time": time, "note": note, "kind": kind,
        "before": before, "after": after, "verified": verified,
    })
    state.save_json("order_history", history)


# --------------------------------------------------------------------------- #
# 写盘 / 回滚
# --------------------------------------------------------------------------- #
def _write_root_dir(h, lay, chain, old_bytes, new_bytes):
    """按扇区对齐写入根目录链，仅写内容有变化的扇区。"""
    bps = lay["bytes_per_sector"]
    csize = lay["cluster_size"]
    for idx, cluster in enumerate(chain):
        base = fat32.cluster_offset(lay, cluster)
        seg_old = old_bytes[idx * csize:(idx + 1) * csize]
        seg_new = new_bytes[idx * csize:(idx + 1) * csize]
        for off in range(0, csize, bps):
            if seg_old[off:off + bps] != seg_new[off:off + bps]:
                h.write(base + off, seg_new[off:off + bps])


def _restore(h, lay, chain, orig_bytes):
    """用备份原始字节整条簇链写回，并 flush。"""
    csize = lay["cluster_size"]
    for idx, cluster in enumerate(chain):
        base = fat32.cluster_offset(lay, cluster)
        chunk = orig_bytes[idx * csize:(idx + 1) * csize]
        h.write(base, chunk)
    h.flush()


def _open_raw_or_error(drive):
    h = device.open_volume(drive, rw=True)
    if h is None:
        raise OrderError("raw 卷句柄打开失败（可能需要管理员权限），无法写盘")
    return h


def apply_order(names, note=""):
    """备份 → 写盘 → 回读校验；失败自动回滚。返回写入结果。"""
    with _LOCK:
        prev = preview_order(names)
        if not prev["valid"]:
            raise OrderError("预览校验未通过：" + "；".join(prev["errors"]))
        names = list(names)

        dev = device.get_device_status(refresh=True)
        if not dev["connected"]:
            raise OrderError("设备未连接，无法写盘")
        drive = dev["drive"]

        h = _open_raw_or_error(drive)
        bin_path = None
        lay = None
        chain = None
        bpb = None
        try:
            boot = h.read(0, 512)
            bpb = fat32.parse_bpb(boot)
            lay = fat32.layout(bpb)
            root_bytes, chain = fat32.read_chain(h, lay, bpb["root_cluster"])
            parsed = fat32.parse_directory(root_bytes)
            before = [e["name"] for e in _regular(parsed)]

            os.makedirs(config.BACKUP_DIR, exist_ok=True)
            backup_id = "rootdir_" + _stamp()
            bin_path = os.path.join(config.BACKUP_DIR, backup_id + ".bin")
            manifest_path = os.path.join(config.BACKUP_DIR, backup_id + ".json")
            offsets = [fat32.cluster_offset(lay, c) for c in chain]
            sha = hashlib.sha256(root_bytes).hexdigest()
            with open(bin_path, "wb") as f:
                f.write(root_bytes)

            new_bytes = fat32.build_reordered(root_bytes, parsed, names)
            if len(new_bytes) != len(root_bytes):
                raise OrderError(
                    f"重排结果长度异常（{len(new_bytes)} != {len(root_bytes)}），已中止写盘")
            h.flush()
            locked = h.ioctl(0x00090018)  # FSCTL_LOCK_VOLUME，拿不到锁不致命
            lock_msg = None if locked else "卷锁定失败（不致命），继续写盘"
            _write_root_dir(h, lay, chain, root_bytes, new_bytes)
            h.flush()
            # 写盘完成先解锁卷，否则 Windows 侧 os.listdir 等其他句柄会被拒绝
            h.ioctl(0x0009001C)  # FSCTL_UNLOCK_VOLUME

            after_bytes, _ = fat32.read_chain(h, lay, bpb["root_cluster"])
            v = fat32.verify_reordered(after_bytes, names, parsed)
            win_names = set(os.listdir(dev["drive_path"]))
            missing_win = [n for n in names if n not in win_names]
            if missing_win:
                v["errors"].append("Windows 侧目录缺少：" + ", ".join(missing_win))

            if not v["ok"]:
                _restore(h, lay, chain, root_bytes)
                h.ioctl(0x0009001C)
                _record_history(backup_id, _now(), note, "apply",
                                before, before, False)
                raise OrderError("写后校验失败，已自动回滚：" + "；".join(v["errors"]))

            manifest = {
                "backup_id": backup_id, "type": "rootdir", "time": _now(),
                "note": note, "items": len(before), "bytes": len(root_bytes),
                "before": before, "after": names, "kind": "apply",
                "verified": True, "cluster_chain": chain,
                "root_dir_offsets": offsets, "sha256": sha,
            }
            _write_manifest(manifest_path, manifest)
            _record_history(backup_id, manifest["time"], note, "apply",
                            before, names, True)
            result = {
                "changed": prev["changed_count"] > 0,
                "backup_id": backup_id,
                "verified": True,
                "order_after": names,
                "moved": prev["changed_count"],
            }
            if lock_msg:
                result["message"] = lock_msg
            return result
        except OrderError:
            raise
        except Exception as e:
            # 兜底：若备份已生成则尝试回滚
            if bin_path is not None and lay is not None and chain is not None:
                try:
                    with open(bin_path, "rb") as f:
                        orig = f.read()
                    _restore(h, lay, chain, orig)
                    h.ioctl(0x0009001C)
                except OSError:
                    pass
            raise OrderError(f"写盘异常，已尝试回滚：{e}")
        finally:
            try:
                h.ioctl(0x0009001C)
            except Exception:
                pass
            h.close()


def rollback(backup_id=None):
    """从指定（或缺省最近一次）rootdir 备份还原根目录并回读校验。"""
    with _LOCK:
        backups = _list_backups()
        if not backups:
            raise OrderError("没有可回滚的备份")
        if backup_id is None:
            manifest = backups[0]
        else:
            match = [b for b in backups if b.get("backup_id") == backup_id]
            if not match:
                raise OrderError(f"备份不存在：{backup_id}")
            manifest = match[0]

        os.makedirs(config.BACKUP_DIR, exist_ok=True)
        bin_path = os.path.join(config.BACKUP_DIR,
                                manifest["backup_id"] + ".bin")
        if not os.path.exists(bin_path):
            raise OrderError("备份数据缺失：" + os.path.basename(bin_path))

        dev = device.get_device_status(refresh=True)
        if not dev["connected"]:
            raise OrderError("设备未连接，无法回滚")
        h = _open_raw_or_error(dev["drive"])
        try:
            boot = h.read(0, 512)
            bpb = fat32.parse_bpb(boot)
            lay = fat32.layout(bpb)
            _cur, chain = fat32.read_chain(h, lay, bpb["root_cluster"])
            h.flush()
            h.ioctl(0x00090018)  # FSCTL_LOCK_VOLUME，拿不到锁不致命
            with open(bin_path, "rb") as f:
                orig = f.read()
            _restore(h, lay, chain, orig)
            h.ioctl(0x0009001C)  # FSCTL_UNLOCK_VOLUME

            after_bytes, _ = fat32.read_chain(h, lay, bpb["root_cluster"])
            v = fat32.verify_reordered(after_bytes, manifest.get("before", []),
                                      None)
            if not v["ok"]:
                raise OrderError("回滚后校验失败：" + "；".join(v["errors"]))

            current = [e["name"] for e in
                       fat32.parse_directory(after_bytes)
                       if not e["is_dir"] and not e["is_volume"]]
            _record_history(manifest["backup_id"], _now(),
                            "回滚到 " + manifest["backup_id"], "rollback",
                            manifest.get("after", []), current, True)
            return {
                "restored": True,
                "backup_id": manifest["backup_id"],
                "verified": True,
                "order_after": manifest.get("before", []),
            }
        finally:
            h.close()


def get_history():
    return state.load_json("order_history", [])
