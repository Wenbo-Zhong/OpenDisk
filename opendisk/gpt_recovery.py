"""Diagnose interrupted GPT/FAT32 batches and restore the pre-batch bytes only."""

from hashlib import sha256

from . import deep, export_target as target, fat_format as fat32
from . import gpt_batch as batch, gpt_batch_archive as archives, gpt_batch_undo as undo
from . import gpt_edit as edit, gpt_repair as repair, gpt_snapshot as gps
from . import image, recovery_log


def _common(actual, target_bytes):
    # Locate the longest matching prefix with bounded native byte comparisons.
    lo, hi = 0, len(actual)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if actual[lo:mid] == target_bytes[lo:mid]:
            lo = mid
        else:
            hi = mid - 1
    return lo


def _transition(actual, start, target_bytes):
    """A single forward short write. Matching an arbitrary mix is insufficient."""
    lo = _common(actual, target_bytes)
    return 0 < lo < len(actual) and actual[lo:] == start[lo:]


def _state(actual, original, planned):
    if actual == original:
        return "same" if original == planned else "original"
    if actual == planned:
        return "planned"
    if _transition(actual, original, planned) or _transition(actual, planned, original):
        return "partial"
    return "unknown"


def _matches(log, offset, actual, original, planned, digest):
    """Exact hashes everywhere except the single range in flight at interruption."""
    if log.last and offset == log.last[0]:
        _, length, before, after = log.last
        if length != len(actual):
            return False
        if digest in (before, after):
            return True
        if offset in log.spans:
            # A second interruption can split the previously torn range.
            # Reproduce its exact earlier state before testing the new prefix.
            a, b = log.spans[offset]
            source = original[:a] + planned[a:b] + original[b:]
            if (sha256(source).hexdigest() == before and sha256(original).hexdigest() == after
                    and _transition(actual, source, original)):
                return True
        for start, end in ((original, planned), (planned, original)):
            if (sha256(start).hexdigest() == before and sha256(end).hexdigest() == after
                    and _transition(actual, start, end)):
                return True
        return False
    if offset in log.expected:
        return log.expected[offset] == digest
    if log.direction == "recovery":
        return False
    return actual == (planned if log.direction == "undo" else original)


def _report(saved, rows, *, skip=0, limit=165):
    page = rows[skip:skip+limit]
    return dict(
        gps._info(saved.plan.session.original), status="preview", archive_version=saved.version,
        archive_verified=True, snapshot_sha256=saved.digest, payload_verified=None,
        journal_verified=None, direction=None, regions=page, total_regions=len(rows),
        next_skip=skip+len(page) if skip+len(page) < len(rows) else None,
        writes=[], write_bytes=0,
        reason="仅比较 GPT 固定区域。未核对卷内容、其余数据或本机中断日志，不能据此写入。",
    )


def _row(name, slot, offset, length, state):
    return dict(region=name, slot=slot, offset=offset, length=length, state=state)


def _gpt(saved, current):
    original = saved.plan.session.original.regions()
    planned = saved.plan.layout.regions()
    for name, (offset, data) in current.regions().items():
        yield name, offset, data, original[name][1], planned[name][1]


def diagnose(disk, snap, *, skip=0, limit=50):
    """MCP cannot open a journal, read a partition or request a commit."""
    snap.match(disk)
    if type(skip) is not int or not 0 <= skip <= 165 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("中断诊断分页参数超出范围")
    with image.open_image(disk, buffering=0) as stream:
        current = gps._read(stream, disk)
    rows = [_row(name, None, pos, len(data), _state(data, old, new))
            for name, pos, data, old, new in _gpt(snap, current)]
    for volume in snap.plan.formats:
        rows.extend(_row(name, volume.slot, volume.start+pos, length, "unchecked")
                    for name, pos, length in volume.ranges())
    return _report(snap, rows, skip=skip, limit=limit)


class _Inspection:
    """One common progress check for both batch and standalone operations."""
    def __init__(self, log):
        self.log = log
        self.rows = []
        self.ranges = {}
        self.valid = bool(log and log.active and (log.last or log.direction == "recovery"))

    @property
    def matched(self):
        log = self.log
        return (self.valid and (not log.last or log.last[0] in self.ranges)
                and log.expected.keys() <= self.ranges.keys())

    def inspect(self, name, slot, offset, actual, original, planned):
        log = self.log
        state = _state(actual, original, planned)
        digest = sha256(actual).hexdigest()
        self.ranges[offset] = [offset, digest]
        if self.valid:
            if not _matches(log, offset, actual, original, planned, digest):
                self.valid = False
            elif state in ("partial", "unknown"):
                # Store only the boundaries of a proven planned interval.
                # The next attempt can reconstruct the prior bytes from
                # the two independently verified endpoints of the archive.
                a = _common(actual, original)
                b = len(actual) - _common(actual[::-1], original[::-1])
                if a < b and actual[a:b] == planned[a:b] and (state == "partial" or offset in log.spans):
                    state = "partial"
                    self.ranges[offset].extend((a, b))
        self.rows.append(_row(name, slot, offset, len(actual), state))


def _scan(stream, saved, archive, current, log, cancel):
    plan = saved.plan
    scan = _Inspection(log)
    prefixes = {}

    for name, offset, data, original, planned in _gpt(saved, current):
        scan.inspect(name, None, offset, data, original, planned)
    for volume, item in zip(plan.formats, saved.prefixes):
        gps._checkpoint(cancel)
        data = image.read_at(stream, volume.start, volume.prefix)
        prefixes[volume.slot] = sha256(data).digest()
        original = archive.read(item.member)
        if len(original) != volume.prefix or sha256(original).digest() != item.before:
            raise ValueError("卷原始内容与统一备份摘要不符")
        if saved.version == 1:
            # No saved stamp for reproducing individual v1 FAT32 structures.
            # Do not infer the state of a changed range from its neighbors.
            for name, pos, length in volume.ranges():
                state = "unchecked"
                if data[pos:pos+length] == original[pos:pos+length]:
                    state = "original"
                elif prefixes[volume.slot] == item.after:
                    state = "planned"
                scan.rows.append(_row(name, volume.slot, volume.start+pos, length, state))
            continue
        serial = batch._serial(plan.session.stamp, item.before, volume)
        planned = volume.metadata(serial)
        if sha256(planned).digest() != item.after:
            raise ValueError("原格式化计划复算不一致")
        for name, pos, length in volume.ranges():
            end = pos + length
            scan.inspect(name, volume.slot, volume.start+pos, data[pos:end],
                         original[pos:end], planned[pos:end])
    return scan.rows, scan.ranges, prefixes, scan.matched


def _destination(disk, seed):
    # Keep previous attempts, even if interrupted before the journal advanced.
    for attempt in range(64):
        token = sha256(seed + bytes([attempt])).hexdigest()
        backup = disk.path.with_name(f"{disk.path.name}.recovery-{token[:16]}.bak")
        if not backup.exists(follow_symlinks=False):
            return token, backup
    return None, None


def _review(stream, disk, path, ident, saved, archive, cancel, progress):
    # Even both GPT copies can be inconsistent here. Never use a damaged
    # partition table to locate a volume or to choose a write address.
    stamp = deep._stamp(stream, disk)
    current = gps._read(stream, disk)
    session = edit.Session(current, stamp)
    try:
        log = recovery_log.read(disk, saved.digest)
    except (ValueError, OSError):
        log = None
    rows, ranges, prefixes, matched = _scan(stream, saved, archive, current, log, cancel)
    checked = None
    if saved.version == 2:
        checked = batch._uncovered(stream, saved.plan, cancel, progress) == saved.uncovered
    gps._checkpoint(cancel)
    fat32._unchanged(stream, disk, session)
    report = _report(saved, rows)
    report.update(snapshot_path=str(path), payload_verified=checked, journal_verified=matched,
                  direction=log.direction if log and log.active else None)
    states = {row["state"] for row in rows}
    status = "blocked"
    backup = None
    if saved.version != 2:
        reason = "旧版备份无法复算全部写入内容，仅供诊断。"
    elif not checked:
        reason = "覆盖范围外的数据已变化，可能有新文件。禁止恢复，请保留镜像和备份。"
    elif "unknown" in states:
        reason = "存在无法识别的字节，禁止覆盖。请先另存完整镜像。"
    elif states <= {"same", "original"}:
        status, reason = "original", "已与保存前内容一致，无需恢复。"
    elif states <= {"same", "planned"}:
        status, reason = "completed", "已与整批保存结果一致。如需撤销，请使用统一备份核验与批量撤销。"
    elif not matched:
        reason = "缺少有效的本机中断记录，或当前字节与最后写入进度不符。仅供诊断，禁止写入。"
    else:
        changed = {r["offset"]: r for r in rows if r["state"] in ("planned", "partial")}
        order = [v.start+p for v in reversed(saved.plan.formats) for _, p, _ in v.ranges()]
        order.extend(pos for _, pos, _, _ in gps._writes(current, saved.plan.session.original))
        writes = [{k: row[k] for k in ("region", "slot", "offset", "length")}
                  for pos in order if (row := changed.get(pos))]
        if not writes or len(writes) != len(changed):
            raise ValueError("诊断范围不完整，禁止写入")
        seed = sha256(
            b"OpenDisk-recover-batch-v1\0" + stamp
            + edit._canonical([str(path), ident, saved.digest, log.token, sorted(ranges.values()), writes])
        ).digest()
        token, backup = _destination(disk, seed)
        if backup is None:
            report.update(status="blocked", reason="现场备份名称均已占用，请另存已有备份后重新诊断。")
            return report, session, None, log, ranges, prefixes
        status = "ready"
        reason = "中断进度与镜像相符。将仅恢复清单中的变化区域，回到整批保存前。"
        report.update(confirmation=token, backup_path=str(backup), writes=writes,
                      write_bytes=sum(r["length"] for r in writes))
    report.update(status=status, reason=reason)
    return report, session, backup, log, ranges, prefixes


def preflight(disk, snapshot, *, cancel=None, progress=None):
    gps._check_source(disk)
    with (
        repair._local(disk, "rb") as (_, stream),
        archives.locked(disk, snapshot, cancel) as (saved, archive, path, ident),
    ):
        return _review(stream, disk, path, ident, saved, archive, cancel, progress)[0]


def execute(disk, snapshot, confirmation, *, cancel=None, progress=None, committing=None):
    gps._check_source(disk)
    if not isinstance(confirmation, str) or not confirmation:
        raise ValueError("请先诊断并确认中断恢复计划")
    with (
        target.pinned_location(getattr(disk, "selected_path", disk.path)) as (_, key),
        repair._local(disk, "r+b") as (_, stream),
        archives.locked(disk, snapshot, cancel) as (saved, archive, path, ident),
    ):
        report, session, backup, log, ranges, prefixes = _review(
            stream, disk, path, ident, saved, archive, cancel, progress,
        )
        if backup is None or report.pop("confirmation", None) != confirmation:
            raise ValueError("中断状态或确认码已变化，请重新诊断。" + report["reason"])
        interrupted = session.original, prefixes
        target.recheck(backup.parent, key)
        with target.stage(backup.parent, readable=True) as output:
            offsets, digest, length = undo._stage(
                output, stream, saved, cancel, interrupted=interrupted,
            )
            fat32._unchanged(stream, disk, session)
            target.recheck(backup.parent, key)
            gps._checkpoint(cancel)
            if committing:
                committing()
            gps._checkpoint(cancel)
            output.publish(backup)

            def verify(*, restored):
                for volume, item in zip(saved.plan.formats, saved.prefixes):
                    data = image.read_at(stream, volume.start, volume.prefix)
                    expected = prefixes[volume.slot] if restored else item.before
                    if sha256(data).digest() != expected:
                        raise OSError(f"槽 {volume.slot} 恢复内容回读不一致")
                if batch._uncovered(stream, saved.plan, None, None) != saved.uncovered:
                    raise OSError("恢复范围外的数据发生变化")

            try:
                output.flush()
                fat32._unchanged(stream, disk, session)
                with recovery_log.record(
                    stream, disk, saved.digest, "recovery", token=log.token,
                    initial=sorted(ranges.values()),
                ) as journal:
                    gps._apply_changes(
                        stream, disk, session.original, saved.plan.session.original,
                        undo._changes(output, offsets, saved, archive, interrupted=interrupted),
                        action="中断恢复", verify_extra=verify, journal=journal,
                    )
            except (ValueError, OSError) as exc:
                raise OSError(f"{exc} 请保留原统一备份和恢复前备份 {backup}") from exc
        return dict(report, status="saved", verified=True, backup_sha256=digest,
                    backup_bytes=length, reason="已恢复到整批保存前，主备 GPT、文件系统覆盖区和其余数据均已核对。")
