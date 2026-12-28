"""Untrusted ZIP data cannot supply a target range, receipt, or restore authority."""

from copy import deepcopy
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from opendisk import gpt_batch_undo as undo, gpt_edit as edit, image
from test_fat_format import MIB, SLOT, GUID, digest, prepared
from test_gpt_edit import create
from test_gpt_repair import WINDOWS

pytestmark = WINDOWS


class Forward(io.BytesIO):
    def seek(self, *_):
        raise OSError("forward only")


def encode(members, *, compression=0):
    output = Forward()
    with ZipFile(output, "w", compression=compression) as z:
        for name, data in members:
            z.writestr(name, data)
    return output.getvalue()


@pytest.fixture
def case(tmp_path):
    with TemporaryDirectory(dir=tmp_path) as folder:
        disk = prepared(Path(folder))
        ops = [dict(action="delete", slot=SLOT, partition_guid=GUID), create(1, 40, "格式化"),
               dict(action="format", create_index=2, label="data")]
        plan = edit.begin(disk, local=True).plan(ops)
        result = edit.save(disk, ops, plan.confirmation(disk))
        path = Path(result["backup_path"])
        with ZipFile(path) as z:
            members = [(n, z.read(n)) for n in z.namelist()]
        raw = path.read_bytes()
        before = digest(disk.path)
        yield image.inspect(disk.path), path, result["undo_proof"], members
        assert digest(disk.path) == before and path.read_bytes() == raw


def test_corrupt_archive_boundaries(case):
    disk, path, proof, members = case
    raw = path.read_bytes()
    invalid = path.with_name("invalid.odbak")
    descriptor = raw.index(b"PK\x07\x08")
    bad_descriptor = raw[:descriptor] + b"!" + raw[descriptor+1:]
    fat = members[1]
    with pytest.warns(UserWarning, match="Duplicate"):
        duplicate = encode([members[0], fat, fat, members[2]])
    corrupt = bytearray(raw)
    corrupt[512] ^= 1
    for data in (
        b"", raw[:30], raw[:-1], raw+b"\0", b"!" + raw, corrupt, bad_descriptor, duplicate,
        encode(members, compression=ZIP_DEFLATED),
        encode([members[0], ("../fat32-1.bin", fat[1]), members[2]]),
        encode([members[0], ("fat32-2.bin", fat[1]), members[2]]),
        encode([members[0], (fat[0], fat[1][:-1]), members[2]]),
        encode([members[0], members[2]]), encode(members[::-1]),
        encode(members + [("more", b"")]),
        encode(members[:-1]+[("manifest.json", b" "*((128<<10)+1))]),
        raw[:-10] + struct.pack("<I", 0xFFFFFFFF) + raw[-6:],
        raw[:-42] + b"PK\x06\x07" + raw[-38:],
    ):
        invalid.write_bytes(data)
        with pytest.raises(ValueError):
            undo.preflight(disk, invalid, proof)
    assert set(path.parent.iterdir()) == {path, disk.path, invalid}


def test_consistent_zip_crc_cannot_supply_offsets(case):
    disk, path, proof, members = case
    modified = path.with_name("modified.odbak")
    raw = members[-1][1]
    manifest = json.loads(raw)
    assert manifest["version"] == 2
    for keys, value in (
        (("prefixes", 0, "offset"), 0), (("prefixes", 0, "length"), 1 << 40),
        (("prefixes", 0, "slot"), True), (("prefixes", 0, "member"), "gpt.bin"),
        (("prefixes", 0, "expected_sha256"), "0"*64), (("prefixes", 0, "sha256"), "1"*64),
        (("gpt_regions", 2, "offset"), 0), (("operations", 2, "create_index"), True),
        (("operations", 2, "first_lba"), 0), (("operations", 1, "partition_guid"), GUID),
        (("operations", 2, "label"), "CHANGED"), (("binding",), "f"*64),
        (("plan_stamp",), "0"*64), (("sector",), 512.0), (("version",), True),
        (("expected_gpt_sha256",), "f"*64), (("gpt_sha256",), "2"*64),
        (("operations",), [{}]*33), (("other",), True), (("version",), 1),
    ):
        edited = deepcopy(manifest)
        parent = edited
        for key in keys[:-1]:
            parent = parent[key]
        parent[keys[-1]] = value
        modified.write_bytes(encode(members[:-1] + [("manifest.json", edit._canonical(edited))]))
        with pytest.raises(ValueError):
            undo.authorize(disk, modified)
    for invalid in (b'{"version":2,'+raw[1:], b"["*2000 + b"]"*2000, b"\xff"):
        modified.write_bytes(encode(members[:-1]+[("manifest.json", invalid)]))
        with pytest.raises(ValueError):
            undo.authorize(disk, modified)
    # Recompute a structurally valid ZIP around forged uncovered-data evidence.
    manifest["uncovered_sha256"] = "c"*64
    modified.write_bytes(encode(members[:-1]+[("manifest.json", edit._canonical(manifest))]))
    report = undo.preflight(disk, modified)
    assert report["archive_verified"] and not report["payload_verified"]
    assert "confirmation" not in report
    with pytest.raises(ValueError, match="凭据"):
        undo.preflight(disk, modified, proof)
    assert set(path.parent.iterdir()) == {path, disk.path, modified}


def test_legacy_never_authorizes_writes(case):
    disk, path, proof, members = case
    legacy = path.with_name("legacy.odbak")
    m = json.loads(members[-1][1])
    del m["plan_stamp"], m["uncovered_sha256"]
    m["version"] = 1
    legacy.write_bytes(encode(members[:-1] + [("manifest.json", edit._canonical(m))]))
    report = undo.preflight(disk, legacy)
    assert report["archive_version"] == 1 and report["status"] == "preview"
    assert report["proof_verified"] is report["payload_verified"] is None
    token = undo.preflight(disk, path, proof)["confirmation"]
    for supplied in ("", proof, sha256(legacy.read_bytes()).hexdigest()):
        assert "confirmation" not in undo.preflight(disk, legacy, supplied)
        with pytest.raises(ValueError):
            undo.execute(disk, legacy, supplied, token)
    assert set(path.parent.iterdir()) == {path, disk.path, legacy}


def test_after_save_changed_gap_even_before_preview(case):
    disk, path, proof, _ = case
    stat = disk.path.stat()
    # Change just one sector outside the formatted volume, restore mtime, reopen.
    with disk.path.open("r+b") as f:
        f.seek(MIB//2)
        original = f.read(512)
        f.seek(MIB//2)
        f.write(b"!"*512)
    os.utime(disk.path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    disk = image.inspect(disk.path)
    after = digest(disk.path)
    report = undo.preflight(disk, path)
    assert report["archive_verified"] and report["payload_verified"] is False
    assert "confirmation" not in report and report["status"] == "preview"
    with pytest.raises(ValueError, match="范围外"):
        undo.preflight(disk, path, proof)
    assert set(path.parent.iterdir()) == {path, disk.path} and digest(disk.path) == after
    with disk.path.open("r+b") as f:
        f.seek(MIB//2)
        f.write(original)
