"""Local CLI and real MCP SDK client on disposable images, never devices."""

import asyncio
from hashlib import sha256
import os
from pathlib import Path
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from opendisk import gpt_snapshot as gps, image
from opendisk.mcp_server import create_server
from test_gpt_repair import sample
from test_gpt_repair_interfaces import ROOT, cli
from test_gpt_snapshot import blank, fixture

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows local snapshots")


@pytest.mark.parametrize("n", [512, 4096])
def test_cli_backup_restore(tmp_path, n):
    path, snap = tmp_path / "临时.img", tmp_path / "布局.odgpt"
    good = sample(n, damaged=None)
    path.write_bytes(good)
    args = ("--sector", n)
    assert cli(path, *args, command="backup-gpt")["status"] == "healthy"
    assert list(tmp_path.iterdir()) == [path]
    saved = cli(path, *args, "--save", snap, "--progress", command="backup-gpt")
    assert saved["snapshot_sha256"] == sha256(snap.read_bytes()).hexdigest()
    assert cli(path, *args, "--save", snap, command="backup-gpt", code=1) is None
    damaged = blank(good, n)
    path.write_bytes(damaged)

    def restore(*options, code=0):
        return cli(path, snap, *args, *options, command="restore-gpt", code=code)

    assert restore(code=1)["status"] == "blocked"
    digest = ("--sha256", saved["snapshot_sha256"])
    plan = restore(*digest)
    assert plan["status"] == "ready" and len(plan["writes"]) == 4
    assert all(not c["signature"] for c in plan["current_copies"].values())
    token = plan["confirmation"]
    assert restore(*digest, "--con", token, code=2) is None
    assert restore("--confirm", token, code=1) is None
    assert path.read_bytes() == damaged and not Path(plan["backup_path"]).exists()
    restored = restore(*digest, "--confirm", token)
    assert restored["status"] == "restored" and "confirmation" not in restored
    assert path.read_bytes() == good and restore()["status"] == "unchanged"
    assert Path(plan["backup_path"]).exists()
    assert restore(*digest, "--confirm", token, code=1) is None


def test_bounded_snapshot_read(tmp_path, monkeypatch):
    path, snapshot, good, _ = fixture(tmp_path, 4096)
    path.write_bytes(blank(good, 4096))
    d = image.raw_source(path, 4096)
    bound = gps.authorize(d, snapshot)
    calls = []
    real = image.read_at

    def read(f, start, size):
        calls.append((start, size))
        return real(f, start, size)

    monkeypatch.setattr(image, "read_at", read)
    result = gps.diagnose(d, bound)
    assert result["status"] == "compatible" and result["payload_verified"] is None
    assert calls == [(0, 4096), (4096, 20480), (len(good)-20480, 20480)]
    assert "writes" not in result and "confirmation" not in result


def test_mcp_startup_scope(tmp_path):
    path, snapshot, good, _ = fixture(tmp_path)
    other = tmp_path / "copy.img"
    other.write_bytes(good)
    for args in (
        [("img-3", snapshot)], [("img-1", snapshot)]*2, [("img-2", snapshot)],
    ):
        with pytest.raises(ValueError):
            create_server([path, other], snapshots=args)


def test_snapshot_stdio(tmp_path):
    path, snapshot, good, digest = fixture(tmp_path)
    damaged = blank(good, 512)
    path.write_bytes(damaged)
    other = tmp_path / "other.raw"
    other.write_bytes(good)
    expected = gps.preflight(image.inspect(path), snapshot, expected_sha256=digest)
    exe = os.getenv("OPENDISK_MCP_EXE")
    args = [] if exe else [str(ROOT / "start_mcp.py")]
    args += ["--image", str(path), "--image", str(other), "--gpt-snapshot", "img-1", str(snapshot)]
    params = StdioServerParameters(
        command=str(Path(exe).resolve()) if exe else sys.executable, args=args, cwd=tmp_path,
    )

    async def run():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as client:
            await client.initialize()
            name = "inspect_gpt_snapshot"
            tools = {t.name:t for t in (await client.list_tools()).tools}
            assert not {"restore_gpt", "backup_gpt", "execute_gpt_restore"} & tools.keys()
            tool = tools[name]
            assert tool.annotations.readOnlyHint and not tool.annotations.destructiveHint
            assert set(tool.inputSchema["properties"]) == {"source_id", "skip", "limit"}
            sources = (await client.call_tool("list_sources", {})).structuredContent["images"]
            assert len(sources) == 2 and sources[0]["gpt_snapshot"] and "gpt_snapshot" not in sources[1]
            args = dict(source_id="img-1", limit=1)
            rows = []
            for skip in (0, 1):
                result = await client.call_tool(name, args | {"skip":skip})
                assert not result.isError, result.content
                report = result.structuredContent
                assert report["status"] == "compatible" and report["payload_verified"] is None
                assert report["requires_digest"] and report["total_entries"] == 2
                for key in ("regions", "current_copies", "disk_guid", "snapshot_sha256"):
                    assert report[key] == expected[key]
                assert report["next_skip"] == (1 if skip == 0 else None)
                assert not {"confirmation", "snapshot_path", "backup_path", "writes"} & report.keys()
                assert snapshot.name not in str(result.content) and path.name not in str(result.content)
                rows += report["entries"]
            assert rows == expected["entries"]
            for bad in (
                dict(source_id="img-2"), dict(source_id=str(snapshot)),
                dict(skip=-1), dict(limit=True), dict(limit=101),
            ):
                assert (await client.call_tool(name, args | bad)).isError
            attempt = await client.call_tool(name, args | dict(
                confirm=expected["confirmation"], save=str(other), local=True,
            ))
            assert attempt.isError or attempt.structuredContent["status"] == "compatible"
            assert path.read_bytes() == damaged and other.read_bytes() == good
            assert sha256(snapshot.read_bytes()).hexdigest() == digest
            assert set(tmp_path.iterdir()) == {path, snapshot, other}
            path.rename(tmp_path / "missing")
            missing = await client.call_tool(name, args)
            assert missing.isError and path.name not in str(missing.content)

    asyncio.run(asyncio.wait_for(run(), timeout=75))
