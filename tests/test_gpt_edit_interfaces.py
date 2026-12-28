"""Cross-check edit-gpt and the read-only MCP preview using a real SDK client."""

import asyncio
import json
import os
from pathlib import Path
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import pytest

from opendisk import gpt_edit as edit, image
from test_gpt_edit import check_tsk, create, delete, prepare, synthetic
from test_gpt_repair_interfaces import ROOT, cli

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Local Windows handles")


def run(disk, ops, *args, code=0):
    options = [v for op in ops for v in ("--operation", json.dumps(op, ensure_ascii=False))]
    return cli(
        disk.path, "--sector", disk.sector, *options, *args, command="edit-gpt", code=code
    )


@pytest.mark.parametrize("n",[512,4096])
def test_cli_confirm_full_queue(tmp_path, n):
    raw = synthetic(n)
    d, base = prepare(tmp_path, raw)
    current = run(d,[])
    assert current["status"] == "unchanged" and "confirmation" not in current
    assert current["regions"][1]["slot"] == 8
    ops = [delete(), create(3,5)]
    report = run(d,ops)
    token = report.pop("confirmation")
    backup = Path(report.pop("backup_path"))
    assert report == base.plan(ops).report()
    assert run(d,ops,"--con",token,code=2) is None
    changed = [ops[0],ops[1] | {"alignment":"sector"}]
    assert run(d,changed,"--confirm",token,code=1) is None
    assert run(d,ops[:1],"--confirm",token,code=1) is None
    assert list(tmp_path.iterdir()) == [d.path] and d.path.read_bytes() == raw
    result = run(d,ops,"--confirm",token)
    assert result["verified"] and result["status"] == "saved" and backup.exists()
    assert report["after_sha256"] == result["after_sha256"]
    assert set(tmp_path.iterdir()) == {d.path,backup}
    assert "confirmation" not in result
    check_tsk(d.path,n,[(3,5),(10,2)])
    assert run(d,ops,"--confirm",token,code=1) is None


def test_reject_bad_cli(tmp_path):
    d, _ = prepare(tmp_path,synthetic())
    for argument in (
        '{"action":"delete","slot":1,"slot":8}', '[', 'null',
        '{"action":"create","length":512,"start":NaN}',
        '{"action":"create","name":"'+('x'*2100)+'"}',
    ):
        assert run(d, [], "--operation", argument, code=1) is None
    assert list(tmp_path.iterdir()) == [d.path]


def test_stdio_preview_only(tmp_path):
    raw = synthetic(4096)
    d, base = prepare(tmp_path,raw)
    ops = [delete(),create(3,5)]
    expected = base.plan(ops)
    params = os.getenv("OPENDISK_MCP_EXE")
    args = [] if params else [str(ROOT/"start_mcp.py")]
    args.extend(["--image",str(d.path)])
    server = StdioServerParameters(
        command=str(Path(params).resolve()) if params else sys.executable,
        args=args, cwd=tmp_path,
    )

    async def run_client():
        async with stdio_client(server) as (r,w), ClientSession(r,w) as client:
            await client.initialize()
            name = "preview_gpt_plan"
            tools = {t.name:t for t in (await client.list_tools()).tools}
            assert not {"edit_gpt","save_gpt","delete_partition","create_partition"} & tools.keys()
            tool = tools[name]
            assert tool.annotations.readOnlyHint and not tool.annotations.destructiveHint
            props = tool.inputSchema["properties"]
            assert set(props) == {"source_id","operations","skip","limit"}
            assert props["operations"]["maxItems"] == 32
            query = dict(source_id="img-1", operations=ops, limit=2)
            for skip in (0,2,4):
                response = await client.call_tool(name,query|{"skip":skip})
                assert not response.isError, response.content
                data = response.structuredContent
                assert data == expected.report(skip,2)
                assert d.name not in str(response.content)
                assert not {"backup_path","confirmation","path"} & data.keys()
            # An actual local confirmation is inert on the remote read-only tool.
            response = await client.call_tool(
                name,query|dict(confirm=expected.confirmation(d),local=True,save=True)
            )
            assert response.isError or response.structuredContent == expected.report(0,2)
            for invalid in (
                dict(source_id=str(d.path)),dict(source_id="img-2"),dict(skip=-1),
                dict(limit=101),dict(operations=ops*17),
                dict(operations=[delete()|dict(slot=True)]),
                dict(operations=[delete()|dict(slot=1)]),
                dict(operations=[create()|dict(start="1048576")]),
                dict(operations=[create()|dict(extra=True)]),
                dict(operations=[create(),create()]),
            ):
                denied = await client.call_tool(name,query|invalid)
                assert denied.isError, (invalid,denied.content)
            original = await client.call_tool(name,{"source_id":"img-1","operations":[]})
            assert original.structuredContent == base.plan([]).report()
            assert d.path.read_bytes() == raw and list(tmp_path.iterdir())==[d.path]
            d.path.rename(tmp_path/"missing")
            missing = await client.call_tool(name,query)
            assert missing.isError and d.name not in str(missing.content)

    asyncio.run(asyncio.wait_for(run_client(), timeout=75))


def test_bounded_projection(tmp_path,monkeypatch):
    d,_ = prepare(tmp_path,synthetic(4096))
    calls=[]
    read=image.read_at

    def record(f, pos, length):
        calls.append((pos,length))
        return read(f,pos,length)

    monkeypatch.setattr(image,"read_at",record)
    base = edit.begin(d,local=False)
    for ops in ([],[delete()],[delete(),create(3,5)]):
        base.plan(ops).report()
    assert calls==[(0,4096),(4096,20480),(d.size-20480,20480)]
