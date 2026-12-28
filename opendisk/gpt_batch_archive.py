"""Validate a bounded OpenDisk archive without extracting paths or trusting offsets."""

from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
import re
import struct
from uuid import UUID
from zipfile import BadZipFile, ZIP_STORED, ZipFile

from . import export_target as target, gpt_batch as batch, gpt_edit as edit
from . import gpt_snapshot as gps, image

MAX_ARCHIVE = 545 << 20
MAX_MANIFEST = 128 << 10
MAX_PREFIX = 17 << 20


def _require(condition):
    if not condition:
        raise ValueError("统一备份的结构、范围或摘要校验失败，请选择原始 .odbak 备份")


def _hex(value):
    _require(isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value))
    return bytes.fromhex(value)


def _directory(stream, length):
    # Bound the directory *before* ZipFile allocates entries. OpenDisk writes
    # a single disk, no comment, no ZIP64, no leading or trailing bytes.
    _require(48 <= length <= MAX_ARCHIVE)
    tail = image.read_at(stream, length - 42, 42)
    signature, disk, start, count, total, size, offset, comment = struct.unpack_from(
        "<4s4H2IH", tail, 20,
    )
    _require(signature == b"PK\x05\x06" and tail[:4] != b"PK\x06\x07"
             and disk == start == comment == 0 and 3 <= count == total <= edit.MAX_OPERATIONS + 2
             and size <= 4096 and offset + size + 22 == length)
    return count, offset


def _members(stream, archive, count, end):
    # Only accept the forward-only ZIP_STORED framing used by _Writer.
    # Check local headers and descriptors as well as the central directory.
    entries = archive.infolist()
    _require(len(entries) == count and archive.start_dir == end)
    cursor = 0
    names = []
    for member in entries:
        name = member.filename
        _require(re.fullmatch(r"gpt\.bin|manifest\.json|fat32-[1-9][0-9]{0,2}\.bin", name)
                 and name == member.orig_filename and name not in names
                 and member.header_offset == cursor and not member.extra and not member.comment
                 and member.compress_type == ZIP_STORED and member.flag_bits == 8
                 and member.compress_size == member.file_size <= MAX_PREFIX)
        header = image.read_at(stream, cursor, 30 + len(name))
        _require(header[:4] == b"PK\x03\x04" and header[6:10] == b"\x08\0\0\0"
                 and header[14:26] == bytes(12)
                 and header[26:] == struct.pack("<HH", len(name), 0) + name.encode("ascii"))
        cursor += len(header) + member.file_size
        _require(cursor + 16 <= end and image.read_at(stream, cursor, 16) == struct.pack(
            "<4sIII", b"PK\x07\x08", member.CRC, member.file_size, member.file_size,
        ))
        cursor += 16
        names.append(name)
    _require(cursor == end and names[0] == "gpt.bin" and names[-1] == "manifest.json"
             and entries[-1].file_size <= MAX_MANIFEST)
    return names


def _replay(layout, manifest):
    """Reconstruct normalized inputs. Compare *every* derived field afterwards."""
    rows = manifest["operations"]
    _require(isinstance(rows, list) and 1 <= len(rows) <= edit.MAX_OPERATIONS)
    legacy = manifest["version"] == 1
    stamp = b"" if legacy else _hex(manifest["plan_stamp"])
    kinds = {guid: kind for kind, guid in edit.TYPES.items()}
    ops, ids = [], {}
    for idx, row in enumerate(rows, 1):
        _require(isinstance(row, dict))
        action = row["action"]
        if action == "create":
            if legacy:
                _require(isinstance(row["partition_guid"], str))
                ids[idx] = UUID(row["partition_guid"])
            op = dict(action=action, start=row["start"], length=row["length"], name=row["name"],
                      kind=kinds[row["type_guid"]], alignment=row["alignment"])
        elif action == "delete":
            op = dict(action=action, slot=row["slot"], partition_guid=row["partition_guid"])
        else:
            _require(action == "format")
            op = dict(action=action, label=row["label"])
            if row["create_index"] is None:
                op.update(slot=row["slot"], partition_guid=row["partition_guid"])
            else:
                op.update(create_index=row["create_index"])
        ops.append(op)
    plan = edit.Session(layout, stamp)._plan(ops, legacy_ids=ids)
    _require(plan.formats and edit._canonical(rows) == edit._canonical(plan.queue))
    return plan


@dataclass(frozen=True)
class Prefix:
    member: str
    before: bytes
    after: bytes


@dataclass(frozen=True)
class Backup:
    version: int
    binding: bytes
    plan: edit.Plan
    prefixes: tuple
    uncovered: str | None
    digest: str

    def match(self, disk):
        gps._check_source(disk)
        if (disk.sector, disk.size) != (self.plan.layout.sector, self.plan.layout.size):
            raise ValueError("备份与镜像容量或扇区大小不同，请核对 512 / 4096 B 设置")
        if gps._binding(disk) != self.binding:
            raise ValueError("统一备份仅适用于原镜像，文件身份不匹配")


def _inspect(archive, names, digest, cancel):
    raw = archive.read("manifest.json")
    m = json.loads(raw)
    _require(isinstance(m, dict) and edit._canonical(m) == raw)
    version = m["version"]
    _require(type(version) is int and version in (1, 2))
    extra = {"plan_stamp", "uncovered_sha256"} if version == 2 else set()
    _require(set(m) == {
        "version", "sector", "size", "binding", "gpt_sha256", "expected_gpt_sha256",
        "gpt_regions", "operations", "prefixes",
    } | extra)
    if version == 2:
        _hex(m["uncovered_sha256"])
    n, size = m["sector"], m["size"]
    _require(type(n) is type(size) is int)
    gps._geometry(n, size)
    _require(archive.getinfo("gpt.bin").file_size == 3*n + 2*gps.TABLE)
    raw = archive.read("gpt.bin")
    _require(sha256(raw).hexdigest() == m["gpt_sha256"])
    split = 2*n + gps.TABLE
    layout = gps.Layout(n, size, raw[:n], raw[n:split], raw[split:])
    layout.require_healthy()
    _require(edit._canonical(m["gpt_regions"]) == edit._canonical(batch._regions(layout)))
    plan = _replay(layout, m)
    _require(sha256(plan.layout.raw).hexdigest() == m["expected_gpt_sha256"])
    rows = m["prefixes"]
    _require(isinstance(rows, list) and len(rows) == len(plan.formats) == len(names)-2)
    prefixes = []
    for row, volume, member in zip(rows, plan.formats, names[1:-1]):
        gps._checkpoint(cancel)
        _require(isinstance(row, dict) and member == f"fat32-{volume.slot}.bin"
                 and archive.getinfo(member).file_size == volume.prefix)
        before = sha256(archive.read(member)).digest()
        after = _hex(row["expected_sha256"])
        if version == 2:
            serial = batch._serial(plan.session.stamp, before, volume)
            _require(sha256(volume.metadata(serial)).digest() == after)
        expected = dict(member=member, slot=volume.slot, partition_guid=volume.guid,
                        offset=volume.start, length=volume.prefix,
                        sha256=before.hex(), expected_sha256=after.hex())
        _require(edit._canonical(expected) == edit._canonical(row))
        prefixes.append(Prefix(member, before, after))
    return Backup(version, _hex(m["binding"]), plan, tuple(prefixes), m.get("uncovered_sha256"), digest)


@contextmanager
def locked(disk, path, cancel=None):
    """Pin and verify once. Do not let ZIP/parser errors escape as UI tracebacks."""
    gps._check_source(disk)
    gps._checkpoint(cancel)
    with target.pinned_image(path) as path, target.locked_file(path, "rb") as stream:
        ident = image.identity(stream)
        length = ident[2]
        count, end = _directory(stream, length)
        try:
            archive = ZipFile(stream, "r")
        except (BadZipFile, UnicodeError, ValueError, NotImplementedError, struct.error) as exc:
            raise ValueError("统一备份的 ZIP 目录损坏") from exc
        with archive:
            try:
                names = _members(stream, archive, count, end)
                digest = sha256()
                for pos in range(0, length, batch.CHUNK):
                    gps._checkpoint(cancel)
                    digest.update(image.read_at(stream, pos, min(batch.CHUNK, length-pos)))
                saved = _inspect(archive, names, digest.hexdigest(), cancel)
            except (BadZipFile, KeyError, TypeError, IndexError, AttributeError, UnicodeError,
                    OverflowError, RecursionError, NotImplementedError, struct.error, EOFError) as exc:
                raise ValueError("统一备份损坏或清单无效") from exc
            saved.match(disk)
            yield saved, archive, path, ident
