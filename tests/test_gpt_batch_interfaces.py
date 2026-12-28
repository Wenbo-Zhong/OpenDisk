"""Exercise the CLI and real MCP SDK with disposable local GPT image files."""

import asyncio
from hashlib import sha256
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import pytest

from opendisk import fat, fat_format, gpt_edit, image, mcp_server
from test_fat_format import GUID, MIB, SLOT, digest, prepared
from test_gpt_edit import create
from test_gpt_edit_interfaces import run
from test_gpt_repair_interfaces import ROOT
from test_mcp import TOOLS

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Local Windows handles")

EXISTING = dict(action="format", slot=SLOT, partition_guid=GUID)
TOOL = "preview_gpt_plan"


@pytest.fixture
def folder(tmp_path):
    with TemporaryDirectory(dir=tmp_path) as path:
        yield Path(path)


def batch(length=40):
    return [
        dict(action="delete", slot=SLOT, partition_guid=GUID),
        create(1, length, "数据"),
        dict(action="format", create_index=2, label="data"),
    ]


@pytest.mark.parametrize("existing", [True, False])
def test_batch_cli(folder, existing):
    disk = prepared(folder)
    ops = [EXISTING] if existing else batch()
    before = digest(disk.path)
    report = run(disk, ops)
    token = report.pop("confirmation")
    backup = Path(report.pop("backup_path"))
    assert report == gpt_edit.begin(disk, local=True).plan(ops).report()
    assert report["status"] == "pending" and report["format_count"] == 1
    assert report["backup_kind"] == "gpt_fat32" and report["undo_supported"] is True
    assert report["digest_scope"] == "gpt_metadata"
    assert backup.suffix == ".odbak" and backup.parent == folder
    assert report["write_bytes"] == sum(w["length"] for w in report["writes"])
    fmt = report["operations"][-1]
    assert fmt["action"] == "format" and fmt["filesystem"] == "FAT32"
    assert fmt["start"] == MIB and fmt["length"] == 40*MIB
    assert fmt["label"] == ("" if existing else "DATA")
    assert fmt["write_bytes"] > fmt["cluster_size"] >= disk.sector
    region = next(row for row in report["regions"] if row["slot"] == fmt["slot"])
    assert (region["planned_filesystem"], region["planned_label"]) == ("FAT32", fmt["label"])
    if existing:
        assert (fmt["slot"], fmt["partition_guid"]) == (SLOT, GUID)
        assert report["before_sha256"] == report["after_sha256"]
        assert report["write_bytes"] == fmt["write_bytes"]
    else:
        created = report["operations"][1]
        assert (fmt["slot"], fmt["partition_guid"]) == (created["slot"], created["partition_guid"])
        assert report["write_bytes"] == fmt["write_bytes"] + 2*(16384 + disk.sector)
        assert run(disk, ops[:-1], "--confirm", token, code=1) is None
    changed = [*ops[:-1], dict(ops[-1], label="OTHER")]
    assert run(disk, changed, "--confirm", token, code=1) is None
    assert run(disk, ops, "--limit", 1, "--confirm", token, code=1) is None
    assert list(folder.iterdir()) == [disk.path] and digest(disk.path) == before
    saved = run(disk, ops, "--confirm", token)
    assert saved["status"] == "saved" and saved["verified"] and saved["formatted"] == 1
    assert saved["writes"] == report["writes"] and saved["operations"] == report["operations"]
    assert len(bytes.fromhex(saved["undo_proof"])) == 32 and "confirmation" not in saved
    assert saved["undo_proof"] != saved["backup_sha256"]
    assert saved["backup_path"] == str(backup)
    assert saved["backup_sha256"] == sha256(backup.read_bytes()).hexdigest()
    assert set(folder.iterdir()) == {disk.path, backup}
    fresh = image.inspect(disk.path)
    assert fresh.gpt_health["mirror_agreement"]
    with disk.path.open("rb") as stream:
        reader = fat.Reader(stream, MIB, 40*MIB, None)
        assert reader.filesystem == "FAT32" and not list(reader.records())
        assert image.read_at(stream, MIB + 71, 11) == (fmt["label"] or "NO NAME").encode().ljust(11)
        assert image.read_at(stream, MIB + fmt["write_bytes"], 1) == b"P"
        assert image.read_at(stream, 41*MIB, 1) == b"Q"


def test_cli_invalid_format(folder):
    disk = prepared(folder)
    before = digest(disk.path)
    for ops in (
        [dict(EXISTING, create_index=1)], [dict(EXISTING, slot=True)],
        [dict(action="format", slot=SLOT)], [dict(action="format", create_index=1)],
        [*batch()[:2], dict(action="format", create_index=1)],  # index 1 is a delete
        [*batch()[:2], dict(action="format", create_index="2")],
        [dict(EXISTING, label=None)], [dict(EXISTING, filesystem="FAT32")],
    ):
        assert run(disk, ops, code=1) is None
    duplicate = '{"action":"format","create_index":1,"create_index":2}'
    assert run(disk, batch()[:2], "--operation", duplicate, code=1) is None
    assert list(folder.iterdir()) == [disk.path] and digest(disk.path) == before


@pytest.mark.parametrize("n", [512, 4096])
def test_mcp_batch_bounded_reads(folder, n, monkeypatch):
    disk = prepared(folder, n=n)
    server = mcp_server.create_server([disk.path])
    read = image.read_at
    calls = []

    def record(stream, offset, size):
        calls.append((offset, size))
        return read(stream, offset, size)

    def reject(*args, **kwargs):
        pytest.fail("MCP must never start a local write or preflight")

    monkeypatch.setattr(image, "read_at", record)
    monkeypatch.setattr(gpt_edit, "save", reject)
    monkeypatch.setattr(fat_format, "execute", reject)
    monkeypatch.setattr(fat_format, "preflight", reject)
    for ops in ([EXISTING], batch(40 if n == 512 else 272)):
        calls.clear()
        asyncio.run(server.call_tool(TOOL, dict(source_id="img-1", operations=ops)))
        assert calls == [(0, n), (n, n + 16384), (disk.size - n - 16384, n + 16384)]
    assert list(folder.iterdir()) == [disk.path]


def test_batch_stdio(folder):
    """OPENDISK_MCP_EXE selects the frozen server. Never submit a local save."""
    disk = prepared(folder)
    before = digest(disk.path)
    base = gpt_edit.begin(disk, local=True)
    ops = batch()
    plan = base.plan(ops)
    token = plan.confirmation(disk)
    exe = os.getenv("OPENDISK_MCP_EXE")
    args = [] if exe else ["-B", "-X", "utf8", str(ROOT / "start_mcp.py")]
    server = StdioServerParameters(
        command=str(Path(exe).resolve()) if exe else sys.executable,
        args=[*args, "--image", str(disk.path)], cwd=folder,
    )

    async def check():
        async with stdio_client(server) as (r, w), ClientSession(r, w) as client:
            await client.initialize()
            tools = {t.name: t for t in (await client.list_tools()).tools}
            assert set(tools) == TOOLS
            tool = tools[TOOL]
            assert tool.annotations.readOnlyHint and not tool.annotations.destructiveHint
            props = tool.inputSchema["properties"]
            assert set(props) == {"source_id", "operations", "skip", "limit"}
            assert props["operations"]["maxItems"] == 32 and "create_index" in str(tool.inputSchema)
            assert "FAT32" in tool.description and "45056" in tool.description
            query = dict(source_id="img-1", operations=ops, limit=1)
            for skip in (0, 1):
                res = await client.call_tool(TOOL, dict(query, skip=skip))
                assert not res.isError and res.structuredContent == plan.report(skip, 1), res.content
                forbidden = {"confirmation", "path", "backup_path", "undo_proof", "backup_sha256"}
                assert forbidden.isdisjoint(res.structuredContent)
                assert disk.name not in str(res.content) and token not in str(res.content)
            # A real local confirmation must remain inert even if the SDK ignores extra keys.
            res = await client.call_tool(TOOL, dict(query, local=True, save=True, confirm=token))
            assert res.isError or res.structuredContent == plan.report(0, 1)
            created = plan.queue[1]
            by_guid = [*ops[:2], dict(
                action="format", slot=created["slot"], partition_guid=created["partition_guid"],
            )]
            res = await client.call_tool(TOOL, dict(query, operations=by_guid))
            assert not res.isError and res.structuredContent == base.plan(by_guid).report(0, 1)
            # Small, sector-aligned creates fit in the gap before the 1 MiB boundary.
            small = [dict(action="create", start=(64+i)*512, length=512) for i in range(29)]
            full = [ops[0], *small, ops[1], dict(action="format", create_index=31)]
            res = await client.call_tool(TOOL, dict(query, operations=full))
            assert not res.isError and res.structuredContent == base.plan(full).report(0, 1)
            for bad in (
                [dict(EXISTING, create_index=2)], [dict(EXISTING, slot=True)],
                [dict(EXISTING, confirm=token)], [dict(EXISTING, label="bad/label")],
                [dict(EXISTING, label=None)], [dict(EXISTING, partition_guid="0"*36)],
                [dict(action="format", slot=SLOT)], [dict(action="format", partition_guid=GUID)],
                [dict(action="format", create_index=1), *ops],
                [*ops[:2], dict(action="format", create_index=1)],
                [*ops[:2], dict(action="format", create_index="2")],
                [*ops[:2], dict(action="format", create_index=True)],
                [*ops[:2], dict(action="format", create_index=2, slot=SLOT)],
                [*full, dict(action="create", start=256*512, length=512)],
            ):
                err = await client.call_tool(TOOL, dict(query, operations=bad))
                assert err.isError, (bad, err.content)
            for actions in ([EXISTING], []):
                res = await client.call_tool(TOOL, dict(source_id="img-1", operations=actions))
                assert not res.isError and res.structuredContent == base.plan(actions).report()
            res = await client.call_tool("preview_fat32_format", dict(
                source_id="img-1", slot=SLOT, partition_guid=GUID,
            ))
            assert not res.isError and res.structuredContent == fat_format.diagnose(disk, SLOT, GUID)

    asyncio.run(asyncio.wait_for(check(), timeout=75))
    assert list(folder.iterdir()) == [disk.path] and digest(disk.path) == before
