"""Restore a documented interruption of one GPT edit, initialization or FAT32 format.

The original sidecars keep their existing formats. A local plan is necessary
to prove the other endpoint. Neither a filename nor the journal chooses LBAs.
"""

from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import re

from . import deep, export_target as target, fat_format as fat32, gpt_edit as edit
from . import gpt_init, gpt_recovery as shared, gpt_repair as repair, gpt_snapshot as gps
from . import image, recovery_log

MAX_PREFIX = 17 << 20
LABEL = {"edit": "分区编辑", "init": "初始化", "format": "格式化"}


@dataclass(frozen=True)
class Source:
    operation: str
    digest: str
    binding: bytes
    sector: int
    size: int
    length: int
    snapshot: gps.Snapshot | None = None
    start: int | None = None


@contextmanager
def _locked(disk, backup):
    gps._check_source(disk)
    with target.pinned_image(backup) as path, target.locked_file(path, "rb") as stream:
        ident = image.identity(stream)
        length = ident[2]
        windows = 3 * disk.sector + 2 * gps.TABLE
        name = path.name.casefold()
        start = snapshot = None
        if name.endswith(".odgpt"):
            operation = "edit"
            valid = length == gps.PREFIX.size + windows + 32
        elif re.search(r"\.gpt-init-[a-f0-9]{16}\.bak\Z", name):
            operation = "init"
            valid = length == windows
        elif match := re.search(r"\.fat32-([0-9]{1,19})-[a-f0-9]{16}\.bak\Z", name):
            operation = "format"
            start = int(match[1])
            valid = (0 < length <= MAX_PREFIX and length % disk.sector == 0
                     and start % disk.sector == 0 and start >= 2 * disk.sector + gps.TABLE
                     and start + length <= disk.size - disk.sector - gps.TABLE)
        else:
            raise ValueError("请选择原分区编辑 .odgpt、初始化 .gpt-init-*.bak 或格式化 .fat32-*.bak")
        if not valid:
            raise ValueError("备份长度或位置与当前镜像不符，请核对逻辑扇区大小")
        original = image.read_at(stream, 0, length)
        if operation == "edit":
            snapshot = gps.Snapshot.decode(original)
            gps._match(disk, snapshot)
        elif operation == "init" and any(original):
            raise ValueError("初始化前备份含非零数据，禁止恢复")
        source = Source(operation, sha256(original).hexdigest(), gps._binding(disk),
                        disk.sector, disk.size, length, snapshot, start)
        yield source, path, ident, original


def authorize(disk, snapshot):
    """Only the host may supply a backup. Retain no path, FAT bytes or journal."""
    with _locked(disk, snapshot) as (source, _, _, _):
        return source


def _blank(disk):
    n = disk.sector
    return gps.Layout(n, disk.size, bytes(n), bytes(n + gps.TABLE), bytes(n + gps.TABLE))


def _volume(layout, source, label=""):
    # Match a real healthy GPT partition. Never use the filename as a write offset.
    layout.require_healthy()
    for part in edit.regions(layout):
        if part["slot"] and part["start"] == source.start:
            volume = fat32._select(layout, part["slot"], part["partition_guid"], label)
            if volume.prefix == source.length:
                return volume
    raise ValueError("格式化备份与当前 GPT 分区不符，不能确定覆盖范围")


def _diagnosis(disk, current, source, skip=0, limit=165):
    original = None
    if source.operation == "edit":
        original = source.snapshot.layout
    elif source.operation == "init":
        original = _blank(disk)
    old = original.regions() if original else {}
    rows = []
    for name, (pos, data) in current.regions().items():
        state = "original" if old.get(name) == (pos, data) else "unchecked"
        rows.append(shared._row(name, None, pos, len(data), state))
    if source.operation == "format":
        try:
            volume = _volume(current, source)
        except ValueError:
            pass
        else:
            rows.extend(shared._row(name, volume.slot, volume.start+pos, length, "unchecked")
                        for name, pos, length in volume.ranges())
    page = rows[skip:skip+limit]
    return dict(
        gps._info(original or current), operation=source.operation, status="preview",
        snapshot_sha256=source.digest, archive_verified=source.snapshot is not None,
        journal_verified=None, payload_verified=None, direction=None,
        regions=page, total_regions=len(rows),
        next_skip=skip+len(page) if skip+len(page) < len(rows) else None,
        writes=[], write_bytes=0,
        reason="只读检查 GPT 固定区域。未核实本机日志、计划及卷数据，不能据此写入。",
    )


def diagnose(disk, snap, *, skip=0, limit=50):
    gps._check_source(disk)
    if (snap.binding, snap.sector, snap.size) != (gps._binding(disk), disk.sector, disk.size):
        raise ValueError("绑定的镜像身份、大小或扇区已变化")
    if type(skip) is not int or not 0 <= skip <= 165 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("中断诊断分页参数超出范围")
    with image.open_image(disk, buffering=0) as stream:
        return _diagnosis(disk, gps._read(stream, disk), snap, skip, limit)


@dataclass(frozen=True)
class _Endpoints:
    original: gps.Layout
    planned: gps.Layout
    payload: bytes | None
    volume: fat32._Volume | None = None
    replacement: bytes | None = None

    def check_payload(self, stream, disk, cancel=None, progress=None):
        if self.volume:
            return fat32._payload(stream, disk, self.volume, cancel, progress) == self.payload
        actual = gps._payload(stream, disk, cancel, progress, zero=self.payload is None)
        return actual is not None and (self.payload is None or self.payload == actual)


def _replay(disk, current, source, plan):
    if not plan or plan["operation"] != source.operation:
        raise ValueError("缺少原始操作记录")
    stamp = bytes.fromhex(plan["stamp"])
    if len(stamp) != 32:
        raise ValueError("原始状态摘要不完整")
    if source.operation == "edit":
        snap = source.snapshot
        edit_plan = edit.Session(snap.layout, stamp).plan(plan["operations"])
        if edit_plan.formats or not edit_plan.changed:
            raise ValueError("备份与分区编辑计划不符")
        result = _Endpoints(snap.layout, edit_plan.layout, snap.payload)
    elif source.operation == "init":
        gpt_init._check(disk)
        result = _Endpoints(_blank(disk), gpt_init._empty_gpt(disk, stamp), None)
    else:
        if sha256(current.raw).hexdigest() != plan["gpt"]:
            raise ValueError("GPT 在格式化后已变化")
        volume = _volume(current, source, plan["label"])
        if (volume.slot, volume.guid) != (plan["slot"], plan["guid"]):
            raise ValueError("目标分区身份与原计划不符")
        # The serial was allocated at format time. A later change in localized
        # preview strings must not change the filesystem we reconstruct.
        serial = plan["serial"]
        if type(serial) is not int or not 0 < serial <= 0xFFFFFFFF:
            raise ValueError("卷序列号无效")
        replacement = volume.metadata(serial)
        result = _Endpoints(current, current, bytes.fromhex(plan["payload"]), volume, replacement)
    if sha256(result.replacement or result.planned.raw).hexdigest() != plan["after"]:
        raise ValueError("计划重放结果与本机记录不符")
    return result


@dataclass
class _Restore:
    endpoints: _Endpoints
    changes: list
    prior: bytes
    log: recovery_log.State
    key: str
    ranges: list
    backup: Path


def _review(stream, disk, locked, cancel, progress):
    gps._checkpoint(cancel)
    source, path, ident, original = locked
    stamp = deep._stamp(stream, disk)
    current = gps._read(stream, disk)
    session = edit.Session(current, stamp)
    report = _diagnosis(disk, current, source)
    report.update(snapshot_path=str(path), status="blocked", journal_verified=False)
    key = recovery_log.operation_key(disk, path, source.digest)
    try:
        log = recovery_log.read(disk, key)
        endpoints = _replay(disk, current, source, log.plan if log else None)
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        report["reason"] = "缺少有效的本机日志，或备份、镜像与原计划不符。请核对原文件和扇区大小，仅供诊断。"
        return report, session, None

    scan = shared._Inspection(log)
    before = endpoints.original.regions()
    after = endpoints.planned.regions()
    for name, (pos, data) in current.regions().items():
        scan.inspect(name, None, pos, data, before[name][1], after[name][1])

    v = endpoints.volume
    changes = []
    if v:
        prior = image.read_at(stream, v.start, v.prefix)
        for name, pos, length in v.ranges():
            end = pos + length
            actual, old = prior[pos:end], original[pos:end]
            scan.inspect(name, v.slot, v.start+pos, actual, old, endpoints.replacement[pos:end])
            if actual != old:
                changes.append((name, v.start+pos, actual, old))
    else:
        prior = current.raw
        if current.mbr != endpoints.original.mbr:
            changes.append(("mbr", 0, current.mbr, endpoints.original.mbr))
        changes.extend(gps._writes(current, endpoints.original))

    checked = endpoints.check_payload(stream, disk, cancel, progress)
    gps._checkpoint(cancel)
    fat32._unchanged(stream, disk, session)
    report.update(archive_verified=True, regions=scan.rows, total_regions=len(scan.rows),
                  journal_verified=scan.matched, payload_verified=checked,
                  direction=log.direction if log.active else None, disk_guid=gps._guid(endpoints.planned.primary))
    states = {row["state"] for row in scan.rows}
    restore = None
    kind = LABEL[source.operation]
    if not checked:
        reason = "覆盖范围外的数据已变化，可能有新文件。禁止恢复。"
    elif "unknown" in states:
        reason = "发现无法解释的字节，禁止覆盖。请保留完整镜像。"
    elif states <= {"same", "original"}:
        report["status"] = "original"
        reason = f"当前内容已与{kind}前一致，无需恢复。"
    elif states <= {"same", "planned"}:
        report["status"] = "completed"
        reason = f"{kind}结果完整，无中断范围需要恢复。"
    elif not scan.matched or log.direction not in ("save", "recovery"):
        reason = "当前字节与最后写入进度不符，禁止恢复。"
    else:
        changed = {r["offset"]: r for r in scan.rows if r["state"] in ("planned", "partial")}
        if not changes or set(changed) != {pos for _, pos, _, _ in changes}:
            raise ValueError("恢复范围不完整，禁止写入")
        writes = [{k: changed[pos][k] for k in ("region", "slot", "offset", "length")}
                  for _, pos, _, _ in changes]
        ranges = sorted(scan.ranges.values())
        seed = sha256(b"OpenDisk-restore-operation-v1\0" + stamp + edit._canonical(
            [str(path), ident, key, log.token, ranges, writes]
        )).digest()
        token, backup = shared._destination(disk, seed)
        if backup is None:
            reason = "现场备份名称均已占用，请另存已有备份后重新诊断。"
        else:
            report.update(status="ready", confirmation=token, backup_path=str(backup),
                          writes=writes, write_bytes=sum(w["length"] for w in writes))
            restore = _Restore(endpoints, changes, prior, log, key, ranges, backup)
            reason = {
                "edit": "将仅还原变化的 GPT 区域，恢复到本次分区编辑前。",
                "init": "将还原初始化前的全零镜像，移除未完成的 GPT 和保护 MBR。",
                "format": "将仅还原格式化前被改写的文件系统区域，保留其他数据。",
            }[source.operation]
    report["reason"] = reason
    return report, session, restore


def preflight(disk, snapshot, *, cancel=None, progress=None):
    gps._check_source(disk)
    with repair._local(disk, "rb") as (_, stream), _locked(disk, snapshot) as locked:
        return _review(stream, disk, locked, cancel, progress)[0]


def execute(disk, snapshot, confirmation, *, cancel=None, progress=None, committing=None):
    gps._check_source(disk)
    if not isinstance(confirmation, str) or not confirmation:
        raise ValueError("请先诊断并明确确认恢复")
    with (
        target.pinned_location(getattr(disk, "selected_path", disk.path)) as (_, folder),
        repair._local(disk, "r+b") as (_, stream),
        _locked(disk, snapshot) as locked,
    ):
        report, session, restore = _review(stream, disk, locked, cancel, progress)
        if restore is None or report.pop("confirmation", None) != confirmation:
            raise ValueError("状态或确认码已变化，请重新诊断。" + report["reason"])
        endpoints = restore.endpoints
        v = endpoints.volume

        def verify(*, restored):
            if v:
                expected = restore.prior if restored else locked[3]
                if image.read_at(stream, v.start, v.prefix) != expected:
                    raise OSError("格式化覆盖区域回读不符")
            if not endpoints.check_payload(stream, disk):
                raise OSError("恢复范围外的数据发生变化")

        gps._checkpoint(cancel)
        if committing:
            committing()
        gps._checkpoint(cancel)
        try:
            with gps._publish(restore.backup, folder, restore.prior):
                fat32._unchanged(stream, disk, session)
                if v and image.read_at(stream, v.start, v.prefix) != restore.prior:
                    raise ValueError("备份期间分区内容发生变化")
                with recovery_log.record(stream, disk, restore.key, "recovery",
                                         token=restore.log.token, initial=restore.ranges) as journal:
                    gps._apply_changes(
                        stream, disk, session.original, endpoints.original, restore.changes,
                        action="中断恢复", verify_extra=verify, journal=journal,
                        restore_blank=report["operation"] == "init",
                    )
        except (OSError, ValueError) as exc:
            raise OSError(f"{exc} 请保留原操作备份和现场备份（如已创建）{restore.backup}") from exc
        return dict(report, status="saved", verified=True, backup_bytes=len(restore.prior),
                    backup_sha256=sha256(restore.prior).hexdigest(),
                    reason=f"已恢复至{LABEL[report['operation']]}前，回读和其余数据核对通过。")
