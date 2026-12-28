"""Quick FAT32 on one verified GPT partition in a local RAW image.

PyFat.mkfs opens and truncates a file, and places FSInfo at byte 512 even
with 4 KiB sectors. Use pyfatfs's structure codecs, never its file writer.
Only the contiguous metadata prefix through the root cluster is replaced.
"""

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import re
import struct

from pyfatfs.BootSectorHeader import FAT32BootSectorHeader
from pyfatfs.FATDirectoryEntry import FATDirectoryEntry
from pyfatfs.FSInfo import FSInfo

from . import deep, export_target as target, fat, gpt_edit as edit
from . import gpt_repair as repair, gpt_snapshot as gps, image, recovery_log

RESERVED = 32
MAX_BYTES = 64 << 30  # Bound the backed-up metadata prefix to less than 17 MiB.
MIN_CLUSTERS = 65525


def _geometry(length, n):
    if length > MAX_BYTES:
        raise ValueError("FAT32 快速格式化仅支持不超过 64 GiB 的分区")
    # Follow the conventional FAT32 size bands, never use sub-sector clusters.
    cluster = next(
        max(n, size) for cap, size in (
            (260 << 20, 512), (8 << 30, 4096), (16 << 30, 8192),
            (32 << 30, 16384), (MAX_BYTES, 32768),
        ) if length <= cap
    )
    spc = cluster // n
    remaining = length // n - RESERVED
    # Find the smallest table holding floor((remaining - 2*F)/spc)+2
    # entries, including the two reserved entries. F is in logical sectors.
    divisor = (n // 4) * spc + 2
    sectors = (remaining + spc + 1 + divisor - 1) // divisor
    count = (remaining - 2 * sectors) // spc
    if count < MIN_CLUSTERS:
        minimum = 33 if n == 512 else 257
        raise ValueError(f"分区不足 65525 个 FAT32 数据簇，请选择至少 {minimum} MiB 的分区")
    return cluster, count, sectors * n


@dataclass(frozen=True)
class _Volume:
    sector: int
    start: int
    length: int
    kind: str
    slot: int
    guid: str
    label: str
    cluster: int
    count: int
    fat_bytes: int

    @property
    def prefix(self):
        return RESERVED * self.sector + 2 * self.fat_bytes + self.cluster

    def ranges(self):
        # Relative byte offsets. Publish the primary boot sector last.
        first = RESERVED * self.sector
        yield "fat1", first, self.fat_bytes
        yield "fat2", first + self.fat_bytes, self.fat_bytes
        yield "root", first + 2 * self.fat_bytes, self.cluster
        yield "reserved", self.sector, first - self.sector
        yield "boot", 0, self.sector

    def report(self, disk):
        return dict(
            status="preview", reason="仅核对 GPT 和格式化范围，尚未检查分区内的原始数据",
            filesystem="FAT32", sector=self.sector, size=disk.size, kind=self.kind,
            start=self.start, length=self.length, slot=self.slot, partition_guid=self.guid,
            label=self.label, cluster_size=self.cluster, cluster_count=self.count,
            fat_bytes=self.fat_bytes, metadata_checked=False, write_bytes=self.prefix,
            writes=[
                dict(region=name, offset=self.start + offset, length=size)
                for name, offset, size in self.ranges()
            ],
        )

    def metadata(self, serial):
        n = self.sector
        label = (self.label or "NO NAME").encode("ascii").ljust(11)
        header = FAT32BootSectorHeader()
        header.update(
            BS_jmpBoot=b"\xeb\x58\x90", BS_OEMName=b"MSWIN4.1",
            BPB_BytsPerSec=n, BPB_SecPerClus=self.cluster // n,
            BPB_RsvdSecCnt=RESERVED, BPB_NumFATs=2,
            BPB_RootEntCnt=0, BPB_TotSec16=0, BPB_Media=0xF8, BPB_FATSz16=0,
            BPB_SecPerTrk=63, BPB_NumHeads=255, BPB_HiddSec=self.start // n,
            BPB_TotSec32=self.length // n, BPB_FATSz32=self.fat_bytes // n,
            BPB_ExtFlags=0, BPB_FSVer=0, BPB_RootClus=2,
            BPB_FSInfo=1, BPB_BkBootSec=6, BPB_Reserved=bytes(12),
            BS_DrvNum=0x80, BS_Reserved1=0, BS_BootSig=0x29, BS_VolID=serial,
            BS_VolLab=label, BS_FilSysType=b"FAT32   ",
        )
        info = FSInfo(free_count=self.count - 1, next_free=3)
        data = bytearray(self.prefix)
        data[:len(header)] = bytes(header)
        # Non-bootable volume. Hand failed legacy boot back to the firmware.
        data[90:92] = b"\xcd\x18"
        data[510:512] = b"\x55\xaa"
        data[n:n+len(info)] = bytes(info)
        data[2*n+510:2*n+512] = b"\x55\xaa"
        data[6*n:9*n] = data[:3*n]
        for offset in (RESERVED*n, RESERVED*n + self.fat_bytes):
            # Fixed-disk media descriptor, clean volume, end of root chain.
            struct.pack_into("<III", data, offset, 0x0FFFFFF8, 0x0FFFFFFF, 0x0FFFFFFF)
        if self.label:
            # A volume label occupies all 11 bytes verbatim, not an 8.3 alias.
            struct.pack_into(
                FATDirectoryEntry.FAT_DIRECTORY_LAYOUT, data, self.prefix - self.cluster,
                label, FATDirectoryEntry.ATTR_VOLUME_ID, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
            )
        return bytes(data)


def _select(layout, slot, partition_guid, label):
    if type(slot) is not int or not 1 <= slot <= 128:
        raise ValueError("GPT 槽号应为 1 至 128")
    if (
        not isinstance(label, str) or not re.fullmatch(r"[A-Za-z0-9 _-]{0,11}", label)
        or label != label.strip()
    ):
        raise ValueError("卷标最多 11 个 ASCII 字母、数字、内部空格、下划线或连字符，可留空")
    n = layout.sector
    pos = n + (slot - 1) * 128
    part = edit._partition(layout.primary[pos:pos+128], slot, n)
    if (
        not part or not isinstance(partition_guid, str) or len(partition_guid) != 36
        or partition_guid.lower() != part["partition_guid"]
    ):
        raise ValueError("分区不存在或唯一 GUID 与所选 GPT 槽号不符")
    kind = next((k for k in ("basic", "esp") if part["type_guid"] == edit.TYPES[k]), None)
    if not kind or part["attributes"] & (1 << 60):
        raise ValueError("仅支持未标记只读的 GPT 基本数据分区和 EFI 系统分区")
    if part["first_lba"] > 0xFFFFFFFF:
        raise ValueError("起始 LBA 超出 FAT32 隐藏扇区字段的范围")
    return _Volume(
        n, part["start"], part["length"], kind, slot, part["partition_guid"],
        label.upper(), *_geometry(part["length"], n),
    )


def diagnose(disk, slot, partition_guid, label=""):
    """Read only the fixed GPT windows. Never authorize local changes via MCP."""
    session = edit.begin(disk, local=False)
    return _select(session.original, slot, partition_guid, label).report(disk)


def _unchanged(stream, disk, session):
    if deep._stamp(stream, disk) != session.stamp or gps._read(stream, disk) != session.original:
        raise ValueError("镜像已变化，未写入，请重新预检")


def _replacement(session, volume, original, report):
    binding = sha256(b"OpenDisk-format-fat32-v1\0" + session.stamp + session.original.raw)
    binding.update(edit._canonical(report))
    binding.update(original)
    serial = int.from_bytes(binding.digest()[:4], "little") or 1
    replacement = volume.metadata(serial)
    binding.update(replacement)
    return replacement, binding.hexdigest(), serial


def _payload(stream, disk, volume, cancel=None, progress=None):
    return gps._payload(stream, disk, cancel, progress,
                        exclude=((volume.start, volume.start + volume.prefix),))


def _review(stream, disk, slot, partition_guid, label, cancel, progress):
    gps._checkpoint(cancel)
    session = edit._begin(stream, disk)
    volume = _select(session.original, slot, partition_guid, label)
    report = volume.report(disk)
    total = disk.size - len(session.original.raw)
    data = bytearray()
    while len(data) < volume.prefix:
        gps._checkpoint(cancel)
        size = min(1 << 20, volume.prefix - len(data))
        data.extend(image.read_at(stream, volume.start + len(data), size))
        if progress:
            progress(len(data), total)
    payload = _payload(stream, disk, volume, cancel,
                       (lambda done, _: progress(volume.prefix + done, total)) if progress else None)
    gps._checkpoint(cancel)
    _unchanged(stream, disk, session)
    original = bytes(data)
    del data
    replacement, metadata_token, serial = _replacement(session, volume, original, report)
    token = sha256(bytes.fromhex(metadata_token) + payload).hexdigest()
    path = disk.path.with_name(f"{disk.path.name}.fat32-{volume.start}-{token[:16]}.bak")
    if path.exists(follow_symlinks=False):
        raise ValueError("格式化前备份路径已存在，未覆盖，请先核对已有备份")
    report.update(
        status="ready", reason="将重建 FAT32 元数据，原有文件将无法按原目录访问。不会擦除其余数据簇。",
        metadata_checked=True, confirmation=token, backup_path=str(path),
        backup_offset=volume.start, backup_bytes=volume.prefix,
    )
    return session, volume, original, replacement, payload, serial, report


def preflight(disk, slot, partition_guid, label="", *, cancel=None, progress=None):
    gps._check_source(disk)
    with repair._local(disk, "rb") as (_, stream):
        return _review(stream, disk, slot, partition_guid, label, cancel, progress)[-1]


def _verify(stream, disk, layout, volume, expected):
    if gps._read(stream, disk) != layout:
        raise OSError("GPT 布局与格式化前不一致")
    if image.read_at(stream, volume.start, volume.prefix) != expected:
        raise OSError("FAT32 元数据回读不一致")
    reader = fat.Reader(stream, volume.start, volume.length, None)
    if (
        reader.filesystem != "FAT32" or reader.count != volume.count
        or reader.length != volume.length or reader.cluster != volume.cluster
        or reader.data != volume.start + volume.prefix - volume.cluster
        or next(reader.records(), None) is not None
    ):
        raise OSError("FAT32 几何或根目录复核失败")


def _apply(stream, disk, session, volume, original, replacement, payload, journal):
    _unchanged(stream, disk, session)
    if image.read_at(stream, volume.start, volume.prefix) != original:
        raise ValueError("备份期间分区元数据已变化，未写入")

    def changes():
        for name, pos, size in volume.ranges():
            yield name, volume.start + pos, original[pos:pos+size], replacement[pos:pos+size]

    def verify(*, restored):
        if not restored:
            _verify(stream, disk, session.original, volume, replacement)
        elif image.read_at(stream, volume.start, volume.prefix) != original:
            raise OSError("原始元数据不一致")
        if _payload(stream, disk, volume) != payload:
            raise OSError("格式化范围外的数据发生变化")

    gps._apply_changes(
        stream, disk, session.original, session.original, changes(), action="格式化",
        journal=journal, verify_extra=verify, rollback_message="已回滚并核对原始字节",
    )


def execute(disk, slot, partition_guid, label, confirmation, *, cancel=None,
            progress=None, committing=None):
    gps._check_source(disk)
    if not isinstance(confirmation, str) or not confirmation:
        raise ValueError("请先核对分区并提供格式化确认码")
    with (
        target.pinned_location(getattr(disk, "selected_path", disk.path)) as (_, key),
        repair._local(disk, "r+b") as (_, stream),
    ):
        session, volume, original, replacement, payload, serial, report = _review(
            stream, disk, slot, partition_guid, label, cancel, progress
        )
        if report.pop("confirmation") != confirmation:
            raise ValueError("确认码无效，或镜像、分区或卷标已变化，请重新预检")
        path = Path(report["backup_path"])
        gps._checkpoint(cancel)
        if committing:
            committing()
        gps._checkpoint(cancel)
        try:
            with (
                gps._publish(path, key, original),
                recovery_log.operation(
                    stream, disk, path, original, "format", session.stamp, replacement,
                    slot=volume.slot, guid=volume.guid, label=volume.label, serial=serial,
                    gpt=sha256(session.original.raw).hexdigest(), payload=payload.hex(),
                ) as journal,
            ):
                _apply(stream, disk, session, volume, original, replacement, payload, journal)
        except (OSError, ValueError) as exc:
            raise OSError(f"{exc} 请核实格式化前备份 {path}") from exc
        return dict(
            report, status="saved", reason="FAT32 快速格式化完成，已验证布局和空根目录",
            verified=True, backup_sha256=sha256(original).hexdigest(),
        )
