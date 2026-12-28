"""Cross-check comparison reports via the source CLI and a real stdio client."""

import asyncio
import io
import os
from pathlib import Path
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from opendisk import compare
from test_compare import pair
from test_gpt_repair import sample
from test_gpt_repair_interfaces import ROOT, cli


def test_cli_only_reads_requested_bytes(tmp_path, monkeypatch):
    from opendisk import __main__

    left, right = pair(tmp_path, sample(), sample())
    opened, reads = Path.open, []

    class Audit(io.FileIO):
        def readinto(self, buffer):
            pytest.fail("Buffered read outside the comparison reader")

        def read(self, size=-1):
            reads.append((self.name, self.tell(), size))
            return super().read(size)

    def observed(path, mode="r", buffering=-1, *args, **kwargs):
        if path in (left.path, right.path):
            assert mode == "rb"
            raw = Audit(str(path), mode)
            return raw if buffering == 0 else io.BufferedReader(raw)
        return opened(path, mode, buffering, *args, **kwargs)

    monkeypatch.setattr(Path, "open", observed)
    args = ["opendisk", "compare", str(left.path), str(right.path)]
    monkeypatch.setattr(sys, "argv", args + ["--start", "0", "--length", "0"])
    with pytest.raises(ValueError):
        __main__.main()
    assert reads == []
    monkeypatch.setattr(sys, "argv", args + ["--start", "513", "--right-start", "17", "--length", "1"])
    __main__.main()
    assert reads == [(str(left.path), 513, 1), (str(right.path), 17, 1)]


def test_compare_stdio_and_cli(tmp_path):
    good, bad = sample(4096, damaged=None), sample(4096, damaged="backup")
    bad[511:514] = b"xyz"
    bad[600] = 42
    left, right = pair(tmp_path, good, bad)
    paths = [left.path, right.path, tmp_path / "denied.VHDX"]
    paths[2].write_bytes(good)

    def command(*args, code=0):
        return cli(left.path, right.path, "--sector", 4096, *args, command="compare", code=code)

    expected = []
    for options in (
        dict(region="backup"), dict(region="primary"), dict(region="mbr"),
        dict(start=511, length=128, limit=1), dict(start=511, length=128, limit=1, skip=1),
        dict(start=510, right_start=511, length=5),
    ):
        args = [item for key, value in options.items()
                for item in ("--" + key.replace("_", "-"), value)]
        report = compare.compare_images(left, right, **options)
        assert report == command(*args)
        expected.append((options, report))
    assert command("--region", "mbr", "--start", 0, code=1) is None
    assert command("--start", 1, "--length", len(good), code=1) is None
    assert command(code=1) is None

    exe = os.getenv("OPENDISK_MCP_EXE")
    args = [] if exe else [str(ROOT / "start_mcp.py")]
    for path in paths:
        args.extend(("--image", str(path)))
    params = StdioServerParameters(
        command=str(Path(exe).resolve()) if exe else sys.executable,
        args=args, cwd=tmp_path,
    )

    async def run():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as client:
            await client.initialize()
            name = "compare_images"
            tool = next(t for t in (await client.list_tools()).tools if t.name == name)
            assert tool.annotations.readOnlyHint and not tool.annotations.destructiveHint
            assert set(tool.inputSchema["properties"]) == {
                "left_id", "right_id", "region", "start", "length",
                "right_start", "skip", "limit",
            }
            assert tool.inputSchema["properties"]["limit"]["maximum"] == 100
            ids = dict(left_id="img-1", right_id="img-2")
            for options, report in expected:
                response = await client.call_tool(name, ids | options)
                assert not response.isError, response.content
                assert response.structuredContent == report
                assert not any(p.name in str(response.content) for p in paths)
            valid = ids | dict(start=0, length=512)
            for bad_args in (
                dict(left_id="img-0"), dict(right_id="img-3"),
                dict(right_id=str(left.path)), dict(start=False), dict(length=True),
                dict(region="backup"), dict(right_start=-1), dict(limit=101),
                dict(length=compare.MAX_BYTES + 1), dict(right_start=len(bad)),
            ):
                denied = await client.call_tool(name, valid | bad_args)
                assert denied.isError, (bad_args, denied.content)
            assert [p.read_bytes() for p in paths] == [good, bad, good]
            assert set(tmp_path.iterdir()) == set(paths)
            right.path.rename(tmp_path / "missing")
            response = await client.call_tool(name, valid)
            assert response.isError and right.name not in str(response.content)
            left.path.write_bytes(b"changed")
            response = await client.call_tool(name, valid)
            assert response.isError and "变化" in str(response.content)

    asyncio.run(asyncio.wait_for(run(), timeout=60))
