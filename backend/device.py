# -*- coding: utf-8 -*-
"""设备探测、卷信息读取与安全弹出（ctypes，不依赖 pywin32）。

设备识别链路：注册表 ``USB\\VID_xxxx&PID_xxxx`` 取 USB 实例序列号 →
CIM(Win32_DiskDrive) 按 PNPDeviceID 后缀匹配物理盘 → 卷句柄
``IOCTL_STORAGE_GET_DEVICE_NUMBER`` 映射盘符。全程不写死盘符。
"""
import ctypes
import json
import os
import subprocess
import time
import winreg
from ctypes import wintypes

import config
from backend import fat32

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)

# 明确声明 64 位句柄与指针类型，避免默认 c_int 截断句柄/误判失败返回值
k32.CreateFileW.restype = wintypes.HANDLE
k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                            wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
k32.ReadFile.restype = wintypes.BOOL
k32.ReadFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                         ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
k32.WriteFile.restype = wintypes.BOOL
k32.WriteFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                          ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
k32.SetFilePointerEx.restype = wintypes.BOOL
k32.SetFilePointerEx.argtypes = [wintypes.HANDLE, ctypes.c_longlong,
                                 ctypes.POINTER(ctypes.c_longlong), wintypes.DWORD]
k32.FlushFileBuffers.restype = wintypes.BOOL
k32.FlushFileBuffers.argtypes = [wintypes.HANDLE]
k32.CloseHandle.restype = wintypes.BOOL
k32.CloseHandle.argtypes = [wintypes.HANDLE]
k32.DeviceIoControl.restype = wintypes.BOOL
k32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID,
                                wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]


def _seek(handle, offset):
    new_pos = ctypes.c_longlong(0)
    ok = k32.SetFilePointerEx(handle, offset, ctypes.byref(new_pos), 0)
    if not ok:
        raise OSError(f"SetFilePointerEx 失败 @{offset}: {ctypes.get_last_error()}")

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
INVALID_HANDLE = wintypes.HANDLE(-1).value

FSCTL_LOCK_VOLUME = 0x00090018
FSCTL_DISMOUNT_VOLUME = 0x00090020
IOCTL_STORAGE_MEDIA_REMOVAL = 0x002B4020
IOCTL_STORAGE_EJECT_MEDIA = 0x002B4024
IOCTL_STORAGE_GET_DEVICE_NUMBER = 0x002D1080

_DRIVE_REMOVABLE = 2
_DRIVE_FIXED = 3

_CACHE_TTL = 5.0
_CACHE = {"at": 0.0, "data": None}


# --------------------------------------------------------------------------- #
# 卷句柄抽象
# --------------------------------------------------------------------------- #
class VolumeHandle:
    """raw 卷句柄的薄封装，read/write/flush/close 对齐 fat32 模块约定。"""

    def __init__(self, handle, drive):
        self._h = handle
        self.drive = drive

    def read(self, offset, length):
        # raw 卷要求扇区对齐：向下补齐到 512 字节扇区读后切片
        sector = 512
        start = (offset // sector) * sector
        stop = ((offset + length + sector - 1) // sector) * sector
        total = stop - start
        _seek(self._h, start)
        buf = (ctypes.c_ubyte * total)()
        read_n = wintypes.DWORD()
        ok = k32.ReadFile(self._h, buf, total, ctypes.byref(read_n), None)
        if not ok:
            raise OSError(f"ReadFile 失败 @{offset}: {ctypes.get_last_error()}")
        data = bytes(buf)
        return data[offset - start:offset - start + length]

    def write(self, offset, data):
        _seek(self._h, offset)
        buf = (ctypes.c_ubyte * len(data))(*data)
        written = wintypes.DWORD()
        ok = k32.WriteFile(self._h, buf, len(data), ctypes.byref(written), None)
        if not ok:
            raise OSError(f"WriteFile 失败 @{offset}: {ctypes.get_last_error()}")

    def flush(self):
        k32.FlushFileBuffers(self._h)

    def ioctl(self, code, inbuf=None):
        ret = wintypes.DWORD()
        if inbuf is not None:
            ok = k32.DeviceIoControl(self._h, code, ctypes.byref(inbuf),
                                     ctypes.sizeof(inbuf), None, 0,
                                     ctypes.byref(ret), None)
        else:
            ok = k32.DeviceIoControl(self._h, code, None, 0, None, 0,
                                     ctypes.byref(ret), None)
        return bool(ok)

    def close(self):
        if self._h:
            k32.CloseHandle(self._h)
            self._h = None


def open_volume(drive, rw=False):
    """打开 ``\\\\.\\X:`` 卷句柄；失败返回 None。"""
    if not drive:
        return None
    access = GENERIC_READ | (GENERIC_WRITE if rw else 0)
    path = "\\\\.\\" + drive
    h = k32.CreateFileW(path, access, 7, None, OPEN_EXISTING, 0, None)
    if not h or h == INVALID_HANDLE:
        return None
    return VolumeHandle(h, drive)


# --------------------------------------------------------------------------- #
# 设备发现
# --------------------------------------------------------------------------- #
def _usb_suffixes():
    base = r"SYSTEM\CurrentControlSet\Enum\USB\VID_%s&PID_%s" % (
        config.DEVICE_VID, config.DEVICE_PID)
    try:
        h = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base)
    except OSError:
        return []
    out = []
    i = 0
    while True:
        try:
            out.append(winreg.EnumKey(h, i).upper())
        except OSError:
            break
        i += 1
    return out


# PowerShell 可执行文件定位：优先绝对路径（不依赖 PATH，非标准环境启动服务也能用），再回退 "powershell"
_PS_CACHE = {"exe": None}


def _find_powershell():
    """返回 powershell 可执行路径：优先系统绝对路径，失败回退 PATH 里的 powershell。"""
    cached = _PS_CACHE.get("exe")
    if cached and (not os.path.isabs(cached) or os.path.isfile(cached)):
        return cached
    sysroot = os.environ.get("SystemRoot") or r"C:\Windows"
    candidates = [
        os.path.join(sysroot, "System32", "WindowsPowerShell", "v1.0", "powershell.exe"),
        r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
        "powershell",
    ]
    for cand in candidates:
        if os.path.isabs(cand):
            if os.path.isfile(cand):
                _PS_CACHE["exe"] = cand
                return cand
        else:
            _PS_CACHE["exe"] = cand
            return cand
    _PS_CACHE["exe"] = "powershell"
    return "powershell"


def _decode_ps_output(raw):
    """PowerShell 输出解码：有控制台时多为 UTF-8/CP936 混合，无控制台时为本机 ANSI(GBK)。"""
    if not raw:
        return ""
    for enc in ("utf-8", "gbk", "mbcs", "latin1"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def _run_ps(ps, timeout=15):
    """运行一条 PowerShell 语句并返回 stdout 文本。

    优先使用绝对路径 powershell.exe（不依赖 PATH），失败再回退 "powershell"；
    隐藏窗口（CREATE_NO_WINDOW）、二进制捕获后按 utf-8/gbk/mbcs 自适应解码。
    """
    args = ["-NoProfile", "-NonInteractive", "-Command", ps]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    exes = [_find_powershell()]
    if exes[0] != "powershell":
        exes.append("powershell")
    for exe in exes:
        try:
            p = subprocess.run([exe] + args, capture_output=True, text=False,
                               timeout=timeout, creationflags=flags)
        except (FileNotFoundError, OSError):
            if exe == "powershell":
                return ""
            _PS_CACHE["exe"] = None  # 绝对路径失效，允许重新定位/回退
            continue
        except Exception:
            return ""
        if p.returncode != 0:
            return ""
        return _decode_ps_output(p.stdout).strip()
    return ""


def _cim_disks():
    ps = ("Get-CimInstance Win32_DiskDrive | "
          "Select-Object DeviceID,PNPDeviceID,Model | ConvertTo-Json -Compress")
    try:
        data = json.loads(_run_ps(ps) or "[]")
    except Exception:
        return []
    if isinstance(data, dict):
        data = [data]
    return data


def _match_disk(rows, suffixes):
    for r in rows:
        pnp = (r.get("PNPDeviceID") or "").upper()
        if not pnp:
            continue
        parts = pnp.split("\\")[-1].split("&")
        if suffixes and any(s in parts for s in suffixes):
            return r
    return None


def _disk_number(drive):
    h = open_volume(drive)
    if not h:
        return None
    try:
        class SDN(ctypes.Structure):
            _fields_ = [("DeviceType", wintypes.DWORD),
                        ("DeviceNumber", wintypes.DWORD),
                        ("PartitionNumber", wintypes.DWORD)]
        sdn = SDN()
        ret = wintypes.DWORD()
        ok = k32.DeviceIoControl(h._h, IOCTL_STORAGE_GET_DEVICE_NUMBER, None, 0,
                                 ctypes.byref(sdn), ctypes.sizeof(sdn),
                                 ctypes.byref(ret), None)
        return sdn.DeviceNumber if ok else None
    except OSError:
        return None
    finally:
        h.close()


def _find_device():
    suffixes = _usb_suffixes()
    if not suffixes:
        return None, "未检测到 USB\\VID_%s&PID_%s 设备" % (
            config.DEVICE_VID, config.DEVICE_PID)

    rows = _cim_disks()
    target = _match_disk(rows, suffixes)
    if target is None:
        # 兜底：注册表 USBSTOR 实例 FriendlyName 与 CIM Model 比对
        for r in rows:
            model = (r.get("Model") or "").upper()
            if "BR36" in model or "UDISK" in model:
                target = r
                break
    if target is None:
        return None, "已插入设备但未匹配到对应磁盘"

    dev_id = target.get("DeviceID") or ""
    digits = "".join(ch for ch in dev_id if ch.isdigit())
    phys_num = int(digits) if digits else -1
    model = target.get("Model") or "USB 存储设备"

    for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
        drv = letter + ":"
        if k32.GetDriveTypeW(drv) not in (_DRIVE_REMOVABLE, _DRIVE_FIXED):
            continue
        if _disk_number(drv) == phys_num:
            return {"drive": drv, "drive_path": drv + "\\",
                    "device_name": model}, None

    # 再兜底：CIM 拿不到盘符映射时，取唯一的可移动 FAT32 卷
    for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
        drv = letter + ":"
        if k32.GetDriveTypeW(drv) != _DRIVE_REMOVABLE:
            continue
        fs = _filesystem(drv)
        if fs and fs.upper() == "FAT32":
            return {"drive": drv, "drive_path": drv + "\\",
                    "device_name": model,
                    "message": "按可移动 FAT32 卷兜底匹配"}, None
    return None, "设备已识别但未挂载盘符"


def _filesystem(drive):
    name = ctypes.create_unicode_buffer(260)
    ok = k32.GetVolumeInformationW(drive + "\\", None, 0, None, None, None,
                                   name, 260)
    return name.value if ok else None


def _volume_info(drive):
    root = drive + "\\"
    vol_name = ctypes.create_unicode_buffer(260)
    fs_name = ctypes.create_unicode_buffer(260)
    serial = wintypes.DWORD()
    max_comp = wintypes.DWORD()
    flags = wintypes.DWORD()
    ok = k32.GetVolumeInformationW(root, vol_name, 260, ctypes.byref(serial),
                                  ctypes.byref(max_comp), ctypes.byref(flags),
                                  fs_name, 260)
    total = ctypes.c_ulonglong()
    free = ctypes.c_ulonglong()
    avail = ctypes.c_ulonglong()
    k32.GetDiskFreeSpaceExW(root, ctypes.byref(avail), ctypes.byref(total),
                            ctypes.byref(free))
    return {
        "volume_label": vol_name.value,
        "filesystem": fs_name.value if ok else "",
        "total_bytes": total.value,
        "free_bytes": free.value,
        "used_bytes": total.value - free.value,
    }


def _fat32_summary(drive):
    h = open_volume(drive)
    if not h:
        return {"supported": False, "entry_count": 0}
    try:
        boot = h.read(0, 512)
        bpb = fat32.parse_bpb(boot)
        lay = fat32.layout(bpb)
        root_bytes, _chain = fat32.read_chain(h, lay, bpb["root_cluster"])
        entries = fat32.parse_directory(root_bytes)
        return {
            "supported": True,
            "bytes_per_sector": bpb["bytes_per_sector"],
            "sectors_per_cluster": bpb["sectors_per_cluster"],
            "cluster_size": lay["cluster_size"],
            "root_cluster": bpb["root_cluster"],
            "root_dir_offset": fat32.cluster_offset(lay, bpb["root_cluster"]),
            "entry_count": len(entries),
        }
    except OSError:
        return {"supported": False, "entry_count": 0}
    finally:
        h.close()


def _cim_sound():
    ps = ("Get-CimInstance Win32_SoundDevice | "
          "Select-Object Name,PNPDeviceID | ConvertTo-Json -Compress")
    try:
        data = json.loads(_run_ps(ps) or "[]")
    except Exception:
        return []
    if isinstance(data, dict):
        data = [data]
    return data


def _audio_devices():
    """通过 CIM 匹配 VID/PID 的 USB 音频端点（规避 winmm 枚举的兼容性问题）。"""
    speaker = mic = None
    try:
        vidpid = f"VID_{config.DEVICE_VID}&PID_{config.DEVICE_PID}"
        for r in _cim_sound():
            pnp = (r.get("PNPDeviceID") or "").upper()
            if vidpid in pnp:
                speaker = r.get("Name")
                mic = r.get("Name")
                break
    except Exception:
        pass
    return {"speaker": speaker, "mic": mic}


def _raw_readable(drive):
    h = open_volume(drive)
    if not h:
        return False
    try:
        h.read(0, 512)
        return True
    except OSError:
        return False
    finally:
        h.close()


def _probe():
    status = {
        "connected": False,
        "vid": config.DEVICE_VID,
        "pid": config.DEVICE_PID,
        "device_name": "",
        "drive": "",
        "drive_path": "",
        "filesystem": "",
        "total_bytes": 0,
        "free_bytes": 0,
        "used_bytes": 0,
        "fat32": {"supported": False, "entry_count": 0},
        "usb_audio": {"speaker": None, "mic": None},
        "elevated": bool(shell32.IsUserAnAdmin()),
        "raw_access": False,
        "message": "",
    }
    device, err = _find_device()
    if device is None:
        status["message"] = err or "设备未连接"
        status["usb_audio"] = _audio_devices()
        return status

    status["connected"] = True
    status["device_name"] = device["device_name"]
    status["drive"] = device["drive"]
    status["drive_path"] = device["drive_path"]
    try:
        vol = _volume_info(device["drive"])
        status["filesystem"] = vol["filesystem"]
        status["total_bytes"] = vol["total_bytes"]
        status["free_bytes"] = vol["free_bytes"]
        status["used_bytes"] = vol["used_bytes"]
    except OSError as e:
        status["message"] = f"卷信息读取失败：{e}"
    status["fat32"] = _fat32_summary(device["drive"])
    status["usb_audio"] = _audio_devices()
    status["raw_access"] = _raw_readable(device["drive"])
    if device.get("message"):
        status["message"] = device["message"]
    if not status["raw_access"]:
        status["message"] = (status["message"] + "；" if status["message"] else "") + \
            "raw 卷访问不可用，顺序读取将降级为目录扫描"
    return status


def get_device_status(refresh=False):
    """返回设备状态；带约 5 秒缓存，refresh=True 强制重新探测。"""
    if not refresh and _CACHE["data"] is not None and \
            time.time() - _CACHE["at"] < _CACHE_TTL:
        return _CACHE["data"]
    status = _probe()
    _CACHE["at"] = time.time()
    _CACHE["data"] = status
    return status


def invalidate_cache():
    """清除设备探测缓存，下一次 get_device_status 将重新探测。"""
    _CACHE["at"] = 0.0
    _CACHE["data"] = None


# --------------------------------------------------------------------------- #
# 扫描 / 重新连接
# --------------------------------------------------------------------------- #
SCAN_STEPS_NOT_FOUND = [
    "确认耳机已开机，并用 USB 数据线连接电脑（部分线缆只能充电不能传数据，建议换一根数据线）",
    "换一个 USB 口直连电脑（优先主板/机身后置 USB 口），不要经过不带供电的 USB 集线器或扩展坞",
    "重新插拔耳机，插入后保持 2~3 秒，再点一次「重新连接设备」",
    "无需安装驱动：Windows 自带 USB 大容量存储、USB 音频和 HID 驱动",
    "若系统提示“无法识别的设备”，请到设备管理器检查并更换 USB 口后再扫描",
]

SCAN_STEPS_PARTIAL = [
    "若刚插入耳机，请等系统完成挂载（约 2~3 秒）后再点一次「重新连接设备」",
    "关闭可能正在读写该盘的程序（资源管理器窗口、播放器）后重试",
    "仍异常可重新插拔耳机后再扫描",
]


def hid_interface_status():
    """探测耳机 HID 消费者控制接口（MI_04，VID_4C4A/PID_4155）是否在线。"""
    try:
        from backend import hid as hid_mod
        info = hid_mod.enumerate_headset()
    except Exception as e:
        return {"present": False, "device": None, "error": str(e)}
    if not info:
        return {"present": False, "device": None, "error": None}
    return {"present": True, "device": info, "error": None}


def _scan_complete(st):
    """设备核心能力是否就绪：已连接 + 盘符 + FAT32 可解析 + 原始读可用。"""
    if not st or not st.get("connected"):
        return False
    fat = st.get("fat32") or {}
    return bool(st.get("drive") and st.get("filesystem") and fat.get("supported")
                and st.get("raw_access"))


def scan_device(wait_seconds=3.0, interval=0.5):
    """强制重新探测设备（清缓存），带短暂重试：在 wait_seconds 内每 interval 探测一次，
    设备插入并挂载就绪即提前返回。返回完整状态 + scan（中文结果说明与排查步骤）。
    """
    try:
        wait_seconds = float(wait_seconds)
    except (TypeError, ValueError):
        wait_seconds = 3.0
    wait_seconds = max(0.0, min(wait_seconds, 10.0))
    try:
        interval = float(interval)
    except (TypeError, ValueError):
        interval = 0.5
    interval = max(0.1, min(interval, 2.0))

    invalidate_cache()
    started = time.time()
    deadline = started + wait_seconds
    attempts = 0
    st = None
    while True:
        attempts += 1
        st = _probe()
        _CACHE["at"] = time.time()
        _CACHE["data"] = st
        if _scan_complete(st):
            break
        now = time.time()
        if now >= deadline:
            break
        time.sleep(min(interval, max(0.0, deadline - now)))

    elapsed = round(time.time() - started, 2)
    hid = hid_interface_status()
    fat = st.get("fat32") or {}
    usb = st.get("usb_audio") or {}
    complete = _scan_complete(st)
    scan = {
        "found": bool(st.get("connected")),
        "complete": complete,
        "attempts": attempts,
        "elapsed_sec": elapsed,
        "waited_sec": wait_seconds,
        "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "hid": hid,
        "steps": [],
        "title": "",
        "message": "",
    }

    if st.get("connected") and complete:
        scan["title"] = "已连接伽声耳机"
        scan["message"] = (
            f"已找到伽声耳机（{st.get('device_name') or 'USB 设备'}），盘符 {st.get('drive')}，"
            f"根目录 {fat.get('entry_count', 0)} 个条目，FAT32 原始读写可用，"
            f"USB 声卡：{'正常' if usb.get('speaker') else '未检测到'}。")
    elif st.get("connected"):
        scan["title"] = "设备已连接，但部分能力受限"
        problems = []
        if not fat.get("supported"):
            problems.append("未识别到 FAT32 文件系统（可能盘符尚未挂载完成，或该盘不是 FAT32）")
        if not st.get("raw_access"):
            problems.append("原始卷访问不可用（可能被其他程序占用或权限不足），真实播放顺序将降级为按文件名排序")
        if not usb.get("speaker"):
            problems.append("未检测到 USB 声卡端点")
        if not hid.get("present"):
            problems.append("未检测到 HID 按键接口")
        scan["message"] = "已找到设备 " + (st.get("device_name") or "") + "（盘符 " + str(st.get("drive") or "—") + "），但：" + "；".join(problems or ["状态尚未就绪"]) + "。"
        scan["steps"] = list(SCAN_STEPS_PARTIAL)
    else:
        scan["title"] = "未找到伽声耳机"
        detail = st.get("message") or ""
        scan["message"] = (
            f"已重新探测 {attempts} 次（用时 {elapsed} 秒），未检测到伽声耳机（USB 设备 VID_{config.DEVICE_VID} / PID_{config.DEVICE_PID}）"
            + (f"。探测结果：{detail}" if detail else "") + "。请按以下步骤检查后重试：")
        scan["steps"] = list(SCAN_STEPS_NOT_FOUND)

    result = dict(st)
    result["scan"] = scan
    result["entry_count"] = int(fat.get("entry_count", 0) or 0)
    return result


# --------------------------------------------------------------------------- #
# 安全弹出
# --------------------------------------------------------------------------- #
def safe_eject(drive):
    """按 锁定 → 卸载 → 允许移除 → 弹出 序列执行；失败逐级降级，不抛未捕获异常。"""
    messages = []
    ejected = False
    if not drive:
        return {"ejected": False, "messages": ["设备未连接，无法弹出"]}

    h = None
    try:
        h = k32.CreateFileW("\\\\.\\" + drive, GENERIC_READ | GENERIC_WRITE,
                            7, None, OPEN_EXISTING, 0, None)
        if not h or h == INVALID_HANDLE:
            return {"ejected": False,
                    "messages": [f"无法打开卷 {drive}（可能需要管理员权限）"]}

        def ioctl(code, inbuf=None):
            ret = wintypes.DWORD()
            if inbuf is not None:
                ok = k32.DeviceIoControl(h, code, ctypes.byref(inbuf),
                                         ctypes.sizeof(inbuf), None, 0,
                                         ctypes.byref(ret), None)
            else:
                ok = k32.DeviceIoControl(h, code, None, 0, None, 0,
                                         ctypes.byref(ret), None)
            return bool(ok)

        if not ioctl(FSCTL_LOCK_VOLUME):
            messages.append("锁定卷失败（不致命），继续弹出")
        if not ioctl(FSCTL_DISMOUNT_VOLUME):
            messages.append("卸载卷失败，继续尝试弹出")
        prevent = wintypes.DWORD(0)
        if not ioctl(IOCTL_STORAGE_MEDIA_REMOVAL, prevent):
            messages.append("禁用介质移除失败")
        if ioctl(IOCTL_STORAGE_EJECT_MEDIA):
            ejected = True
            messages.append("已弹出存储介质")
        else:
            messages.append("弹出指令未成功执行")
    except OSError as e:
        messages.append(f"弹出过程异常：{e}")
    except Exception as e:  # 兜底，绝不向上抛
        messages.append(f"弹出过程异常：{e}")
    finally:
        if h is not None:
            k32.CloseHandle(h)
    return {"ejected": ejected, "messages": messages}
