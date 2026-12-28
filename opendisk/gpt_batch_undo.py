"""Inspect a unified GPT/FAT32 backup and undo one unchanged local RAW batch."""

from functools import partial
from hashlib import sha256
import re
from zipfile import ZipFile

from . import export_target as target, fat_format as fat32, gpt_batch as batch
from . import gpt_batch_archive as archives, gpt_edit as edit, gpt_repair as repair
from . import gpt_snapshot as gps, gpt_undo, image, recovery_log


def authorize(disk, path):
    """Host approval at startup. Retain no paths, handles or raw volume prefixes."""
    with archives.locked(disk, path) as (saved, *_):
        return saved


def _report(saved, current, skip=0, limit=100):
    if type(skip) is not int or not 0 <= skip <= 128 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("批量撤销分页参数超出范围")
    plan = saved.plan
    if current != plan.layout:
        raise ValueError("当前 GPT 已变化，与备份记录的保存结果不符，不能撤销")
    previous = plan.session.original
    changes = {}
    if current != previous:
        for item in gpt_undo._differences(current, previous):
            changes[item["slot"]] = dict(item, format=None)
    n = current.sector
    for op in plan.queue:
        if op["action"] != "format":
            continue
        slot = op["slot"]
        if slot not in changes:
            pos = n + (slot-1)*128
            part = edit._partition(current.primary[pos:pos+128], slot, n)
            changes[slot] = dict(slot=slot, current=part, restore=part)
        changes[slot]["format"] = dict(op)
    rows = [changes[key] for key in sorted(changes)]
    page = rows[skip:skip+limit]
    writes = [
        dict(region=name, offset=v.start+pos, length=size, slot=v.slot)
        for v in reversed(plan.formats) for name, pos, size in v.ranges()
    ]
    writes.extend(dict(region=name, offset=pos, length=len(data))
                  for name, pos, _, data in gps._writes(current, previous))
    return dict(
        gps._info(previous), status="preview", archive_version=saved.version, archive_verified=True,
        proof_verified=None, payload_verified=None, snapshot_sha256=saved.digest,
        reason="已核验统一备份及 GPT。未核对卷内容或撤销凭据，仅供只读预览。",
        changes=page, total_changes=len(rows), format_count=len(plan.formats),
        next_skip=skip+len(page) if skip+len(page) < len(rows) else None,
        writes=writes, write_bytes=sum(w["length"] for w in writes),
        before_sha256=sha256(current.raw).hexdigest(), after_sha256=sha256(previous.raw).hexdigest(),
    )


def diagnose(disk, snap, *, skip=0, limit=50):
    """A bounded host-bound comparison, never a write capability."""
    snap.match(disk)
    return _report(snap, edit.begin(disk, local=False).original, skip, limit)


def _check_prefixes(stream, saved, *, original, cancel=None):
    for v, item in zip(saved.plan.formats, saved.prefixes):
        gps._checkpoint(cancel)
        actual = image.read_at(stream, v.start, v.prefix)
        if sha256(actual).digest() != (item.before if original else item.after):
            raise ValueError(f"槽 {v.slot} 的文件系统元数据已变化，可能写入了新文件。请保留镜像和备份")


def _review(stream, disk, path, identity, saved, proof, cancel, progress):
    session = edit._begin(stream, disk)
    report = _report(saved, session.original)
    report.update(snapshot_path=str(path))
    if proof:
        if not isinstance(proof, str) or not re.fullmatch("[0-9a-fA-F]{64}", proof):
            raise ValueError("请提供成功保存时另存的 64 位十六进制撤销凭据")
        if saved.version == 2 and batch._proof(saved.digest, session.original) != proof.lower():
            raise ValueError("撤销凭据、统一备份或当前 GPT 与上次保存结果不符")
    try:
        _check_prefixes(stream, saved, original=False, cancel=cancel)
    except ValueError as exc:
        if proof:
            raise
        report.update(payload_verified=False, reason=f"{exc}。禁止撤销，仅供预览。")
    else:
        if saved.version == 1:
            report.update(reason="旧版统一备份已核对 GPT 与格式化区域，缺少其余数据的摘要，仅供预览。")
        elif batch._uncovered(stream, saved.plan, cancel, progress) != saved.uncovered:
            reason = "镜像中备份范围外的数据已变化，可能写入了新文件，禁止撤销"
            if proof:
                raise ValueError(reason)
            report.update(payload_verified=False, reason=reason)
        else:
            report.update(payload_verified=True, reason="已核验备份和整份镜像。请提供保存时单独保留的撤销凭据。")
    gps._checkpoint(cancel)
    fat32._unchanged(stream, disk, session)
    if not proof or saved.version == 1:
        return session, None, report
    token = sha256(
        b"OpenDisk-confirm-batch-undo-v2\0" + session.stamp + bytes.fromhex(proof)
        + edit._canonical([str(path), identity, saved.digest])
    ).hexdigest()
    backup = disk.path.with_name(f"{disk.path.name}.batch-undo-{token[:16]}.bak")
    if backup.exists(follow_symlinks=False):
        raise ValueError("撤销前备份已存在，禁止覆盖")
    report.update(
        status="ready", proof_verified=True, confirmation=token, backup_path=str(backup),
        reason="已核验撤销凭据、统一备份和整份镜像。确认后恢复整批写入前的原始字节。",
    )
    return session, backup, report


def preflight(disk, snapshot, proof="", *, cancel=None, progress=None):
    gps._check_source(disk)
    with (
        repair._local(disk, "rb") as (_, stream),
        archives.locked(disk, snapshot, cancel) as (saved, _, path, ident),
    ):
        return _review(stream, disk, path, ident, saved, proof, cancel, progress)[2]


def _stage(output, stream, saved, cancel, *, interrupted=None):
    """Back up the current state for a failed undo. This is not a redo receipt."""
    writer = batch._Writer(output)
    layout, digests = interrupted if interrupted else (saved.plan.layout, {})
    manifest = dict(
        kind="batch-recovery" if interrupted else "batch-undo",
        version=1, sector=layout.sector, size=layout.size,
        binding=saved.binding.hex(), snapshot_sha256=saved.digest,
        gpt_regions=batch._regions(layout), gpt_sha256=sha256(layout.raw).hexdigest(),
        prefixes=[],
    )
    offsets = []
    with ZipFile(writer, "w") as backup:
        backup.writestr("gpt.bin", layout.raw)
        for v, item in zip(saved.plan.formats, saved.prefixes):
            gps._checkpoint(cancel)
            data = image.read_at(stream, v.start, v.prefix)
            expected = digests.get(v.slot, item.after)
            if sha256(data).digest() != expected:
                raise ValueError("保存前分区内容发生变化，禁止写入")
            with backup.open(item.member, "w") as member:
                offsets.append(writer.tell())
                member.write(data)
            manifest["prefixes"].append(dict(
                member=item.member, slot=v.slot, partition_guid=v.guid,
                offset=v.start, length=v.prefix, sha256=expected.hex(),
            ))
        backup.writestr("manifest.json", edit._canonical(manifest))
    writer.verify(cancel)
    for offset, v, item in zip(offsets, saved.plan.formats, saved.prefixes):
        gps._checkpoint(cancel)
        batch._original(output, offset, v.prefix, digests.get(v.slot, item.after))
    return offsets, writer.digest.hexdigest(), writer.count


def _changes(output, offsets, saved, archive, *, interrupted=None):
    # Restore volumes before republishing the old partition table. Every
    # offset and length is obtained from the replayed plan, never the ZIP.
    plan = saved.plan
    layout, digests = interrupted if interrupted else (plan.layout, {})
    for offset, v, item in reversed(list(zip(offsets, plan.formats, saved.prefixes))):
        current = batch._original(output, offset, v.prefix, digests.get(v.slot, item.after))
        previous = archive.read(item.member)
        if len(previous) != v.prefix or sha256(previous).digest() != item.before:
            raise OSError("原始分区备份回读不一致")
        for name, pos, size in v.ranges():
            if interrupted and current[pos:pos+size] == previous[pos:pos+size]:
                continue
            rollback = partial(batch._original, output, offset+pos, size,
                               sha256(current[pos:pos+size]).digest())
            yield name, v.start+pos, rollback, previous[pos:pos+size]
    yield from gps._writes(layout, plan.session.original)


def execute(disk, snapshot, proof, confirmation, *, cancel=None, progress=None, committing=None):
    gps._check_source(disk)
    if not isinstance(confirmation, str) or not confirmation or not proof:
        raise ValueError("请提供撤销凭据并先核对批量撤销计划")
    with (
        target.pinned_location(getattr(disk, "selected_path", disk.path)) as (_, key),
        repair._local(disk, "r+b") as (_, stream),
        archives.locked(disk, snapshot, cancel) as (saved, archive, path, ident),
    ):
        session, backup, report = _review(stream, disk, path, ident, saved, proof, cancel, progress)
        if backup is None or confirmation != report.pop("confirmation", None):
            raise ValueError("撤销确认码无效、备份不支持撤销或目标已变化，请重新核对")
        target.recheck(backup.parent, key)
        with target.stage(backup.parent, readable=True) as output:
            offsets, digest, length = _stage(output, stream, saved, cancel)
            fat32._unchanged(stream, disk, session)
            target.recheck(backup.parent, key)
            gps._checkpoint(cancel)
            if committing:
                committing()
            gps._checkpoint(cancel)
            output.publish(backup)

            def verify(*, restored):
                _check_prefixes(stream, saved, original=not restored)
                if batch._uncovered(stream, saved.plan, None, None) != saved.uncovered:
                    raise OSError("回读时发现撤销范围外的数据发生变化")

            try:
                output.flush()
                fat32._unchanged(stream, disk, session)
                with recovery_log.record(stream, disk, saved.digest, "undo") as journal:
                    gps._apply_changes(
                        stream, disk, session.original, saved.plan.session.original,
                        _changes(output, offsets, saved, archive),
                        action="批量撤销", verify_extra=verify, journal=journal,
                    )
            except (OSError, ValueError) as exc:
                raise OSError(f"{exc} 请保留原统一备份以及撤销前备份 {backup}") from exc
        return dict(
            report, status="saved", verified=True, backup_sha256=digest, backup_bytes=length,
            reason="已撤销整批操作，回读核对原始 GPT、各卷覆盖区及其余镜像内容通过。",
        )
