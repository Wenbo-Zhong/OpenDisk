"""Cross-process diagnosis after a forced exit on private unmounted RAW images."""

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import pytest

from opendisk import gpt_batch_undo, image, mcp_server
from test_fat_format import MIB, digest, prepared
from test_gpt_batch_interfaces import batch
from test_gpt_repair_interfaces import ROOT, cli
from test_mcp import TOOLS

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Local Windows RAW images")
TOOL = "diagnose_batch_recovery"
COMMAND = "recover-batch"


# End the child without exception unwinding. A normal raised exception would
# enter the live process's rollback path, leaving no interruption to inspect.
CRASH = """
import json, os, sys
from opendisk import gpt_edit, gpt_repair, image

disk = image.raw_source(sys.argv[1], int(sys.argv[2]))
ops = json.loads(sys.argv[3])
plan = gpt_edit.begin(disk, local=True).plan(ops)
stop_at = int(sys.argv[4])
count = 0
write = gpt_repair._write

def interrupted(stream, pos, data):
    global count
    count += 1
    if count != stop_at:
        return write(stream, pos, data)
    if count == 2:
        write(stream, pos, data)
    else:
        stream.seek(pos)
        half = len(data)//2
        assert stream.write(data[:half]) == half
        stream.flush()
        os.fsync(stream.fileno())
    os._exit(73)

gpt_repair._write = interrupted
gpt_edit.save(disk, ops, plan.confirmation(disk))
"""


@pytest.fixture
def private_state(monkeypatch):
    # Leave room for a digest plus extension on Windows without long paths.
    with TemporaryDirectory() as local:
        monkeypatch.setenv("LOCALAPPDATA", local)
        yield Path(local)


@pytest.fixture
def folder(private_state):
    with TemporaryDirectory() as temp:
        yield Path(temp)


def interrupt(folder, n=512, stop_at=2):
    disk = prepared(folder, n=n)
    before = digest(disk.path)
    ops = batch(40 if n == 512 else 272)
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", CRASH,
         str(disk.path), str(n), json.dumps(ops), str(stop_at)],
        cwd=ROOT, capture_output=True, timeout=75,
    )
    assert proc.returncode == 73, proc.stderr
    archive, = folder.glob("*.odbak")
    assert digest(disk.path) != before
    disk = image.inspect(disk.path, n)
    if stop_at == 2:
        # Both tables have valid CRCs, but describe different layouts.
        assert disk.gpt_health["mirror_agreement"] is False and not disk.parts
    return disk, archive, before


@pytest.mark.parametrize("n, stop_at", [(512, 2), (4096, 5)])
def test_recovery_cli(folder, private_state, n, stop_at):
    disk, archive, original = interrupt(folder, n, stop_at)
    before = {p: digest(p) for p in folder.iterdir()}
    logs = {p: digest(p) for p in private_state.rglob("*.odlog")}
    assert logs

    def run(*args, code=0):
        return cli(disk.path, archive, "--sector", n, *args, command=COMMAND, code=code)

    report = run("--progress")
    assert report["status"] == "ready" and report["direction"] == "save"
    assert report["sector"] == n and report["size"] == disk.size
    assert report["journal_verified"] and report["payload_verified"]
    assert report["snapshot_sha256"] == before[archive].hex()
    assert report["write_bytes"] == sum(w["length"] for w in report["writes"]) > 0
    if stop_at == 5:
        assert any(r["slot"] and r["state"] == "partial" for r in report["regions"])
    token = report["confirmation"]
    backup = Path(report["backup_path"])
    assert not backup.exists()
    assert run("--con", token, code=2) is None
    assert run("--confirm", "0"*64, code=1) is None
    assert {p: digest(p) for p in folder.iterdir()} == before
    assert {p: digest(p) for p in private_state.rglob("*.odlog")} == logs
    done = run("--confirm", token, "--progress")
    assert done["status"] == "saved" and done["verified"]
    assert "confirmation" not in done and done["writes"] == report["writes"]
    assert Path(done["backup_path"]) == backup and digest(backup).hex() == done["backup_sha256"]
    assert digest(disk.path) == original and digest(archive) == before[archive]
    assert image.inspect(disk.path, n).gpt_health["mirror_agreement"]
    restored = run()
    assert restored["status"] == "original" and "confirmation" not in restored


def test_recovery_cli_rechecks_outside_writes(folder):
    disk, archive, _ = interrupt(folder)
    plan = cli(disk.path, archive, command=COMMAND)
    with disk.path.open("r+b") as f:
        f.seek(16*MIB)
        f.write(b"keep this newer data")
    changed = {p: digest(p) for p in folder.iterdir()}
    check = cli(disk.path, archive, command=COMMAND, code=1)
    assert check["status"] == "blocked" and check["payload_verified"] is False
    assert "confirmation" not in check and not check["writes"]
    cli(disk.path, archive, "--confirm", plan["confirmation"], command=COMMAND, code=1)
    assert {p: digest(p) for p in folder.iterdir()} == changed


def test_recovery_cli_without_local_journal(folder, tmp_path, monkeypatch):
    disk, archive, _ = interrupt(folder)
    token = cli(disk.path, archive, command=COMMAND)["confirmation"]
    before = {p: digest(p) for p in folder.iterdir()}
    missing = tmp_path / "other-profile"
    missing.mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(missing))
    report = cli(disk.path, archive, command=COMMAND, code=1)
    assert report["status"] == "blocked" and not report["journal_verified"]
    assert "confirmation" not in report and not report["writes"]
    cli(disk.path, archive, "--confirm", token, command=COMMAND, code=1)
    assert not list(missing.iterdir())
    assert {p: digest(p) for p in folder.iterdir()} == before


@pytest.mark.parametrize("n", [512, 4096])
def test_recovery_mcp_limits(folder, n, monkeypatch):
    from opendisk import gpt_recovery, recovery_log

    disk, archive, _ = interrupt(folder, n)
    server = mcp_server.create_server([disk.path], sector=n, batch_backups=[("img-1", archive)])
    archive.rename(folder/"moved.odbak")
    calls = []
    read = image.read_at

    def record(stream, pos, length):
        calls.append((pos, length))
        return read(stream, pos, length)

    def reject(*args, **kwargs):
        pytest.fail("MCP cannot enter local recovery or reopen the archive")

    monkeypatch.setattr(image, "read_at", record)
    monkeypatch.setattr(gpt_batch_undo, "authorize", reject)
    monkeypatch.setattr(recovery_log, "read", reject)
    for name in ("execute", "preflight"):
        monkeypatch.setattr(gpt_recovery, name, reject)
    asyncio.run(server.call_tool(TOOL, dict(source_id="img-1", limit=1)))
    assert calls == [(0, n), (n, n+16384), (disk.size-n-16384, n+16384)]


def test_recovery_stdio(folder):
    from opendisk import gpt_recovery

    disk, archive, _ = interrupt(folder)
    bound = gpt_batch_undo.authorize(disk, archive)
    token = gpt_recovery.preflight(disk, archive)["confirmation"]
    before = {p: digest(p) for p in folder.iterdir()}
    exe = os.getenv("OPENDISK_MCP_EXE")
    args = [] if exe else ["-B", "-X", "utf8", str(ROOT/"start_mcp.py")]
    params = StdioServerParameters(
        command=str(Path(exe).resolve()) if exe else sys.executable,
        args=[*args, "--image", str(disk.path), "--batch-backup", "img-1", str(archive)],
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
            assert "45056" in tool.description and "unchecked" in tool.description
            query = dict(source_id="img-1", limit=3)
            rows, skip = [], 0
            while skip is not None:
                reply = await client.call_tool(TOOL, dict(query, skip=skip))
                expected = gpt_recovery.diagnose(disk, bound, skip=skip, limit=3)
                assert not reply.isError and reply.structuredContent == expected, reply.content
                report = reply.structuredContent
                assert report["status"] == "preview" and report["snapshot_sha256"] == before[archive].hex()
                assert report["journal_verified"] is report["payload_verified"] is None
                assert not report["writes"] and not report["write_bytes"]
                assert {"confirmation", "backup_path", "snapshot_path"}.isdisjoint(report)
                for secret in (str(folder), disk.name, archive.name, token):
                    assert secret not in str(reply.content)
                assert 1 <= len(report["regions"]) <= 3
                rows.extend(report["regions"])
                skip = report["next_skip"]
                assert skip is None or skip == len(rows) <= 165
            assert len(rows) == report["total_regions"]
            assert any(r["state"] == "planned" for r in rows)
            assert any(r["state"] == "original" for r in rows)
            assert [r["state"] for r in rows if r["slot"]] == ["unchecked"]*5
            for invalid in (
                dict(source_id="img-2"), dict(source_id=str(archive)), dict(skip=-1),
                dict(skip=True), dict(skip=166), dict(limit=False), dict(limit=101),
            ):
                assert (await client.call_tool(TOOL, query | invalid)).isError
            attempt = await client.call_tool(TOOL, dict(
                query, local=True, confirm=token, snapshot=str(archive), save=True,
            ))
            assert attempt.isError or attempt.structuredContent == gpt_recovery.diagnose(disk, bound, limit=3)

    asyncio.run(asyncio.wait_for(check(), timeout=75))
    assert {p: digest(p) for p in folder.iterdir()} == before
