"""Bounded boot-sector discovery. Never install a proposed partition or alter a Disk."""

from dataclasses import dataclass
from hashlib import sha256
from itertools import islice

from . import catalog, image, ntfs
from .exfat import c_exfat
from .fat import FAT32BootSectorHeader

MAX_BYTES = 64 << 20
MAX_HITS = 100
PAGE = 64 << 10
PROBE_LIMIT = 1 << 20
NOTE = (
    "仅检查指定范围内对齐的引导扇区。签名、结构与目录可读性均不能证明卷已恢复。"
    "重叠检查仅覆盖本次命中及当前可用分区表。"
)


class _Limit(Exception):
    pass


class _Cache:
    """Charge each cached page once, including out-of-order filesystem probes."""

    def __init__(self, handle, start, end, budget, cancel):
        self.handle = handle
        self.start, self.end = start, end
        self.budget = budget
        self.cancel = cancel
        self.pages = {}
        self.used = 0
        self.pos = start
        self.remaining = 0

    def page(self, base):
        catalog.checkpoint(self.cancel)
        if base not in self.pages:
            n = min(PAGE, self.end - base, self.budget - self.used)
            if n <= 0:
                raise _Limit
            self.pages[base] = image.read_at(self.handle, base, n)
            self.used += n
        return self.pages[base]

    def seek(self, offset):
        self.pos = offset
        return offset

    def tell(self):
        return self.pos

    def read(self, n):
        if n < 0 or self.pos < self.start or self.pos + n > self.end:
            raise ValueError("探测超出指定范围")
        if n > self.remaining:
            raise _Limit
        self.remaining -= n
        result = bytearray()
        while n:
            rel = (self.pos - self.start) % PAGE
            buf = self.page(self.pos - rel)
            count = min(n, len(buf) - rel)
            if count <= 0:
                raise _Limit
            result.extend(buf[rel : rel + count])
            self.pos += count
            n -= count
        return bytes(result)


def validate(disk, start, end, max_bytes):
    if (
        not disk.path
        or isinstance(disk, image.CandidateDisk)
        or disk.sector not in (512, 4096)
    ):
        raise ValueError("仅可搜索 512 / 4096 B 扇区的普通原始镜像")
    if not 0 <= start < end <= disk.size or start % disk.sector:
        raise ValueError("起点须按镜像扇区对齐，且 0 ≤ 起点 < 终点 ≤ 镜像大小（字节）")
    if not disk.sector <= max_bytes <= MAX_BYTES or max_bytes % disk.sector:
        raise ValueError("扫描预算须为扇区整数倍，最多 64 MiB")


def boot_signature(header):
    oem = header[3:11]
    if oem == b"NTFS    ":
        return "NTFS"
    if oem == b"EXFAT   ":
        return "exFAT"
    if header[54:62] in (b"FAT16   ", b"FAT12   ") or header[82:90] == b"FAT32   ":
        return "FAT"
    if header[510:512] == b"\x55\xaa":
        if header[0] in (0xEB, 0xE9) and (
            header[16] in (1, 2)
            or header[11:13] in (b"\0\x02", b"\0\x04", b"\0\x08", b"\0\x10")
        ):
            return "FAT"
        return "55AA"
    return None


def boot_geometry(kind, header):
    # Only obtain the proposed byte span here. The existing filesystem readers
    # remain responsible for validating the BPB, layout, MFT and boot checksum.
    if kind == "NTFS":
        boot = ntfs.c_ntfs.BOOT_SECTOR(header)
        return boot.Bpb.BytesPerSector, boot.NumberSectors
    if kind == "exFAT":
        boot = c_exfat.EXFAT_HEADER(header)
        shift = boot.bytes_per_sector_exp
        return (1 << shift if 9 <= shift <= 12 else 0), boot.volume_sector_count
    boot = FAT32BootSectorHeader()
    boot.parse_header(header)
    return boot["BPB_BytsPerSec"], boot["BPB_TotSec16"] or boot["BPB_TotSec32"]


def _root(reader):
    if reader.filesystem == "NTFS":
        reader.limit = min(reader.limit, 6 * reader.unit)
        root = next(islice(reader.raw_records(), 5, 6), None)
        if root is None:
            raise ValueError("未找到 NTFS 根目录记录")
        _, flags, link, _ = ntfs.record(root[1])
        if flags & 3 != 3 or link:
            raise ValueError("NTFS 根目录记录无效")
    else:
        first = next(reader.records(), None)
        if first is None and getattr(reader, "invalid", 0):
            raise ValueError("根目录仅含异常记录")


def _remember_backup(backups, row, header):
    """Only a validated primary can identify an in-volume reserved copy."""
    if not row["structure_valid"]:
        return
    bps = row["bytes_per_sector"]
    start = row["offset"]
    if row["filesystem"] == "exFAT":
        span = 12 * bps
        backups[start + span] = (start, span, True)
    elif row["filesystem"] == "FAT32":
        bpb = FAT32BootSectorHeader()
        bpb.parse_header(header)
        sector = bpb["BPB_BkBootSec"]
        if 0 < sector < bpb["BPB_RsvdSecCnt"]:
            backups[start + sector * bps] = (start, bps, False)


def _backup_source(cache, offset, backups):
    if offset not in backups:
        return None
    start, span, exfat = backups[offset]

    # Compare the whole reserved copy. exFAT's boot checksum excludes
    # VolumeFlags and PercentInUse, which can change on the main copy.
    def region(pos):
        cache.seek(pos)
        raw = cache.read(span)
        return raw[:106] + raw[108:112] + raw[113:] if exfat else raw

    cache.remaining = PROBE_LIMIT
    try:
        if region(start) == region(offset):
            return start
    except _Limit:
        pass
    return None


def _probe(cache, disk, offset, header, signature, backup_of):
    row = dict(
        offset=offset,
        lba=offset // disk.sector,
        signature=signature,
        boot_marker=header[510:512] == b"\x55\xaa",
        filesystem=None,
        size=None,
        end=None,
        bytes_per_sector=None,
        structure_valid=None,
        image_bounds_valid=None,
        range_valid=None,
        directory_readable=None,
        same_boot_as=None,
        backup_of=backup_of,
        existing_part=None,
        partition_overlaps=[],
        partition_overlap_count=0,
        candidate_overlaps=[],
        layout_conflict=None,
        can_browse=False,
        confirmed=False,
        status="unconfirmed",
        reason="未知文件系统，仅匹配到 55AA",
    )
    if len(header) < 512:
        row.update(status="truncated", reason="引导扇区不足 512 B")
        return row
    if backup_of is not None:
        row.update(
            status="backup",
            reason=f"与 {backup_of} B 处主引导区匹配的保留备份，不单独作为卷打开",
        )
        return row
    if signature == "55AA":
        return row
    if signature == "FAT" and header[54:62] == b"FAT12   ":
        row["reason"] = "匹配 FAT12 标签，当前未支持该文件系统"
        return row
    if not row["boot_marker"]:
        row.update(
            structure_valid=False,
            status="invalid_structure",
            reason="缺少引导扇区结束标记 55AA",
        )
        return row
    bps, sectors = boot_geometry(signature, header)
    if bps not in (512, 1024, 2048, 4096) or sectors <= 0:
        row.update(
            structure_valid=False,
            status="invalid_structure",
            reason="扇区字节数或卷长度无效",
        )
        return row
    length = bps * sectors
    end = offset + length
    row.update(
        size=length,
        end=end,
        bytes_per_sector=bps,
        image_bounds_valid=end <= disk.size,
        range_valid=end <= cache.end,
    )
    if end > disk.size:
        row.update(status="outside_image", reason="声明的卷末尾超出镜像，可能被截断")
        return row
    if end > cache.end:
        row.update(
            status="outside_range", reason="声明的卷末尾超出指定终点，未越界探测"
        )
        return row
    cache.remaining = PROBE_LIMIT
    try:
        guard = image.VolumeFile(cache, offset, length)
        volume = _view(disk, row, header)
        reader = catalog.volume_reader(guard, volume, None, cache.cancel)
        row.update(structure_valid=True, filesystem=reader.filesystem)
        _root(reader)
        row.update(
            directory_readable=True,
            status="browsable",
            can_browse=True,
            reason="引导结构和根目录探测通过，可尝试只读列目录",
        )
    except _Limit:
        row.update(
            status="probe_budget", reason="剩余扫描预算或单卷探测上限不足，未确认"
        )
    except (ValueError, EOFError, OverflowError) as exc:
        if row["structure_valid"]:
            row.update(
                status="unconfirmed",
                directory_readable=False,
                reason=f"目录探测失败。{exc}",
            )
        else:
            row.update(
                structure_valid=False,
                status="invalid_structure",
                reason=str(exc) or "引导结构异常",
            )
    return row


def _view(disk, row, boot):
    view = image.CandidateDisk(
        disk.name,
        disk.size,
        "候选卷",
        disk.sector,
        path=disk.path,
        identity=disk.identity,
        volume_start=row["offset"],
        volume_size=row["size"],
        boot_sha256=sha256(boot).hexdigest(),
    )
    view.selected_path = getattr(disk, "selected_path", disk.path)
    return view


def _conflicts(rows, disk):
    for i, row in enumerate(rows):
        if not row["structure_valid"]:
            continue
        start, end = row["offset"], row["end"]
        if disk.gpt_health and disk.gpt_health.get("mirror_agreement") is False:
            row["layout_conflict"] = "GPT 主备布局冲突"
        elif (
            disk.gpt_usable
            and not disk.gpt_usable[0] <= start < end <= disk.gpt_usable[1]
        ):
            row["layout_conflict"] = "超出 GPT 可用区间"
        elif disk.parts and start == 0:
            row["layout_conflict"] = "与现有分区表重叠"
        for part, p in enumerate(disk.parts, 1):
            if start == p.offset and end == p.offset + p.size:
                row["existing_part"] = part
            elif start < p.offset + p.size and p.offset < end:
                row["partition_overlap_count"] += 1
                if len(row["partition_overlaps"]) < 16:
                    row["partition_overlaps"].append(part)
        for other in rows[:i]:
            if other["structure_valid"] and start < other["end"]:
                row["candidate_overlaps"].append(other["offset"])
                other["candidate_overlaps"].append(start)
    for row in rows:
        if row["existing_part"]:
            row.update(
                can_browse=False,
                status="existing",
                reason="与已列分区完全一致，请使用原分区入口",
            )
        elif row["layout_conflict"]:
            row.update(
                can_browse=False, status="conflict", reason=row["layout_conflict"]
            )
        elif row["partition_overlaps"] or row["candidate_overlaps"]:
            row.update(
                can_browse=False,
                status="conflict",
                reason="与已有分区或其他候选卷重叠，禁止从候选入口打开",
            )


@dataclass
class Results:
    disk: image.Disk
    report: dict
    boots: dict

    def volume(self, offset):
        row = next(
            (v for v in self.report["candidates"] if v["offset"] == offset), None
        )
        if row is None or not row["can_browse"]:
            raise ValueError("该偏移不在本批可浏览的候选卷中")
        view = _view(self.disk, row, self.boots[offset])
        with image.open_image(view):
            pass
        return view


def find_volumes(disk, start, end, *, max_bytes=MAX_BYTES, cancel=None, progress=None):
    """Search aligned starts in [start,end). A later directory open is a separate action."""
    validate(disk, start, end, max_bytes)
    catalog.checkpoint(cancel)
    rows, boots, seen, backups = [], {}, {}, {}
    pos = start
    stop = None
    with image.open_image(disk) as f:
        cache = _Cache(f, start, end, max_bytes, cancel)
        if progress:
            progress(0, min(end - start, max_bytes))
        while pos < end:
            catalog.checkpoint(cancel)
            base = pos
            try:
                chunk = cache.page(base)
            except _Limit:
                stop = "byte_budget"
                break
            for index in range(0, len(chunk), disk.sector):
                catalog.checkpoint(cancel)
                offset = base + index
                header = chunk[index : index + 512]
                signature = boot_signature(header)
                pos = min(end, offset + disk.sector)
                if not signature:
                    continue
                if offset == 0 and signature == "55AA" and disk.style in ("MBR", "GPT"):
                    continue
                backup = _backup_source(cache, offset, backups)
                row = _probe(cache, disk, offset, header, signature, backup)
                _remember_backup(backups, row, header)
                if header in seen:
                    row["same_boot_as"] = seen[header]
                else:
                    seen[header] = offset
                boots[offset] = header
                rows.append(row)
                if len(rows) >= MAX_HITS and pos < end:
                    stop = "hit_limit"
                    break
            if progress:
                progress(cache.used, min(end - start, max_bytes))
            if stop:
                break
        _conflicts(rows, disk)
        catalog.checkpoint(cancel)
    report = dict(
        start=start,
        end=end,
        sector_size=disk.sector,
        max_bytes=max_bytes,
        probe_limit=PROBE_LIMIT,
        hit_limit=MAX_HITS,
        bytes_read=cache.used,
        scanned_end=pos,
        stop_reason=stop,
        next_start=pos if pos < end else None,
        layout=disk.style,
        layout_warning=disk.warning,
        matched=len(rows),
        candidates=rows,
        note=NOTE,
    )
    return Results(disk, report, boots)
