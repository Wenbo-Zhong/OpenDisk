"""Generate client snippets without editing any client settings."""

import json
from pathlib import Path
import sys


def client_config(disk=None, *, toml=False, index_path=None, part=None):
    if getattr(sys, "frozen", False):
        program = Path(sys.executable).with_name("OpenDisk-MCP.exe")
        args = []
    else:
        program = Path(sys.executable)
        args = [str(Path(__file__).resolve().parents[1] / "start_mcp.py")]
    if disk and disk.path:
        args.extend(["--image", str(disk.path), "--sector", str(disk.sector)])
        if index_path:
            args.extend(
                ["--index", "img-1", str(part or 0), str(Path(index_path).absolute())]
            )
    command = str(program)
    if toml:
        return (
            "[mcp_servers.opendisk]\ncommand = "
            + json.dumps(command, ensure_ascii=False)
            + "\nargs = "
            + json.dumps(args, ensure_ascii=False)
        )
    return json.dumps(
        {"mcpServers": {"opendisk": {"command": command, "args": args}}},
        indent=2,
        ensure_ascii=False,
    )
