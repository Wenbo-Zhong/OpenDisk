"""Bounded bridge from an already-open read-only volume to The Sleuth Kit."""

from concurrent.futures import CancelledError
from contextlib import contextmanager
import struct
import pytsk3 as tsk
from .image import read_at


class VolumeImage(tsk.Img_Info):
    def __init__(self, reader):
        self.reader = reader
        self.remaining = 64 << 20
        super().__init__(url="", type=tsk.TSK_IMG_TYPE_EXTERNAL)

    def get_size(self):
        return self.reader.length

    def read(self, offset, size):
        r = self.reader
        if r.cancel and r.cancel.is_set():
            raise CancelledError()
        if not 0 <= offset <= r.length or size < 0:
            raise ValueError("TSK 请求越界")
        count = min(size, r.length - offset)
        self.remaining -= count
        if self.remaining < 0:
            raise ValueError("TSK 元数据读取超过上限")
        return read_at(r.f, r.base + offset, count)

    def close(self):
        # The enclosing open_image context owns the underlying handle.
        pass


@contextmanager
def fat_file(r, row):
    _, deleted, _, first, size, offset = row[:6]
    if not 2 <= first < r.count + 2 or first in r.seen or size > r.count * r.cluster:
        raise ValueError("FAT 文件簇或长度异常")
    mask = 0xFFFF if r.width == 2 else 0xFFFFFFF
    marker = (
        int.from_bytes(read_at(r.f, r.table + first * r.width, r.width), "little")
        & mask
    )
    if deleted and marker:
        raise ValueError("已删除文件的首簇不再标为空闲，拒绝预览")
    if not deleted and not (
        2 <= marker < min(mask - 15, r.count + 2) or marker >= mask - 7
    ):
        raise ValueError("FAT 首簇未分配或损坏")
    # FAT metadata numbers start at 3, one per 32-byte directory slot.
    inode = 3 + (offset - r.fixed[0]) // 32
    img = VolumeImage(r)
    try:
        fs = tsk.FS_Info(
            img, type=tsk.TSK_FS_TYPE_FAT16 if r.width == 2 else tsk.TSK_FS_TYPE_FAT32
        )
        if fs.info.block_size != r.bps:
            raise ValueError("TSK 扇区大小不一致")
        file = fs.open_meta(inode=inode)
        meta = file.info.meta
        if not meta or meta.type != tsk.TSK_FS_META_TYPE_REG or meta.size != size:
            raise ValueError("TSK 文件记录不一致")
        runs = (run for attr in file for run in attr)
        run = next(runs, None)
        if not run or run.addr * r.bps != r.data - r.base + (first - 2) * r.cluster:
            raise ValueError("TSK 起始数据位置不一致")
        yield file, run, runs
    except (OSError, RuntimeError, OverflowError) as exc:
        if r.cancel and r.cancel.is_set():
            raise CancelledError() from exc
        raise ValueError("TSK 无法读取 FAT 文件记录") from exc


def read_fat(r, row, limit, *, start=0):
    deleted, size = row[1], row[4]
    readable = min(size, r.cluster) if deleted else size
    if start >= readable:
        raise ValueError("FAT 删除记录仅支持首簇预览" if deleted else "文件偏移超界")
    with fat_file(r, row) as (file, _, _runs):
        want = min(readable - start, limit)
        data = file.read_random(start, want)
        if len(data) != want:
            raise ValueError("TSK 返回的文件内容不完整")
        return data


def fat_runs(r, row):
    """Only live records. TSK may hypothesize contiguous blocks for deleted files."""
    from itertools import chain

    if row[1]:
        raise ValueError("FAT 删除记录不推断簇链")
    runs = []
    expected = 0
    need = (row[4] + r.cluster - 1) // r.cluster
    with fat_file(r, row) as (_, head, tail):
        for run in chain((head,), tail):
            if r.cancel and r.cancel.is_set():
                raise CancelledError()
            first, misaligned = divmod(r.base + run.addr * r.bps - r.data, r.cluster)
            count, remainder = divmod(run.len * r.bps, r.cluster)
            if (
                run.flags
                or run.offset * r.bps != expected * r.cluster
                or misaligned
                or remainder
                or not 0 <= first < first + count <= r.count
                or expected + count > need
                or len(runs) >= 65536
            ):
                raise ValueError("TSK 返回无效、超长或不连续的逻辑簇范围")
            runs.append((first, count))
            expected += count
    if expected != need:
        raise ValueError("TSK 簇链未覆盖完整文件")
    # Audit TSK's proposed ranges against the active FAT, never infer new ranges
    # from untrusted table entries. Check the last marker too (including cycles).
    mask = 0xFFFF if r.width == 2 else 0xFFFFFFF
    for j, (first, count) in enumerate(runs):
        for pos in range(0, count, 4096):
            if r.cancel and r.cancel.is_set():
                raise CancelledError()
            cluster = first + 2 + pos
            buf = read_at(
                r.f, r.table + cluster * r.width, min(4096, count - pos) * r.width
            )
            for i, (raw,) in enumerate(
                struct.iter_unpack("<H" if r.width == 2 else "<I", buf)
            ):
                current = cluster + i
                value = raw & mask
                last = pos + i + 1 == count
                end = last and j + 1 == len(runs)
                if current in r.seen or (
                    value < mask - 7
                    if end
                    else value != (runs[j + 1][0] + 2 if last else current + 1)
                ):
                    raise ValueError("TSK 数据段与 FAT 簇链或目录范围不一致")
    return runs
