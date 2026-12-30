# -*- coding: utf-8 -*-
"""伽声管家 · 全局配置"""
import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(ROOT, "data")
BACKUP_DIR = os.path.join(ROOT, "backups")
FRONTEND_DIR = os.path.join(ROOT, "frontend")
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")
# 在线音乐（与声轨播放器 data/musicdl.db 完全隔离）
MUSIC_DB_PATH = os.path.join(DATA_DIR, "music.db")
MUSIC_DOWNLOAD_DIR = os.path.join(ROOT, "downloads")
MUSIC_TMP_DIR = os.path.join(DATA_DIR, "music_tmp")
MUSIC_COVER_DIR = os.path.join(DATA_DIR, "music_covers")

HOST = "127.0.0.1"
PORT = 5002

DEVICE_VID = "4C4A"
DEVICE_PID = "4155"

os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(BACKUP_DIR, exist_ok=True)
os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(MUSIC_DOWNLOAD_DIR, exist_ok=True)
os.makedirs(MUSIC_TMP_DIR, exist_ok=True)
os.makedirs(MUSIC_COVER_DIR, exist_ok=True)

PYTHON_EXE = sys.executable