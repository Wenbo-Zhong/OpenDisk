"""Shared read-only file index."""

from array import array
from contextlib import closing
from concurrent.futures import CancelledError
from hashlib import sha256
import sqlite3
from threading import RLock
import weakref
from . import search
from .image import CandidateDisk, identity, open_image, read_at


MAX_ROWS = 100000
MAX_PATH_BYTES = 16 << 20


def checkpoint(cancel):
    if cancel and cancel.is_set():
        raise CancelledError()


def checked(records, cancel):
    budget = MAX_PATH_BYTES
    for i, row in enumerate(records):
        if cancel and cancel.is_set():
            raise CancelledError()
        budget -= len(row[0].encode("utf-8"))
        if i >= MAX_ROWS or len(row[0]) > 4096 or budget < 0:
            raise ValueError("目录索引超出本版容量限制")
        yield row


def volume_bounds(disk, part):
    base, length = 0, disk.size
    if isinstance(disk, CandidateDisk):
        if part is not None:
            raise ValueError("候选卷不使用分区序号")
        base, length = disk.volume_start, disk.volume_size
    if part is not None:
        if not 1 <= part <= len(disk.parts):
            raise ValueError("分区序号超出范围")
        p = disk.parts[part - 1]
        base, length = p.offset, p.size
    if length < 512:
        raise ValueError("卷头不完整")
    if base < 0 or base + length > disk.size:
        raise ValueError("分区范围越界")
    return base, length


def volume_reader(f, disk, part, cancel):
    from . import ntfs, exfat, fat

    base, length = volume_bounds(disk, part)
    signature = read_at(f, base + 3, 8)
    module = {b"NTFS    ": ntfs, b"EXFAT   ": exfat}.get(signature, fat)
    return module.Reader(f, base, length, cancel)


def validate_page(skip, limit, minimum):
    if not 0 <= skip <= MAX_ROWS:
        raise ValueError("分页起点超出范围")
    if not 1 <= limit <= 10000 or not 0 <= minimum <= 2**63 - 1:
        raise ValueError("结果上限 1–10000，最小大小须为非负整数")


def scope(f, disk, part):
    base, length = volume_bounds(disk, part)
    return dict(
        identity=list(identity(f)),
        sector=disk.sector,
        part=part,
        volume_offset=base,
        volume_size=length,
    )


def coverage(reader):
    if reader.filesystem == "NTFS":
        return reader.limit - reader.limit % reader.unit
    remaining = reader.budget if reader.filesystem == "exFAT" else reader.remaining
    return (32 << 20) - remaining


def notes(fs, invalid, partial):
    lines = ["仅列元数据，未验证内容是否可恢复。"]
    if fs.startswith("FAT"):
        lines.append("删除记录的短文件名首字节未知，用 ? 标记。")
    if fs == "NTFS":
        lines.append("每条 MFT 记录只列一个名称，父引用无法验证时标为 [未关联]。")
    if invalid:
        lines.append(f"已跳过 {invalid} 条异常记录。")
    if partial:
        lines.append("MFT 仅扫描了部分记录。")
    return " ".join(lines)


class _MetadataReads:
    """Remember only read coordinates and a digest, never the bytes or an open handle."""

    def __init__(self, f):
        self.f = f
        self.ranges = array("Q")
        self.digest = sha256()

    def seek(self, *args):
        return self.f.seek(*args)

    def read(self, amount):
        start = self.f.tell()
        data = self.f.read(amount)
        self.ranges.extend((start, len(data)))
        self.digest.update(data)
        return data


class Scan:
    """One immutable, completely committed directory listing. Never a content cache."""

    def __init__(
        self,
        db,
        source,
        info,
        *,
        reads=None,
        image_digest=None,
        fingerprint_seconds=0.0,
        legacy=False,
    ):
        self.db = db
        self.source = source
        self.info = info
        self.reads = reads
        self.image_digest = image_digest
        self.legacy = legacy
        self.loaded = image_digest is not None
        self.fingerprint_seconds = fingerprint_seconds
        # GUI jobs may be dispatched to different worker threads.
        self.lock = RLock()
        self._dispose = weakref.finalize(self, db.close)

    def close(self):
        with self.lock:
            self._dispose()

    def verify(self, f, disk, part):
        if not self._dispose.alive:
            raise ValueError("扫描会话已关闭，请重新扫描")
        if scope(f, disk, part) != self.source:
            raise ValueError("索引与镜像、扇区大小或分区不匹配，请重新扫描")

    def check_metadata(self, f, cancel, progress):
        # Saving can happen much later than scanning. Recheck just the previously
        # read regions without running a second directory traversal.
        if self.reads is None:
            return
        ranges, expected = self.reads
        digest = sha256()
        for i in range(0, len(ranges), 2):
            checkpoint(cancel)
            if progress and i % 1024 == 0:
                progress("复核元数据区段", i // 2)
            digest.update(read_at(f, ranges[i], ranges[i + 1]))
        if expected != digest.digest():
            raise ValueError("扫描后目录元数据已变化，请重新扫描")

    def summary(self):
        return {
            **self.info,
            **{k: v for k, v in self.source.items() if k != "identity"},
            "loaded": self.loaded,
            "fingerprint_seconds": self.fingerprint_seconds,
            "partial_reason": "MFT 扫描范围受限" if self.info["partial"] else None,
        }

    def page(
        self,
        disk,
        part=None,
        *,
        deleted=False,
        contains="",
        minimum=0,
        limit=500,
        skip=0,
        options=search.FileQuery(),
        details=False,
        cancel=None,
    ):
        validate_page(skip, limit, minimum)
        checkpoint(cancel)
        condition, params, order = options.sql(deleted, contains, minimum)
        details = details or options != search.FileQuery()
        columns = search.DETAIL if details else search.BASIC
        with self.lock, open_image(disk) as f:
            self.verify(f, disk, part)
            if cancel:
                self.db.set_progress_handler(cancel.is_set, 1000)
            try:
                if not condition and order == "rowid ASC":
                    # Immutable table, contiguous one-based rowids.
                    count = self.info["records"]
                    rows = self.db.execute(
                        f"SELECT {columns} FROM files WHERE rowid>? ORDER BY rowid LIMIT ?",
                        (skip, limit),
                    )
                else:
                    count = self.db.execute(
                        "SELECT count(*) FROM files" + condition, params
                    ).fetchone()[0]
                    rows = self.db.execute(
                        f"SELECT {columns} FROM files{condition} ORDER BY {order} LIMIT ? OFFSET ?",
                        (*params, limit, skip),
                    )
                files = [dict(r) for r in rows]
            except sqlite3.OperationalError:
                checkpoint(cancel)
                raise
            finally:
                self.db.set_progress_handler(None, 0)
            checkpoint(cancel)
        fs, partial, invalid = (
            self.info[k] for k in ("filesystem", "partial", "invalid")
        )
        note = notes(fs, invalid, partial)
        if details and self.legacy:
            note += " 旧索引未存时间，按未知处理。NTFS 未关联分组按旧路径标记推断。"
        return {
            "filesystem": fs,
            "partial": partial,
            "invalid": invalid,
            "matched": count,
            "truncated": count > skip + limit,
            "next_skip": skip + limit if count > skip + limit else None,
            "note": note,
            "files": files,
        }


def build_table(rows, cancel, progress=None):
    db = sqlite3.connect(":memory:", check_same_thread=False)
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("""CREATE TABLE files(
              path TEXT, deleted INTEGER, directory INTEGER, first_cluster INTEGER,
              size INTEGER, modified TEXT, utc_offset_minutes INTEGER, modified_source TEXT,
              unlinked INTEGER, entry_offset INTEGER, parent TEXT, name TEXT,
              path_key TEXT, name_key TEXT, extension TEXT)""")

        def stream():
            for n, row in enumerate(checked(rows, cancel), 1):
                if progress and n % 512 == 0:
                    progress("建立目录索引", n)
                yield search.indexed(row)

        with db:
            db.executemany(
                "INSERT INTO files VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", stream()
            )
            if cancel:
                db.set_progress_handler(cancel.is_set, 1000)
            try:
                db.execute(
                    "CREATE INDEX children ON files(parent,directory,unlinked,name_key)"
                )
                db.execute("CREATE INDEX offsets ON files(entry_offset)")
            except sqlite3.OperationalError:
                checkpoint(cancel)
                raise
            finally:
                db.set_progress_handler(None, 0)
            checkpoint(cancel)
        db.execute("PRAGMA query_only=ON")
        return db
    except BaseException:
        db.close()
        raise


def scan(disk, part=None, *, cancel=None, progress=None):
    if not disk.path:
        raise ValueError("仅支持普通镜像")
    checkpoint(cancel)
    if progress:
        progress("扫描目录", 0)
    db = None
    try:
        with open_image(disk) as f:
            source = scope(f, disk, part)
            read_log = _MetadataReads(f)
            reader = volume_reader(read_log, disk, part, cancel)
            reader.progress = progress
            reader.include_metadata = True
            db = build_table(reader.records(), cancel, progress)
            info = dict(
                filesystem=reader.filesystem,
                records=db.total_changes,
                metadata_bytes=coverage(reader),
                invalid=getattr(reader, "invalid", 0),
                partial=getattr(reader, "partial", False),
            )
        if progress:
            progress("索引完成", info["records"])
        checkpoint(cancel)
        return Scan(db, source, info, reads=(read_log.ranges, read_log.digest.digest()))
    except BaseException:
        if db is not None:
            db.close()
        raise


def catalog(
    disk,
    part=None,
    *,
    deleted=False,
    contains="",
    minimum=0,
    limit=500,
    skip=0,
    options=search.FileQuery(),
    details=False,
    cancel=None,
):
    """Compatibility API for one-shot callers."""
    validate_page(skip, limit, minimum)
    options.validate_size(minimum)
    with closing(scan(disk, part, cancel=cancel)) as result:
        return result.page(
            disk,
            part,
            deleted=deleted,
            contains=contains,
            minimum=minimum,
            limit=limit,
            skip=skip,
            options=options,
            details=details,
            cancel=cancel,
        )


def list_streams(disk, entry_offset, part=None, *, skip=0, limit=25, cancel=None):
    """Page named $DATA attributes. Never open a name as a path."""
    from . import ntfs

    if not disk.path or not 0 <= entry_offset < disk.size:
        raise ValueError("记录偏移超出镜像")
    if not 0 <= skip <= 65535 or not 1 <= limit <= 100:
        raise ValueError("备用流分页起点应为 0–65535，每页 1–100 条")
    with open_image(disk) as f:
        reader = volume_reader(f, disk, part, cancel)
        if reader.filesystem != "NTFS":
            raise ValueError("备用数据流仅支持 NTFS 普通文件")
        name, deleted, attrs, _ = reader.file_attributes(entry_offset)
        items = []
        matched = invalid = 0
        partial = False
        for attr in attrs:
            if cancel and cancel.is_set():
                raise CancelledError()
            if attr.type == ntfs.ATTRIBUTE_TYPE_CODE.ATTRIBUTE_LIST:
                partial = True
            if not ntfs.is_named_data(attr):
                continue
            if attr.lowest_vcn:
                partial = True
                continue
            try:
                item = ntfs.describe_stream(attr, reader)
            except ValueError:
                invalid += 1
                continue
            if skip <= matched < skip + limit:
                items.append(item)
            matched += 1
    return dict(
        filesystem="NTFS",
        entry_offset=entry_offset,
        name=name,
        deleted=deleted,
        matched=matched,
        streams=items,
        next_skip=skip + limit if matched > skip + limit else None,
        partial=partial or invalid > 0,
        invalid=invalid,
        note="仅列基础记录中的备用流。删除记录的非驻留内容须在预览时重新核对分配位图。",
    )
