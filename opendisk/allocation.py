"""Evidence about current allocation, never an estimate of recovery probability."""

from concurrent.futures import CancelledError
from dissect.fat.c_exfat import c_exfat

from . import ntfs
from .streams import run_stream
from .catalog import checked, volume_reader
from .image import open_image, read_at

MAX_BITMAP = 32 << 20
MAX_CLUSTERS = 1 << 20


def check_cancel(r):
    if r.cancel and r.cancel.is_set():
        raise CancelledError()


def require_allocated(r, bitmap, runs):
    # Check the interiors too. An inconsistent bitmap cannot authorize a preview.
    for start, count in runs:
        check_cancel(r)
        end = start + count
        lo, hi = (start + 7) // 8, end // 8
        if (
            (hi > lo and bitmap.count(255, lo, hi) != hi - lo)
            or any(not bit(bitmap, i) for i in range(start, min(end, lo * 8)))
            or any(not bit(bitmap, i) for i in range(max(start, hi * 8), end))
        ):
            raise ValueError("位图与 MFT 或位图自身占用状态冲突")


def ntfs_bitmap(r, raw):
    if not raw:
        raise ValueError("缺少 NTFS 卷分配位图")
    _, flags, link, attrs = ntfs.record(raw)
    info = ntfs.metadata(attrs)
    if not flags & 1 or flags & 2 or link or not info or info[2] != "$Bitmap":
        raise ValueError("无法验证 NTFS 卷分配位图记录")
    attr = ntfs.stream(attrs)
    need = (r.clusters + 7) // 8
    if need > MAX_BITMAP:
        raise ValueError("卷分配位图超过 32 MiB 检查上限")
    if attr.flags:
        raise ValueError("不支持该 NTFS 位图属性")
    if attr.resident:
        if attr.size < need:
            raise ValueError("驻留分配位图过短")
        bitmap = attr.data()[:need]
    else:
        if not need <= attr.header.Form.Nonresident.ValidDataLength <= attr.size:
            raise ValueError("NTFS 位图长度异常")
        runs, _ = ntfs.mapping(attr, r.clusters)
        stream = run_stream(r.f, r.base, r.clusters, r.cluster, runs, need)
        bitmap = bytearray()
        while len(bitmap) < need:
            check_cancel(r)
            n = min(1 << 20, need - len(bitmap))
            chunk = stream.read(n)
            if len(chunk) != n:
                raise ValueError("NTFS 位图不完整")
            bitmap.extend(chunk)
        require_allocated(r, bitmap, runs)
    require_allocated(r, bitmap, r.runs)
    return bitmap


def exfat_bitmap(r):
    if len(r.bitmaps) != 1:
        raise ValueError("未找到唯一的活动 exFAT 分配位图")
    entry = c_exfat.BITMAP_DIRECTORY_ENTRY(r.bitmaps[0])
    first, length = entry.bitmap_start_cluster, entry.bitmap_length
    if length != (r.count + 7) // 8 or length > MAX_BITMAP:
        raise ValueError("exFAT 位图长度异常或超出 32 MiB 上限")
    data = bytearray()
    seen = set()
    while len(data) < length:
        check_cancel(r)
        if not 2 <= first < r.count + 2 or first in seen or first in r.seen:
            raise ValueError("exFAT 位图簇链异常")
        seen.add(first)
        data.extend(
            read_at(
                r.f,
                r.data + (first - 2) * r.cluster,
                min(length - len(data), r.cluster),
            )
        )
        first = int.from_bytes(read_at(r.f, r.table + first * 4, 4), "little")
    if first != 0xFFFFFFFF:
        raise ValueError("exFAT 位图簇链未正常结束")
    if any(not bit(data, c - 2) for c in seen | r.seen):
        raise ValueError("位图与目录或位图自身占用状态冲突")
    return data


def bit(bitmap, index):
    return (bitmap[index // 8] >> (index % 8)) & 1


def verify_runs(
    r, report, runs, bitmap_record=None, *, deleted=True, visible_clusters=None
):
    need = report["total_clusters"]
    if need > MAX_CLUSTERS:
        raise ValueError("文件超过 1048576 簇检查上限")
    if sum(count for _, count in runs) < need:
        raise ValueError("原数据段未覆盖完整文件")
    bitmap = (
        ntfs_bitmap(r, bitmap_record) if r.filesystem == "NTFS" else exfat_bitmap(r)
    )
    used = checked_count = 0
    states = []
    for start, count in runs:
        length = min(count, need - checked_count)
        # Whole-stream evidence includes the uninitialized tail. Each displayed
        # data extent describes only clusters containing actual initialized bytes.
        visible = (
            length
            if visible_clusters is None
            else max(0, min(length, visible_clusters - checked_count))
        )
        visible_used = 0
        for i in range(start, start + length):
            if checked_count % 4096 == 0:
                check_cancel(r)
            occupied = bit(bitmap, i)
            used += occupied
            if i - start < visible:
                visible_used += occupied
            checked_count += 1
        states.append(
            "allocated"
            if visible_used == visible
            else "mixed"
            if visible_used
            else "free"
        )
        if checked_count == need:
            break
    report.update(
        checked_clusters=need,
        allocated_clusters=used,
        free_clusters=need - used,
        status="conflict" if used else "free",
        reason="原数据范围存在已分配簇" if used else "对应数据簇目前均标为空闲",
    )
    if not deleted:
        report.update(
            status="allocated" if used == need else "conflict",
            reason="数据簇均标为已分配" if used == need else "现存文件包含标为空闲的簇",
        )
    return states


def check_ntfs(r, attr, bitmap_record, report):
    if attr.resident:
        report.update(
            status="resident",
            total_clusters=0,
            reason="数据仍驻留在 MFT 记录中，无外部数据簇",
        )
        return
    if not attr.size:
        report.update(status="empty", total_clusters=0, reason="空文件")
        return
    report["total_clusters"] = (attr.size + r.cluster - 1) // r.cluster
    if not 0 <= attr.header.Form.Nonresident.ValidDataLength <= attr.size:
        raise ValueError("NTFS 数据长度异常")
    runs, _ = ntfs.mapping(attr, r.clusters)
    verify_runs(r, report, runs, bitmap_record)
    return runs


def find_row(r, offset, *, complete=False):
    ex = r.filesystem == "exFAT"
    rows = r.records(with_stream=True) if ex else r.records()
    records = checked(rows, r.cancel)
    for row in records:
        if row[5] == offset:
            if complete or (ex and row[1] and row[4]):
                # Complete the same bounded walk before trusting root bitmap
                # uniqueness and all known directory cluster allocations.
                for _ in records:
                    pass
            return row
    raise ValueError("未找到对应目录记录")


def deleted_exfat_runs(r, row, count):
    first = row[3]
    if not row[6] and count > 1:
        raise ValueError("已删除的非连续 exFAT 文件缺少可信原簇链")
    if first - 2 + count > r.count:
        raise ValueError("exFAT 文件超出数据区")
    return [(first - 2, count)]


def check_fat(r, row, report):
    _, deleted, directory, first, size, _ = row[:6]
    if not deleted or directory:
        raise ValueError("需要已删除的普通文件记录")
    count = (size + r.cluster - 1) // r.cluster
    report["total_clusters"] = count
    if not count:
        report.update(status="empty", reason="空文件")
        return
    if not 2 <= first < r.count + 2 or count > r.count:
        raise ValueError("首簇或文件长度异常")
    if r.filesystem == "exFAT":
        runs = deleted_exfat_runs(r, row, count)
        verify_runs(r, report, runs)
        return runs
    value = int.from_bytes(read_at(r.f, r.table + first * r.width, r.width), "little")
    occupied = bool(value & (0xFFFF if r.width == 2 else 0xFFFFFFF))
    if not occupied and first in r.seen:
        raise ValueError("FAT 首簇与目录重叠")
    report.update(
        status="conflict" if occupied else "partial" if count > 1 else "free",
        checked_clusters=1,
        allocated_clusters=int(occupied),
        free_clusters=int(not occupied),
        reason="首簇未标为空闲"
        if occupied
        else "仅首簇空闲，无法验证后续簇"
        if count > 1
        else "首簇标为空闲",
    )


def free_runs(r, *args):
    """Return only the exact extents verified on this open image."""
    report = {}
    try:
        check = check_ntfs if r.filesystem == "NTFS" else check_fat
        runs = check(r, *args, report)
        if not runs or report["status"] != "free":
            raise ValueError(report["reason"])
    except ValueError as exc:
        raise ValueError(f"分配位图核对未通过，无法预览。{exc}") from exc
    check_cancel(r)
    return runs


def assess(disk, entry_offset, part=None, *, stream_id=None, cancel=None):
    if not disk.path or not 0 <= entry_offset < disk.size:
        raise ValueError("记录偏移超出镜像")
    with open_image(disk) as f:
        r = volume_reader(f, disk, part, cancel)
        check_cancel(r)
        report = dict(
            filesystem=r.filesystem,
            entry_offset=entry_offset,
            status="unknown",
            cluster_bytes=r.cluster,
            total_clusters=None,
            checked_clusters=0,
            allocated_clusters=0,
            free_clusters=0,
            note="仅反映镜像中的分配状态。空闲不代表数据未被覆盖或清零。",
        )
        if stream_id is not None:
            if r.filesystem != "NTFS":
                raise ValueError("备用数据流仅支持 NTFS 普通文件")
            selected = r.find_file(entry_offset, stream_id)
            report.update(stream_id=stream_id, stream_name=selected[2].name)
        try:
            if r.filesystem == "NTFS":
                _, deleted, attr, bitmap = (
                    selected if stream_id is not None else r.find_file(entry_offset)
                )
                if not deleted:
                    raise ValueError("需要已删除的普通文件基础记录")
                check_ntfs(r, attr, bitmap, report)
            else:
                check_fat(r, find_row(r, entry_offset), report)
        except ValueError as e:
            report["reason"] = str(e)
    return report
