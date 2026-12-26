"""No device access. The binary only receives a version query or an offline database lookup."""

import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from opendisk import backend, smartmontools as sm

ROOT = Path(__file__).resolve().parents[1]


def test_release_artifacts():
    sm.verify(packaging=True)
    with tarfile.open(sm.ROOT / sm.SOURCE) as archive:
        assert b"GPL-2.0-or-later" in archive.extractfile(
            "smartmontools-7.5/smartctl.cpp"
        ).read(1024)
        for name in ("COPYING", "README", "AUTHORS", "INSTALL"):
            assert (
                archive.extractfile("smartmontools-7.5/" + name).read()
                == (sm.ROOT / (name + ".txt")).read_bytes()
            )


@pytest.mark.parametrize(
    "file", ["smartctl.exe", "drivedb.h", "drivedb-add.h", "COPYING.txt", sm.SOURCE]
)
def test_corruption_no_fallback(tmp_path, monkeypatch, file):
    for name in [*sm.PAYLOAD, *sm.DISTRIBUTION]:
        shutil.copyfile(sm.ROOT / name, tmp_path / name)
    monkeypatch.setattr(sm, "ROOT", tmp_path)
    monkeypatch.setattr(backend.shutil, "which", lambda *_: pytest.fail("PATH"))
    monkeypatch.setattr(
        backend, "run", lambda *_args, **_kw: pytest.fail("unverified program")
    )
    (tmp_path / file).write_bytes(b"not the release")
    with pytest.raises(ValueError):
        sm.verify(packaging=True)
    if file not in sm.DISTRIBUTION:
        with pytest.raises(ValueError):
            backend.smartctl_info()
        (tmp_path / file).unlink()
        if file in sm.PAYLOAD:
            with pytest.raises(ValueError):
                backend.tool("smartctl")


def test_offline_model_lookup(tmp_path):
    # -P showall MODEL performs a database match and returns the number of matches.
    result = backend.run(
        [
            sm.executable(),
            "-B",
            str(sm.ROOT / "drivedb.h"),
            "-P",
            "showall",
            "Samsung SSD 870 EVO 500GB",
        ],
        cwd=tmp_path,
    )
    assert result.returncode == 1 and b"Samsung based SSDs" in result.stdout
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "passed,label,status",
    [
        (True, "通过", 0),
        (False, "未通过", 8),
        (None, "未知", 2),
        (1, "未知", 4),
        ([], "未知", 16),
    ],
)
def test_health_arguments(monkeypatch, passed, label, status):
    data = {
        "model_name": "synthetic",
        "temperature": {"current": 42},
        "power_on_time": {"hours": 123},
        "smart_status": {"passed": passed},
        "power_cycle_count": 9,
    }

    def fake(args):
        assert args == [str(sm.ROOT / "smartctl.exe"), "-a", "-j", "/dev/pd3"]
        return subprocess.CompletedProcess(args, status, json.dumps(data).encode(), b"")

    monkeypatch.setattr(backend, "run", fake)
    result = backend.smart(3)
    assert result["原始报告"] == data and result["退出码"] == status
    assert (
        result["SMART 健康状态"] == label
        and result["温度 °C"] == 42
        and result["通电小时"] == 123
    )


@pytest.mark.parametrize("bad", [-1, True, "-t", "/dev/pd0", 0.1])
def test_invalid_number_does_not_launch(monkeypatch, bad):
    monkeypatch.setattr(backend, "run", lambda *_: pytest.fail("unexpected process"))
    with pytest.raises(ValueError):
        backend.smart(bad)


@pytest.mark.parametrize(
    "output",
    [
        b"broken",
        b"[]",
        b'{"smartctl":null}',
        b'{"smartctl":{"version":[7,4],"exit_status":0}}',
    ],
)
def test_invalid_version(monkeypatch, output):
    def fake(args, timeout):
        assert args[1:] == ["-j", "-V"] and timeout == 8
        return subprocess.CompletedProcess(args, 0, output, b"")

    monkeypatch.setattr(backend, "run", fake)
    with pytest.raises(ValueError, match="自检失败"):
        backend.smartctl_info()


def test_offline_cli_and_gui(tmp_path):
    env = os.environ.copy()
    env["PATH"] = str(tmp_path)
    (tmp_path / "smartctl.exe").write_bytes(b"not executable")
    env["PYTHONPATH"] = str(ROOT)
    result = subprocess.run(
        [sys.executable, "-m", "opendisk", "smart", "--version"],
        capture_output=True,
        env=env,
        cwd=tmp_path,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == dict(sm.info(), executed=True)
    result = subprocess.run(
        [sys.executable, str(ROOT / "start_gui.py"), "--smoke-test-smartctl"],
        capture_output=True,
        env=env,
        cwd=tmp_path,
        timeout=35,
    )
    assert result.returncode == 0, result.stderr


def test_smartctl_mcp(tmp_path):
    exe = os.getenv("OPENDISK_MCP_EXE")
    cmd = exe or sys.executable
    args = [] if exe else [str(ROOT / "start_mcp.py")]

    async def run():
        params = StdioServerParameters(command=cmd, args=args, cwd=tmp_path)
        async with stdio_client(params) as (r, w), ClientSession(r, w) as session:
            await session.initialize()
            tools = {t.name: t for t in (await session.list_tools()).tools}
            assert "smart" not in tools and "smartctl" not in tools
            tool = tools["smartctl_info"]
            assert not tool.inputSchema["properties"] and tool.annotations.readOnlyHint
            info = await session.call_tool("smartctl_info", {})
            assert not info.isError and info.structuredContent == sm.info()
            assert (
                not info.structuredContent["executed"]
                and not info.structuredContent["device_access"]
            )

    asyncio.run(asyncio.wait_for(run(), timeout=50))
