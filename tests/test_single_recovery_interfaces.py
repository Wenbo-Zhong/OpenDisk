"""Exercise the recovery CLI and the host-bound read-only MCP tool on private RAW files."""

import asyncio
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import pytest

from opendisk import image, mcp_server, recovery_log
from test_fat_format import GUID, MIB, SLOT, digest, prepared
from test_gpt_edit import create, delete, synthetic
from test_gpt_init import blank
from test_gpt_repair import WINDOWS
from test_gpt_repair_interfaces import ROOT, cli
from test_mcp import TOOLS
from test_single_recovery_faults import crash

pytestmark = WINDOWS
COMMAND = "recover-operation"
TOOL = "diagnose_operation_recovery"


@pytest.fixture
def folder(monkeypatch):
    with TemporaryDirectory() as local, TemporaryDirectory() as temp:
        monkeypatch.setenv("LOCALAPPDATA", local)
        yield Path(temp)


def interrupted(folder, operation, n=512):
    work = folder / operation
    work.mkdir()
    if operation == "edit":
        path = work / "重新划分.img"
        path.write_bytes(synthetic(n))
        args, step, cut = [delete(), create(3, 5)], 2, 24
    elif operation == "init":
        path = blank(work, n).path
        args, step, cut = [], 2, 24
    else:
        path = prepared(work, n).path
        args, step, cut = [SLOT, GUID, "RECOVER"], 1, 512
    original = digest(path)
    disk = crash(path, operation, json.dumps(args), step, cut, sector=n)
    backup, = work.glob("*.odgpt" if operation == "edit" else "*.bak")
    assert original != digest(path)
    return disk, backup, original


def fingerprints(folder):
    return {p: digest(p) for root in (folder, Path(os.environ["LOCALAPPDATA"]))
            for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("operation,n", [("edit", 512), ("init", 4096), ("format", 4096)])
def test_operation_recovery_cli(folder, operation, n):
    disk, source, original = interrupted(folder, operation, n)
    before = fingerprints(folder)

    def run(*args, code=0):
        return cli(disk.path, source, "--sector", n, *args, command=COMMAND, code=code)

    plan = run("--progress")
    assert plan["status"] == "ready" and plan["operation"] == operation
    assert plan["journal_verified"] and plan["payload_verified"]
    assert plan["sector"] == n and plan["size"] == disk.size
    assert any(row["state"] == "partial" for row in plan["regions"])
    assert plan["write_bytes"] == sum(w["length"] for w in plan["writes"]) > 0
    token = plan["confirmation"]
    rescue = Path(plan["backup_path"])
    assert not rescue.exists()
    assert run("--con", token, code=2) is None
    assert run("--confirm", "0"*64, code=1) is None
    assert fingerprints(folder) == before
    result = run("--confirm", token, "--progress")
    assert result["status"] == "saved" and result["verified"]
    assert result["writes"] == plan["writes"] and "confirmation" not in result
    assert Path(result["backup_path"]) == rescue and digest(rescue).hex() == result["backup_sha256"]
    assert digest(disk.path) == original and digest(source) == before[source]
    restored = run()
    assert restored["status"] == "original" and "confirmation" not in restored


@pytest.mark.parametrize("operation", ["edit", "init", "format"])
def test_operation_recovery_cli_preserves_later_data(folder, operation):
    disk, source, _ = interrupted(folder, operation)
    plan = cli(disk.path, source, command=COMMAND)
    with disk.path.open("r+b") as stream:
        stream.seek(2*MIB)
        stream.write(b"later file")
    before = fingerprints(folder)
    denied = cli(disk.path, source, command=COMMAND, code=1)
    assert denied["status"] == "blocked" and not denied["writes"] and "confirmation" not in denied
    cli(disk.path, source, "--confirm", plan["confirmation"], command=COMMAND, code=1)
    assert fingerprints(folder) == before


@pytest.mark.parametrize("n", [512, 4096])
def test_operation_recovery_mcp_limits(folder, monkeypatch, n):
    from opendisk import single_recovery

    disk, source, _ = interrupted(folder, "format", n)
    pair = ("img-1", source)
    for invalid in ([pair, pair], [("img-2", source)]):
        with pytest.raises(ValueError):
            mcp_server.create_server([disk.path], sector=n, operation_backups=invalid)
    calls = []
    read = image.read_at

    def record(stream, pos, length):
        calls.append((pos, length))
        return read(stream, pos, length)

    def reject(*args, **kwargs):
        pytest.fail("MCP cannot access a local journal or enter local recovery")

    monkeypatch.setattr(recovery_log, "read", reject)
    monkeypatch.setattr(recovery_log, "record", reject)
    for name in ("preflight", "execute"):
        monkeypatch.setattr(single_recovery, name, reject)
    server = mcp_server.create_server([disk.path], sector=n, operation_backups=[pair])
    source.rename(folder / "moved.bak")
    monkeypatch.setattr(single_recovery, "authorize", reject)
    monkeypatch.setattr(image, "read_at", record)
    asyncio.run(server.call_tool(TOOL, dict(source_id="img-1", limit=1)))
    assert calls == [(0, n), (n, n+16384), (disk.size-n-16384, n+16384)]


def test_operation_recovery_stdio(folder):
    from opendisk import single_recovery

    exe = os.getenv("OPENDISK_MCP_EXE")
    args = [] if exe else ["-B", "-X", "utf8", str(ROOT/"start_mcp.py")]
    cases = {}
    for i, operation in enumerate(("edit", "init", "format"), 1):
        disk, source, _ = interrupted(folder, operation)
        key = f"img-{i}"
        args.extend(["--image", str(disk.path), "--operation-backup", key, str(source)])
        cases[key] = operation, disk, source, single_recovery.authorize(disk, source)
    args.extend(["--image", str(blank(folder).path)])
    params = StdioServerParameters(
        command=str(Path(exe).resolve()) if exe else sys.executable, args=args, cwd=folder,
    )
    before = fingerprints(folder)

    async def check():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as client:
            await client.initialize()
            tools = {t.name: t for t in (await client.list_tools()).tools}
            assert set(tools) == TOOLS
            tool = tools[TOOL]
            assert tool.annotations.readOnlyHint and not tool.annotations.destructiveHint
            assert set(tool.inputSchema["properties"]) == {"source_id", "skip", "limit"}
            assert "45056" in tool.description and "unchecked" in tool.description
            images = (await client.call_tool("list_sources", {})).structuredContent["images"]
            assert [i.get("operation_backup", False) for i in images] == [True, True, True, False]
            for key, (op, disk, source, bound) in cases.items():
                query = dict(source_id=key, limit=3)
                rows, skip = [], 0
                while skip is not None:
                    reply = await client.call_tool(TOOL, dict(query, skip=skip))
                    expected = single_recovery.diagnose(disk, bound, skip=skip, limit=3)
                    assert not reply.isError and reply.structuredContent == expected, reply.content
                    report = reply.structuredContent
                    assert report["operation"] == op and report["status"] == "preview"
                    assert report["journal_verified"] is report["payload_verified"] is None
                    assert not report["writes"] and not report["write_bytes"]
                    assert {"confirmation", "snapshot_path", "backup_path"}.isdisjoint(report)
                    assert all(value not in str(reply.content) for value in (str(folder), disk.name, source.name))
                    assert 1 <= len(report["regions"]) <= 3
                    rows.extend(report["regions"])
                    skip = report["next_skip"]
                    assert skip is None or skip == len(rows) <= 165
                assert len(rows) == report["total_regions"]
                if op == "format":
                    assert [row["state"] for row in rows if row["slot"]] == ["unchecked"]*5
                extra = await client.call_tool(TOOL, dict(query, save=True, confirm="1"*64, path=str(source)))
                assert extra.isError or extra.structuredContent == single_recovery.diagnose(disk, bound, limit=3)
            for invalid in (
                dict(source_id="img-4"), dict(source_id=str(folder)), dict(skip=-1), dict(skip=True),
                dict(skip=166), dict(limit=0), dict(limit=101), dict(limit=True),
            ):
                assert (await client.call_tool(TOOL, dict(source_id="img-1") | invalid)).isError

    asyncio.run(asyncio.wait_for(check(), timeout=90))
    assert fingerprints(folder) == before
