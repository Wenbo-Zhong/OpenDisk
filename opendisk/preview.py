"""Bounded previews of verified directory records in ordinary raw images."""

from concurrent.futures import CancelledError
from . import ntfs
from .streams import prefix
from .image import open_image, read_at
from .catalog import volume_reader
from .allocation import free_runs, find_row


MAX_FILE_OFFSET = 64 << 20


def page_size(size, start, limit):
    if start > size or (start == size and size != 0):
        raise ValueError("文件偏移超界")
    return min(limit, size - start)


CANDIDATE = "Dissect · 候选数据，文件所需簇均标为空闲，无法确认是否已覆盖"


def ntfs_prefix(reader, name, deleted, attr, bitmap, limit, start=0):
    size = attr.size
    want = page_size(size, start, limit)
    if attr.flags:
        raise ValueError("暂不预览压缩、加密或稀疏数据流")
    if attr.resident:
        return (
            name,
            deleted,
            size,
            attr.data()[start : start + want],
            "Dissect · MFT 驻留数据",
            "dissect.ntfs",
        )
    if not size:
        return name, deleted, size, b"", "空文件", "opendisk"
    initialized = attr.header.Form.Nonresident.ValidDataLength
    if not 0 <= initialized <= size <= reader.clusters * reader.cluster:
        raise ValueError("NTFS 数据长度异常")
    if deleted:
        runs = free_runs(reader, attr, bitmap)
    else:
        runs, _ = ntfs.mapping(attr, reader.clusters)
    content = prefix(
        reader.f,
        reader.base,
        reader.clusters,
        reader.cluster,
        runs,
        min(want, max(0, initialized - start)),
        want,
        start=start,
    )
    note = CANDIDATE if deleted else "Dissect · NTFS 非驻留数据"
    return name, deleted, size, content, note, "dissect.util"


def cluster_prefix(reader, row, limit, start=0):
    name, deleted, directory, cluster, size, _ = row[:6]
    if directory:
        raise ValueError("目录不支持内容预览")
    want = page_size(size, start, limit)
    if not size:
        return name, deleted, 0, b"", "空文件", "opendisk"
    if reader.filesystem != "exFAT":
        from .tsk import read_fat

        data = read_fat(reader, row, limit, start=start)
        note = (
            "The Sleuth Kit · FAT 簇链"
            if not deleted
            else "The Sleuth Kit · 仅首簇候选数据，FAT 标为空闲，无法确认是否已覆盖"
        )
        return name, deleted, size, data, note, "pytsk3"
    continuous, valid = row[6:]
    valid = min(want, max(0, valid - start))
    runs = (
        free_runs(reader, row)
        if deleted
        else exfat_runs(reader, cluster, continuous, start + valid if valid else 0)
    )
    content = prefix(
        reader.f,
        reader.data,
        reader.count,
        reader.cluster,
        runs,
        valid,
        want,
        start=start,
    )
    note = "Dissect · 连续簇" if continuous else "Dissect · FAT 簇链"
    return name, deleted, size, content, CANDIDATE if deleted else note, "dissect.util"


def exfat_runs(reader, cluster, continuous, valid, *, complete=False):
    runs = []
    visited = set()
    if continuous and valid:
        if reader.cancel and reader.cancel.is_set():
            raise CancelledError()
        count = (valid + reader.cluster - 1) // reader.cluster
        if not 2 <= cluster < cluster + count <= reader.count + 2 or any(
            cluster <= c < cluster + count for c in reader.seen
        ):
            raise ValueError("数据簇越界、循环或与目录重叠")
        return [(cluster - 2, count)]
    for _ in range(0, valid, reader.cluster):
        if reader.cancel and reader.cancel.is_set():
            raise CancelledError()
        if (
            not 2 <= cluster < reader.count + 2
            or cluster in visited
            or cluster in reader.seen
        ):
            raise ValueError("数据簇越界、循环或与目录重叠")
        visited.add(cluster)
        nxt = int.from_bytes(read_at(reader.f, reader.table + cluster * 4, 4), "little")
        if not (2 <= nxt < reader.count + 2 or nxt == 0xFFFFFFFF):
            raise ValueError("exFAT 簇链异常")
        if runs and sum(runs[-1]) == cluster - 2:
            runs[-1] = (runs[-1][0], runs[-1][1] + 1)
        else:
            if complete and len(runs) >= 65536:
                raise ValueError("文件超过 65536 个数据段上限")
            runs.append((cluster - 2, 1))
        cluster = nxt
    if complete and not continuous and cluster != 0xFFFFFFFF:
        raise ValueError("exFAT 簇链未正常结束")
    return runs


def preview(
    disk,
    entry_offset,
    part=None,
    *,
    length=512,
    file_offset=0,
    stream_id=None,
    cancel=None,
):
    if not disk.path or not 0 <= entry_offset < disk.size or not 1 <= length <= 4096:
        raise ValueError("仅支持镜像内的记录偏移及 1–4096 字节预览")
    if not 0 <= file_offset <= MAX_FILE_OFFSET:
        raise ValueError("文件偏移须为 0–64 MiB")
    if cancel and cancel.is_set():
        raise CancelledError()
    with open_image(disk) as f:
        r = volume_reader(f, disk, part, cancel)
        if r.filesystem == "NTFS":
            selected = r.find_file(entry_offset, stream_id)
            result = ntfs_prefix(r, *selected, length, file_offset)
        else:
            if stream_id is not None:
                raise ValueError("备用数据流仅支持 NTFS 普通文件")
            result = cluster_prefix(r, find_row(r, entry_offset), length, file_offset)
    name, deleted, size, data, note, engine = result
    readable = min(size, r.cluster) if deleted and engine == "pytsk3" else size
    end = file_offset + len(data)
    next_offset = end if end < readable and end <= MAX_FILE_OFFSET else None
    try:
        text = data.decode("utf-8-sig" if file_offset == 0 else "utf-8")
        if not all(c.isprintable() or c in "\r\n\t" for c in text):
            text = None
    except UnicodeDecodeError:
        text = None
    output = {
        "filesystem": r.filesystem,
        "name": name,
        "deleted": deleted,
        "size": size,
        "entry_offset": entry_offset,
        "bytes_read": len(data),
        "file_offset": file_offset,
        "next_offset": next_offset,
        "truncated": len(data) < size,
        "note": note,
        "text": text,
        "engine": engine,
        "hex": data.hex(" ").upper(),
    }
    if stream_id is not None:
        output.update(stream_id=stream_id, stream_name=selected[2].name)
    return output
