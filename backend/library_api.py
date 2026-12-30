# -*- coding: utf-8 -*-
"""伽声管家 · 曲库 / 导入 / 备份恢复 路由（Blueprint）。

路由全路径 `/api/...`，信封：成功 {"ok": true, "data": ...}，
失败 {"ok": false, "error": "中文错误信息"}，HTTP 200（参数错误可 400）。
"""
import os
import re
import shutil
from datetime import datetime

from flask import Blueprint, request, send_file, jsonify

import config
from backend import library, library_delete as ld, transcode

bp = Blueprint("library", __name__)

_MIME = {
    ".mp3": "audio/mpeg",
    ".flac": "audio/flac",
    ".aac": "audio/aac",
    ".m4a": "audio/mp4",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".wma": "audio/x-ms-wma",
}


def _ok(data, msg=None):
    body = {"ok": True, "data": data}
    if msg:
        body["msg"] = msg
    return jsonify(body), 200


def _fail(error, code=200):
    return jsonify({"ok": False, "error": error}), code


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _public_items(items):
    """去掉内部下划线前缀字段（_raw_tags/_mtime）后再返回前端。"""
    return [{k: v for k, v in it.items() if not k.startswith("_")}
            for it in items]


# ---------------------------------------------------------------------------
# 曲库查询 / 试听
# ---------------------------------------------------------------------------

@bp.route("/api/library", methods=["GET"])
def api_library():
    try:
        refresh = request.args.get("refresh", "0") == "1"
        data = library.scan(force=refresh)
        data["items"] = _public_items(data["items"])
        return _ok(data)
    except Exception as e:
        return _fail(f"曲库扫描失败: {repr(e)}")


@bp.route("/api/library/scan", methods=["POST"])
def api_library_scan():
    try:
        data = library.scan(force=True)
        data["items"] = _public_items(data["items"])
        return _ok(data)
    except Exception as e:
        return _fail(f"强制重扫失败: {repr(e)}")


@bp.route("/api/library/detail", methods=["GET"])
def api_library_detail():
    try:
        name = request.args.get("name", "")
        item = library.detail(name)
        if item is None:
            return _fail("文件不存在于 F: 根目录", 404)
        return _ok(item)
    except Exception as e:
        return _fail(f"读取单曲详情失败: {repr(e)}")


@bp.route("/api/library/stream", methods=["GET"])
def api_library_stream():
    try:
        name = request.args.get("name", "")
        path = library.find_audio(name)
        if path is None:
            return _fail("文件不存在或类型不支持", 404)
        ext = os.path.splitext(path)[1].lower()
        mimetype = _MIME.get(ext, "application/octet-stream")
        # conditional=True 支持 Range，供前端 <audio> 拖动进度
        return send_file(path, mimetype=mimetype, conditional=True)
    except Exception as e:
        return _fail(f"音频流读取失败: {repr(e)}")


@bp.route("/api/library/item", methods=["PATCH"])
def api_library_item():
    try:
        body = request.get_json(force=True, silent=True) or {}
        name = body.get("name", "")
        if not name:
            return _fail("缺少文件名 name", 400)
        patches = {k: body[k] for k in ("tags", "rating", "favorite", "note")
                   if k in body}
        item, err = library.update_annotation(name, patches)
        if err:
            return _fail(err, 404)
        return _ok(item, "标注已更新")
    except Exception as e:
        return _fail(f"更新标注失败: {repr(e)}")


@bp.route("/api/library/delete", methods=["POST"])
def api_library_delete():
    try:
        body = request.get_json(force=True, silent=True) or {}
        result = ld.delete_tracks(body.get("names"))
        return _ok(result, f"已删除 {result['deleted_count']} 首")
    except ld.DeleteError as exc:
        return _fail(exc.message, exc.code)
    except Exception as e:
        return _fail(f"删除失败: {repr(e)}", 500)


# ---------------------------------------------------------------------------
# 导入 / 转码
# ---------------------------------------------------------------------------

@bp.route("/api/import/formats", methods=["GET"])
def api_import_formats():
    try:
        return _ok(transcode.get_formats())
    except Exception as e:
        return _fail(f"读取转码格式失败: {repr(e)}")


@bp.route("/api/import/upload", methods=["POST"])
def api_import_upload():
    try:
        filename = request.args.get("filename", "")
        if not filename:
            return _fail("缺少 filename 参数", 400)
        payload = request.get_data() or b""
        if not payload:
            return _fail("上传内容为空", 400)
        info = transcode.save_upload(filename, payload)
        return _ok(info, "上传完成")
    except Exception as e:
        return _fail(f"上传保存失败: {repr(e)}")


@bp.route("/api/import/run", methods=["POST"])
def api_import_run():
    try:
        body = request.get_json(force=True, silent=True) or {}
        upload_ids = body.get("upload_ids", []) or []
        target_format = body.get("target_format", "mp3")
        mp3_bitrate = int(body.get("mp3_bitrate", 128) or 128)
        out_name = body.get("out_name")
        overwrite = bool(body.get("overwrite", False))
        result = transcode.run_import(upload_ids, target_format, mp3_bitrate,
                                      out_name=out_name, overwrite=overwrite)
        return _ok(result)
    except Exception as e:
        return _fail(f"导入执行失败: {repr(e)}")


@bp.route("/api/import/from_pc", methods=["POST"])
def api_import_from_pc():
    try:
        body = request.get_json(force=True, silent=True) or {}
        paths = body.get("paths", []) or []
        target_format = body.get("target_format", "mp3")
        mp3_bitrate = int(body.get("mp3_bitrate", 128) or 128)
        overwrite = bool(body.get("overwrite", False))
        result = transcode.import_from_pc(paths, target_format, mp3_bitrate,
                                           overwrite=overwrite)
        return _ok(result)
    except Exception as e:
        return _fail(f"本机导入失败: {repr(e)}")


# ---------------------------------------------------------------------------
# 备份 / 恢复
# ---------------------------------------------------------------------------

_BACKUP_ID_RE = re.compile(r"^(library|rootdir)_\d{8}_\d{6}$")


def _backup_dir(backup_id):
    if not backup_id or not _BACKUP_ID_RE.match(backup_id):
        return None
    return os.path.join(config.BACKUP_DIR, backup_id)


def _list_backups():
    """扫描 backups/ 下两类备份，返回清单列表（按 time 倒序）。"""
    items = []
    try:
        entries = list(os.scandir(config.BACKUP_DIR))
    except OSError:
        entries = []

    for entry in entries:
        try:
            # 曲库文件备份：目录 + manifest.json
            if entry.is_dir(follow_symlinks=False) and entry.name.startswith("library_"):
                manifest_path = os.path.join(entry.path, "manifest.json")
                if not os.path.isfile(manifest_path):
                    continue
                import json
                with open(manifest_path, "r", encoding="utf-8") as f:
                    manifest = json.load(f)
                items.append({
                    "backup_id": manifest.get("backup_id", entry.name),
                    "type": "library",
                    "time": manifest.get("time", ""),
                    "note": manifest.get("note", ""),
                    "size_bytes": int(manifest.get("size_bytes", 0) or 0),
                    "items": int(manifest.get("items", 0) or 0),
                })
            # 根目录扇区备份：rootdir_*.json（另一模块写）
            elif entry.is_file(follow_symlinks=False) and entry.name.startswith("rootdir_"):
                import json
                with open(entry.path, "r", encoding="utf-8") as f:
                    manifest = json.load(f)
                items.append({
                    "backup_id": manifest.get("backup_id",
                                              os.path.splitext(entry.name)[0]),
                    "type": "rootdir",
                    "time": manifest.get("time", ""),
                    "note": manifest.get("note", ""),
                    "size_bytes": int(manifest.get("bytes", 0) or 0),
                    "items": int(manifest.get("items", 0) or 0),
                })
        except Exception:
            continue

    items.sort(key=lambda x: x.get("time", ""), reverse=True)
    return items


@bp.route("/api/backups", methods=["GET"])
def api_backups():
    try:
        return _ok({"backups": _list_backups()})
    except Exception as e:
        return _fail(f"读取备份清单失败: {repr(e)}")


def create_library_backup(entries, backup_dir, note):
    """把 entries: [(name, size, src_path)] 复制到 backup_dir 并写 manifest。

    返回 manifest 字典。供路由与自测复用。
    """
    import json
    os.makedirs(backup_dir, exist_ok=True)
    files = []
    total_bytes = 0
    for name, size, src in entries:
        dst = os.path.join(backup_dir, name)
        shutil.copy2(src, dst)
        dst_size = os.path.getsize(dst)
        if dst_size != size:
            raise IOError(f"备份校验失败: {name} 大小不一致")
        files.append({"name": name, "size": dst_size})
        total_bytes += dst_size

    backup_id = os.path.basename(backup_dir)
    manifest = {
        "backup_id": backup_id,
        "type": "library",
        "time": _now(),
        "note": note,
        "items": len(files),
        "size_bytes": total_bytes,
        "files": files,
    }
    manifest_path = os.path.join(backup_dir, "manifest.json")
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    return manifest


@bp.route("/api/backup/create", methods=["POST"])
def api_backup_create():
    try:
        body = request.get_json(force=True, silent=True) or {}
        btype = body.get("type", "library")
        note = body.get("note", "") or ""
        if btype != "library":
            return _fail(f"暂不支持的备份类型: {btype}", 400)

        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_id = f"library_{stamp}"
        backup_dir = os.path.join(config.BACKUP_DIR, backup_id)

        entries = [(name, size, os.path.join(library.ROOT_PATH, name))
                   for _, name, size, _, _ in library._list_root_entries()]
        manifest = create_library_backup(entries, backup_dir, note)

        return _ok({
            "backup_id": backup_id,
            "type": "library",
            "items": manifest["items"],
            "size_bytes": manifest["size_bytes"],
            "dir": backup_dir,
        }, "曲库备份完成")
    except Exception as e:
        return _fail(f"创建备份失败: {repr(e)}")


@bp.route("/api/backup/restore", methods=["POST"])
def api_backup_restore():
    try:
        body = request.get_json(force=True, silent=True) or {}
        backup_id = body.get("backup_id", "")
        names = body.get("names") or None
        backup_dir = _backup_dir(backup_id)
        if backup_dir is None or not os.path.isdir(backup_dir):
            return _fail("备份不存在或备份标识不合法", 404)

        manifest_path = os.path.join(backup_dir, "manifest.json")
        import json
        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)

        files = {f["name"]: f["size"] for f in manifest.get("files", [])}
        if names:
            files = {n: files[n] for n in names if n in files}

        restored, failed = [], []
        for name, expect_size in files.items():
            try:
                src = os.path.join(backup_dir, name)
                if not os.path.isfile(src):
                    failed.append({"name": name, "error": "备份文件缺失"})
                    continue
                dst = os.path.join(library.ROOT_PATH, name)
                shutil.copy2(src, dst)
                if os.path.getsize(dst) != expect_size:
                    failed.append({"name": name, "error": "恢复后大小校验不一致"})
                    continue
                restored.append(name)
            except Exception as e:
                failed.append({"name": name, "error": repr(e)})

        return _ok({"restored": restored, "failed": failed})
    except Exception as e:
        return _fail(f"备份恢复失败: {repr(e)}")
