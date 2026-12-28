"""Rebuild one standard GPT mirror. No caller-supplied offsets or payloads."""

from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import struct
import zlib

from . import image, export_target as target

TABLE = 128 * 128
HEADER = 92


@dataclass(frozen=True)
class _Plan:
    sector: int
    size: int
    status: str
    reason: str
    source: str | None = None
    target: str | None = None
    offset: int | None = None
    original: bytes = b""
    replacement: bytes = b""
    evidence: bytes = b""

    @property
    def length(self):
        return len(self.original)

    def changes(self):
        # Commit the table first and publish a changed header last.
        split = self.sector if self.target == "primary" else TABLE
        table, header = (slice(split, None), slice(0, split))
        if self.target == "backup":
            table, header = header, table
        for part in (table, header):
            if self.original[part] != self.replacement[part]:
                yield self.offset + part.start, self.original[part], self.replacement[part]

    def report(self):
        writes = [
            dict(offset=offset, length=len(new)) for offset, _, new in self.changes()
        ]
        return dict(
            status=self.status, reason=self.reason, sector=self.sector, size=self.size,
            source=self.source, target=self.target, offset=self.offset, length=self.length,
            writes=writes, write_bytes=sum(w["length"] for w in writes),
        )


def _protective(mbr, blocks):
    return (
        mbr[510:512] == b"\x55\xaa" and mbr[446] == 0 and mbr[450] == 0xEE
        and struct.unpack_from("<II", mbr, 454) == (1, min(blocks - 1, 0xFFFFFFFF))
        and not any(mbr[462:510])
    )


def _valid(header, entries, blocks, index, position):
    def read_entries(pos, total):
        if pos != position or total != TABLE:
            raise ValueError("分区项数组不在标准位置")
        return entries

    try:
        image.parse_gpt_copy(header, blocks, index, read_entries)
    except ValueError:
        return False
    return True


def _standard(header, entries, blocks):
    first, last = struct.unpack_from("<QQ", header, 40)
    sectors = TABLE // len(header)
    if not (
        struct.unpack_from("<II", header, 8) == (0x10000, HEADER)
        and not any(header[20:24]) and not any(header[HEADER:])
        and any(header[56:72])
        and struct.unpack_from("<II", header, 80) == (128, 128)
        and 2 + sectors <= first <= last < blocks - 1 - sectors
    ):
        return False
    unique = set()
    for i in range(0, TABLE, 128):
        if any(entries[i:i + 16]):
            guid = entries[i + 16:i + 32]
            if not any(guid) or guid in unique:
                return False
            unique.add(guid)
    return True


def _mirror(header, position):
    new = bytearray(header)
    new[16:20] = bytes(4)
    new[24:32], new[32:40] = header[32:40], header[24:32]
    struct.pack_into("<Q", new, 72, position)
    struct.pack_into("<I", new, 16, zlib.crc32(new[:HEADER]))
    return bytes(new)


def _plan(stream, sector, size):
    def blocked(reason):
        return _Plan(sector, size, "blocked", reason)

    if sector not in (512, 4096) or size % sector or size < 4 * sector + 2 * TABLE:
        return blocked("仅支持扇区完整、足够容纳两份标准 GPT 的整盘镜像")
    blocks = size // sector
    end = blocks - 1
    backup_pos = end - TABLE // sector
    mbr = image.read_at(stream, 0, sector)
    if not _protective(mbr, blocks):
        return blocked("保护 MBR 缺失、混合或长度不符，不能安全修复")
    # Never follow an LBA read from a damaged header.
    a = image.read_at(stream, sector, sector + TABLE)
    b = image.read_at(stream, backup_pos * sector, sector + TABLE)
    return _assess(sector, size, mbr, a, b)


def _assess(sector, size, mbr, a, b):
    """Check the two fixed windows after geometry and protective MBR validation."""
    def blocked(reason):
        return _Plan(sector, size, "blocked", reason)

    blocks = size // sector
    end = blocks - 1
    backup_pos = end - TABLE // sector
    ah, at = a[:sector], a[sector:]
    bh, bt = b[TABLE:], b[:TABLE]
    primary = _valid(ah, at, blocks, 1, 2)
    backup = _valid(bh, bt, blocks, end, backup_pos)
    if not primary and not backup:
        return blocked("没有通过校验且位于标准位置的 GPT 副本")
    header, entries = (ah, at) if primary else (bh, bt)
    if not _standard(header, entries, blocks):
        return blocked("GPT 版本、保留字段、GUID、分区项规格或可用范围不符合安全修复条件")
    if primary:
        source, dest = "primary", "backup"
        offset, original, old_header, old_table = backup_pos * sector, b, bh, bt
        new = _mirror(ah, backup_pos)
        replacement = at + new
    else:
        source, dest = "backup", "primary"
        offset, original, old_header, old_table = sector, a, ah, at
        new = _mirror(bh, 2)
        replacement = new + bt
    if primary and backup:
        if replacement != original:
            return blocked("GPT 主表和备份表均有效但内容冲突，无法自动选择")
        return _Plan(sector, size, "healthy", "两份 GPT 均通过校验且一致，无需修复")
    # Never overwrite a divergent layout, even one with an invalid CRC.
    # Allow a blank mirror, a bad array with the exact expected header, or
    # an intact array with a missing header or damage confined to signature/CRC.
    if any(original) and old_header != new:
        if old_table != entries or (
            any(old_header)
            and (old_header[8:16] != new[8:16] or old_header[20:] != new[20:])
        ):
            return blocked("损坏侧存在冲突或非标准数据，不能确定覆盖范围")
    return _Plan(
        sector, size, "ready", "仅一份 GPT 有效，可重建另一份",
        source, dest, offset, original, replacement, mbr + (a if primary else b),
    )


def _write(stream, offset, data):
    stream.seek(offset)
    if stream.write(data) != len(data):
        raise OSError("写入不完整")
    stream.flush()
    if hasattr(stream, "fileno"):
        os.fsync(stream.fileno())
    if image.read_at(stream, offset, len(data)) != data:
        raise OSError("写入后回读不一致")


def _commit(stream, plan, backup):
    """Operate on already locked streams, including the disposable VM test disk."""
    if plan.status != "ready":
        raise ValueError(plan.reason)
    # Keep the verified backup locked until success or rollback. The final
    # name can never refer to our partial backup, even after a crash.
    with target.stage(backup.parent, readable=True) as output:
        try:
            output.write(plan.original)
            output.flush()
            output.verify(plan.original)
            output.publish(backup)
            output.flush()
        except (OSError, ValueError) as exc:
            raise OSError(f"备份失败，镜像未写入。{exc}") from exc
        _apply(stream, plan)


def _apply(stream, plan):
    if _plan(stream, plan.sector, plan.size) != plan:
        raise ValueError("备份期间 GPT 已变化，未写入镜像")
    attempted = []
    try:
        for offset, old, new in plan.changes():
            attempted.append((offset, old))
            _write(stream, offset, new)
        if _plan(stream, plan.sector, plan.size).status != "healthy":
            raise OSError("写入后 GPT 双表校验失败")
    except BaseException as exc:
        errors = []
        for offset, old in reversed(attempted):
            try:
                _write(stream, offset, old)
            except BaseException as failure:
                errors.append(str(failure))
        try:
            if _plan(stream, plan.sector, plan.size) != plan:
                raise OSError("回滚校验不一致")
        except BaseException as failure:
            errors.append(str(failure))
        if errors:
            raise OSError(f"修复失败，无法确认已回滚，请停止写入并保留备份。{errors[0]}") from exc
        raise OSError(f"修复失败，已回滚并核对原始扇区。{exc}") from exc


def _require_raw(path):
    if Path(path).suffix.lower() in (".vhd", ".vhdx"):
        raise ValueError("VHD/VHDX 不能作为 RAW 镜像修复，请使用本机虚拟磁盘预检")


def inspect_local(path, sector=None):
    """Reject device syntax, streams and path redirections before the first CLI read."""
    _require_raw(path)
    with target.pinned_image(path) as path, target.locked_file(path, "rb"):
        return image.inspect(path, sector)


def _require_image(disk):
    if (
        not isinstance(disk, image.Disk) or isinstance(disk, image.CandidateDisk)
        or disk.number is not None or not disk.path or not disk.identity
    ):
        raise ValueError("仅支持已打开的整盘普通镜像，不支持设备或候选卷")
    _require_raw(disk.path)
    _require_raw(getattr(disk, "selected_path", disk.path))


@contextmanager
def _local(disk, mode):
    _require_image(disk)
    selected = getattr(disk, "selected_path", disk.path)
    with target.pinned_image(selected) as path, target.locked_file(path, mode) as stream:
        if (
            path != disk.path or image.identity(stream) != disk.identity
            or disk.size != disk.identity[2]
        ):
            raise ValueError("镜像身份或内容已变化，请重新打开后预检")
        yield path, stream


def _review(identity, path, plan, **context):
    report = dict(plan.report(), **context)
    if plan.status == "ready":
        scope = json.dumps(
            [str(path), identity, report], sort_keys=True, separators=(",", ":")
        ).encode()
        token = sha256(scope + plan.evidence + plan.original + plan.replacement).hexdigest()
        backup = path.with_name(f"{path.name}.gpt-{plan.offset}-{token[:12]}.bak")
        if backup.exists(follow_symlinks=False):
            raise ValueError(f"备份路径已被占用，未覆盖。请先核对并移走已有备份。{backup}")
        report.update(confirmation=token, backup_path=str(backup))
    return report


def preflight(disk, *, local=False):
    """Withhold host paths and local confirmation from inspection clients."""
    _require_image(disk)
    if not local:
        with image.open_image(disk) as stream:
            return _plan(stream, disk.sector, disk.size).report()
    with _local(disk, "rb") as (path, stream):
        return _review(disk.identity, path, _plan(stream, disk.sector, disk.size))


def execute(disk, confirmation):
    if not isinstance(confirmation, str) or not confirmation:
        raise ValueError("请先核对修复范围并明确确认")
    with _local(disk, "r+b") as (path, stream):
        plan = _plan(stream, disk.sector, disk.size)
        report = _review(disk.identity, path, plan)
        return _confirmed(stream, plan, report, confirmation)


def _confirmed(stream, plan, report, confirmation):
    if not confirmation or confirmation != report.pop("confirmation", None):
        raise ValueError("确认码无效或修复计划已变化，请重新预检")
    backup = Path(report["backup_path"])
    try:
        _commit(stream, plan, backup)
    except (ValueError, OSError) as exc:
        raise OSError(f"{exc} 备份路径 {backup}") from exc
    report.update(status="repaired", reason="已修复并回读验证两份 GPT 一致")
    return report
