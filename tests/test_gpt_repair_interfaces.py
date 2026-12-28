"""Exercise source CLI and real stdio clients on disposable GPT images."""

import asyncio
import json
import os
from pathlib import Path
import signal
import subprocess
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from opendisk.image import inspect
from test_gpt_repair import sample


ROOT = Path(__file__).resolve().parents[1]


def cli(path, *args, code=0, command="repair-gpt"):
    proc = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "opendisk",
            command,
            str(path),
            *map(str, args),
        ],
        cwd=ROOT,
        capture_output=True,
        timeout=30,
    )
    assert proc.returncode == code and b"Traceback" not in proc.stderr, (
        proc.stdout,
        proc.stderr,
    )
    return json.loads(proc.stdout) if proc.stdout else None


@pytest.mark.parametrize(
    "args", [("--part", 1), ("--confirm",), ("--con", "token"), ("--sector", 1024)]
)
def test_reject_invalid_cli(tmp_path, args):
    path = tmp_path / "image.raw"
    path.write_bytes(bytes(512))
    assert cli(path, *args, code=2) is None
    assert path.read_bytes() == bytes(512) and list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize(
    "args",
    [("--sector", 512), ("--device-number", 1), ("--con", "token"), ("--confirm",)],
)
def test_virtual_cli_requires_file_and_exact_confirmation(tmp_path, args):
    path = tmp_path / "sample.vhd"
    assert cli(path, *args, command="repair-virtual-gpt", code=2) is None
    assert not path.exists()


def test_virtual_cli_dispatch(tmp_path, monkeypatch):
    """Mock the block backend. Never attach or open a device in this test."""
    from opendisk import __main__, virtual_gpt

    path = str(tmp_path / "虚拟 盘.vhdx")
    args = ["opendisk", "repair-virtual-gpt", path]
    previous = signal.getsignal(signal.SIGINT)
    plan = dict(status="ready", vhd_path=path, device_number=7, confirmation="token")
    calls = []

    def review(source):
        assert signal.getsignal(signal.SIGINT) == previous
        calls.append(("preflight", source))
        return plan

    def execute(source, confirmation):
        assert signal.getsignal(signal.SIGINT) == signal.SIG_IGN
        calls.append(("execute", source, confirmation))
        if confirmation != "token":
            raise ValueError("确认码无效")
        return dict(status="repaired", vhd_path=source, device_number=7)

    monkeypatch.setattr(virtual_gpt, "preflight", review)
    monkeypatch.setattr(virtual_gpt, "execute", execute)
    monkeypatch.setattr(sys, "argv", args)
    # Verify this dispatcher's serialized result independently of process-wide
    # stdout changes during wx.App teardown. The VM test uses real CLI pipes.
    output = []
    monkeypatch.setattr(__main__, "print", output.append, raising=False)
    __main__.main()
    assert json.loads(output.pop()) == plan
    assert calls == [("preflight", path)]
    monkeypatch.setattr(sys, "argv", [*args, "--confirm", "token"])
    __main__.main()
    assert signal.getsignal(signal.SIGINT) == previous
    assert json.loads(output.pop()) == dict(
        status="repaired", vhd_path=path, device_number=7
    )
    assert calls[-1] == ("execute", path, "token")
    monkeypatch.setattr(sys, "argv", [*args, "--confirm", "wrong"])
    with pytest.raises(ValueError, match="确认码"):
        __main__.main()
    assert signal.getsignal(signal.SIGINT) == previous
    assert calls[-1] == ("execute", path, "wrong")
    plan = dict(status="blocked", vhd_path=path, device_number=7)
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit) as blocked:
        __main__.main()
    assert blocked.value.code == 1
    assert json.loads(output.pop()) == plan and not output


@pytest.mark.skipif(os.name != "nt", reason="Local repair requires Windows")
@pytest.mark.parametrize("sector,side", [(512, "primary"), (4096, "backup")])
def test_repair_cli(tmp_path, sector, side):
    path = tmp_path / "临时 盘.img"
    original = sample(sector, damaged=side)
    path.write_bytes(original)
    args = ("--sector", sector)
    plan = cli(path, *args)
    assert plan["status"] == "ready" and plan["target"] == side
    token = plan["confirmation"]
    backup = Path(plan["backup_path"])
    assert token and backup.parent == tmp_path and not backup.exists()
    assert cli(path, *args, "--confirm", "bad", code=1) is None
    assert path.read_bytes() == original and list(tmp_path.iterdir()) == [path]
    result = cli(path, *args, "--confirm", token)
    assert result["status"] == "repaired" and "confirmation" not in result
    assert Path(result["backup_path"]) == backup
    offset = plan["offset"]
    saved = original[offset : offset + plan["length"]]
    assert backup.read_bytes() == saved
    repaired = sample(sector, damaged=None)
    assert path.read_bytes() == repaired
    assert inspect(path).gpt_health["mirror_agreement"] is True
    assert cli(path)["status"] == "healthy"
    assert cli(path, *args, "--confirm", token, code=1) is None
    assert path.read_bytes() == repaired and backup.read_bytes() == saved


@pytest.mark.skipif(os.name != "nt", reason="Local repair requires Windows")
def test_repair_cli_requires_new_confirmation(tmp_path):
    path = tmp_path / "disk.img"
    path.write_bytes(sample())
    token = cli(path)["confirmation"]
    changed = sample(damaged="backup")
    path.write_bytes(changed)
    assert cli(path, "--confirm", token, code=1) is None
    assert path.read_bytes() == changed and list(tmp_path.iterdir()) == [path]


def test_gpt_repair_stdio(tmp_path):
    paths = [tmp_path / f"private-{i}.img" for i in range(3)]
    originals = [sample(), sample(4096, damaged=None), bytes(512 * 128)]
    # Even a valid RAW layout must not be repairable under a container name.
    paths.extend([tmp_path / "private-disk.VHD", tmp_path / "private-disk.VhDx"])
    originals.extend([sample(), sample(4096)])
    exe = os.getenv("OPENDISK_MCP_EXE")
    args = [] if exe else [str(ROOT / "start_mcp.py")]
    for path, data in zip(paths, originals):
        path.write_bytes(data)
        args.extend(["--image", str(path)])
    params = StdioServerParameters(
        command=str(Path(exe).resolve()) if exe else sys.executable,
        args=args,
        cwd=tmp_path,
    )
    token = "not-a-token"
    if os.name == "nt":
        expected = cli(paths[0])
        token = expected.pop("confirmation")
        expected.pop("backup_path")
        assert cli(paths[2], code=1)["status"] == "blocked"
        for path in paths[3:]:
            assert cli(path, code=1) is None

    async def run():
        async with stdio_client(params) as (r, w), ClientSession(r, w) as client:
            await client.initialize()
            name = "preflight_gpt_repair"
            tools = {t.name: t for t in (await client.list_tools()).tools}
            assert not {
                "repair_gpt",
                "execute_gpt_repair",
                "repair_virtual_gpt",
                "preflight_virtual_gpt",
            } & tools.keys()
            tool = tools[name]
            assert "VHD/VHDX" in tool.description and "RAW" in tool.description
            assert tool.annotations.readOnlyHint and not tool.annotations.destructiveHint
            assert set(tool.inputSchema["properties"]) == {"source_id"}
            for i, status in enumerate(("ready", "healthy", "blocked"), 1):
                result = await client.call_tool(name, {"source_id": f"img-{i}"})
                assert not result.isError, result.content
                data = result.structuredContent
                assert data["status"] == status
                assert set(data) == {
                    "status",
                    "reason",
                    "sector",
                    "size",
                    "source",
                    "target",
                    "offset",
                    "length",
                    "writes",
                    "write_bytes",
                }
                assert "private-" not in str(result.content)
                assert len(data["writes"]) <= 2
                assert all(set(w) == {"offset", "length"} for w in data["writes"])
                if status == "ready":
                    if os.name == "nt":
                        assert data == expected
                    # Extra fields may be dropped by FastMCP. Even a valid local
                    # token cannot turn this tool into a writer.
                    attempt = await client.call_tool(
                        name,
                        {
                            "source_id": "img-1",
                            "path": str(paths[2]),
                            "local": True,
                            "confirm": token,
                        },
                    )
                    assert attempt.isError or attempt.structuredContent == data
            for source_id in ("img-4", "img-5"):
                denied = await client.call_tool(name, {"source_id": source_id})
                assert denied.isError and "VHD" in str(denied.content)
                assert "private-" not in str(denied.content)
            for bad in ("img-6", str(paths[0])):
                assert (await client.call_tool(name, {"source_id": bad})).isError
            assert [p.read_bytes() for p in paths] == originals
            assert set(tmp_path.iterdir()) == set(paths)
            paths[1].write_bytes(originals[0])
            assert (await client.call_tool(name, {"source_id": "img-2"})).isError
            # Losing the approved image must not leak its path through an OS error.
            paths[0].rename(tmp_path / "unavailable.img")
            missing = await client.call_tool(name, {"source_id": "img-1"})
            assert missing.isError and paths[0].name not in str(missing.content)

    asyncio.run(asyncio.wait_for(run(), timeout=60))
