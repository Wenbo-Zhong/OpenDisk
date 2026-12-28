"""Reverse a verified local GPT edit, never a recovery or a filesystem operation."""

from hashlib import sha256
import re

from . import deep, export_target as target, gpt_edit as edit, gpt_repair as repair
from . import gpt_snapshot as gps, image


def _differences(current, previous):
    if current == previous:
        raise ValueError("当前布局与快照相同，没有需要撤销的操作")
    n = current.sector
    if edit._rebuild(previous, current.primary[n:]) != current:
        raise ValueError("磁盘 GUID、保护 MBR 或 GPT 几何发生变化，无法撤销")
    used = {gps._guid(previous.primary)}
    used.update(p["partition_guid"] for p in edit._partitions(previous.primary[n:], n))
    changes = []
    count = 0
    for slot in range(1, 129):
        pos = n + (slot - 1) * 128
        new = current.primary[pos:pos+128]
        old = previous.primary[pos:pos+128]
        if new == old:
            continue
        a = edit._partition(new, slot, n)
        b = edit._partition(old, slot, n)
        # A saved batch can only clear an occupied slot or populate a fully
        # blank one. Reuse requires two operations and a fresh unique ID.
        if ((not a and new != edit.EMPTY) or (not b and old != edit.EMPTY)
                or (a and (a["attributes"] or a["type_guid"] not in edit.TYPES.values()))
                or (a and a["partition_guid"] in used)):
            raise ValueError("分区项变化与创建、删除操作不符，禁止撤销")
        count += int(bool(a)) + int(bool(b))
        changes.append(dict(slot=slot, current=a, restore=b))
    if not 1 <= count <= edit.MAX_OPERATIONS:
        raise ValueError("分区项变化超出单批编辑范围")
    return changes


def _report(current, previous, skip=0, limit=100):
    changes = _differences(current, previous)
    page = changes[skip:skip+limit]
    writes = [
        dict(region=r, offset=offset, length=len(new))
        for r, offset, _, new in gps._writes(current, previous)
    ]
    return dict(
        gps._info(previous), changes=page, total_changes=len(changes),
        next_skip=skip + len(page) if skip + len(page) < len(changes) else None,
        before_sha256=sha256(current.raw).hexdigest(), after_sha256=sha256(previous.raw).hexdigest(),
        writes=writes, write_bytes=sum(w["length"] for w in writes),
    )


def diagnose(disk, snap, *, skip=0, limit=50):
    """No proof or payload check over MCP. Only a structural comparison."""
    if type(skip) is not int or not 0 <= skip <= 128 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("撤销差异分页参数超出范围")
    gps._match(disk, snap)
    session = edit.begin(disk, local=False)
    return dict(
        _report(session.original, snap.layout, skip, limit),
        status="preview", payload_verified=None, proof_verified=None,
        reason="仅比较分区表。撤销凭据与分区表外数据须由本机用户另行核对。",
    )


def _review(stream, disk, path, identity, snap, proof, cancel, progress):
    gps._match(disk, snap)
    if not isinstance(proof, str) or not re.fullmatch("[a-fA-F0-9]{64}", proof):
        raise ValueError("请提供成功保存时另存的 64 位撤销凭据")
    session = edit._begin(stream, disk)
    current = session.original
    data = snap.encode()
    if proof.lower() != edit._undo_proof(data, current):
        raise ValueError("撤销凭据、快照或当前布局与上次保存结果不符")
    report = _report(current, snap.layout)
    if gps._payload(stream, disk, cancel, progress) != snap.payload:
        raise ValueError("分区表外的数据已变化，禁止撤销。请保留镜像与快照")
    if deep._stamp(stream, disk) != session.stamp or gps._read(stream, disk) != current:
        raise ValueError("核对期间镜像已变化，请重新打开")
    token = sha256(
        b"OpenDisk-confirm-undo-v1\0" + session.stamp + bytes.fromhex(proof)
        + edit._canonical([str(path), identity])
    ).hexdigest()
    backup = disk.path.with_name(f"{disk.path.name}.gpt-undo-{token[:16]}.odgpt")
    if backup.exists(follow_symlinks=False):
        raise ValueError("撤销前快照已存在，禁止覆盖")
    return current, backup, dict(
        report, status="ready", reason="已核对保存结果、快照及分区表外全部数据，等待确认撤销",
        confirmation=token, backup_path=str(backup), snapshot_path=str(path),
        proof_verified=True, payload_verified=True, snapshot_sha256=sha256(data).hexdigest(),
    )


def preflight(disk, snapshot, proof, *, cancel=None, progress=None):
    gps._check_source(disk)
    with repair._local(disk, "rb") as (_, stream), gps._locked_snapshot(snapshot) as (snap, path, ident):
        return _review(stream, disk, path, ident, snap, proof, cancel, progress)[2]


def execute(disk, snapshot, proof, confirmation, *, cancel=None, progress=None, committing=None):
    gps._check_source(disk)
    if not isinstance(confirmation, str) or not confirmation:
        raise ValueError("请先核对撤销计划")
    with (
        target.pinned_location(getattr(disk, "selected_path", disk.path)) as (_, key),
        repair._local(disk, "r+b") as (_, stream),
        gps._locked_snapshot(snapshot) as (snap, path, ident),
    ):
        current, backup, report = _review(stream, disk, path, ident, snap, proof, cancel, progress)
        if confirmation != report.pop("confirmation"):
            raise ValueError("撤销确认码无效或目标已变化，请重新核对")
        data = gps.Snapshot(current, snap.binding, snap.payload).encode()
        if committing:
            committing()
        gps._checkpoint(cancel)
        try:
            with gps._publish(backup, key, data):
                gps._apply(stream, disk, current, snap.layout, action="撤销分区编辑")
        except (OSError, ValueError) as exc:
            raise OSError(f"{exc} 请检查撤销前快照 {backup}") from exc
        return dict(
            report, status="saved", verified=True, reason="已撤销并验证两份 GPT",
            backup_sha256=sha256(data).hexdigest(),
        )
