"""Paged reads retain allocation gates, stream alignment and bounded I/O."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from opendisk import image, catalog
from opendisk.preview import preview, MAX_FILE_OFFSET
from test_preview import fragmented_ntfs, fragmented_exfat, ntfs, fat
from test_deleted_preview import deleted_ntfs, deleted_exfat


@pytest.mark.parametrize("make,entry", [(fragmented_ntfs,51*512),(fragmented_exfat,26*512)])
@pytest.mark.parametrize("start,length,expected,next_offset", [(510,4,b"aabb",514),(515,5,bytes(5),None),(512,8,b"bbb"+bytes(5),None)])
def test_fragmented_page(tmp_path,make,entry,start,length,expected,next_offset):
    path=tmp_path/"stream.img"; raw=make(); path.write_bytes(raw)
    result=preview(image.inspect(path),entry,file_offset=start,length=length)
    assert bytes.fromhex(result["hex"])==expected
    assert result["file_offset"]==start and result["next_offset"]==next_offset
    assert path.read_bytes()==raw


@pytest.mark.parametrize("make",[deleted_ntfs,deleted_exfat])
def test_deleted_pages(tmp_path,make):
    path=tmp_path/"deleted.img"
    raw,entry=make("free"); path.write_bytes(raw)
    result=preview(image.inspect(path),entry,file_offset=510,length=8)
    assert bytes.fromhex(result["hex"])==b"aabbb"+bytes(3)
    assert "候选" in result["note"] and result["next_offset"]==518
    assert path.read_bytes()==raw
    raw,entry=make("conflict"); path.write_bytes(raw)
    # Even a requested logical-zero page requires the whole deleted extent gate.
    with pytest.raises(ValueError,match="分配位图"):
        preview(image.inspect(path),entry,file_offset=515,length=1)
    assert path.read_bytes()==raw


def test_resident_bounds(tmp_path):
    path=tmp_path/"resident.img"; raw=ntfs(); path.write_bytes(raw)
    disk=image.inspect(path); entry=catalog.catalog(disk,deleted=True)["files"][0]["entry_offset"]
    assert preview(disk,entry,file_offset=1,length=2)["text"]=="es"
    assert preview(disk,entry,file_offset=3,length=2)["next_offset"] is None
    for offset in (-1,4,MAX_FILE_OFFSET+1):
        with pytest.raises(ValueError):preview(disk,entry,file_offset=offset)
    assert path.read_bytes()==raw


@pytest.mark.parametrize("is32",[False,True])
def test_fat_pages(tmp_path,is32):
    path=tmp_path/"fat.img"; root=fat(path,is32,True)
    disk=image.inspect(path)
    with image.open_image(disk) as f:r=catalog.volume_reader(f,disk,1,None)
    raw=bytearray(path.read_bytes()); raw[r.data+6*512:r.data+7*512]=b"X"*512
    raw[r.data+5*512:r.data+5*512+12]=b"live content"
    raw[r.table+7*r.width:r.table+8*r.width]=b"\xff"*r.width
    path.write_bytes(raw); disk=image.inspect(path)
    result=preview(disk,root+32,1,file_offset=510,length=10)
    assert result["text"]=="XX" and result["next_offset"] is None
    with pytest.raises(ValueError,match="首簇"):
        preview(disk,root+32,1,file_offset=512)
    assert preview(disk,root+512+64,1,file_offset=5,length=7)["text"]=="content"
    assert path.read_bytes()==raw


def test_page_interfaces(tmp_path,monkeypatch):
    path=tmp_path/"paged.img"; raw=fragmented_ntfs(); path.write_bytes(raw); entry=51*512
    expected=preview(image.inspect(path),entry,file_offset=510,length=4)
    cli=subprocess.check_output([sys.executable,"-X","utf8","-m","opendisk","preview",str(path),str(entry),"--file-offset","510","--length","4"])
    assert json.loads(cli)==expected
    exe=os.environ.get("OPENDISK_MCP_EXE")
    async def check():
        params=StdioServerParameters(command=exe or sys.executable,args=([] if exe else ["-m","opendisk.mcp_server"])+["--image",str(path)],cwd=Path(__file__).resolve().parents[1])
        async with stdio_client(params) as (read,write):
            async with ClientSession(read,write) as session:
                await session.initialize()
                out=await session.call_tool("preview_file",{"source_id":"img-1","entry_offset":entry,"file_offset":510,"length":4})
                assert not out.isError and out.structuredContent==expected
    asyncio.run(check())
    wx=pytest.importorskip("wx"); from opendisk import gui
    app=wx.GetApp() or wx.App(False); monkeypatch.setattr(gui.Frame,"reload",lambda self:None)
    frame=gui.Frame()
    def wait(done):
        deadline=time.monotonic()+8
        while not done() and time.monotonic()<deadline:app.Yield();time.sleep(.01)
        assert done()
    try:
        frame.disks=[image.inspect(path)]; frame.sources.rebuild(); frame.select(0); frame.browse_files()
        wait(lambda:frame.records is not None)
        frame.query.SetValue("test.bin"); app.Yield()
        panel=frame.records; panel.file_offset.SetValue("510"); panel.load_preview(); wait(lambda:panel.pending is None)
        text=panel.content.GetValue()
        assert "文件偏移 510 B" in text and "000001FE" in text and "61 61 62 62 62 00" in text
        panel.file_offset.SetValue("abc"); panel.load_preview(); assert "十进制整数" in panel.content.GetValue()
    finally:frame.Close(); app.Yield()
    assert path.read_bytes()==raw
