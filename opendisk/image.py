import os
from hashlib import sha256
import stat
import struct
import zlib
from concurrent.futures import CancelledError
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID


@dataclass
class Volume:
    mounts: list[str] = field(default_factory=list)
    filesystem: str = ""
    label: str = ""
    free: int | None = None
    capacity: int | None = None


@dataclass
class Partition:
    name: str
    offset: int
    size: int
    kind: str
    volume: Volume | None = None


@dataclass
class Disk:
    name: str
    size: int
    style: str
    sector: int
    parts: list[Partition] = field(default_factory=list)
    number: int | None = None
    path: Path | None = None
    warning: str = ""
    volume: Volume | None = None
    bus: str = ""
    physical_sector: int | None = None
    identity: tuple[int, int, int, int] | None = field(default=None, repr=False)
    gpt_health: dict | None = None
    # Internal validated layout bounds, kept out of the public dataclass schema.
    gpt_usable = None
    extended_bounds = None
    ebr_offsets = ()


@dataclass
class CandidateDisk(Disk):
    """A temporary view with absolute image offsets, never a partition table."""

    volume_start: int = 0
    volume_size: int = 0
    boot_sha256: str = ""


class VolumeFile:
    """Restrict absolute reads, including indirect reads performed by libraries."""

    def __init__(self, f, start, size):
        self._file = f
        self.start = start
        self.end = start + size
        self.seek(start)

    def tell(self):
        return self._file.tell()

    def seek(self, offset, whence=0):
        if whence == 1:
            offset += self.tell()
        elif whence == 2:
            offset += self.end
        elif whence != 0:
            raise ValueError("不支持的偏移基准")
        if not self.start <= offset <= self.end:
            raise ValueError("候选卷定位越界")
        return self._file.seek(offset)

    def read(self, size):
        if size < 0 or self.tell() + size > self.end:
            raise ValueError("候选卷读取越界")
        return self._file.read(size)


def identity(f):
    if isinstance(f, VolumeFile):
        return identity(f._file)
    st = os.fstat(f.fileno())
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


@contextmanager
def open_image(disk, *, buffering=-1):
    with regular(disk.path).open("rb", buffering=buffering) as f:
        before = identity(f)
        if before[2] != disk.size or (disk.identity and before != disk.identity):
            raise ValueError("镜像已变化，请重新打开")
        if isinstance(disk, CandidateDisk):
            if (
                not 0 <= disk.volume_start <= disk.size - disk.volume_size
                or disk.volume_size < 512
            ):
                raise ValueError("候选卷范围异常")
            view = VolumeFile(f, disk.volume_start, disk.volume_size)
            if sha256(view.read(512)).hexdigest() != disk.boot_sha256:
                raise ValueError("候选卷引导扇区已变化，请重新查找")
            view.seek(disk.volume_start)
            yield view
        else:
            yield f
        if before != identity(f):
            raise ValueError("读取期间镜像发生变化，结果已丢弃")


def regular(path):
    if os.name == "nt" and str(path).replace("/", "\\").startswith(
        ("\\\\.\\", "\\\\?\\", "\\??\\")
    ):
        raise ValueError("不支持设备路径")
    path = Path(path).resolve(strict=True)
    if str(path).startswith(("\\\\.\\", "\\\\?\\")) or not stat.S_ISREG(
        path.stat().st_mode
    ):
        raise ValueError("仅接受普通镜像文件")
    return path


def raw_source(path, sector=512):
    """Capture identity without probing partition tables outside a requested range."""
    raw = regular(path)
    with raw.open("rb") as f:
        original = identity(f)
    disk = Disk(raw.name, original[2], "RAW", sector, path=raw, identity=original)
    disk.selected_path = Path(path).absolute()
    return disk


def read_at(stream, offset, length):
    stream.seek(offset)
    data = stream.read(length)
    if len(data) != length:
        raise ValueError("镜像不完整或读取过程中发生变化")
    return data


EXTENDED = (0x05, 0x0F, 0x85)


def logical_parts(f, sector, base, count, *, layout=None):
    current = base
    limit = base + count
    visited = set()
    parts = []
    while True:
        if current in visited or len(visited) >= 1024:
            raise ValueError("EBR 链循环或超过 1024 项")
        visited.add(current)
        raw = read_at(f, current * sector, 512)
        if raw[510:] != b"\x55\xaa":
            raise ValueError("EBR 签名异常")
        typ, delta, length = struct.unpack_from("<B3xII", raw, 450)
        start = current + delta
        if (
            not typ
            or typ in (*EXTENDED, 0xEE)
            or not delta
            or not length
            or start + length > limit
        ):
            raise ValueError("EBR 逻辑分区范围异常")
        if raw[482] or raw[498]:
            raise ValueError("不支持多余的 EBR 分区项")
        parts.append(
            Partition(
                f"#{len(parts) + 5}",
                start * sector,
                length * sector,
                f"逻辑 0x{typ:02X}",
            )
        )
        link, offset, span = struct.unpack_from("<B3xII", raw, 466)
        if link == offset == span == 0:
            break
        if link not in EXTENDED or not span or offset + span > count:
            raise ValueError("EBR 链接越界")
        current = base + offset
    if any(p.offset <= n * sector < p.offset + p.size for p in parts for n in visited):
        raise ValueError("EBR 与逻辑分区重叠")
    if layout is not None:
        layout.extended_bounds = base * sector, limit * sector
        layout.ebr_offsets = tuple(sorted(n * sector for n in visited))
    return parts


def inspect(path, sector=None):
    selected = Path(path).absolute()
    path = regular(path)
    with path.open("rb") as f:
        original = identity(f)
        size = original[2]
        if size == 0:
            raise ValueError("空镜像")

        def signatures(n):
            return (
                size >= n + 8 and read_at(f, n, 8) == b"EFI PART",
                size >= 3 * n
                and size % n == 0
                and read_at(f, size - n, 8) == b"EFI PART",
            )

        if sector is None:
            sector = next(
                (n for n in (512, 4096) if any(signatures(n))),
                512,
            )
        if sector not in (512, 4096):
            raise ValueError("仅支持 512 或 4096 字节扇区")
        disk = Disk(path.name, size, "RAW", sector, path=path, identity=original)
        disk.selected_path = selected
        mbr = read_at(f, 0, min(size, 512))
        try:
            if any(signatures(sector)):
                disk.style = "GPT"
                disk.gpt_health = {}
                disk.parts, disk.warning = gpt(
                    f, sector, size // sector, disk.gpt_health, layout=disk
                )
            elif mbr[510:] == b"\x55\xaa":
                disk.style = "MBR"
                extended = None
                ranges = []
                for i in range(4):
                    typ, start, count = struct.unpack_from("<B3xII", mbr, 450 + i * 16)
                    if typ == 0:
                        continue
                    if typ == 0xEE:
                        raise ValueError(
                            "保护 MBR 存在，未找到 GPT 主表，请检查扇区大小"
                        )
                    if not start or not count or start + count > size // sector:
                        raise ValueError("MBR 分区范围异常")
                    if any(start < b and a < start + count for a, b in ranges):
                        raise ValueError("MBR 分区范围重叠")
                    ranges.append((start, start + count))
                    if typ in EXTENDED:
                        if extended:
                            raise ValueError("存在多个扩展分区")
                        extended = start, count
                        continue
                    disk.parts.append(
                        Partition(
                            f"#{i + 1}", start * sector, count * sector, f"0x{typ:02X}"
                        )
                    )
                if extended:
                    disk.parts.extend(logical_parts(f, sector, *extended, layout=disk))
                if not disk.parts:
                    disk.style = "RAW"
            disk.parts.sort(key=lambda p: p.offset)
            if any(
                a.offset + a.size > b.offset for a, b in zip(disk.parts, disk.parts[1:])
            ):
                raise ValueError("分区范围重叠")
        except ValueError as e:
            disk.parts.clear()
            disk.warning = str(e)
        if original != identity(f):
            raise ValueError("读取期间镜像发生变化，请重新打开")
        return disk


def gpt(f, sector, blocks, health=None, *, layout=None):
    copies = []
    errors = []
    health = {} if health is None else health
    health.update(mirror_agreement=None, layout_source=None)
    for index, label, key in [(1, "主表", "primary"), (blocks - 1, "备份表", "backup")]:
        status = dict(
            lba=index,
            signature=None,
            header_crc=None,
            array_crc=None,
            layout_valid=False,
            error=None,
        )
        health[key] = status
        try:
            copies.append(gpt_copy(f, sector, blocks, index, status))
            status["layout_valid"] = True
        except ValueError as exc:
            status["error"] = str(exc)
            errors.append(f"GPT {label}：{exc}")
    if not copies:
        raise ValueError("；".join(errors))
    if len(copies) == 2:
        health["mirror_agreement"] = copies[0][1] == copies[1][1]
        if not health["mirror_agreement"]:
            raise ValueError("GPT 主表和备份表内容冲突，未选用任一布局")
        health["layout_source"] = "both"
    else:
        health["layout_source"] = (
            "primary" if health["primary"]["layout_valid"] else "backup"
        )
    if errors:
        errors.append(
            "仅显示备份表" if errors[0].startswith("GPT 主表") else "仅显示主表"
        )
    if layout is not None:
        first, last = struct.unpack_from("<QQ", copies[0][1][0])
        layout.gpt_usable = first * sector, (last + 1) * sector
    return copies[0][0], "；".join(errors)


def gpt_copy(f, sector, blocks, index, status=None):
    if blocks < 4:
        raise ValueError("镜像太短")
    return parse_gpt_copy(
        read_at(f, index * sector, sector), blocks, index,
        lambda pos, total: read_at(f, pos * sector, total), status,
    )


def parse_gpt_copy(header, blocks, index, read_entries, status=None):
    """Validate one copy, allowing repair to supply an immutable, bounded snapshot."""
    status = {} if status is None else status
    sector = len(header)
    h = bytearray(header)
    status["signature"] = h[:8] == b"EFI PART"
    if not status["signature"]:
        raise ValueError("缺少签名")
    length, crc = struct.unpack_from("<II", h, 12)
    h[16:20] = bytes(4)
    status["header_crc"] = (
        zlib.crc32(h[:length]) == crc if 92 <= length <= sector else None
    )
    if status["header_crc"] is not True:
        raise ValueError("表头 CRC 或长度异常")
    current, backup, first, last = struct.unpack_from("<4Q", h, 24)
    pos, count, stride, checksum = struct.unpack_from("<QIII", h, 72)
    total = count * stride
    if not (
        (current, backup) == (index, blocks - index)
        and 2 < first <= last < blocks - 1
        and (2 <= pos < first if index == 1 else last < pos < index)
        and 128 <= stride <= 4096
        and stride % 128 == 0
        and 1 <= count <= 16384
        and total <= min(16 << 20, ((first if index == 1 else index) - pos) * sector)
    ):
        raise ValueError("表范围异常或超出解析限制")
    table = read_entries(pos, total)
    status["array_crc"] = zlib.crc32(table) == checksum
    if not status["array_crc"]:
        raise ValueError("GPT 分区项 CRC 异常")
    parts = []
    for i in range(count):
        entry = table[i * stride : (i + 1) * stride]
        if entry[:16] == bytes(16):
            continue
        start, end = struct.unpack_from("<QQ", entry, 32)
        if not first <= start <= end <= last:
            raise ValueError("GPT 分区范围异常")
        name = entry[56:128].decode("utf-16le", "replace").split("\0")[0]
        parts.append(
            Partition(
                name or f"#{i + 1}",
                start * sector,
                (end - start + 1) * sector,
                str(UUID(bytes_le=entry[:16])),
            )
        )
    ordered = sorted(parts, key=lambda p: p.offset)
    if any(a.offset + a.size > b.offset for a, b in zip(ordered, ordered[1:])):
        raise ValueError("分区范围重叠")
    return parts, (bytes(h[40:72]), count, stride, table)


def page(disk, lba):
    offset = lba * disk.sector
    if not disk.path or not 0 <= offset < disk.size:
        raise ValueError("扇区超出镜像范围")
    with open_image(disk) as f:
        data = read_at(f, offset, min(disk.sector, disk.size - offset))
    lines = []
    for i in range(0, len(data), 16):
        row = data[i : i + 16]
        chars = "".join(chr(b) if 32 <= b < 127 else "." for b in row)
        lines.append(f"{offset + i:012X}  {row.hex(' ').upper():47}  {chars}")
    return "\n".join(lines)


def search(
    disk, pattern, start=0, *, end=None, cancel=None, progress=None, chunk=2**20
):
    """Find the first exact byte sequence at or after start, even across reads."""
    if not disk.path or not 1 <= len(pattern) <= 4096 or chunk <= 0:
        raise ValueError("搜索内容须为 1 到 4096 字节，仅支持普通镜像")
    end = disk.size if end is None else end
    if not 0 <= start <= end <= disk.size:
        raise ValueError("起点超出镜像范围")
    tail = b""
    pos = start
    with open_image(disk) as f:
        while pos < end:
            if cancel is not None and cancel.is_set():
                raise CancelledError()
            count = min(chunk, end - pos)
            data = tail + read_at(f, pos, count)
            hit = data.find(pattern)
            if hit >= 0:
                return pos - len(tail) + hit
            pos += count
            tail = data[-(len(pattern) - 1) :] if len(pattern) > 1 else b""
            if progress:
                progress(pos, end)
    return None
