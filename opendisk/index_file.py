"""Portable, bounded metadata snapshots. Never open a supplied database or follow its paths."""

from bisect import bisect_right
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
from time import monotonic

from . import catalog, search
from .image import identity, open_image, regular
from .streams import mft_ranges

# Bump the reader revision if directory interpretation or scan budgets change.
FORMAT = "OpenDisk-directory-2"
READER = "0.9.6"
LEGACY = ("OpenDisk-directory-1", "0.9.4")
MAX_FILE = 112 << 20  # 16 MiB of paths even with sixfold JSON escaping, plus fields
MAX_LINE = 26 << 10
DAMAGED = "目录索引损坏、格式错误或未保存完整，请重新扫描"
MISMATCH = "索引与镜像、扇区大小或分区不匹配，请重新扫描"


def _path(path):
    raw = os.fspath(path)
    if os.name == "nt" and (
        raw.replace("/", "\\").startswith(("\\\\", "\\??\\"))
        or os.path.isreserved(raw)
        or ":" in os.path.splitdrive(raw)[1]
    ):
        raise ValueError("索引仅支持本地普通文件")
    return Path(path)


def _fingerprint(f, size, cancel, progress):
    start = monotonic()
    f.seek(0)
    digest = sha256()
    done = 0
    while done < size:
        catalog.checkpoint(cancel)
        if progress and done % (32 << 20) == 0:
            progress("校验镜像 (MiB)", done >> 20)
        chunk = f.read(min(size - done, 1 << 20))
        if not chunk:
            raise ValueError("镜像校验未完成")
        digest.update(chunk)
        done += len(chunk)
    catalog.checkpoint(cancel)
    return digest.hexdigest(), round(monotonic() - start, 6)


def _line(obj):
    return (
        json.dumps(
            obj,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        + b"\n"
    )


def save(scan, disk, part, path, *, cancel=None, progress=None):
    """Publish a new file only after the complete write and final source check."""
    target = _path(path)
    target = target.parent.resolve(strict=True) / target.name
    if os.path.lexists(target):
        raise ValueError("索引目标已存在，请选择新文件，不覆盖原文件")
    tmp = None
    try:
        with scan.lock, open_image(disk) as f:
            scan.verify(f, disk, part)
            scan.check_metadata(f, cancel, progress)
            fingerprint, elapsed = _fingerprint(f, disk.size, cancel, progress)
            if scan.loaded and scan.image_digest != fingerprint:
                raise ValueError("镜像内容指纹不匹配，请重新扫描")
            header = _line(
                dict(
                    format=LEGACY[0] if scan.legacy else FORMAT,
                    reader=LEGACY[1] if scan.legacy else READER,
                    source=scan.source,
                    image_sha256=fingerprint,
                    info=scan.info,
                )
            )
            checksum = sha256(header)
            with tempfile.NamedTemporaryFile(
                dir=target.parent, prefix=".odix-", delete=False
            ) as output:
                tmp = Path(output.name)
                output.write(header)
                for n, row in enumerate(
                    scan.db.execute(
                        f"SELECT {search.BASIC if scan.legacy else search.STORED} FROM files ORDER BY rowid"
                    )
                ):
                    catalog.checkpoint(cancel)
                    if progress and n % 512 == 0:
                        progress("保存索引", n)
                    data = _line(tuple(row))
                    checksum.update(data)
                    output.write(data)
                output.write(_line(checksum.hexdigest()))
                output.flush()
                os.fsync(output.fileno())
        catalog.checkpoint(cancel)
        # A second process creating the destination during the hash must win.
        if os.name == "nt":
            tmp.rename(target)
            tmp = None
        else:
            os.link(tmp, target)
        return elapsed
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _read(stream, checksum):
    data = stream.readline(MAX_LINE + 1)
    if len(data) > MAX_LINE or not data.endswith(b"\n"):
        raise ValueError(DAMAGED)
    try:
        obj = json.loads(data.decode("utf-8"))
        if _line(obj) != data:  # canonical form also rejects duplicate object keys
            raise ValueError()
    except (ValueError, RecursionError, OverflowError):
        raise ValueError(DAMAGED) from None
    checksum.update(data)
    return obj


def _number(n, maximum):
    return type(n) is int and 0 <= n <= maximum


def _check_info(info, reader):
    if not isinstance(info, dict) or set(info) != {
        "records",
        "filesystem",
        "invalid",
        "partial",
        "metadata_bytes",
    }:
        raise ValueError(DAMAGED)
    ntfs = reader.filesystem == "NTFS"
    if not (
        info["filesystem"] == reader.filesystem
        and info["partial"] is getattr(reader, "partial", False)
        and _number(info["records"], catalog.MAX_ROWS)
        and _number(info["invalid"], 1 << 20)
        and _number(info["metadata_bytes"], (128 if ntfs else 32) << 20)
        and (not ntfs or info["metadata_bytes"] == catalog.coverage(reader))
    ):
        raise ValueError(DAMAGED)


def _record_location(reader):
    """Validate coordinates only. File access always resolves the original record again."""
    if reader.filesystem == "NTFS":
        # Map physical offsets back to logical MFT positions, including split runs.
        ranges = sorted(mft_ranges(reader))
        starts = [r[0] for r in ranges]

        def valid(offset):
            i = bisect_right(starts, offset) - 1
            if i < 0:
                return False
            start, end, pos = ranges[i]
            pos += offset - start
            return (
                offset < end
                and 16 * reader.unit <= pos < catalog.coverage(reader)
                and pos % reader.unit == 0
            )

        return valid

    def valid(offset):
        if reader.filesystem == "FAT16":
            start, length = reader.fixed
            if start <= offset < start + length:
                return True
        return reader.data <= offset < reader.data + reader.count * reader.cluster

    return valid


def _rows(stream, digest, count, source, reader, cancel, legacy):
    start = source["volume_offset"]
    end = start + source["volume_size"]
    seen = set()
    valid = _record_location(reader)
    for _ in range(count):
        catalog.checkpoint(cancel)
        row = _read(stream, digest)
        if not isinstance(row, list) or len(row) != (6 if legacy else 10):
            raise ValueError(DAMAGED)
        path, deleted, directory, cluster, size, *metadata, offset = row
        if not (
            isinstance(path, str)
            and path.startswith("/")
            and len(path) <= 4096
            and "\x00" not in path
            and _number(deleted, 1)
            and _number(directory, 1)
            and (
                cluster is None
                if reader.filesystem == "NTFS"
                else _number(cluster, 0xFFFFFFFF)
            )
            and _number(size, 2**63 - 1)
            and _number(offset, end - 32)
            and offset >= start
            and (offset - start) % 32 == 0
            and offset not in seen
            and valid(offset)
        ):
            raise ValueError("目录索引含异常字段或无效记录偏移，请重新扫描")
        seen.add(offset)
        marked = reader.filesystem == "NTFS" and path.startswith(search.ORPHANS + "/")
        if legacy:
            metadata = [*search.UNKNOWN, int(marked)]
        else:
            stamp, zone, origin, unlinked = metadata
            if (
                not _number(unlinked, 1)
                or (unlinked and not marked)
                or not search.valid_time(reader.filesystem, stamp, zone, origin)
            ):
                raise ValueError(DAMAGED)
        yield path, deleted, directory, cluster, size, *metadata, offset
    if stream.read(68) != _line(digest.hexdigest()):
        raise ValueError(DAMAGED)


def load(disk, part, path, *, cancel=None, progress=None):
    """Rebuild a private in-memory table from data only, without traversing directories."""
    db = None
    try:
        catalog.checkpoint(cancel)
        with open_image(disk) as f, regular(_path(path)).open("rb") as stream:
            before = identity(stream)
            if not 0 < before[2] <= MAX_FILE:
                raise ValueError(DAMAGED)
            digest = sha256()
            header = _read(stream, digest)
            if not isinstance(header, dict) or set(header) != {
                "format",
                "reader",
                "source",
                "image_sha256",
                "info",
            }:
                raise ValueError(DAMAGED)
            revision = header["format"], header["reader"]
            legacy = revision == LEGACY
            if not legacy and revision != (FORMAT, READER):
                raise ValueError("目录索引版本不兼容，请重新扫描")
            source = catalog.scope(f, disk, part)
            if _line(header["source"]) != _line(source):
                raise ValueError(MISMATCH)
            reader = catalog.volume_reader(f, disk, part, cancel)
            info = header["info"]
            _check_info(info, reader)
            rows = _rows(
                stream, digest, info["records"], source, reader, cancel, legacy
            )
            db = catalog.build_table(rows, cancel, progress)
            if identity(stream) != before:
                raise ValueError(DAMAGED)
            fingerprint, elapsed = _fingerprint(f, disk.size, cancel, progress)
            if fingerprint != header["image_sha256"]:
                raise ValueError("镜像内容指纹不匹配，请重新扫描")
        catalog.checkpoint(cancel)
        return catalog.Scan(
            db,
            source,
            info,
            image_digest=fingerprint,
            fingerprint_seconds=elapsed,
            legacy=legacy,
        )
    except BaseException:
        if db is not None:
            db.close()
        raise
