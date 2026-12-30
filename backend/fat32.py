# -*- coding: utf-8 -*-
"""纯逻辑 FAT32 解析 / 重排模块。

不依赖 Windows 具体路径，便于在合成镜像（内存字节数组 / 临时文件）上单测。
外部只需提供一个具备 ``read(offset, length)`` 与 ``write(offset, data)``
方法的对象（见 :class:`MemoryReader` / :class:`FileReader`）。
"""
import struct

# 属性位
ATTR_READ_ONLY = 0x01
ATTR_HIDDEN = 0x02
ATTR_SYSTEM = 0x04
ATTR_VOLUME_ID = 0x08
ATTR_DIRECTORY = 0x10
ATTR_ARCHIVE = 0x20
ATTR_LFN = 0x0F

FREE_ENTRY = 0x00
DELETED_ENTRY = 0xE5
LFN_LAST_FLAG = 0x40
END_OF_CHAIN_MIN = 0x0FFFFFF8
BAD_CLUSTER = 0x0FFFFFF7

SLOT_SIZE = 32


# --------------------------------------------------------------------------- #
# 读取抽象
# --------------------------------------------------------------------------- #
class MemoryReader:
    """基于 bytearray 的读写抽象（单测用）。"""

    def __init__(self, data):
        self.data = bytearray(data)

    def read(self, offset, length):
        return bytes(self.data[offset:offset + length])

    def write(self, offset, data):
        self.data[offset:offset + len(data)] = data

    def close(self):
        pass


class FileReader:
    """普通文件路径读写抽象（seek / pread 风格）。"""

    def __init__(self, path, rw=True):
        self._fp = open(path, "r+b" if rw else "rb")

    def read(self, offset, length):
        self._fp.seek(offset)
        return self._fp.read(length)

    def write(self, offset, data):
        self._fp.seek(offset)
        self._fp.write(data)

    def flush(self):
        self._fp.flush()

    def close(self):
        self._fp.close()


# --------------------------------------------------------------------------- #
# BPB / 布局
# --------------------------------------------------------------------------- #
def parse_bpb(boot):
    """解析引导扇区 BPB。

    返回 dict：bytes_per_sector, sectors_per_cluster, reserved_sectors,
    num_fats, fat_size_32, root_cluster, total_sectors, fat_sector_start。
    """
    bytes_per_sector = struct.unpack_from("<H", boot, 11)[0]
    sectors_per_cluster = boot[13]
    reserved_sectors = struct.unpack_from("<H", boot, 14)[0]
    num_fats = boot[16]
    total_16 = struct.unpack_from("<H", boot, 19)[0]
    fat_size_32 = struct.unpack_from("<I", boot, 36)[0]
    total_32 = struct.unpack_from("<I", boot, 32)[0]
    root_cluster = struct.unpack_from("<I", boot, 44)[0]
    total_sectors = total_16 or total_32
    return {
        "bytes_per_sector": bytes_per_sector,
        "sectors_per_cluster": sectors_per_cluster,
        "reserved_sectors": reserved_sectors,
        "num_fats": num_fats,
        "fat_size_32": fat_size_32,
        "root_cluster": root_cluster,
        "total_sectors": total_sectors,
    }


def layout(bpb):
    """由 BPB 计算关键布局偏移（字节偏移）。"""
    bps = bpb["bytes_per_sector"]
    spc = bpb["sectors_per_cluster"]
    fat_start = bpb["reserved_sectors"] * bps
    fat_size_bytes = bpb["fat_size_32"] * bps
    cluster_size = spc * bps
    data_start = (bpb["reserved_sectors"] + bpb["num_fats"] * bpb["fat_size_32"]) * bps
    return {
        "bytes_per_sector": bps,
        "sectors_per_cluster": spc,
        "cluster_size": cluster_size,
        "fat_start": fat_start,
        "fat_size_bytes": fat_size_bytes,
        "data_start": data_start,
    }


def _fat_entry_offset(lay, cluster):
    return lay["fat_start"] + cluster * 4


def next_cluster(reader, lay, cluster):
    """读取 FAT 中该簇的下一簇号；链尾返回 None。"""
    raw = reader.read(_fat_entry_offset(lay, cluster), 4)
    value = struct.unpack("<I", raw)[0] & 0x0FFFFFFF
    if value >= END_OF_CHAIN_MIN or value == BAD_CLUSTER:
        return None
    return value


def cluster_offset(lay, cluster):
    """簇号在数据区中的字节偏移。"""
    return lay["data_start"] + (cluster - 2) * lay["cluster_size"]


def read_chain(reader, lay, start_cluster):
    """沿 FAT 链读取整条簇链的字节（根目录 / 文件内容通用）。"""
    out = bytearray()
    chain = []
    cluster = start_cluster
    seen = set()
    while cluster is not None and cluster >= 2 and cluster not in seen:
        seen.add(cluster)
        chain.append(cluster)
        out += reader.read(cluster_offset(lay, cluster), lay["cluster_size"])
        cluster = next_cluster(reader, lay, cluster)
    return bytes(out), chain


# --------------------------------------------------------------------------- #
# 目录项解析
# --------------------------------------------------------------------------- #
def lfn_checksum(short_name_11):
    """按 FAT 规范计算 8.3 短名的 LFN 校验和。"""
    if isinstance(short_name_11, str):
        short_name_11 = short_name_11.encode("latin1")
    s = 0
    for b in short_name_11:
        s = ((s >> 1) | (s << 7)) & 0xFF
        s = (s + b) & 0xFF
    return s


def _decode_short(short11):
    """解码 8.3 短名（中文 OEM 码位尽量按 GBK 还原，失败回退 latin1）。"""
    name = bytes(short11[0:8]).rstrip(b" ")
    ext = bytes(short11[8:11]).rstrip(b" ")
    try:
        name_s = name.decode("gbk")
        ext_s = ext.decode("gbk")
    except UnicodeDecodeError:
        name_s = name.decode("latin1")
        ext_s = ext.decode("latin1")
    return name_s + ("." + ext_s if ext_s else "")


def _decode_lfn_part(entry):
    chunks = [entry[1:11], entry[14:26], entry[28:32]]
    return b"".join(chunks).decode("utf-16le", errors="replace")


def parse_directory(dir_bytes):
    """解析目录字节，返回条目列表。

    每个条目：
      slot_start / slot_end : 槽位起止索引（含）
      slots                 : 原始 32 字节目录项列表（LFN 组 + 8.3 项，磁盘顺序）
      name / short_name / size / start_cluster
      is_dir / is_volume / has_lfn / checksum_ok
    """
    entries = []
    pending = []  # (slot_index, raw)
    total = len(dir_bytes) // SLOT_SIZE
    i = 0
    while i < total:
        raw = bytes(dir_bytes[i * SLOT_SIZE:(i + 1) * SLOT_SIZE])
        first = raw[0]
        attr = raw[11]
        if first == FREE_ENTRY:
            break  # 目录结束
        if first == DELETED_ENTRY:
            pending = []
            i += 1
            continue
        if attr == ATTR_LFN:
            pending.append((i, raw))
        else:
            is_dir = bool(attr & ATTR_DIRECTORY)
            is_volume = bool(attr & ATTR_VOLUME_ID)
            parts = []
            checksum = None
            for _, p in pending:
                ordinal = p[0] & 0x1F
                parts.append((ordinal, _decode_lfn_part(p)))
                checksum = p[13]
            parts.sort(key=lambda x: x[0])
            if parts:
                name = "".join(x[1] for x in parts).rstrip("\x00\uffff")
                has_lfn = True
                checksum_ok = (lfn_checksum(raw[0:11]) == checksum)
            else:
                name = _decode_short(raw[0:11])
                has_lfn = False
                checksum_ok = True
            size = struct.unpack_from("<I", raw, 28)[0]
            start_cluster = struct.unpack_from("<H", raw, 26)[0] | (
                struct.unpack_from("<H", raw, 20)[0] << 16)
            entries.append({
                "slot_start": pending[0][0] if pending else i,
                "slot_end": i,
                "slots": [p[1] for p in pending] + [raw],
                "name": name,
                "short_name": _decode_short(raw[0:11]),
                "size": size,
                "start_cluster": start_cluster,
                "is_dir": is_dir,
                "is_volume": is_volume,
                "has_lfn": has_lfn,
                "checksum_ok": checksum_ok,
            })
            pending = []
        i += 1
    return entries


# --------------------------------------------------------------------------- #
# 重排
# --------------------------------------------------------------------------- #
def _movable(entries):
    return [e for e in entries if not e["is_dir"] and not e["is_volume"]]


def build_reordered(root_bytes, entries, target_names):
    """按 target_names 顺序生成新的根目录槽位字节。

    - 目录 / 卷标条目保持原槽位不动；普通文件整组搬移（LFN + 8.3 一起）。
    - 组内字节原样保留，校验和不重新计算（因而保持有效）。
    - 末尾 0x00 终止区与已删槽位原样保留，槽位总数不变。

    校验失败抛 ValueError（中文信息）。
    """
    target_names = list(target_names)
    movable = _movable(entries)
    name_map = {}
    for e in movable:
        if e["name"] in name_map:
            raise ValueError(f"根目录存在重名条目：{e['name']}")
        name_map[e["name"]] = e

    current_names = [e["name"] for e in movable]
    dups = {n for n in target_names if target_names.count(n) > 1}
    if dups:
        raise ValueError(f"目标顺序存在重复条目：{', '.join(sorted(dups))}")
    missing = [n for n in current_names if n not in target_names]
    extra = [n for n in target_names if n not in name_map]
    if missing:
        raise ValueError(f"缺少文件：{', '.join(missing)}")
    if extra:
        raise ValueError(f"多出文件：{', '.join(extra)}")

    target_groups = [name_map[n] for n in target_names]
    target_iter = iter(target_groups)

    # 按原顺序重建槽位：非普通文件条目（目录/卷标）原位保留，普通文件依次
# 填入目标顺序的整组（LFN + 8.3）；原目录表中不属于任何有效条目的槽位
# （已删 0xE5 槽位等空洞）统一保留在条目区末尾，保持总长度与槽位数不变。
    if not entries:
        return bytes(root_bytes)
    n_slots = entries[-1]["slot_end"] + 1
    orig_slots = [bytes(root_bytes[i * SLOT_SIZE:(i + 1) * SLOT_SIZE]) for i in range(n_slots)]
    covered = set()
    for e in entries:
        for k in range(e["slot_start"], e["slot_end"] + 1):
            covered.add(k)
    gap_slots = [orig_slots[i] for i in range(n_slots) if i not in covered]

    out = []
    for e in entries:
        if e["is_dir"] or e["is_volume"]:
            out.extend(bytes(s) for s in e["slots"])
        else:
            try:
                out.extend(bytes(s) for s in next(target_iter)["slots"])
            except StopIteration:
                raise ValueError("目标顺序条目数不足，无法重排")
    out.extend(gap_slots)

    tail = bytes(root_bytes[n_slots * SLOT_SIZE:])
    new_bytes = b"".join(out) + tail
    if len(new_bytes) != len(root_bytes):
        raise ValueError(
            f"重排后长度不一致（{len(new_bytes)} != {len(root_bytes)}），已中止")
    return new_bytes


def verify_reordered(root_bytes, target_names, original_entries=None):
    """校验重排后的根目录字节。

    返回 ``{"ok": bool, "errors": [中文...], "entries": [...], "names": [...]}``。
    """
    errors = []
    entries = parse_directory(root_bytes)
    names = [e["name"] for e in entries if not e["is_dir"] and not e["is_volume"]]
    target_names = list(target_names)

    if names != target_names:
        errors.append(
            f"顺序不一致：当前 {names[:5]}... 目标 {target_names[:5]}...")
    if set(names) != set(target_names):
        errors.append("文件集合与目标不一致")
    for e in entries:
        if not e["checksum_ok"]:
            errors.append(f"LFN 校验和失效：{e['name']}")
    if original_entries is not None:
        orig_slots = sorted(tuple(s) for e in original_entries for s in e["slots"])
        new_slots = sorted(tuple(s) for e in entries for s in e["slots"])
        if orig_slots != new_slots:
            errors.append("槽位字节集合发生变化（整组搬移被破坏）")
    return {
        "ok": not errors,
        "errors": errors,
        "entries": entries,
        "names": names,
    }
