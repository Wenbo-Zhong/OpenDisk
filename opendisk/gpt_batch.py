"""One verified, non-replacing archive and rollback boundary for a GPT/FAT32 batch."""

from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from zipfile import ZIP_STORED, ZipFile

from . import export_target as target, fat_format as fat32, gpt_edit as edit
from . import gpt_snapshot as gps, image, recovery_log

CHUNK = 1 << 20


def _uncovered(stream, plan, cancel, progress):
    spans = sorted((v.start, v.start + v.prefix) for v in plan.formats)
    return gps._payload(stream, plan.layout, cancel, progress, exclude=spans).hex()


def _proof(archive_digest, layout):
    # The caller keeps this separately. The v2 archive commits to all other
    # image bytes, including gaps, non-target volumes and unused data clusters.
    return sha256(b"OpenDisk-batch-undo-v2\0" + bytes.fromhex(archive_digest) + layout.raw).hexdigest()


def _serial(stamp, before, volume):
    data = stamp + before + volume.guid.encode("ascii")
    return int.from_bytes(sha256(data).digest()[:4], "little") or 1


def _regions(layout):
    return [dict(region=name, offset=start, length=len(data))
            for name, (start, data) in layout.regions().items()]


class _Writer:
    """Forward-only ZIP output. Keep a digest of every emitted byte, including headers."""

    def __init__(self, output):
        self.output = output
        self.count = 0
        self.digest = sha256()

    def write(self, data):
        self.output.write(bytes(data))
        self.digest.update(data)
        self.count += len(data)
        return len(data)

    def tell(self):
        return self.count

    def flush(self):
        self.output.flush()

    def verify(self, cancel):
        actual = sha256()
        for offset in range(0, self.count, CHUNK):
            gps._checkpoint(cancel)
            actual.update(self.output.read_at(offset, min(CHUNK, self.count - offset)))
        if actual.digest() != self.digest.digest():
            raise OSError("统一备份回读核对失败，未写入镜像")


@dataclass(frozen=True)
class _Prefix:
    volume: fat32._Volume
    archive_offset: int
    serial: int
    before: bytes
    after: bytes

    def metadata(self):
        data = self.volume.metadata(self.serial)
        if sha256(data).digest() != self.after:
            raise ValueError("FAT32 计划与待写入内容不一致")
        return data

    def check_original(self, stream):
        data = image.read_at(stream, self.volume.start, self.volume.prefix)
        if sha256(data).digest() != self.before:
            raise OSError(f"槽 {self.volume.slot} 的原始分区内容不一致")
        return data


def _stage(output, stream, disk, plan, cancel, progress):
    """The ZIP contains no input paths. Member names and offsets are computed locally."""
    writer = _Writer(output)
    prefixes = []
    original = plan.session.original
    total = sum(v.prefix for v in plan.formats)
    done = disk.size - len(original.raw) - total
    work = done + 2*total
    uncovered = _uncovered(stream, plan, cancel,
                           (lambda n, _: progress(n, work)) if progress else None)
    manifest = dict(
        version=2, sector=disk.sector, size=disk.size, binding=gps._binding(disk).hex(),
        plan_stamp=plan.session.stamp.hex(), uncovered_sha256=uncovered,
        operations=plan.queue, gpt_sha256=sha256(original.raw).hexdigest(),
        expected_gpt_sha256=sha256(plan.layout.raw).hexdigest(),
        gpt_regions=_regions(original),
        prefixes=[],
    )
    with ZipFile(writer, "w", compression=ZIP_STORED) as archive:
        archive.writestr("gpt.bin", original.raw)
        for v in plan.formats:
            gps._checkpoint(cancel)
            data = image.read_at(stream, v.start, v.prefix)
            before = sha256(data).digest()
            name = f"fat32-{v.slot}.bin"
            with archive.open(name, "w") as member:
                # Stored, not compressed. Keep our own record of the payload
                # position; rollback never parses offsets out of archive input.
                position = writer.tell()
                member.write(data)
            serial = _serial(plan.session.stamp, before, v)
            after = sha256(v.metadata(serial)).digest()
            prefixes.append(_Prefix(v, position, serial, before, after))
            manifest["prefixes"].append(dict(
                member=name, slot=v.slot, partition_guid=v.guid, offset=v.start, length=v.prefix,
                sha256=before.hex(), expected_sha256=after.hex(),
            ))
            done += v.prefix
            if progress:
                progress(done, work)
        archive.writestr("manifest.json", edit._canonical(manifest))
    writer.verify(cancel)
    for prefix in prefixes:
        gps._checkpoint(cancel)
        data = prefix.check_original(stream)
        length = prefix.volume.prefix
        if output.read_at(prefix.archive_offset, length) != data:
            raise OSError("统一备份的分区数据与原件不符，未写入镜像")
        done += length
        if progress:
            progress(done, work)
    return prefixes, writer.digest.hexdigest(), writer.count


def _original(output, offset, size, digest):
    data = output.read_at(offset, size)
    if sha256(data).digest() != digest:
        raise OSError("备份范围摘要不符，无法安全回滚")
    return data


def _changes(output, stream, disk, plan, prefixes):
    yield from gps._writes(plan.session.original, plan.layout)
    if gps._read(stream, disk) != plan.layout:
        raise OSError("新分区表回读不一致，未开始格式化")
    for prefix in prefixes:
        volume = prefix.volume
        old = prefix.check_original(stream)
        new = prefix.metadata()
        for name, pos, size in volume.ranges():
            read_old = partial(
                _original, output, prefix.archive_offset + pos, size,
                sha256(old[pos:pos+size]).digest(),
            )
            yield name, volume.start + pos, read_old, new[pos:pos+size]


def commit(stream, disk, plan, path, key, cancel, progress, committing):
    """Called only with an exclusive RAW handle and a replayed, confirmed plan."""
    gps._checkpoint(cancel)
    target.recheck(path.parent, key)
    report = plan.report()
    with target.stage(path.parent, readable=True) as output:
        prefixes, digest, length = _stage(output, stream, disk, plan, cancel, progress)
        gps._checkpoint(cancel)
        fat32._unchanged(stream, disk, plan.session)
        target.recheck(path.parent, key)
        if committing:
            committing()
        gps._checkpoint(cancel)
        output.publish(path)
        try:
            output.flush()
        except OSError as exc:
            raise OSError(f"统一备份刷盘失败，未写入镜像。请检查 {path}。{exc}") from exc

        def verify(*, restored):
            for prefix in prefixes:
                if restored:
                    prefix.check_original(stream)
                else:
                    fat32._verify(stream, disk, plan.layout, prefix.volume, prefix.metadata())

        try:
            fat32._unchanged(stream, disk, plan.session)
            with recovery_log.record(stream, disk, digest, "save") as journal:
                gps._apply_changes(
                    stream, disk, plan.session.original, plan.layout,
                    _changes(output, stream, disk, plan, prefixes),
                    action="整批保存", verify_extra=verify, journal=journal,
                )
        except (OSError, ValueError) as exc:
            raise OSError(f"{exc} 请保留统一备份 {path}") from exc
    return dict(
        report, status="saved", verified=True, formatted=len(prefixes),
        backup_path=str(path), backup_bytes=length, backup_sha256=digest,
        undo_proof=_proof(digest, plan.layout),
    )
