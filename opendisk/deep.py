"""Bounded signature search. Checkpoints are positions, never evidence or write authority."""

from concurrent.futures import CancelledError
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import re
import struct

from . import catalog, image, picture, picture_codec as codec, carve_bounds

MAX_BYTES = 64 << 20
DEFAULT_BYTES = 8 << 20
MAX_HITS = 100
MAX_DECODES = 4
PROBE_BYTES = 16 << 20
BLOCK = 65536
SIGNATURE = re.compile(re.escape(codec.JPEG) + b"|" + re.escape(codec.PNG))
GUARD = max(len(codec.PNG), len(codec.JPEG)) - 1
RECORD = struct.Struct("<4sQQQQ32s")
TOKEN_LENGTH = 2 * (RECORD.size + 32)
NOTE = "仅检测指定范围内连续的 JPEG/PNG 候选。原文件名、目录、分配和分片状态未知。完整像素解码不证明原文件已恢复。"
EXPORT_NOTE = (
    "只另存本批无重叠且结构、完整解码均通过的连续候选。不拼接分片，不证明原文件已恢复。"
)
LIMITS = dict(
    read_bytes=MAX_BYTES,
    hits=MAX_HITS,
    probes=PROBE_BYTES,
    decodes=MAX_DECODES,
    markers=carve_bounds.MAX_MARKERS,
    **codec.LIMITS,
)


def source(path, sector=512):
    """Open the CLI source without probing partition tables outside the requested range."""
    raw = image.regular(path)
    with raw.open("rb") as f:
        identity = image.identity(f)
    disk = image.Disk(raw.name, identity[2], "RAW", sector, path=raw, identity=identity)
    disk.selected_path = Path(path).absolute()
    return disk


def _change(f):
    if os.name != "nt":
        return os.fstat(f.fileno()).st_ctime_ns
    # st_ctime on Windows is creation time. FileBasicInfo.ChangeTime tracks
    # same-length edits even if a program restores LastWriteTime.
    import ctypes as c
    from ctypes import wintypes as w
    import msvcrt

    query = c.WinDLL("kernel32", use_last_error=True).GetFileInformationByHandleEx
    query.argtypes = [w.HANDLE, c.c_int, w.LPVOID, w.DWORD]
    info = (c.c_longlong * 5)()
    if (
        not query(msvcrt.get_osfhandle(f.fileno()), 0, c.byref(info), c.sizeof(info))
        or info[3] <= 0
    ):
        raise ValueError("无法核实普通文件变更时间，不能安全续扫")
    return info[3]


def _stamp(f, disk):
    ident = image.identity(f)
    if not ident[1]:
        raise ValueError("无法取得可靠的普通文件身份")
    parts = (os.path.normcase(str(disk.path)), ident, _change(f), disk.sector)
    return sha256(repr(parts).encode("utf-8", "surrogatepass")).digest()


def _pack(start, end, cursor, covered, stamp):
    payload = RECORD.pack(
        b"ODC1", start, end, cursor, covered if covered > cursor else 0, stamp
    )
    return (payload + sha256(payload).digest()).hex()


def _resume(token, start, end, stamp):
    if token is None:
        return start, 0
    error = "检查点无效、损坏或版本不兼容"
    if (
        type(token) is not str
        or len(token) != TOKEN_LENGTH
        or not re.fullmatch("[0-9a-f]+", token)
    ):
        raise ValueError(error)
    raw = bytes.fromhex(token)
    if sha256(raw[:-32]).digest() != raw[-32:]:
        raise ValueError(error)
    version, lo, hi, cursor, covered, source = RECORD.unpack(raw[:-32])
    if (
        version != b"ODC1"
        or not lo <= cursor < hi
        or (covered and not cursor < covered <= min(hi, cursor + codec.MAX_INPUT))
    ):
        raise ValueError(error)
    if source != stamp or (lo, hi) != (start, end):
        raise ValueError("检查点与镜像身份、变更时间、扇区或范围不符，请重新扫描")
    return cursor, covered


def validate(disk, start, end, max_bytes, limit):
    if (
        not disk.path
        or isinstance(disk, image.CandidateDisk)
        or disk.identity is None
        or disk.number is not None
        or disk.sector not in (512, 4096)
    ):
        raise ValueError("深度扫描只接受普通原始镜像")
    if any(type(n) is not int for n in (start, end, max_bytes, limit)):
        raise ValueError("范围、预算和条数须为整数")
    if not 0 <= start < end <= disk.size:
        raise ValueError("需要明确的字节范围，0 ≤ 起点 < 排他终点 ≤ 镜像大小")
    if not 512 <= max_bytes <= MAX_BYTES or not 1 <= limit <= MAX_HITS:
        raise ValueError("每批读取 512 B–64 MiB，最多 1–100 条")


class _Window:
    """Forward-only, byte-accounted reads. No extra file reads during probing."""

    def __init__(self, f, base, stop, cancel, progress):
        self.f, self.base, self.stop = f, base, stop
        self.cancel, self.progress = cancel, progress
        self.data = bytearray()

    def fill(self, until):
        goal = min(until, self.stop) - self.base
        while len(self.data) < goal:
            catalog.checkpoint(self.cancel)
            n = min(BLOCK, goal - len(self.data))
            self.data.extend(image.read_at(self.f, self.base + len(self.data), n))
            if self.progress:
                self.progress(len(self.data), self.stop - self.base)
            catalog.checkpoint(self.cancel)


def _candidate(data, offset, kind, covered, more, cancel):
    row = dict(
        offset=offset,
        format=kind,
        signature=True,
        structure="unknown",
        decode="not_checked",
        status="signature",
        size=None,
        end=None,
        width=None,
        height=None,
        overlap=offset < covered,
        exportable=False,
        sha256=None,
        reason=None,
        message=None,
    )
    try:
        size = carve_bounds.length(data[: codec.MAX_INPUT], kind, cancel)
    except carve_bounds.Short:
        if len(data) >= codec.MAX_INPUT and (more or len(data) > codec.MAX_INPUT):
            row.update(
                status="unknown",
                reason="input_budget",
                message="4 MiB 内未核实连续边界",
            )
        elif more:
            raise
        else:
            row.update(
                status="partial",
                structure="incomplete",
                reason="range_end",
                message="范围内结构不完整，可能截断或分片",
            )
    except carve_bounds.Unsupported as exc:
        row.update(status="unknown", reason="unsupported", message=str(exc))
    except ValueError as exc:
        row.update(structure="failed", reason="invalid_structure", message=str(exc))
    else:
        # A nested signature can start in this candidate's final seven bytes.
        if more and len(data) < size + GUARD:
            raise carve_bounds.Short
        nested = SIGNATURE.search(data, 1, size + GUARD)
        row.update(
            size=size,
            end=offset + size,
            structure="passed",
            status="structure",
            overlap=row["overlap"] or bool(nested and nested.start() < size),
        )
        payload = bytes(data[:size])
        result = picture.decode_candidate(payload, cancel)
        row.update(
            decode=result["status"],
            reason=result["reason"],
            message=result["message"],
            width=result.get("width"),
            height=result.get("height"),
        )
        if row["decode"] == "decoded":
            row.update(
                status="decoded",
                sha256=sha256(payload).hexdigest(),
                exportable=not row["overlap"],
            )
        elif row["decode"] == "decode_failed":
            row["status"] = "decode_failed"
    if row["overlap"]:
        row["message"] += "。候选区间与其他签名重叠，禁止另存"
    return row


@dataclass(frozen=True)
class Span:
    offset: int
    size: int
    kind: str
    digest: str

    @property
    def name(self):
        return f"candidate_{self.offset:016x}." + (
            "jpg" if self.kind == "JPEG" else "png"
        )


@dataclass
class Batch:
    report: dict
    stamp: bytes
    spans: dict[int, Span]

    @contextmanager
    def mapping(self, disk, offset):
        # Only a freshly verified, internal result can supply export boundaries.
        # Never use offsets, sizes or names taken from a checkpoint or UI row.
        span = self.spans.get(offset)
        if span is None:
            raise ValueError("仅能另存本批无重叠且完整解码通过的候选")
        with image.open_image(disk) as f:
            if _stamp(f, disk) != self.stamp:
                raise ValueError("扫描后源镜像发生变化")
            meta = dict(
                name=span.name,
                size=span.size,
                valid_bytes=span.size,
                partial=False,
                filesystem="RAW",
                deleted=None,
                allocation={"status": "unknown"},
                entry_offset=offset,
                expected_sha256=span.digest,
                source=self.stamp.hex(),
                search_range=(self.report["start"], self.report["end"]),
            )
            yield f, meta, [("data", 0, span.size, offset, None)]
            if _stamp(f, disk) != self.stamp:
                raise ValueError("核对期间源镜像发生变化")


def scan(
    disk,
    start,
    end,
    *,
    max_bytes=DEFAULT_BYTES,
    limit=25,
    checkpoint=None,
    cancel=None,
    progress=None,
):
    validate(disk, start, end, max_bytes, limit)
    rows = []
    spans = {}
    probes = decodes = 0
    stop_reason = None
    pending = None
    with image.open_image(disk) as f:
        stamp = _stamp(f, disk)
        cursor, covered = _resume(checkpoint, start, end, stamp)
        base = cursor
        stop = min(base + max_bytes, end)
        window = _Window(f, base, stop, cancel, progress)
        # Only commit starts with sufficient lookahead for both signatures.
        boundary = stop if stop == end else stop - GUARD
        try:
            if progress:
                progress(0, stop - base)
            while cursor < boundary:
                catalog.checkpoint(cancel)
                if len(rows) >= limit:
                    stop_reason = "hit_limit"
                    break
                if decodes >= MAX_DECODES:
                    stop_reason = "decode_limit"
                    break
                until = min(boundary, cursor + BLOCK)
                window.fill(until + GUARD)
                match = SIGNATURE.search(
                    window.data, cursor - base, until - base + GUARD
                )
                if match is None or match.start() + base >= until:
                    cursor = until
                    continue
                cursor = base + match.start()
                kind = codec.identify(match.group())
                finish = min(stop, cursor + codec.MAX_INPUT + GUARD)
                if probes + finish - cursor > PROBE_BYTES:
                    stop_reason = "probe_budget"
                    break
                window.fill(finish)
                data = window.data[cursor - base : finish - base]
                probes += len(data)
                try:
                    row = _candidate(data, cursor, kind, covered, finish < end, cancel)
                except carve_bounds.Short:
                    pending = dict(
                        offset=cursor,
                        format=kind,
                        signature=True,
                        structure="unknown",
                        decode="not_checked",
                        reason="byte_budget",
                    )
                    stop_reason = "increase_budget" if cursor == base else "byte_budget"
                    break
                catalog.checkpoint(cancel)
                if row["end"] is not None:
                    covered = max(covered, row["end"])
                    decodes += 1
                if row["exportable"]:
                    spans[cursor] = Span(cursor, row["size"], kind, row["sha256"])
                rows.append(row)
                cursor += 1
            if cursor < end and not stop_reason:
                stop_reason = "byte_budget"
        except (CancelledError, KeyboardInterrupt):
            stop_reason = "cancelled"
        if _stamp(f, disk) != stamp:
            raise ValueError("源镜像已变化，丢弃本批结果")
    token = None if cursor == end else _pack(start, end, cursor, covered, stamp)
    report = dict(
        start=start,
        end=end,
        batch_start=base,
        next_offset=cursor if token else None,
        checkpoint=token,
        complete=token is None,
        cancelled=stop_reason == "cancelled",
        stop_reason=stop_reason,
        bytes_read=len(window.data),
        max_bytes=max_bytes,
        limit=limit,
        probe_bytes=probes,
        decode_attempts=decodes,
        matched=len(rows),
        candidates=rows,
        pending=pending,
        limits=LIMITS.copy(),
        note=NOTE,
    )
    return Batch(report, stamp, spans)
