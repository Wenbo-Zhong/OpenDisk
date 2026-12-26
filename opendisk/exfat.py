"""Bounded, read-only exFAT directory walker."""

import struct
from collections import deque
from concurrent.futures import CancelledError

from dissect.fat.c_exfat import (
    BITMAP_ENTRY,
    EOC,
    FILE_ENTRY,
    FILENAME_ENTRY,
    STREAM_ENTRY,
    c_exfat,
)

from .search import dos_modified
from .image import read_at


def checksum(data, bits, skip):
    value = 0
    mask = (1 << bits) - 1
    for i, b in enumerate(data):
        if i not in skip:
            value = (((value >> 1) | ((value & 1) << (bits - 1))) + b) & mask
    return value


class Reader:
    filesystem = "exFAT"

    def __init__(self, f, base, length, cancel):
        self.f, self.cancel = f, cancel
        if length < 512:
            raise ValueError("exFAT 引导扇区不完整")
        # Only parse bounded buffers. Dissect's full walker follows the FAT
        # eagerly, with no cycle guard, and discards deleted file sets.
        boot = c_exfat.EXFAT_HEADER(read_at(f, base, 512))
        shift = boot.bytes_per_sector_exp
        exp = boot.sectors_per_cluster_exp
        fats = boot.number_of_fats
        if (
            boot.fs_name != b"EXFAT   "
            or boot.boot_signature != 0xAA55
            or not 9 <= shift <= 12
            or shift + exp > 25
            or fats not in (1, 2)
        ):
            raise ValueError("exFAT 引导参数异常")
        bps = 1 << shift
        sectors = boot.volume_sector_count
        fat, span = boot.fat_sector, boot.fat_sector_count
        heap, count = boot.cluster_heap_sector, boot.cluster_heap_count
        root = boot.root_dir_cluster
        if not (
            24 <= fat
            and fat + fats * span <= heap
            and heap + (count << exp) <= sectors
            and sectors * bps <= length
            and 1 <= count <= 0xFFFFFFF5
            and span * bps >= (count + 2) * 4
            and 2 <= root < count + 2
        ):
            raise ValueError("exFAT 布局越界")
        region = read_at(f, base, 12 * bps)
        crc = checksum(region[: 11 * bps], 32, {106, 107, 112})
        if region[11 * bps :] != struct.pack("<I", crc) * (bps // 4):
            raise ValueError("exFAT 主引导区校验失败")
        self.active_fat = (boot.volume_flags & 1) if fats == 2 else 0
        self.table = base + (fat + self.active_fat * span) * bps
        self.data = base + heap * bps
        self.cluster = bps << exp
        self.count, self.root = count, root
        self.bitmaps = []
        self.seen = set()
        self.budget = 32 << 20
        self.invalid = 0

    def entries(self, cluster, remaining, contiguous):
        root = cluster == self.root and remaining is None
        while True:
            if not 2 <= cluster < self.count + 2 or cluster in self.seen:
                raise ValueError("exFAT 目录链越界、交叉或循环")
            self.seen.add(cluster)
            offset = self.data + (cluster - 2) * self.cluster
            for pos in range(0, self.cluster, 65536):
                if self.cancel and self.cancel.is_set():
                    raise CancelledError()
                n = min(self.cluster - pos, 65536)
                self.budget -= n
                if self.budget < 0:
                    raise ValueError("exFAT 目录超过 32 MiB")
                chunk = read_at(self.f, offset + pos, n)
                for i in range(0, n, 32):
                    if chunk[i] == 0:
                        return
                    entry = chunk[i : i + 32]
                    # Count root bitmap candidates even inside a corrupt file
                    # set. Two suffice to prove the active bitmap is ambiguous.
                    if (
                        root
                        and entry[0] == BITMAP_ENTRY
                        and entry[1] == self.active_fat
                        and len(self.bitmaps) < 2
                    ):
                        self.bitmaps.append(entry)
                    yield offset + pos + i, entry
            if remaining is not None:
                remaining -= self.cluster
                if remaining == 0:
                    return
            if contiguous:
                cluster += 1
            else:
                cluster = int.from_bytes(
                    read_at(self.f, self.table + 4 * cluster, 4), "little"
                )
                if cluster == EOC:
                    if remaining:
                        raise ValueError("exFAT 目录链提前结束")
                    return

    def records(self, *, with_stream=False):
        queue = deque([("", self.root, None, False)])
        while queue:
            parent, *args = queue.popleft()
            stream = self.entries(*args)
            for offset, e in stream:
                if e[0] | 0x80 != FILE_ENTRY:
                    continue
                entry = c_exfat.FILE_DIRECTORY_ENTRY(e)
                count = entry.subentry_count
                if not 2 <= count <= 18:
                    self.invalid += 1
                    continue
                deleted = entry.entry_type != FILE_ENTRY
                group = bytearray(e)
                for _ in range(count):
                    item = next(stream, None)
                    if item is None:
                        break
                    group.extend(item[1])
                if len(group) != 32 * (1 + count) or any(
                    bool(group[i] & 128) == deleted for i in range(0, len(group), 32)
                ):
                    self.invalid += 1
                    continue
                # Deleted candidates must match the original active entry-set checksum.
                for i in range(0, len(group), 32):
                    group[i] |= 128
                if (
                    group[32] != STREAM_ENTRY
                    or checksum(group, 16, {2, 3}) != entry.checksum
                ):
                    self.invalid += 1
                    continue
                data = c_exfat.STREAM_DIRECTORY_ENTRY(group[32:64])
                n = data.filename_length
                end = 64 + 32 * ((n + 14) // 15)
                if (
                    not n
                    or end > len(group)
                    or any(group[i] != FILENAME_ENTRY for i in range(64, end, 32))
                ):
                    self.invalid += 1
                    continue
                # A surrogate pair can span two entries. Decode only after joining.
                text = b"".join(group[i + 2 : i + 32] for i in range(64, end, 32))
                name = text[: n * 2].decode("utf-16le", "replace")
                first, size = int(data.location), int(data.data_length)
                directory = bool(entry.attributes.directory)
                contiguous = bool(data.flags.not_fragmented)
                valid = int(data.valid_data_length)
                if (
                    name in (".", "..")
                    or any(ord(c) < 32 or c in "/\\" for c in name)
                    or not data.flags.allocation_possible
                    or data.flags.reserved_1
                    or valid > size
                    or size > self.count * self.cluster
                    or (size and not 2 <= first < self.count + 2)
                    or (
                        contiguous
                        and size
                        and (first - 2) * self.cluster + size
                        > self.count * self.cluster
                    )
                    or (
                        directory and (not size or size % self.cluster or valid != size)
                    )
                ):
                    self.invalid += 1
                    continue
                path = parent + "/" + name
                if directory and not deleted:
                    queue.append((path, first, size, contiguous))
                if getattr(self, "include_metadata", False):
                    stamp = dos_modified(
                        entry.modified_time,
                        entry.modified_offset,
                        entry.modified_timezone,
                    )
                    yield path, deleted, directory, first, size, *stamp, False, offset
                    continue
                row = path, deleted, directory, first, size, offset
                yield (*row, contiguous, valid) if with_stream else row
