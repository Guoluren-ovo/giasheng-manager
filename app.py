# -*- coding: utf-8 -*-
"""伽声管家 · Flask 入口

启动：python app.py [--open] [--port 5002]
- 监听 127.0.0.1:5002（避开 5000 端口的 musicdl-web-player）
- 静态目录 = frontend/（/static/*），首页 = frontend/index.html
- 自动注册 backend/*_api.py 的 Blueprint（变量名 bp）
"""
import argparse
import importlib
import os
import socket
import sys
import threading
import time
import webbrowser

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import config  # noqa: E402
from flask import Flask, jsonify, request, send_from_directory  # noqa: E402

API_MODULES = [
    ("backend.device_api", "设备 / 播放顺序"),
    ("backend.library_api", "曲库 / 导入 / 备份"),
    ("backend.system_api", "音频输出 / 按键"),
    ("backend.music_api", "在线音乐"),
    ("backend.music_transfer_api", "在线音乐传输"),
]


def _safe_call(fn):
    try:
        fn()
    except Exception:
        pass


def create_app():
    app = Flask(__name__, static_folder=config.FRONTEND_DIR, static_url_path="/static")
    app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0
    try:
        app.json.ensure_ascii = False
    except Exception:
        app.config["JSON_AS_ASCII"] = False

    registered, failed = [], []
    for modname, label in API_MODULES:
        try:
            mod = importlib.import_module(modname)
            bp = getattr(mod, "bp", None)
            if bp is None:
                raise RuntimeError("模块缺少 Blueprint 变量 bp")
            app.register_blueprint(bp)
            registered.append({"module": modname, "label": label})
            starter = getattr(mod, "start_background", None)
            if callable(starter):
                try:
                    starter()
                except Exception as exc:
                    print(f"[伽声管家] 后台启动警告 {modname}: {exc}")
            stopper = getattr(mod, "shutdown_background", None)
            if callable(stopper):
                import atexit
                atexit.register(lambda fn=stopper: _safe_call(fn))
        except Exception as exc:  # 某个模块未就绪不影响其余页面
            failed.append({"module": modname, "label": label, "error": f"{type(exc).__name__}: {exc}"})
            print(f"[伽声管家] 警告：模块 {modname} 加载失败 -> {exc}")

    @app.route("/")
    def index():
        return send_from_directory(config.FRONTEND_DIR, "index.html")

    @app.route("/favicon.ico")
    def favicon():
        ico = os.path.join(ROOT, "assets", "icon.ico")
        if os.path.exists(ico):
            return send_from_directory(os.path.join(ROOT, "assets"), "icon.ico", mimetype="image/x-icon")
        return ("", 404)

    @app.route("/api/ping")
    def ping():
        return jsonify({"ok": True, "data": {
            "app": "伽声管家", "port": config.PORT,
            "modules": registered, "failed": failed,
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        }})

    @app.errorhandler(404)
    def not_found(e):
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": f"接口不存在：{request.path}"}), 404
        return send_from_directory(config.FRONTEND_DIR, "index.html")

    @app.errorhandler(405)
    def method_not_allowed(e):
        return jsonify({"ok": False, "error": f"请求方法不允许：{request.method} {request.path}"}), 405

    @app.errorhandler(Exception)
    def any_error(e):
        from werkzeug.exceptions import HTTPException
        if isinstance(e, HTTPException):
            return jsonify({"ok": False, "error": f"HTTP {e.code}: {e.description}"}), e.code
        import traceback
        traceback.print_exc()
        return jsonify({"ok": False, "error": f"服务器内部错误：{type(e).__name__}: {e}"}), 500

    return app


app = create_app()


def _port_in_use(host, port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        return s.connect_ex((host, port)) == 0


def main():
    try:  # 设置控制台窗口标题（避免批处理里写中文引发编码问题）
        import ctypes
        ctypes.windll.kernel32.SetConsoleTitleW("伽声管家")
    except Exception:
        pass
    parser = argparse.ArgumentParser(description="伽声管家")
    parser.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    parser.add_argument("--port", type=int, default=config.PORT)
    parser.add_argument("--host", default=config.HOST)
    args = parser.parse_args()

    url = f"http://{args.host}:{args.port}/"
    if _port_in_use(args.host, args.port):
        # 已有实例在跑：直接打开浏览器即可
        print(f"[伽声管家] 端口 {args.port} 已有服务在运行，直接打开 {url}")
        if args.open:
            webbrowser.open(url)
        return

    if args.open:
        def _open():
            time.sleep(0.8)
            webbrowser.open(url)
        threading.Thread(target=_open, daemon=True).start()

    print("=" * 56)
    print("  伽声管家 · 伽声耳机管理助手")
    print(f"  界面地址: {url}")
    print(f"  项目目录: {config.ROOT}")
    print("  关闭本窗口即停止服务")
    print("=" * 56)
    app.run(host=args.host, port=args.port, debug=False, threaded=True, use_reloader=False)


if __name__ == "__main__":
    main()