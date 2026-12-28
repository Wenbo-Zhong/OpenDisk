"""Exercise the three new local actions and their bounded read-only counterparts."""
import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import pytest

from opendisk import fat_format, gpt_init, gpt_undo, gpt_snapshot, gpt_edit, image
from test_gpt_edit import create
from test_gpt_repair_interfaces import ROOT, cli

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Local Windows handles")


@pytest.mark.parametrize("sector", [512, 4096])
def test_actions_smoke(tmp_path, sector):
    exe = os.getenv("OPENDISK_GUI_EXE")
    command = [str(Path(exe).resolve())] if exe else [sys.executable, str(ROOT/"start_gui.py")]
    run = subprocess.run(
        [*command, "--smoke-test-disk-actions", str(sector)],
        cwd=tmp_path, capture_output=True, timeout=120,
    )
    assert run.returncode == 0, run.stderr
    assert not list(tmp_path.iterdir())


def blank(path):
    with path.open("xb") as f:
        f.truncate(48 << 20)


def test_local_plan_and_confirmation(tmp_path):
    path = tmp_path / "新镜像.img"
    blank(path)
    assert cli(path, command="init-gpt", code=2) is None
    plan = cli(path, "--sector", 512, command="init-gpt")
    assert plan["zero_verified"] and plan["write_bytes"] == 1536
    assert set(tmp_path.iterdir()) == {path}
    assert cli(path, "--sector", 4096, "--confirm", plan["confirmation"],
               command="init-gpt", code=1) is None
    assert cli(path, "--sector", 512, "--confirm", plan["confirmation"],
               command="init-gpt")["verified"]
    base = sha256(path.read_bytes()).digest()
    ops = ["--operation", json.dumps(create(1, 40))]

    def save():
        preview = cli(path, *ops, command="edit-gpt")
        return cli(path, *ops, "--confirm", preview["confirmation"], command="edit-gpt")

    result = save()
    undo = [result["backup_path"], "--proof", result["undo_proof"]]
    preview = cli(path, *undo, command="undo-gpt")
    assert preview["changes"][0]["restore"] is None
    assert cli(path, *undo, "--confirm", preview["confirmation"], command="undo-gpt")["verified"]
    assert sha256(path.read_bytes()).digest() == base
    saved = save()
    guid = saved["operations"][0]["partition_guid"]
    flags = ["--slot", 1, "--partition-guid", guid, "--label"]
    preview = cli(path, *flags, "test", command="format-fat32")
    assert preview["label"] == "TEST" and not Path(preview["backup_path"]).exists()
    before = path.read_bytes()
    assert cli(path, *flags, "other", "--confirm", preview["confirmation"],
               command="format-fat32", code=1) is None
    assert path.read_bytes() == before
    report = cli(path, *flags, "test", "--confirm", preview["confirmation"], command="format-fat32")
    assert report["verified"] and report["status"] == "saved"
    after = path.read_bytes()
    start = report["start"]
    end = start + report["write_bytes"]
    assert before[:start] == after[:start] and before[end:] == after[end:]
    assert after[start+82:start+90] == b"FAT32   "
    assert cli(path, saved["backup_path"], "--proof", saved["undo_proof"],
               command="undo-gpt", code=1) is None


def test_actions_stdio(tmp_path):
    path = tmp_path / "source.img"
    other = tmp_path / "blank.img"
    blank(path)
    blank(other)
    disk = image.inspect(path)
    gpt_init.execute(disk, gpt_init.preflight(disk)["confirmation"])
    disk = image.inspect(path)
    ops = [create(1, 40), create(42, 1)]
    plan = gpt_edit.begin(disk, local=True).plan(ops)
    saved = gpt_edit.save(disk, ops, plan.confirmation(disk))
    disk = image.inspect(path)
    snap = gpt_snapshot.authorize(disk, saved["backup_path"])
    guid = plan.queue[0]["partition_guid"]
    before = {p: sha256(p.read_bytes()).hexdigest() for p in tmp_path.iterdir()}
    exe = os.getenv("OPENDISK_MCP_EXE")
    args = [] if exe else [str(ROOT/"start_mcp.py")]
    args += ["--image", str(path), "--image", str(other), "--gpt-snapshot", "img-1", saved["backup_path"]]
    server = StdioServerParameters(
        command=str(Path(exe).resolve()) if exe else sys.executable, args=args, cwd=tmp_path,
    )

    async def run():
        async with stdio_client(server) as (r, w), ClientSession(r, w) as client:
            await client.initialize()
            tools = {t.name: t for t in (await client.list_tools()).tools}
            init = "preview_gpt_init"
            undo = "preview_gpt_undo"
            fmt = "preview_fat32_format"
            a, b = dict(source_id="img-1"), dict(source_id="img-2")
            volume = dict(a, slot=1, partition_guid=guid, label="disk")
            for name, params, expected in (
                (init, b, gpt_init.diagnose(image.inspect(other))),
                (init, a, gpt_init.diagnose(disk)),
                (undo, dict(a, limit=1), gpt_undo.diagnose(disk, snap, limit=1)),
                (undo, dict(a, limit=1, skip=1), gpt_undo.diagnose(disk, snap, limit=1, skip=1)),
                (fmt, volume, fat_format.diagnose(disk, 1, guid, "disk")),
            ):
                tool = tools[name]
                assert tool.annotations.readOnlyHint and not tool.annotations.destructiveHint
                forbidden = {"proof", "confirmation", "confirm", "path", "backup_path", "save", "undo_proof"}
                assert forbidden.isdisjoint(tool.inputSchema["properties"])
                res = await client.call_tool(name, params)
                assert not res.isError and res.structuredContent == expected, res.content
                assert forbidden.isdisjoint(res.structuredContent) and path.name not in str(res.content)
                res = await client.call_tool(name, dict(params, save=True, confirm="a"*64))
                assert res.isError or res.structuredContent == expected
            for name, params in (
                (undo, b), (undo, dict(a, limit=101)), (init, dict(source_id=str(path))),
                (fmt, dict(volume, slot=True)), (fmt, dict(volume, slot=2)),
                (fmt, dict(volume, label="toolonglabel")), (fmt, dict(volume, label="a/b")),
            ):
                assert (await client.call_tool(name, params)).isError

    asyncio.run(asyncio.wait_for(run(), timeout=75))
    assert {p: sha256(p.read_bytes()).hexdigest() for p in tmp_path.iterdir()} == before
