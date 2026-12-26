"""Map file bytes to RAW image bytes without exporting payload or trusting saved extents."""

from bisect import bisect_right
from contextlib import contextmanager

from . import allocation, catalog, ntfs
from .image import open_image
from .preview import exfat_runs
from .streams import mft_ranges

MAX_RUNS = 65536
NOTE = (
    "仅描述镜像采集时的映射与分配状态。空闲不代表原内容仍在，文件可能已被覆盖或清零。"
)


def _allocation(status="unknown", reason="无法确认簇分配状态", count=0):
    return dict(
        status=status,
        reason=reason,
        total_clusters=count,
        checked_clusters=0,
        allocated_clusters=0,
        free_clusters=0,
    )


def _merge(runs, need, capacity):
    """Trim preallocation and count only physically adjacent runs in file order."""
    merged = []
    for start, count in runs:
        if not need:
            break
        if not 0 <= start < start + count <= capacity:
            raise ValueError("文件数据段超出卷范围")
        take = min(count, need)
        if merged and sum(merged[-1]) == start:
            merged[-1] = (merged[-1][0], merged[-1][1] + take)
        else:
            merged.append((start, take))
        need -= take
    if need or len(merged) > MAX_RUNS:
        raise ValueError("文件数据段不完整或超过 65536 段上限")
    ordered = sorted(merged)
    if any(a + n > b for (a, n), (b, _) in zip(ordered, ordered[1:])):
        raise ValueError("文件数据段重叠")
    return merged


def _resident(reader, entry, attr):
    """Translate through the MFT's own runlist and USA replacements.

    Dissect applies the update sequence before it returns an attribute. The
    original final two bytes of each 512-byte unit live in the fixup array.
    """
    ranges = list(mft_ranges(reader))
    starts = [logical for _, _, logical in ranges]
    record = next(
        logical + entry - start
        for start, end, logical in ranges
        if start <= entry < end
    )
    attr.fh.seek(0)
    header = ntfs.c_ntfs._FILE_RECORD_SEGMENT_HEADER(attr.fh)
    usa = header.MultiSectorHeader.UpdateSequenceArrayOffset
    first = attr.offset + attr.header.Form.Resident.ValueOffset
    segments = []
    pos = 0
    while pos < attr.size:
        rel = first + pos
        sector, within = divmod(rel, 512)
        fixup = within >= 510
        physical_in_record = usa + (sector + 1) * 2 + within - 510 if fixup else rel
        logical = record + physical_in_record
        start, end, base = ranges[bisect_right(starts, logical) - 1]
        address = start + logical - base
        n = min(attr.size - pos, (512 if fixup else 510) - within, end - address)
        if (
            n <= 0
            or not 0 <= physical_in_record < physical_in_record + n <= reader.unit
        ):
            raise ValueError("驻留数据超出 MFT 记录范围")
        segments.append(("fixup" if fixup else "resident", pos, n, address, "resident"))
        pos += n
    return segments


def _external(reader, size, deleted, attr, bitmap, row):
    count = (size + reader.cluster - 1) // reader.cluster
    is_ntfs = reader.filesystem == "NTFS"
    is_exfat = reader.filesystem == "exFAT"
    report = _allocation(count=count)
    if not (is_ntfs or is_exfat) and deleted:
        # Deleted FAT chains are not reliable, including TSK's inferred runs.
        allocation.check_fat(reader, row, report)
        n = min(reader.cluster, size)
        address = reader.data + (row[3] - 2) * reader.cluster
        state = "allocated" if report["allocated_clusters"] else "free"
        segments = [("data", 0, n, address, state)]
        if n < size:
            segments.append(("unknown", n, size - n, None, "unknown"))
        return segments, report, None if n < size else 1, n if n == size else None
    if count > allocation.MAX_CLUSTERS:
        raise ValueError("文件超过 1048576 簇检查上限")
    if is_ntfs:
        base, capacity = reader.base, reader.clusters
        valid = attr.header.Form.Nonresident.ValidDataLength
        if not 0 <= valid <= size <= capacity * reader.cluster:
            raise ValueError("NTFS 数据长度异常")
        runs, _ = ntfs.mapping(attr, capacity)
        # User file attributes must not point into $MFT.
        occupied = sorted(reader.runs)
        starts = [start for start, _ in occupied]
        for start, n in runs:
            i = bisect_right(starts, start + n - 1) - 1
            if i >= 0 and sum(occupied[i]) > start:
                raise ValueError("数据段与 MFT 重叠")
    else:
        base, capacity = reader.data, reader.count
        if is_exfat:
            valid = row[7]
            if deleted:
                if not row[6] and count > 1:
                    report["reason"] = "已删除的非连续 exFAT 文件缺少可信原簇链"
                    return [("unknown", 0, size, None, "unknown")], report, None, valid
                runs = allocation.deleted_exfat_runs(reader, row, count)
            else:
                runs = exfat_runs(reader, row[3], row[6], size, complete=True)
        else:
            from .tsk import fat_runs

            valid = size
            runs = fat_runs(reader, row)
    runs = _merge(runs, count, capacity)
    if is_ntfs or is_exfat:
        try:
            states = allocation.verify_runs(
                reader,
                report,
                runs,
                bitmap,
                deleted=deleted,
                visible_clusters=(valid + reader.cluster - 1) // reader.cluster,
            )
        except ValueError as exc:
            report["reason"] = str(exc)
            states = ["unknown"] * len(runs)
    else:
        report.update(
            status="allocated",
            reason="TSK 数据段与活动 FAT 表一致",
            checked_clusters=count,
            allocated_clusters=count,
        )
        states = ["allocated"] * len(runs)
    segments = []
    pos = 0
    for (start, n), state in zip(runs, states, strict=True):
        length = min(n * reader.cluster, valid - pos)
        if length <= 0:
            break
        segments.append(("data", pos, length, base + start * reader.cluster, state))
        pos += length
    if valid < size:
        segments.append(("logical_zero", valid, size - valid, None, "not_applicable"))
    return segments, report, len(runs), valid


def _location(pos, address, sector):
    return dict(
        file_offset=pos,
        image_offset=address,
        lba=address // sector if address is not None else None,
        within_sector=address % sector if address is not None else None,
        can_jump=address is not None,
    )


def blocked_candidate(result):
    # A later conflict disqualifies every deleted-file candidate, even on page 1.
    status = result["allocation"]["status"]
    return (
        result["deleted"] and status not in ("resident", "free", "partial")
    ) or status == "conflict"


def _page(result, segments, file_offset, skip, limit):
    blocked = blocked_candidate(result)
    sector = result["sector_size"]
    location = None
    if file_offset is not None and segments:
        skip = bisect_right([s[1] for s in segments], file_offset) - 1
        kind, pos, _, address, _ = segments[skip]
        physical = (
            address + file_offset - pos if not blocked and address is not None else None
        )
        location = dict(
            index=skip, kind=kind, **_location(file_offset, physical, sector)
        )
    items = []
    for i, (kind, pos, length, address, state) in enumerate(
        segments[skip : skip + limit], skip
    ):
        if blocked:
            address = None
        items.append(
            dict(
                index=i,
                kind=kind,
                length=length,
                allocation=state,
                **_location(pos, address, sector),
            )
        )
    result.update(
        extents=items,
        jumpable_bytes=sum(
            n for _, _, n, a, _ in segments if a is not None and not blocked
        ),
        logical_zero_bytes=sum(n for k, _, n, _, _ in segments if k == "logical_zero"),
        matched=len(segments),
        location=location,
        next_skip=skip + limit if skip + limit < len(segments) else None,
    )
    return result


class MappingError(ValueError):
    """The selected file has no trustworthy physical mapping."""


class UnsupportedStream(ValueError):
    pass


@contextmanager
def mapped_file(
    disk,
    entry_offset,
    part=None,
    *,
    stream_id=None,
    file_offset=None,
    skip=0,
    limit=25,
    scan=None,
    cancel=None,
    ordinary_only=False,
):
    """Resolve the selected entry from the same read-only handle used for allocation checks."""
    if not disk.path or not 0 <= entry_offset < disk.size:
        raise ValueError("记录偏移超出普通镜像范围")
    if not 0 <= skip <= MAX_RUNS + 1 or not 1 <= limit <= 100:
        raise ValueError("数据段分页起点超界或每页不在 1–100 范围内")
    if file_offset is not None and skip:
        raise ValueError("按文件偏移定位时请省略分页起点")
    catalog.checkpoint(cancel)
    with open_image(disk) as f:
        if scan is not None:
            with scan.lock:
                scan.verify(f, disk, part)
                indexed = scan.db.execute(
                    "SELECT * FROM files WHERE entry_offset=?", (entry_offset,)
                ).fetchone()
                if not indexed or indexed["directory"]:
                    raise ValueError("索引中未找到此普通文件记录")
        reader = catalog.volume_reader(f, disk, part, cancel)
        attr = bitmap = row = None
        resident = False
        if reader.filesystem == "NTFS":
            reader.ordinary_only = ordinary_only
            name, deleted, attr, bitmap = reader.find_file(entry_offset, stream_id)
            engine = "dissect.ntfs"
            size, resident = attr.size, attr.resident
            if attr.flags or attr.compression_unit:
                raise UnsupportedStream("暂不支持压缩、加密或稀疏数据流")
        else:
            if stream_id is not None:
                raise ValueError("备用数据流仅支持 NTFS 普通文件")
            row = allocation.find_row(reader, entry_offset, complete=True)
            name, deleted, directory, _, size, _ = row[:6]
            if directory:
                raise ValueError("目录不支持文件分布")
            engine = (
                "dissect.fat"
                if reader.filesystem == "exFAT"
                else "FAT"
                if deleted
                else "pytsk3"
            )
        if scan is not None and (
            indexed["path"].rsplit("/", 1)[-1] != name.rsplit("/", 1)[-1]
            or indexed["deleted"] != deleted
            or (stream_id is None and indexed["size"] != size)
            or (row and indexed["first_cluster"] != row[3])
        ):
            raise ValueError("索引记录与镜像中的文件不一致，请重新扫描")
        if file_offset is not None and not 0 <= file_offset < max(1, size):
            raise ValueError("文件偏移超界")
        if not size:
            segments, report, runs, valid, layout = (
                [],
                _allocation("empty", "空文件"),
                0,
                0,
                "empty",
            )
        elif resident:
            try:
                segments = _resident(reader, entry_offset, attr)
            except ValueError as exc:
                raise MappingError(str(exc)) from exc
            report = _allocation("resident", "内容驻留在 MFT 内，没有独立的数据簇")
            runs, valid, layout = 0, size, "resident"
        else:
            try:
                segments, report, runs, valid = _external(
                    reader, size, deleted, attr, bitmap, row
                )
            except ValueError as exc:
                raise MappingError(str(exc)) from exc
            layout = (
                "unknown"
                if runs is None
                else "fragmented"
                if runs > 1
                else "contiguous"
            )
        base, length = catalog.volume_bounds(disk, part)
        if any(
            addr is not None and not base <= addr < addr + n <= base + length
            for _, _, n, addr, _ in segments
        ):
            raise MappingError("物理范围超出所选卷")
        catalog.checkpoint(cancel)
        result = dict(
            filesystem=reader.filesystem,
            name=name,
            part=part,
            entry_offset=entry_offset,
            stream_id=stream_id,
            stream_name=attr.name if stream_id is not None else None,
            deleted=deleted,
            size=size,
            valid_bytes=valid,
            layout=layout,
            physical_runs=runs,
            partial=runs is None,
            allocation=report,
            engine=engine,
            note=NOTE,
            volume_offset=base,
            volume_size=length,
            sector_size=disk.sector,
            cluster_bytes=reader.cluster,
        )
        yield f, result, segments


def file_extents(
    disk,
    entry_offset,
    part=None,
    *,
    stream_id=None,
    file_offset=None,
    skip=0,
    limit=25,
    scan=None,
    cancel=None,
):
    with mapped_file(
        disk,
        entry_offset,
        part,
        stream_id=stream_id,
        file_offset=file_offset,
        skip=skip,
        limit=limit,
        scan=scan,
        cancel=cancel,
    ) as (_, result, segments):
        return _page(result, segments, file_offset, skip, limit)
