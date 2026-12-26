"""A single exFAT gallery through source CLI, real MCP stdio and wx."""

import asyncio
from contextlib import closing
from base64 import b64decode
from io import BytesIO
import json
import os
import subprocess
import sys
import time

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from PIL import Image
import pytest

from opendisk import catalog, image, index_file
from test_picture import volume, picture_bytes, OFFSET
from test_exfat import group
from test_ads import sample as ads, named, ENTRY
from test_index_interfaces import ROOT


def gallery(path):
    raw, offset = volume(b"")
    assert offset == OFFSET
    jpeg = picture_bytes("JPEG")
    for i, (name, data) in enumerate(
        [
            ("错配.jpg", picture_bytes()),
            ("normal.jpg", jpeg),
            ("cut.jpg", jpeg[:-180]),
            ("wide.png", picture_bytes(size=(16385, 1))),
            ("fake.png", b"only text"),
        ]
    ):
        first = 3 + i * 16
        record = offset + 96 * i
        pos = offset + (first - 2) * 512
        assert len(data) <= 16 * 512
        raw[record : record + 96] = group(name, first, len(data))
        raw[pos : pos + len(data)] = data
    path.write_bytes(raw)
    return image.inspect(path)


def cli(p, offset, *args, ok=True):
    cmd = [
        sys.executable,
        "-X",
        "utf8",
        "-m",
        "opendisk",
        "check-image",
        str(p),
        str(offset),
        *map(str, args),
    ]
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, timeout=30)
    if ok:
        assert proc.returncode == 0 and not proc.stderr, proc.stderr
        return json.loads(proc.stdout)
    assert proc.returncode and not proc.stdout and b"Traceback" not in proc.stderr


def test_picture_cli(tmp_path):
    p = tmp_path / "样本.img"
    d = gallery(p)
    before = p.read_bytes()
    idx = tmp_path / "目录.odix"
    with closing(catalog.scan(d)) as scan:
        index_file.save(scan, d, None, idx)
    result = cli(p, OFFSET, "--load-index", idx)
    assert (
        result["status"] == "decoded"
        and result["format"] == "PNG"
        and not result["extension_matches"]
    )
    assert result["thumbnail"] is None
    assert cli(p, OFFSET + 32, "--load-index", idx, ok=False) is None
    assert cli(p, OFFSET, "--stream-id", 1, ok=False) is None
    assert cli(p, OFFSET, "--load-index", idx, "--sector", 4096, ok=False) is None
    assert p.read_bytes() == before


def test_picture_mcp(tmp_path):
    p = tmp_path / "带 空格.img"
    d = gallery(p)
    idx = tmp_path / "目录.odix"
    with closing(catalog.scan(d)) as scan:
        index_file.save(scan, d, None, idx)
    expected = [
        cli(p, OFFSET + 96 * i, "--load-index", idx, "--thumbnail") for i in range(5)
    ]
    assert [r["status"] for r in expected] == [
        "decoded",
        "decoded",
        "decode_failed",
        "not_checked",
        "not_checked",
    ]
    assert expected[3]["reason"] == "pixel_budget"
    bad = tmp_path / "overlap.img"
    bad.write_bytes(volume(picture_bytes(), first=2)[0])
    q = tmp_path / "stream.img"
    q.write_bytes(ads("free", [named("tiny.png", picture_bytes(size=(16, 16)))]))
    other = image.inspect(q)
    stream = catalog.list_streams(other, ENTRY)["streams"][0]["stream_id"]
    before = [f.read_bytes() for f in (p, idx, bad, q)]
    exe = os.getenv("OPENDISK_MCP_EXE")
    args = [] if exe else [str(ROOT / "start_mcp.py")]
    args += [
        "--image",
        str(p),
        "--index",
        "img-1",
        "0",
        str(idx),
        "--image",
        str(bad),
        "--image",
        str(q),
    ]

    async def run():
        params = StdioServerParameters(
            command=exe or sys.executable, args=args, cwd=tmp_path
        )
        async with (
            stdio_client(params) as (read, write),
            ClientSession(read, write) as client,
        ):
            await client.initialize()

            async def call(name="check_image", reject=False, **kw):
                result = await client.call_tool(name, kw)
                assert bool(result.isError) == reject, result.content
                return result.structuredContent

            scan = await call("open_scan", source_id="img-1", use_saved=True)
            key = dict(source_id="img-1", scan_id=scan["scan_id"])
            rows = (await call("list_files", **key, sort="scan"))["files"]
            assert len(rows) == 5
            for row, ref in zip(rows, expected, strict=True):
                value = await call(
                    **key, entry_offset=row["entry_offset"], thumbnail=True
                )
                assert value == ref
                if value["thumbnail"]:
                    with Image.open(
                        BytesIO(b64decode(value["thumbnail"]["base64"]))
                    ) as im:
                        im.load()
                        assert im.size == (256, 160)
            assert (await call(source_id="img-1", entry_offset=OFFSET))[
                "thumbnail"
            ] is None
            invalid = await call(source_id="img-2", entry_offset=OFFSET, thumbnail=True)
            assert invalid["reason"] == "invalid_mapping" and invalid["bytes_read"] == 0
            await call(
                reject=True,
                source_id="img-2",
                entry_offset=OFFSET,
                scan_id=scan["scan_id"],
            )
            await call(reject=True, **key, entry_offset=OFFSET + 1)
            await call(reject=True, **key, entry_offset=OFFSET, thumbnail="yes")
            candidate = await call(
                source_id="img-3", entry_offset=ENTRY, stream_id=stream
            )
            assert candidate == cli(q, ENTRY, "--stream-id", stream)
            assert candidate["deleted"] and candidate["status"] == "decoded"
            await call("close_scan", **key)
            await call(reject=True, **key, entry_offset=OFFSET)

    asyncio.run(asyncio.wait_for(run(), timeout=105))
    assert [f.read_bytes() for f in (p, idx, bad, q)] == before


def test_picture_dialog(tmp_path, monkeypatch):
    wx = pytest.importorskip("wx")
    from opendisk.gui import Frame
    from opendisk.picture_dialog import PictureDialog

    app = wx.GetApp() or wx.App(False)
    p = tmp_path / "图集.img"
    d = gallery(p)
    before = p.read_bytes()
    frame = Frame(load_devices=False)
    errors = []
    monkeypatch.setattr(wx, "MessageBox", lambda m, *a, **k: errors.append(m))

    def wait(cond):
        end = time.monotonic() + 14
        while not cond() and time.monotonic() < end:
            app.Yield()
            time.sleep(0.02)
        assert cond(), errors

    try:
        frame.disks = [d]
        frame.sources.rebuild()
        frame.select(0)
        frame.browse_files()
        wait(lambda: frame.records and not frame.search_stop)
        panel = frame.records
        assert panel.picture_btn.IsEnabled()
        with PictureDialog(panel, OFFSET, None) as dlg:
            dlg.cancel()
            wait(lambda: not dlg.pending)
            assert dlg.result["reason"] == "cancelled" and not dlg.result["thumbnail"]
        with PictureDialog(panel, OFFSET, None) as dlg:
            wait(lambda: not dlg.pending)
            assert dlg.result == cli(p, OFFSET, "--thumbnail")
            assert "不符" in dlg.details.GetValue() and "通过" in dlg.status.GetLabel()
            assert dlg.bitmap.GetBitmap().GetWidth() == 256
        with PictureDialog(panel, OFFSET + 192, None) as dlg:
            wait(lambda: not dlg.pending)
            assert "失败" in dlg.status.GetLabel() and dlg.result["thumbnail"] is None
        assert not errors
    finally:
        frame.Close()
        app.Yield()
    assert before == p.read_bytes()


def test_gallery_smoke(tmp_path):
    p = tmp_path / "图集.img"
    gallery(p)
    before = p.read_bytes()
    result = subprocess.run(
        [sys.executable, str(ROOT / "start_gui.py"), "--smoke-test-picture", str(p)],
        cwd=tmp_path,
        timeout=75,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    assert p.read_bytes() == before
