"""Bounded, position-for-position comparison of two authorized RAW ranges."""

from concurrent.futures import CancelledError
from hashlib import sha256
from typing import Literal

from . import image
from .gpt_repair import TABLE

Region = Literal["custom", "mbr", "primary", "backup"]
MAX_BYTES = 4 * 1024 * 1024
CHUNK = 64 * 1024
PREVIEW = 16
PAGE = 100


def eligible(disk):
    return bool(
        isinstance(disk, image.Disk)
        and not isinstance(disk, image.CandidateDisk)
        and disk.number is None
        and disk.path
        and disk.identity
        and disk.sector in (512, 4096)
        and all(
            path.suffix.casefold() not in (".vhd", ".vhdx", ".vmdk", ".vdi", ".qcow2")
            for path in (disk.path, getattr(disk, "selected_path", disk.path))
        )
    )


def bounds(left, right, region, start=None, length=None, right_start=None):
    if not eligible(left) or not eligible(right):
        raise ValueError("仅支持已打开的普通 RAW 镜像，不支持设备、候选卷或虚拟磁盘容器")
    if region == "custom":
        if right_start is None:
            right_start = start
    else:
        if any(value is not None for value in (start, length, right_start)):
            raise ValueError("预设范围不能与自定义字节参数同时使用")
        if region == "mbr":
            start = right_start = 0
            length = 512
        elif region in ("primary", "backup"):
            # These are the two standard repair windows, not a layout diagnosis.
            sector = left.sector
            if right.sector != sector or any(
                d.size % sector or d.size < 4 * sector + 2 * TABLE for d in (left, right)
            ):
                raise ValueError("GPT 预设需要相同扇区大小和完整、足够长的镜像，请改用自定义范围")
            length = sector + TABLE
            start = sector if region == "primary" else left.size - length
            right_start = sector if region == "primary" else right.size - length
        else:
            raise ValueError("未知的比较范围")
    if type(length) is not int or not 1 <= length <= MAX_BYTES:
        raise ValueError(f"比较长度必须为 1 至 {MAX_BYTES} 字节")
    for side, disk, pos in (("左", left, start), ("右", right, right_start)):
        if type(pos) is not int or not 0 <= pos <= disk.size - length:
            raise ValueError(f"{side}侧须指定非负整数起点，范围不得超出镜像")
    return start, right_start, length


def _position(offset, disk, preview):
    lba, within = divmod(offset, disk.sector)
    return dict(offset=offset, lba=lba, within_sector=within, hex=preview.hex())


def compare_images(
    left, right, *, region: Region = "custom", start=None, length=None,
    right_start=None, skip=0, limit=50, cancel=None, progress=None,
):
    start, right_start, length = bounds(left, right, region, start, length, right_start)
    if type(skip) is not int or not 0 <= skip <= MAX_BYTES // 2:
        raise ValueError("跳过的差异段数超出范围")
    if type(limit) is not int or not 1 <= limit <= PAGE:
        raise ValueError(f"每页须为 1 至 {PAGE} 段")

    def checkpoint():
        if cancel is not None and cancel.is_set():
            raise CancelledError()

    first, second = sha256(), sha256()
    runs = []
    count = changed = 0
    run = None
    a_hex, b_hex = bytearray(), bytearray()

    # Track only the requested page. A run and its preview can cross read boundaries.
    def finish(end):
        nonlocal count, changed, run
        size = end - run
        if a_hex:
            runs.append(dict(
                length=size,
                left=_position(start + run, left, a_hex),
                right=_position(right_start + run, right, b_hex),
            ))
            a_hex.clear()
            b_hex.clear()
        changed += size
        count += 1
        run = None

    checkpoint()
    # Suppress buffered read-ahead on short ranges and partial final chunks.
    with image.open_image(left, buffering=0) as a, image.open_image(right, buffering=0) as b:
        for pos in range(0, length, CHUNK):
            checkpoint()
            size = min(CHUNK, length - pos)
            x = image.read_at(a, start + pos, size)
            y = image.read_at(b, right_start + pos, size)
            first.update(x)
            second.update(y)
            if x == y:
                if run is not None:
                    finish(pos)
            else:
                for i, (u, v) in enumerate(zip(x, y), pos):
                    if u == v:
                        if run is not None:
                            finish(i)
                    else:
                        if run is None:
                            run = i
                        if skip <= count < skip + limit and i - run < PREVIEW:
                            a_hex.append(u)
                            b_hex.append(v)
            if progress:
                progress(pos + size, length)
        if run is not None:
            finish(length)
        checkpoint()

    def summary(disk, offset, digest):
        return dict(start=offset, end=offset + length, sector_size=disk.sector,
                    sha256=digest.hexdigest())

    return dict(
        region=region, length=length, equal=changed == 0, changed_bytes=changed,
        left=summary(left, start, first), right=summary(right, right_start, second),
        total_runs=count, runs=runs,
        next_skip=skip + len(runs) if skip + len(runs) < count else None,
    )
