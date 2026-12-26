"""Free allocation bits are not proof of original recoverable content."""

import hashlib
import json
import subprocess
import sys

import pytest

from opendisk.allocation import assess
from opendisk.image import inspect
from opendisk.preview import preview
from test_deleted_preview import deleted_exfat, deleted_ntfs


@pytest.mark.parametrize("make, overwritten_offset", [
    (deleted_ntfs, 80 * 512),
    (deleted_exfat, 31 * 512),
])
def test_free_but_overwritten(tmp_path, make, overwritten_offset):
    raw, entry_offset = make("free")
    path = tmp_path / "candidate.img"
    path.write_bytes(raw)
    original = bytes.fromhex(preview(inspect(path), entry_offset, length=4096)["hex"])

    # Simulate an intervening file being created and subsequently deleted:
    # allocation bits are unchanged (free), but the old bytes are gone.
    raw[overwritten_offset:overwritten_offset + 512] = b"Z" * 512
    path.write_bytes(raw)
    before = hashlib.sha256(path.read_bytes()).digest()
    disk = inspect(path)
    assert assess(disk, entry_offset)["status"] == "free"
    result = preview(disk, entry_offset, length=4096)
    assert result["deleted"]
    assert bytes.fromhex(result["hex"]) == b"Z" * 512 + original[512:]
    assert bytes.fromhex(result["hex"]) != original
    assert "候选" in result["note"] and "无法确认是否已覆盖" in result["note"]

    cmd = [sys.executable, "-X", "utf8", "-m", "opendisk", "preview"]
    out = subprocess.check_output(cmd + [str(path), str(entry_offset), "--length", "4096"])
    assert json.loads(out) == result
    assert hashlib.sha256(path.read_bytes()).digest() == before
