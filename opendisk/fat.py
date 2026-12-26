"""Read directory metadata only. Never follow deleted chains or extract content."""

from collections import deque
from concurrent.futures import CancelledError
import struct
from pyfatfs.BootSectorHeader import FAT32BootSectorHeader
from pyfatfs.EightDotThree import EightDotThree
from pyfatfs.FATDirectoryEntry import FATLongDirectoryEntry, FATDirectoryEntry
from pyfatfs._exceptions import PyFATException

from .search import dos_modified
from .image import read_at
from .catalog import catalog as catalog


def alias(raw):
    value = EightDotThree(encoding="cp437")
    value.set_byte_name(bytes(raw))
    return value


def long_name(entries, short):
    if not 1 <= len(entries) <= 20:
        return None
    checksum = alias(short).checksum()
    chain = FATLongDirectoryEntry()
    try:
        for i, e in enumerate(reversed(entries), 1):
            if e[0] != (i | (64 if i == len(entries) else 0)) or e[13] != checksum:
                return None
            chain.add_lfn_entry(*struct.unpack(chain.FAT_LONG_DIRECTORY_LAYOUT, e))
        name = str(chain).split(chr(0), 1)[0]
    except (PyFATException, UnicodeError):
        return None
    return None if any(ord(c) < 32 or c in "/\\" for c in name) else name


def short_name(e):
    raw = b"?" + e[1:11] if e[0] == 229 else e[:11]
    return "".join(
        c if ord(c) >= 32 and c not in "/\\" else "�" for c in str(alias(raw))
    )


class Reader:
    def __init__(self, f, base, length, cancel):
        self.f, self.base, self.cancel = f, base, cancel
        if length < 512:
            raise ValueError("FAT 引导扇区不完整")
        boot = read_at(f, base, 512)
        # Common BPB fields share the same layout; extended fields only apply to FAT32.
        bpb = FAT32BootSectorHeader()
        bpb.parse_header(boot)
        bps, spc = bpb["BPB_BytsPerSec"], bpb["BPB_SecPerClus"]
        reserved, fats, roots = (
            bpb["BPB_RsvdSecCnt"],
            bpb["BPB_NumFATs"],
            bpb["BPB_RootEntCnt"],
        )
        total = bpb["BPB_TotSec16"] or bpb["BPB_TotSec32"]
        fat16 = bpb["BPB_FATSz16"]
        fat = fat16 or bpb["BPB_FATSz32"]
        if not (
            boot[510:] == b"\x55\xaa"
            and boot[0] in (0xEB, 0xE9)
            and bps in (512, 1024, 2048, 4096)
            and spc in (1, 2, 4, 8, 16, 32, 64, 128)
            and reserved
            and fats in (1, 2)
            and fat
            and total * bps <= length
        ):
            raise ValueError("不支持的 FAT 引导扇区或卷范围越界")
        root = reserved + fats * fat
        data = root + (roots * 32 + bps - 1) // bps
        self.count = (total - data) // spc
        if not 4085 <= self.count < 0xFFFFFF0 - 2:
            raise ValueError("仅支持 FAT16 和 FAT32，请检查分区选择")
        self.width = 2 if self.count < 65525 else 4
        self.filesystem = f"FAT{self.width * 8}"
        if fat * bps < (self.count + 2) * self.width:
            raise ValueError("FAT 长度不足")
        self.root = None
        self.fixed = (base + root * bps, roots * 32)
        active = 0
        if self.width == 4:
            flags = bpb["BPB_ExtFlags"]
            active = (flags & 15) if flags & 128 else 0
            self.root = bpb["BPB_RootClus"]
            if roots or fat16 or active >= fats:
                raise ValueError("FAT32 布局异常")
        elif not fat16 or not roots:
            raise ValueError("FAT16 布局异常")
        self.table = base + (reserved + active * fat) * bps
        self.length = total * bps
        self.bps = bps
        self.data = base + data * bps
        self.cluster = spc * bps
        self.seen = set()
        self.remaining = 32 << 20

    def chunks(self, cluster):
        while True:
            if self.cancel and self.cancel.is_set():
                raise CancelledError()
            if cluster is None:
                offset, size = self.fixed
            else:
                if not 2 <= cluster < self.count + 2 or cluster in self.seen:
                    raise ValueError("目录簇越界、交叉引用或循环")
                self.seen.add(cluster)
                offset = self.data + (cluster - 2) * self.cluster
                size = self.cluster
            self.remaining -= size
            if self.remaining < 0:
                raise ValueError("目录数据超出本版 32 MiB 上限")
            yield offset, read_at(self.f, offset, size)
            if cluster is None:
                return
            entry = read_at(self.f, self.table + cluster * self.width, self.width)
            mask = 0xFFFF if self.width == 2 else 0xFFFFFFF
            cluster = int.from_bytes(entry, "little") & mask
            if cluster >= mask - 7:
                return
            if cluster >= mask - 15:
                raise ValueError("目录链包含坏簇或保留簇")

    def directory(self, cluster):
        pending = []
        for offset, chunk in self.chunks(cluster):
            for i in range(0, len(chunk), 32):
                e = chunk[i : i + 32]
                if e[0] == 0:
                    return
                if e[11] == 15:
                    if e[0] == 229 or e[0] & 64:
                        pending.clear()
                    if e[0] != 229 and len(pending) < 21:
                        pending.append(e)
                    continue
                deleted = e[0] == 229
                name = (None if deleted else long_name(pending, e[:11])) or short_name(
                    e
                )
                pending.clear()
                if e[11] & 0xC8 or name in ("", ".", ".."):
                    continue
                fields = dict(
                    zip(
                        FATDirectoryEntry.FAT_DIRECTORY_VARS,
                        struct.unpack(FATDirectoryEntry.FAT_DIRECTORY_LAYOUT, e),
                    )
                )
                first, size = fields["DIR_FstClusLO"], fields["DIR_FileSize"]
                if self.width == 4:
                    first |= (fields["DIR_FstClusHI"] & 4095) << 16
                row = name, deleted, bool(e[11] & 16), first, size, offset + i
                if getattr(self, "include_metadata", False):
                    stamp = dos_modified(
                        (fields["DIR_WrtDate"] << 16) | fields["DIR_WrtTime"]
                    )
                    row = (*row, *stamp, False)
                yield row

    def records(self):
        queue = deque([("", self.root)])
        while queue:
            parent, cluster = queue.popleft()
            for name, deleted, directory, first, size, offset, *extra in self.directory(
                cluster
            ):
                path = parent + "/" + name
                if directory and not deleted:
                    queue.append((path, first))
                yield path, deleted, directory, first, size, *extra, offset
