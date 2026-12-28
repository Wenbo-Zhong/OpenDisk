"""Verified GPT snapshots for the same local RAW file. Never accept write offsets."""

from concurrent.futures import CancelledError
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import struct
from uuid import UUID
import zlib

from . import compare, export_target as target, gpt_repair as repair, image

MAGIC = b"ODGPT1\r\n"
PREFIX = struct.Struct("<8sIQ32s32s")
TABLE = repair.TABLE
SIDES = ("primary", "backup")
FIELDS = (
    ("signature", 0, 8), ("revision", 8, 12), ("header_size", 12, 16),
    ("header_crc", 16, 20), ("reserved", 20, 24), ("current_lba", 24, 32),
    ("other_lba", 32, 40), ("first_usable_lba", 40, 48),
    ("last_usable_lba", 48, 56), ("disk_guid", 56, 72), ("array_lba", 72, 80),
    ("entry_count", 80, 84), ("entry_size", 84, 88), ("array_crc", 88, 92),
    ("padding", 92, None),
)
ENTRY = (
    ("type_guid", 0, 16), ("partition_guid", 16, 32), ("first_lba", 32, 40),
    ("last_lba", 40, 48), ("attributes", 48, 56), ("name", 56, 128),
)


def _check_source(disk):
    if not compare.eligible(disk) or not disk.identity[1] or disk.size != disk.identity[2]:
        raise ValueError("只支持身份可核对的普通 RAW 镜像，不支持设备、容器或候选卷")
    _geometry(disk.sector, disk.size)


def _geometry(n, size):
    if n not in (512, 4096) or size % n or not 4 * n + 2 * TABLE <= size < 2**63:
        raise ValueError("镜像扇区大小、长度或对齐不符合标准 GPT 快照要求")


def _binding(disk):
    dev, ino = disk.identity[:2]
    return sha256(f"{dev}:{ino}".encode("ascii")).digest()


@dataclass(frozen=True)
class Layout:
    sector: int
    size: int
    mbr: bytes
    primary: bytes
    backup: bytes

    @property
    def raw(self):
        return self.mbr + self.primary + self.backup

    def regions(self):
        n = self.sector
        return {
            "mbr": (0, self.mbr),
            "primary_header": (n, self.primary[:n]),
            "primary_array": (2 * n, self.primary[n:]),
            "backup_array": (self.size - n - TABLE, self.backup[:TABLE]),
            "backup_header": (self.size - n, self.backup[TABLE:]),
        }

    def require_healthy(self):
        if not repair._protective(self.mbr, self.size // self.sector):
            raise ValueError("保护 MBR 不完整或存在混合分区，不能用作健康快照")
        plan = repair._assess(self.sector, self.size, self.mbr, self.primary, self.backup)
        if plan.status != "healthy":
            raise ValueError("快照要求两份标准 GPT 完整有效且一致。" + plan.reason)


def _read(stream, disk):
    n, size = disk.sector, disk.size
    return Layout(
        n, size, image.read_at(stream, 0, n), image.read_at(stream, n, n + TABLE),
        image.read_at(stream, size - n - TABLE, n + TABLE),
    )


@dataclass(frozen=True)
class Snapshot:
    layout: Layout
    binding: bytes
    payload: bytes

    def encode(self):
        layout = self.layout
        data = PREFIX.pack(
            MAGIC, layout.sector, layout.size, self.binding, self.payload
        ) + layout.raw
        return data + sha256(data).digest()

    @classmethod
    def decode(cls, data):
        if len(data) < PREFIX.size:
            raise ValueError("快照不完整")
        magic, n, size, binding, payload = PREFIX.unpack_from(data)
        if magic != MAGIC:
            raise ValueError("不是支持的 ODGPT1 快照，故障备份 .bak 不能直接还原")
        _geometry(n, size)
        if len(data) != PREFIX.size + 3 * n + 2 * TABLE + 32:
            raise ValueError("快照长度不符")
        if sha256(data[:-32]).digest() != data[-32:]:
            raise ValueError("快照 SHA-256 校验失败")
        raw = data[PREFIX.size:-32]
        split = 2 * n + TABLE
        layout = Layout(n, size, raw[:n], raw[n:split], raw[split:])
        layout.require_healthy()
        return cls(layout, binding, payload)


@contextmanager
def _locked_snapshot(path):
    with target.pinned_image(path) as path, target.locked_file(path, "rb") as stream:
        identity = image.identity(stream)
        if identity[2] not in (PREFIX.size + 3 * n + 2 * TABLE + 32 for n in (512, 4096)):
            raise ValueError("快照长度不符，请选择完整的 .odgpt 文件")
        snap = Snapshot.decode(image.read_at(stream, 0, identity[2]))
        yield snap, path, identity


def _match(disk, snap):
    _check_source(disk)
    if (disk.sector, disk.size) != (snap.layout.sector, snap.layout.size):
        raise ValueError("快照与当前镜像容量或逻辑扇区大小不同，请核对 512 / 4096 B 设置")
    if snap.binding != _binding(disk):
        raise ValueError("快照与当前文件身份不匹配，不能用于其他镜像或副本")


def authorize(disk, path):
    """Host startup only. Bind the validated immutable contents, never an agent path."""
    with _locked_snapshot(path) as (snap, _, _):
        _match(disk, snap)
        return snap


def _checkpoint(cancel):
    if cancel is not None and cancel.is_set():
        raise CancelledError()


def _payload(stream, disk, cancel, progress, *, exclude=(), zero=False):
    """Hash gaps and all data between the GPT windows except verified metadata."""
    start = 2 * disk.sector + TABLE
    end = disk.size - disk.sector - TABLE
    length = end - start - sum(b-a for a, b in exclude)
    digest = sha256()
    done = 0
    zeros = bytes(1 << 20) if zero else None
    for stop, after in (*exclude, (end, end)):
        if not start <= stop <= after <= end:
            raise ValueError("元数据范围超出可用区域或互相重叠")
        while start < stop:
            _checkpoint(cancel)
            block = image.read_at(stream, start, min(1 << 20, stop - start))
            if zero and block != zeros[:len(block)]:
                return None
            digest.update(block)
            start += len(block)
            done += len(block)
            if progress:
                progress(done, length)
        start = after
    _checkpoint(cancel)
    return digest.digest()


@contextmanager
def _publish(path, key, data):
    target.recheck(path.parent, key)
    with target.stage(path.parent, readable=True) as output:
        output.write(data)
        output.flush()
        output.verify(data)
        target.recheck(path.parent, key)
        output.publish(path)
        output.flush()
        yield


def _guid(header):
    return str(UUID(bytes_le=header[56:72]))


def _info(layout):
    return dict(
        sector=layout.sector, size=layout.size, disk_guid=_guid(layout.primary),
        metadata_bytes=len(layout.raw),
        partitions=sum(
            any(layout.primary[i:i + 16])
            for i in range(layout.sector, len(layout.primary), 128)
        ),
    )


def backup(disk, destination=None, *, cancel=None, progress=None):
    """Without an output path, check eligibility only. Save never replaces files."""
    _check_source(disk)
    with repair._local(disk, "rb") as (_, stream):
        layout = _read(stream, disk)
        layout.require_healthy()
        report = _info(layout)
        if destination is None:
            return dict(report, status="healthy")
        with target.pinned_location(destination) as (output, key):
            if output.suffix.casefold() != ".odgpt":
                raise ValueError("请使用 .odgpt 扩展名")
            if output.exists(follow_symlinks=False):
                raise ValueError("快照目标已存在，未覆盖")
            payload = _payload(stream, disk, cancel, progress)
            snap = Snapshot(layout, _binding(disk), payload)
            data = snap.encode()
            if _read(stream, disk) != layout or image.identity(stream) != disk.identity:
                raise ValueError("创建快照期间镜像已变化")
            _checkpoint(cancel)
            with _publish(output, key, data):
                return dict(
                    report, status="saved", snapshot_path=str(output),
                    snapshot_sha256=sha256(data).hexdigest(), snapshot_bytes=len(data),
                )


def _changed_fields(a, b, fields):
    return [name for name, start, end in fields if a[start:end] != b[start:end]]


def _entry_values(entry):
    if not any(entry[:16]):
        return None
    start, end = struct.unpack_from("<QQ", entry, 32)
    return dict(
        type_guid=str(UUID(bytes_le=entry[:16])),
        partition_guid=str(UUID(bytes_le=entry[16:32])),
        first_lba=start, last_lba=end,
    )


def _changes(current, expected):
    before, saved = current.regions(), expected.regions()
    regions, entries = [], []
    for name, (offset, data) in before.items():
        original = saved[name][1]
        count = sum(a != b for a, b in zip(data, original))
        item = dict(region=name, offset=offset, length=len(data), changed_bytes=count)
        if name.endswith("_header"):
            item["fields"] = _changed_fields(data, original, FIELDS)
        if count and name.endswith("_array"):
            for i in range(0, TABLE, 128):
                a, b = data[i:i + 128], original[i:i + 128]
                if a != b:
                    entries.append(dict(
                        side=name.split("_")[0], slot=i // 128 + 1, offset=offset + i,
                        fields=_changed_fields(a, b, ENTRY),
                        current=_entry_values(a), saved=_entry_values(b),
                    ))
        regions.append(item)
    return regions, entries


def _status(current, expected):
    if current.mbr != expected.mbr:
        return "blocked", "保护 MBR 或首扇区与快照不同，禁止覆盖"
    if current == expected:
        return "unchanged", "两份 GPT 和保护 MBR 均与快照一致，无需还原"
    # Only restore lost or corrupted copies. A valid but different table is
    # evidence of a layout change, even if the other copy agrees with the backup.
    old, saved = current.regions(), expected.regions()
    for side in SIDES:
        header = old[side + "_header"][1]
        table = old[side + "_array"][1]
        ref = saved[side + "_header"][1]
        if any(header) and (header[8:16] != ref[8:16] or header[20:] != ref[20:]):
            return "blocked", "当前表头的 GUID、边界、规格或分区项校验值与快照冲突"
        if table != saved[side + "_array"][1] and (
            (not any(header) and any(table))
            or zlib.crc32(table) == struct.unpack_from("<I", ref, 88)[0]
        ):
            return "blocked", "分区项与快照冲突或缺少可核对的表头"
    return "compatible", "固定范围符合还原条件，仍需本机核对其余内容"


def _copy_status(layout, side):
    n = layout.sector
    blocks = layout.size // n
    primary = side == "primary"
    index = 1 if primary else blocks - 1
    regions = layout.regions()
    header = regions[side + "_header"][1]
    offset, table = regions[side + "_array"]
    state = dict(
        disk_guid=_guid(header), signature=None, header_crc=None, array_crc=None,
        layout_valid=False, error=None,
    )

    def entries(lba, size):
        if lba * n != offset or size != TABLE:
            raise ValueError("分区项数组不在标准位置")
        return table

    try:
        image.parse_gpt_copy(header, blocks, index, entries, state)
        if not repair._standard(header, table, blocks):
            raise ValueError("副本不符合标准 GPT 快照要求")
        state["layout_valid"] = True
    except ValueError as exc:
        state["error"] = str(exc)
    return state


def _report(current, snap, skip=0, limit=256):
    regions, entries = _changes(current, snap.layout)
    status, reason = _status(current, snap.layout)
    page = entries[skip:skip + limit]
    return dict(
        _info(snap.layout), status=status, reason=reason,
        current_copies={side: _copy_status(current, side) for side in SIDES},
        snapshot_sha256=sha256(snap.encode()).hexdigest(),
        regions=regions, entries=page, total_entries=len(entries),
        next_skip=skip + len(page) if skip + len(page) < len(entries) else None,
        payload_verified=None,
        requires_digest=all(
            getattr(current, side) != getattr(snap.layout, side) for side in SIDES
        ),
    )


def diagnose(disk, snap, *, skip=0, limit=50):
    """MCP never reads the payload or returns host paths or write credentials."""
    _match(disk, snap)
    if type(skip) is not int or not 0 <= skip <= 256 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("差异分页参数超出范围")
    with image.open_image(disk, buffering=0) as stream:
        return _report(_read(stream, disk), snap, skip, limit)


def _writes(current, expected):
    before, saved = current.regions(), expected.regions()
    # Restore the backup copy first. For each side publish its header last.
    for side in ("backup", "primary"):
        for region in (side + "_array", side + "_header"):
            offset, old = before[region]
            new = saved[region][1]
            if old != new:
                yield region, offset, old, new


def _review(stream, disk, source, snap, path, identity, cancel, progress, expected_sha256):
    _match(disk, snap)
    current = _read(stream, disk)
    report = _report(current, snap)
    report.update(snapshot_path=str(path), writes=[], write_bytes=0)
    if expected_sha256 and expected_sha256.lower() != report["snapshot_sha256"]:
        report.update(status="blocked", reason="快照与备份时另存的 SHA-256 不同")
        return current, report
    if report["status"] != "compatible":
        return current, report
    if report["requires_digest"] and not expected_sha256:
        report.update(
            status="blocked",
            reason="没有完整副本可交叉核对，请提供备份时独立保存的 SHA-256 后重新预检",
        )
        return current, report
    payload = _payload(stream, disk, cancel, progress)
    if payload != snap.payload:
        report.update(status="blocked", reason="分区表之外的内容已变化，拒绝还原", payload_verified=False)
        return current, report
    if image.identity(stream) != disk.identity or _read(stream, disk) != current:
        raise ValueError("核对期间镜像已变化，请重新预检")
    writes = [
        dict(region=name, offset=offset, length=len(new))
        for name, offset, _, new in _writes(current, snap.layout)
    ]
    binding = json.dumps(
        ["restore-gpt-v1", str(source), disk.identity, str(path), identity, writes],
        sort_keys=True, separators=(",", ":"),
    ).encode()
    token = sha256(binding + current.raw + snap.encode()).hexdigest()
    undo = source.with_name(f"{source.name}.gpt-before-{token[:12]}.bak")
    if undo.exists(follow_symlinks=False):
        raise ValueError("还原前备份已存在，未覆盖，请核对备份后重新预检")
    report.update(
        status="ready", reason="身份、保护 MBR 和其余内容均已核对，等待确认",
        payload_verified=True, writes=writes, write_bytes=sum(x["length"] for x in writes),
        confirmation=token, backup_path=str(undo),
    )
    return current, report


def preflight(disk, snapshot, *, expected_sha256=None, cancel=None, progress=None):
    _check_source(disk)
    with repair._local(disk, "rb") as (source, stream):
        with _locked_snapshot(snapshot) as (snap, path, identity):
            return _review(
                stream, disk, source, snap, path, identity, cancel, progress, expected_sha256
            )[1]


def _apply(stream, disk, current, expected, *, action="还原", journal=None, verify_extra=None):
    _apply_changes(stream, disk, current, expected, _writes(current, expected),
                   action=action, journal=journal, verify_extra=verify_extra)


def _apply_changes(stream, disk, current, expected, changes, *, action, verify_extra=None,
                   journal=None, restore_blank=False, rollback_message="已回滚并逐字节核对"):
    """One rollback boundary for GPT and optional additional, pre-backed-up ranges.

    The original bytes can be supplied lazily from the locked backup so that
    multiple filesystem prefixes need not all fit in memory.
    """
    if _read(stream, disk) != current:
        raise ValueError(f"写入前 GPT 已变化，未执行{action}")
    attempted = []
    try:
        for _, offset, old, new in changes:
            if journal is not None:
                journal.intent(offset, new)
            attempted.append((offset, old))
            repair._write(stream, offset, new)
        if _read(stream, disk) != expected:
            raise OSError("回读结果与预期 GPT 布局不符")
        if restore_blank:
            if any(expected.raw) or verify_extra is None:
                raise OSError("初始化前应为全零镜像")
        elif repair._plan(stream, disk.sector, disk.size).status != "healthy":
            raise OSError("回读结果与预期 GPT 布局不符")
        if verify_extra:
            verify_extra(restored=False)
        if journal is not None:
            journal.verified()
    except BaseException as exc:
        failures = []
        for offset, old in reversed(attempted):
            try:
                data = old() if callable(old) else old
                if journal is not None:
                    try:
                        journal.intent(offset, data)
                    except BaseException as failure:
                        # Never let a log-device failure prevent best-effort rollback.
                        failures.append(str(failure))
                repair._write(stream, offset, data)
            except BaseException as failure:
                failures.append(str(failure))
        try:
            if _read(stream, disk) != current:
                failures.append("与写入前的原始字节不一致")
            if verify_extra:
                verify_extra(restored=True)
            if journal is not None and not failures:
                journal.rolled_back()
        except BaseException as failure:
            failures.append(str(failure))
        if failures:
            raise OSError(f"无法确认已回滚，停止操作并保留备份。{failures[0]}") from exc
        raise OSError(f"{action}失败，{rollback_message}。{exc}") from exc


def execute(disk, snapshot, confirmation, *, expected_sha256=None, progress=None,
            cancel=None, committing=None):
    _check_source(disk)
    if not isinstance(confirmation, str) or not confirmation:
        raise ValueError("须先预检并提供还原确认码")
    with (
        target.pinned_location(getattr(disk, "selected_path", disk.path)) as (_, key),
        repair._local(disk, "r+b") as (source, stream),
    ):
        with _locked_snapshot(snapshot) as (snap, path, identity):
            current, plan = _review(
                stream, disk, source, snap, path, identity, cancel, progress, expected_sha256
            )
            if plan.pop("confirmation", None) != confirmation:
                raise ValueError("还原确认码无效或计划已变化，请重新预检")
            undo = Path(plan["backup_path"])
            if committing:
                committing()
            _checkpoint(cancel)
            try:
                with _publish(undo, key, current.raw):
                    _apply(stream, disk, current, snap.layout)
            except (OSError, ValueError) as exc:
                raise OSError(f"{exc} 请核实备份 {undo}") from exc
            return dict(plan, status="restored", reason="已还原并验证两份 GPT 与快照完全一致")
