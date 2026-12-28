"""Local .odbak verification, explicit CLI undo and read-only MCP previews."""

import asyncio
import os
from pathlib import Path
from shutil import copyfile
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import pytest

from opendisk import gpt_batch_undo as undo, gpt_edit, image, mcp_server
from test_fat_format import MIB, SLOT, digest, prepared
from test_gpt_batch_interfaces import EXISTING, batch, folder
from test_gpt_edit_interfaces import run
from test_gpt_repair_interfaces import ROOT, cli
from test_mcp import TOOLS

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Local Windows handles")
TOOL = "preview_batch_undo"


def save(folder, sector=512):
    source = prepared(folder, n=sector)
    ops = batch(40 if sector == 512 else 272)
    plan = gpt_edit.begin(source, local=True).plan(ops)
    saved = gpt_edit.save(source, ops, plan.confirmation(source))
    return image.inspect(source.path), Path(saved["backup_path"]), saved["undo_proof"]


@pytest.mark.parametrize("existing", [False, True])
def test_batch_undo_cli(folder, existing):
    disk = prepared(folder)
    before = digest(disk.path)
    ops = [EXISTING] if existing else batch()
    preview = run(disk, ops)
    saved = run(disk, ops, "--confirm", preview["confirmation"], "--progress")
    archive = Path(saved["backup_path"])
    proof = saved["undo_proof"]
    after = digest(disk.path)
    assert after != before

    def command(*args, code=0):
        return cli(disk.path, archive, "--sector", 512, *args, command="undo-batch", code=code)

    review = command()
    assert review["status"] == "preview" and review["archive_verified"]
    assert review["archive_version"] == 2
    assert review["proof_verified"] is None and review["payload_verified"] is True
    assert review["snapshot_sha256"] == saved["backup_sha256"]
    assert {"confirmation", "backup_path", "undo_proof"}.isdisjoint(review)
    assert review["total_changes"] == (1 if existing else 2)
    formatted = [row["format"] for row in review["changes"] if row["format"]]
    assert len(formatted) == 1 and formatted[0]["slot"] == saved["operations"][-1]["slot"]
    assert review["write_bytes"] == sum(w["length"] for w in review["writes"])

    auth = ("--proof", proof)
    plan = command(*auth, "--progress")
    assert plan["status"] == "ready" and plan["proof_verified"] and plan["payload_verified"]
    assert plan["changes"] == review["changes"] and plan["writes"] == review["writes"]
    assert proof not in str(plan)
    token = plan["confirmation"]
    backup = Path(plan["backup_path"])
    assert command(*auth, "--con", token, code=2) is None
    assert command("--confirm", token, code=1) is None
    assert command("--proof", saved["backup_sha256"], "--confirm", token, code=1) is None
    assert command(*auth, "--confirm", preview["confirmation"], code=1) is None
    assert set(folder.iterdir()) == {disk.path, archive} and digest(disk.path) == after
    result = command(*auth, "--confirm", token, "--progress")
    assert result["status"] == "saved" and result["verified"]
    assert result["backup_path"] == str(backup) and digest(backup).hex() == result["backup_sha256"]
    assert {"confirmation", "undo_proof"}.isdisjoint(result)
    assert digest(disk.path) == before and digest(archive).hex() == saved["backup_sha256"]
    assert set(folder.iterdir()) == {disk.path, archive, backup}


def test_undo_cli_rechecks_after_preview(folder):
    disk, archive, proof = save(folder, 4096)
    args = (disk.path, archive, "--sector", 4096, "--proof", proof)
    plan = cli(*args, command="undo-batch")
    assert plan["status"] == "ready"
    # Simulate data arriving in a data cluster, outside the backed-up prefix.
    with disk.path.open("r+b") as f:
        f.seek(32*MIB)
        f.write(b"keep this later data")
    after = digest(disk.path)
    assert cli(*args, "--confirm", plan["confirmation"], command="undo-batch", code=1) is None
    assert digest(disk.path) == after and set(folder.iterdir()) == {disk.path, archive}


@pytest.mark.parametrize("n", [512, 4096])
def test_undo_mcp_limits(folder, n, monkeypatch):
    disk, archive, _ = save(folder, n)
    server = mcp_server.create_server([disk.path], batch_backups=[("img-1", archive)])
    # The host approved the validated contents at startup, never a path to reopen.
    archive.rename(folder/"stored.odbak")
    calls = []
    read = image.read_at

    def record(stream, start, size):
        calls.append((start, size))
        return read(stream, start, size)

    def reject(*args, **kwargs):
        pytest.fail("MCP cannot access the local undo or backup reader")

    monkeypatch.setattr(image, "read_at", record)
    for name in ("authorize", "execute", "preflight"):
        monkeypatch.setattr(undo, name, reject)
    asyncio.run(server.call_tool(TOOL, dict(source_id="img-1", limit=1)))
    assert calls == [(0, n), (n, n+16384), (disk.size-n-16384, n+16384)]


def test_undo_mcp_host_bindings(folder):
    disk, archive, _ = save(folder)
    other = folder/"copy.img"
    copyfile(disk.path, other)
    for bindings in (
        [("img-3", archive)], [("img-1", archive)]*2, [("img-2", archive)],
    ):
        with pytest.raises(ValueError):
            mcp_server.create_server([disk.path, other], batch_backups=bindings)


def test_batch_undo_stdio(folder):
    disk, archive, proof = save(folder)
    other = folder/"other.img"
    copyfile(disk.path, other)
    bound = undo.authorize(disk, archive)
    token = undo.preflight(disk, archive, proof)["confirmation"]
    before = {p: digest(p) for p in folder.iterdir()}
    exe = os.getenv("OPENDISK_MCP_EXE")
    args = [] if exe else ["-B", "-X", "utf8", str(ROOT/"start_mcp.py")]
    params = StdioServerParameters(
        command=str(Path(exe).resolve()) if exe else sys.executable,
        args=[*args, "--image", str(disk.path), "--image", str(other),
              "--batch-backup", "img-1", str(archive)],
        cwd=folder,
    )

    async def check():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as client:
            await client.initialize()
            tools = {t.name: t for t in (await client.list_tools()).tools}
            assert set(tools) == TOOLS
            tool = tools[TOOL]
            assert tool.annotations.readOnlyHint and not tool.annotations.destructiveHint
            assert set(tool.inputSchema["properties"]) == {"source_id", "skip", "limit"}
            assert "45056" in tool.description
            sources = (await client.call_tool("list_sources", {})).structuredContent["images"]
            assert sources[0]["batch_backup"] and "batch_backup" not in sources[1]
            query = dict(source_id="img-1", limit=1)
            rows = []
            for skip in (0, 1):
                reply = await client.call_tool(TOOL, dict(query, skip=skip))
                expected = undo.diagnose(disk, bound, skip=skip, limit=1)
                assert not reply.isError and reply.structuredContent == expected, reply.content
                result = reply.structuredContent
                assert result["next_skip"] == (1 if skip == 0 else None)
                assert result["archive_verified"] and result["status"] == "preview"
                assert result["proof_verified"] is None and result["payload_verified"] is None
                assert {"confirmation", "undo_proof", "backup_path", "snapshot_path"}.isdisjoint(result)
                for secret in (proof, token, archive.name, disk.name, str(folder)):
                    assert secret not in str(reply.content)
                rows.extend(result["changes"])
            assert len(rows) == 2 and len({r["slot"] for r in rows}) == 2
            assert SLOT in {r["slot"] for r in rows} and any(r["format"] for r in rows)
            for invalid in (
                dict(source_id="img-2"), dict(source_id=str(archive)), dict(skip=-1),
                dict(skip=True), dict(skip=129), dict(limit=False), dict(limit=101),
            ):
                assert (await client.call_tool(TOOL, query | invalid)).isError
            attempt = await client.call_tool(TOOL, dict(
                query, local=True, proof=proof, confirm=token, snapshot=str(archive), save=True,
            ))
            assert attempt.isError or attempt.structuredContent == undo.diagnose(disk, bound, limit=1)

    asyncio.run(asyncio.wait_for(check(), timeout=75))
    assert {p: digest(p) for p in folder.iterdir()} == before
