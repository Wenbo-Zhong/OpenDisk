"""Initialize an empty GPT only after two full zero checks of the same RAW file."""

from hashlib import sha256
import struct
from uuid import NAMESPACE_URL, uuid5
import zlib

from . import deep, export_target as target, gpt_repair as repair, gpt_snapshot as gps, image, recovery_log

SUFFIXES = (".img", ".raw", ".dd", ".bin")
CHUNK = 1 << 20


def _check(disk):
    gps._check_source(disk)
    if any(
        path.suffix.casefold() not in SUFFIXES
        for path in (disk.path, getattr(disk, "selected_path", disk.path))
    ):
        raise ValueError("初始化仅支持 .img、.raw、.dd、.bin 普通 RAW 整盘镜像")


def _geometry(disk):
    # The usable interval is in bytes, excluding both 16 KiB arrays and headers.
    return dict(
        sector=disk.sector, size=disk.size,
        usable_start=2 * disk.sector + gps.TABLE,
        usable_end=disk.size - disk.sector - gps.TABLE,
    )


def diagnose(disk):
    """Read only the proposed metadata windows. Never authorize a write here."""
    _check(disk)
    with image.open_image(disk, buffering=0) as stream:
        raw = gps._read(stream, disk).raw
    occupied = any(raw)
    return dict(
        _geometry(disk), checked_bytes=len(raw), zero_verified=False if occupied else None,
        status="blocked" if occupied else "possible",
        reason=(
            "保护 MBR 或 GPT 预留区存在非零数据，禁止初始化"
            if occupied else "仅核对了保护 MBR 和 GPT 预留区，整盘是否全零须在本机预检"
        ),
    )


def _empty_gpt(disk, stamp):
    n = disk.sector
    end = disk.size // n - 1
    sectors = gps.TABLE // n
    # Stable across independent CLI calls, distinct for a different file or revision.
    guid = uuid5(NAMESPACE_URL, "urn:opendisk:init-gpt:" + stamp.hex())
    mbr = bytearray(n)
    struct.pack_into(
        "<B3sB3sII", mbr, 446, 0, b"\0\x02\0", 0xEE, b"\xff" * 3,
        1, min(end, 0xFFFFFFFF),
    )
    mbr[510:512] = b"\x55\xaa"
    table = bytes(gps.TABLE)
    header = bytearray(n)
    struct.pack_into(
        "<8sIIII4Q16sQIII", header, 0, b"EFI PART", 0x10000, repair.HEADER, 0, 0,
        1, end, 2 + sectors, end - sectors - 1, guid.bytes_le, 2, 128, 128,
        zlib.crc32(table),
    )
    struct.pack_into("<I", header, 16, zlib.crc32(header[:repair.HEADER]))
    layout = gps.Layout(
        n, disk.size, bytes(mbr), bytes(header) + table,
        table + repair._mirror(bytes(header), end - sectors),
    )
    layout.require_healthy()
    return layout


def _changes(current, expected):
    # Empty partition arrays already match. Publish the protective MBR last.
    yield from gps._writes(current, expected)
    yield "mbr", 0, current.mbr, expected.mbr


def _review(stream, disk, path, cancel, progress, confirmation=None):
    gps._checkpoint(cancel)
    stamp = deep._stamp(stream, disk)
    expected = _empty_gpt(disk, stamp)
    token = sha256(
        b"OpenDisk-init-gpt-v1\0" + stamp + str(path).encode("utf-8", "surrogatepass")
        + expected.raw
    ).hexdigest()
    if confirmation is not None and token != confirmation:
        raise ValueError("确认码无效或镜像已变化，请重新预检")
    backup = path.with_name(f"{path.name}.gpt-init-{token[:16]}.bak")
    if backup.exists(follow_symlinks=False):
        raise ValueError("初始化前备份已存在，未覆盖，请核对已有文件")

    zeros = bytes(CHUNK)
    for offset in range(0, disk.size, CHUNK):
        gps._checkpoint(cancel)
        length = min(CHUNK, disk.size - offset)
        if image.read_at(stream, offset, length) != zeros[:length]:
            raise ValueError("镜像含非零数据，禁止初始化。请使用全零的普通 RAW 镜像")
        if progress:
            progress(offset + length, disk.size)
    gps._checkpoint(cancel)
    current = gps._read(stream, disk)
    if any(current.raw) or deep._stamp(stream, disk) != stamp:
        raise ValueError("核对期间镜像已变化，请重新预检")
    writes = [
        dict(region=name, offset=offset, length=len(data))
        for name, offset, _, data in _changes(current, expected)
    ]
    plan = dict(
        _geometry(disk), status="ready", reason="已核对整盘全零，确认后将写入空 GPT 和保护 MBR",
        checked_bytes=disk.size, zero_verified=True, disk_guid=gps._guid(expected.primary),
        writes=writes, write_bytes=sum(item["length"] for item in writes),
        backup_path=str(backup), backup_bytes=len(current.raw), confirmation=token,
    )
    return current, expected, backup, plan, stamp


def preflight(disk, *, cancel=None, progress=None):
    _check(disk)
    with repair._local(disk, "rb") as (path, stream):
        return _review(stream, disk, path, cancel, progress)[3]


def execute(disk, confirmation, *, cancel=None, progress=None, committing=None):
    _check(disk)
    if not isinstance(confirmation, str) or not confirmation:
        raise ValueError("请先预检并明确确认初始化")
    with (
        target.pinned_location(getattr(disk, "selected_path", disk.path)) as (_, key),
        repair._local(disk, "r+b") as (path, stream),
    ):
        current, expected, backup, plan, stamp = _review(
            stream, disk, path, cancel, progress, confirmation
        )
        if committing:
            committing()
        gps._checkpoint(cancel)

        def verify(*, restored):
            if gps._payload(stream, disk, None, None, zero=True) is None:
                raise OSError("初始化范围外发现非零数据")

        try:
            with (
                gps._publish(backup, key, current.raw),
                recovery_log.operation(stream, disk, backup, current.raw, "init", stamp, expected.raw) as journal,
            ):
                gps._apply_changes(
                    stream, disk, current, expected, _changes(current, expected),
                    action="初始化 GPT", journal=journal, verify_extra=verify,
                )
        except (OSError, ValueError) as exc:
            raise OSError(f"{exc} 请核实初始化前备份 {backup}") from exc
        plan.pop("confirmation")
        return dict(
            plan, status="saved", verified=True, backup_sha256=sha256(current.raw).hexdigest(),
            reason="已写入并核对空 GPT 双表和保护 MBR，尚未创建分区",
        )
