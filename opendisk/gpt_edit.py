"""Stage GPT operations in memory, then independently replay a confirmed batch."""

from dataclasses import dataclass
from hashlib import sha256
import json
import struct
import unicodedata
from uuid import UUID, uuid5
import zlib

from . import deep, export_target as target, gpt_repair as repair, gpt_snapshot as gps, image

MAX_OPERATIONS = 32
MIB = 1 << 20
TYPES = {
    "basic": "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7",
    "esp": "c12a7328-f81f-11d2-ba4b-00a0c93ec93b",
    "msr": "e3c9e316-0b5c-4db8-817d-f92df00215ae",
    "recovery": "de94bba4-06d1-4d40-a16a-bfd50179d6ac",
}
EMPTY = bytes(128)


def _text(name):
    if not isinstance(name, str) or len(name) > 36 or any(
        unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") for c in name
    ):
        raise ValueError("分区名过长或包含控制字符")
    data = name.encode("utf-16le")
    if len(data) > 72:
        raise ValueError("分区名最多 36 个 UTF-16 代码单元")
    return data


def _canonical(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode("ascii")


def _partition(entry, slot, sector):
    entry = bytes(entry)
    part = gps._entry_values(entry)
    if not part:
        return None
    start = part["first_lba"] * sector
    end = (part["last_lba"] + 1) * sector
    name = entry[56:].decode("utf-16le", "replace").split("\0")[0]
    return dict(
        part, slot=slot, start=start, end=end, length=end-start, name=name,
        attributes=struct.unpack_from("<Q", entry, 48)[0],
    )


def _partitions(table, sector):
    for i in range(0, gps.TABLE, 128):
        entry = _partition(table[i:i+128], i // 128 + 1, sector)
        if entry:
            yield entry


def _bounds(layout):
    first, last = struct.unpack_from("<QQ", layout.primary, 40)
    return first * layout.sector, (last + 1) * layout.sector


def regions(layout):
    """Include all gaps, even on an empty GPT or below the GUI's pixel size."""
    n = layout.sector
    pos, high = _bounds(layout)
    rows = []
    for part in sorted(_partitions(layout.primary[n:], n), key=lambda p: p["start"]):
        if pos < part["start"]:
            rows.append(dict(slot=None, start=pos, end=part["start"], length=part["start"]-pos))
        rows.append(part)
        pos = part["end"]
    if pos < high:
        rows.append(dict(slot=None, start=pos, end=high, length=high-pos))
    return rows


def _rebuild(original, table):
    """Keep both headers' individual LBAs, GUIDs, flags and reserved bytes."""
    n = original.sector

    def header(old):
        data = bytearray(old)
        struct.pack_into("<I", data, 88, zlib.crc32(table))
        struct.pack_into("<I", data, 16, 0)
        struct.pack_into("<I", data, 16, zlib.crc32(data[:repair.HEADER]))
        return bytes(data)

    result = gps.Layout(
        n, original.size, original.mbr,
        header(original.primary[:n]) + table, table + header(original.backup[-n:]),
    )
    result.require_healthy()
    return result


def _create(layout, table, op, namespace, used, *, legacy_id=None):
    if set(op) - {"action", "start", "length", "name", "kind", "alignment"}:
        raise ValueError("新建操作包含未知参数")
    start, length = op.get("start"), op.get("length")
    n = layout.sector
    alignment = op.get("alignment", "sector")
    if alignment not in ("sector", "mib"):
        raise ValueError("请选择按扇区或 1 MiB 对齐")
    if type(start) is not int or type(length) is not int or length <= 0:
        raise ValueError("起点和长度须为整数字节，长度须为正")
    if start % (MIB if alignment == "mib" else n) or length % n:
        raise ValueError("起点不符合对齐要求或长度不是整扇区")
    lo, hi = _bounds(layout)
    end = start + length
    if not lo <= start < end <= hi:
        raise ValueError("新分区超出 GPT 可用范围")
    if any(start < p["end"] and p["start"] < end for p in _partitions(table, n)):
        raise ValueError("新分区与待保存布局中的分区重叠")
    kind = op.get("kind", "basic")
    if not isinstance(kind, str) or kind not in TYPES:
        raise ValueError("不支持的 GPT 分区类型")
    name = _text(op.get("name", ""))
    pos = next((i for i in range(0, gps.TABLE, 128) if table[i:i+128] == EMPTY), None)
    if pos is None:
        raise ValueError("没有完整空白的 GPT 分区项，不能覆盖残留信息")
    # Stable across preview, pagination and replay. Different revisions or
    # queue prefixes get different GUIDs, including a delete + recreate.
    guid = legacy_id if legacy_id is not None else uuid5(namespace, f"{pos}:{start}:{length}:{kind}")
    if guid in used or not guid.int:
        raise ValueError("新分区 GUID 冲突")
    used.add(guid)
    entry = struct.pack(
        "<16s16sQQQ72s", UUID(TYPES[kind]).bytes_le, guid.bytes_le,
        start // n, end // n - 1, 0, name,
    )
    table[pos:pos+128] = entry
    return _partition(entry, pos // 128 + 1, n)


def _delete(layout, table, op):
    if set(op) != {"action", "slot", "partition_guid"}:
        raise ValueError("删除只接受原始槽号与分区唯一 GUID")
    slot = op["slot"]
    if type(slot) is not int or not 1 <= slot <= 128:
        raise ValueError("GPT 槽号应为 1 至 128")
    pos = (slot - 1) * 128
    part = _partition(table[pos:pos+128], slot, layout.sector)
    if not part:
        raise ValueError("所选分区已删除或槽位为空")
    guid = op["partition_guid"]
    if not isinstance(guid, str) or guid.lower() != part["partition_guid"]:
        raise ValueError("分区唯一 GUID 与该槽位不匹配")
    table[pos:pos+128] = EMPTY
    return part


def _format(layout, table, op, queue, formats):
    from . import fat_format

    fields = set(op) - {"action", "label"}
    index = op.get("create_index")
    if fields == {"create_index"}:
        if (type(index) is not int or not 1 <= index <= len(queue)
                or queue[index-1]["action"] != "create"):
            raise ValueError("请选择前面一项新建操作的序号，从 1 开始")
        target = queue[index-1]
        slot, guid = target["slot"], target["partition_guid"]
    elif fields == {"slot", "partition_guid"}:
        slot, guid = op["slot"], op["partition_guid"]
    else:
        raise ValueError("格式化须指定新建操作序号，或同时提供槽号与分区唯一 GUID")
    # Resolve against this step of the projected table. A deleted target or
    # a reused slot must never redirect an earlier format to a different ID.
    projected = _rebuild(layout, bytes(table))
    volume = fat_format._select(projected, slot, guid, op.get("label", ""))
    if slot in formats:
        raise ValueError("该分区已安排格式化，请先撤销原格式化操作")
    formats[slot] = volume
    pos = (slot - 1) * 128
    return dict(
        _partition(table[pos:pos+128], slot, layout.sector),
        create_index=index, filesystem="FAT32", label=volume.label,
        cluster_size=volume.cluster, cluster_count=volume.count,
        write_bytes=volume.prefix,
    )


@dataclass(frozen=True)
class Session:
    original: gps.Layout
    stamp: bytes

    def plan(self, operations):
        return self._plan(operations)

    def _plan(self, operations, *, legacy_ids=None):
        # Only the read-only v1 archive inspector needs the saved GUIDs.
        # User plans and writable archives always derive them from the stamp.
        if not isinstance(operations, (list, tuple)) or len(operations) > MAX_OPERATIONS:
            raise ValueError(f"每批最多 {MAX_OPERATIONS} 项操作")
        layout = self.original
        table = bytearray(layout.primary[layout.sector:])
        disk_guid = UUID(bytes_le=layout.primary[56:72])
        used = {disk_guid, *(UUID(p["partition_guid"]) for p in _partitions(table, layout.sector))}
        sequence = uuid5(disk_guid, self.stamp.hex())
        queue = []
        formats = {}
        for number, op in enumerate(operations, 1):
            try:
                if not isinstance(op, dict):
                    raise ValueError("每个操作都须为对象")
                if op.get("action") == "create":
                    part = _create(layout, table, op, sequence, used,
                                   legacy_id=legacy_ids[number] if legacy_ids else None)
                    part["alignment"] = op.get("alignment", "sector")
                elif op.get("action") == "delete":
                    part = _delete(layout, table, op)
                    if part["slot"] in formats:
                        raise ValueError("该分区已安排格式化，请先撤销格式化操作再删除")
                elif op.get("action") == "format":
                    part = _format(layout, table, op, queue, formats)
                else:
                    raise ValueError("只支持 create、delete 与 format")
            except ValueError as exc:
                raise ValueError(f"第 {number} 项未加入。{exc}") from exc
            queue.append(dict(action=op["action"], **part))
            sequence = uuid5(sequence, _canonical(queue[-1]).decode("ascii"))
        result = _rebuild(layout, bytes(table))
        return Plan(self, result, tuple(queue), tuple(formats.values()))


@dataclass(frozen=True)
class Plan:
    session: Session
    layout: gps.Layout
    queue: tuple
    formats: tuple = ()

    @property
    def changed(self):
        return bool(self.formats) or self.layout != self.session.original

    def report(self, skip=0, limit=50):
        if type(skip) is not int or not 0 <= skip <= 257 or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("布局分页参数超出范围")
        original = self.session.original
        rows = regions(self.layout)
        page = rows[skip:skip+limit]
        writes = [
            dict(region=name, offset=offset, length=len(new))
            for name, offset, _, new in gps._writes(original, self.layout)
        ]
        extra = {}
        if self.formats:
            extra.update(format_count=len(self.formats), backup_kind="gpt_fat32",
                         undo_supported=True, digest_scope="gpt_metadata")
            by_slot = {v.slot: v for v in self.formats}
            for row in page:
                if volume := by_slot.get(row["slot"]):
                    row.update(planned_filesystem="FAT32", planned_label=volume.label)
            for volume in self.formats:
                writes.extend(
                    dict(region=name, offset=volume.start + pos, length=size, slot=volume.slot)
                    for name, pos, size in volume.ranges()
                )
        lo, hi = _bounds(original)
        return dict(
            gps._info(self.layout), status="pending" if self.changed else "unchanged",
            usable_start=lo, usable_end=hi, operations=list(self.queue),
            regions=page, total_regions=len(rows),
            next_skip=skip + len(page) if skip + len(page) < len(rows) else None,
            writes=writes, write_bytes=sum(w["length"] for w in writes),
            before_sha256=sha256(original.raw).hexdigest(),
            after_sha256=sha256(self.layout.raw).hexdigest(),
            **extra,
        )

    def confirmation(self, disk):
        if not self.changed:
            raise ValueError("没有需要保存的布局变化")
        domain = b"OpenDisk-batch-v2\0" if self.formats else b"OpenDisk-edit-gpt-v1\0"
        return sha256(
            domain + self.session.stamp + _canonical(str(disk.path))
            + self.session.original.raw + _canonical(self.queue) + self.layout.raw
        ).hexdigest()

    def backup_path(self, disk):
        token = self.confirmation(disk)
        if self.formats:
            return disk.path.with_name(f"{disk.path.name}.batch-{token[:16]}.odbak")
        return disk.path.with_name(f"{disk.path.name}.gpt-edit-{token[:16]}.odgpt")


def _begin(stream, disk):
    stamp = deep._stamp(stream, disk)
    original = gps._read(stream, disk)
    original.require_healthy()
    if stamp != deep._stamp(stream, disk):
        raise ValueError("核对期间镜像已变化")
    return Session(original, stamp)


def begin(disk, *, local):
    gps._check_source(disk)
    if local:
        with repair._local(disk, "rb") as (_, stream):
            return _begin(stream, disk)
    with image.open_image(disk, buffering=0) as stream:
        return _begin(stream, disk)


def _undo_proof(snapshot, result):
    # Retain separately from the sidecar. The snapshot includes the file
    # binding and payload digest. The proof also fixes the exact saved layout.
    return sha256(b"OpenDisk-undo-v1\0" + snapshot + result.raw).hexdigest()


def save(disk, operations, confirmation, *, cancel=None, progress=None, committing=None):
    """Rebuild everything from the locked original. Never accept proposed bytes."""
    gps._check_source(disk)
    if not isinstance(confirmation, str) or not confirmation:
        raise ValueError("请先核对待执行操作")
    with (
        target.pinned_location(getattr(disk, "selected_path", disk.path)) as (_, key),
        repair._local(disk, "r+b") as (_, stream),
    ):
        session = _begin(stream, disk)
        plan = session.plan(operations)
        if plan.confirmation(disk) != confirmation:
            raise ValueError("确认码无效或镜像、待执行操作已变化，请重新预览")
        path = plan.backup_path(disk)
        if path.exists(follow_symlinks=False):
            raise ValueError("保存前备份已存在，未覆盖。请检查已有文件")
        if plan.formats:
            from .gpt_batch import commit
            return commit(stream, disk, plan, path, key, cancel, progress, committing)
        payload = gps._payload(stream, disk, cancel, progress)
        snapshot = gps.Snapshot(session.original, gps._binding(disk), payload).encode()
        if session.stamp != deep._stamp(stream, disk) or gps._read(stream, disk) != session.original:
            raise ValueError("保存前镜像已变化，未写入")
        if committing:
            committing()
        gps._checkpoint(cancel)

        def verify(*, restored):
            if gps._payload(stream, disk, None, None) != payload:
                raise OSError("GPT 以外的数据发生变化")

        try:
            from . import recovery_log
            with (
                gps._publish(path, key, snapshot),
                recovery_log.operation(stream, disk, path, snapshot, "edit", session.stamp,
                                       plan.layout.raw, operations=operations) as journal,
            ):
                gps._apply(
                    stream, disk, session.original, plan.layout, action="保存更改",
                    journal=journal, verify_extra=verify,
                )
        except (OSError, ValueError) as exc:
            raise OSError(f"{exc} 请检查保存前快照 {path}") from exc
        return dict(
            plan.report(), status="saved", verified=True, backup_path=str(path),
            backup_sha256=sha256(snapshot).hexdigest(),
            undo_proof=_undo_proof(snapshot, plan.layout),
        )
