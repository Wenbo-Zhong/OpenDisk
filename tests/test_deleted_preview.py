"""Only preview deleted extents when the whole file is marked free."""

import asyncio
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import time

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from opendisk.allocation import assess
from opendisk.image import inspect
from opendisk.preview import preview
from test_exfat import group, rotate_sum, sample
from test_ntfs import file, resident
from test_preview import fragmented_ntfs


def deleted_ntfs(status):
    raw = fragmented_ntfs(deleted=True)
    bits = bytearray([255] * 16)
    bits[10] &= ~1  # First run at LCN 80.
    if status != "conflict":
        bits[11] &= ~4  # Second run at LCN 90.
    raw[16 * 512 : 18 * 512] = file(6, "$Bitmap", extra=resident(128, bits))
    if status == "unknown":
        raw[16 * 512 + 510] ^= 1
    return raw, 51 * 512


def deleted_exfat(status):
    raw = sample()
    base = 25 * 512
    for i in range(1, 15):
        raw[base + i * 32] = 0xA0
    struct.pack_into("<IQ", raw, base + 20, 6, 13)
    struct.pack_into("<I", raw, 24 * 512 + 6 * 4, 0xFFFFFFFF)
    raw[29 * 512] = 0x1B | (0x80 if status == "conflict" else 0)
    if status == "unknown":
        raw[base + 32] = 0x81  # Ambiguous bitmap.
    entry = group("test.bin", 8, 520)
    struct.pack_into("<Q", entry, 40, 515)
    struct.pack_into("<H", entry, 2, rotate_sum(entry[:2] + entry[4:], 16))
    for i in (0, 32, 64):
        entry[i] &= 127
    raw[26 * 512 : 26 * 512 + 96] = entry
    raw[31 * 512 : 33 * 512] = b"a" * 512 + b"b" * 512
    return raw, 26 * 512


IMAGES = (deleted_ntfs, deleted_exfat)
STATES = ("free", "conflict", "unknown")


def check_candidate(result):
    assert result["deleted"] and result["engine"] == "dissect.util"
    assert "候选" in result["note"] and "空闲" in result["note"]
    assert bytes.fromhex(result["hex"]) == b"a" * 512 + b"bbb" + bytes(5)


@pytest.mark.parametrize("make", IMAGES)
@pytest.mark.parametrize("status", STATES)
def test_deleted_preview(tmp_path, make, status):
    raw, offset = make(status)
    path = tmp_path / "候选.img"
    path.write_bytes(raw)
    disk = inspect(path)
    assert assess(disk, offset)["status"] == status
    if status == "free":
        result = preview(disk, offset, length=4096)
        check_candidate(result)
        cmd = [sys.executable, "-X", "utf8", "-m", "opendisk", "preview"]
        out = subprocess.check_output(
            cmd + [str(path), str(offset), "--length", "4096"]
        )
        assert json.loads(out) == result
    else:
        # A one-byte request must still check the second cluster.
        with pytest.raises(ValueError, match="分配位图"):
            preview(disk, offset, length=1)
    assert path.read_bytes() == raw


@pytest.mark.parametrize("make", IMAGES)
@pytest.mark.parametrize("status", ["free", "conflict"])
def test_deleted_gui(tmp_path, monkeypatch, make, status):
    wx = pytest.importorskip("wx")
    from opendisk import gui

    app = wx.GetApp() or wx.App(False)
    monkeypatch.setattr(gui.Frame, "reload", lambda self: None)
    path = tmp_path / "view.img"
    raw, offset = make(status)
    path.write_bytes(raw)
    frame = gui.Frame()

    def wait(done):
        deadline = time.monotonic() + 8
        while not done() and time.monotonic() < deadline:
            app.Yield()
            time.sleep(0.01)
        assert done()

    try:
        frame.disks = [inspect(path)]
        frame.sources.rebuild()
        frame.select(0)
        frame.browse_files()
        wait(lambda: frame.records is not None)
        frame.query.SetValue("test.bin")
        app.Yield()
        panel = frame.records
        (row,) = panel.visible
        assert row["entry_offset"] == offset and panel.peek.IsEnabled()
        panel.load_preview()
        wait(lambda: panel.pending is None)
        value = panel.content.GetValue()
        if status == "free":
            assert "候选" in value and "62 62 62 00 00 00 00 00" in value
        else:
            assert "分配位图" in value and "61 61 61" not in value
        assert panel.peek.IsEnabled() and panel.check.IsEnabled()
    finally:
        frame.Close()
        app.Yield()


def test_deleted_mcp(tmp_path):
    exe = os.getenv("OPENDISK_MCP_EXE")
    args = [] if exe else [str(Path(__file__).resolve().parents[1] / "start_mcp.py")]
    cases = []
    for make in IMAGES:
        for status in STATES:
            raw, offset = make(status)
            path = tmp_path / f"{make.__name__}-{status}.img"
            path.write_bytes(raw)
            args.extend(["--image", str(path)])
            cases.append((status, offset))
    command = str(Path(exe).resolve()) if exe else sys.executable
    params = StdioServerParameters(command=command, args=args, cwd=tmp_path)

    async def exercise():
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                for i, (status, offset) in enumerate(cases, 1):
                    record = {"source_id": f"img-{i}", "entry_offset": offset}
                    allocation = await session.call_tool("check_allocation", record)
                    assert allocation.structuredContent["status"] == status
                    length = 4096 if status == "free" else 1
                    result = await session.call_tool(
                        "preview_file", dict(record, length=length)
                    )
                    if status == "free":
                        assert not result.isError
                        check_candidate(result.structuredContent)
                    else:
                        assert result.isError and "分配位图" in result.content[0].text

    asyncio.run(asyncio.wait_for(exercise(), timeout=60))


@pytest.mark.parametrize(
    "broken", ["mft_inside", "bitmap_self", "incomplete", "short_size"]
)
def test_refuse_inconsistent_ntfs(tmp_path, broken):
    from test_allocation import runs

    raw, offset = deleted_ntfs("free")
    bits = bytearray([255] * 16)
    bits[10] &= ~1
    bits[11] &= ~4
    if broken == "mft_inside":
        bits[2] &= ~1  # Internal MFT cluster, not the first or the last.
    if broken == "bitmap_self":
        bits[8] &= ~64
    if broken == "incomplete":
        raw[offset : offset + 1024] = file(18, "bad", flags=0, extra=runs(80, 800))
    raw[70 * 512 : 70 * 512 + 16] = bits
    bitmap = runs(70, 15 if broken == "short_size" else 16)
    raw[16 * 512 : 18 * 512] = file(6, "$Bitmap", extra=bitmap)
    path = tmp_path / "bad-bitmap.img"
    path.write_bytes(raw)
    disk = inspect(path)
    assert assess(disk, offset)["status"] == "unknown"
    with pytest.raises(ValueError, match="分配位图"):
        preview(disk, offset, length=1)


def test_deleted_exfat_noncontiguous(tmp_path):
    raw, offset = deleted_exfat("free")
    entry = group("chain", 8, 520)
    entry[33] = 1
    struct.pack_into("<H", entry, 2, rotate_sum(entry[:2] + entry[4:], 16))
    for i in [0, 32, 64]:
        entry[i] &= 127
    raw[offset : offset + 96] = entry
    path = tmp_path / "chain.img"
    path.write_bytes(raw)
    disk = inspect(path)
    assert assess(disk, offset)["status"] == "unknown"
    with pytest.raises(ValueError, match="非连续"):
        preview(disk, offset, length=1)
