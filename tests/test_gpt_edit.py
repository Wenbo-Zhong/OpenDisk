"""Disposable synthetic RAW files only. Check the complete image and independent parser."""

from concurrent.futures import CancelledError
from hashlib import sha256
import os
from pathlib import Path
import struct
from threading import Event
from types import SimpleNamespace
from uuid import UUID
import zlib

import pytest
import pytsk3 as tsk

from opendisk import gpt_edit as edit, gpt_snapshot as gps, image, partition_map
from opendisk.tsk import VolumeImage
from test_gpt_repair import recalc, sample, WINDOWS


def synthetic(n=512, slots=((8, 4, 7), (1, 10, 12)), *, dirty=False):
    """Unsorted and sparse slots. Third value in each tuple is exclusive MiB."""
    raw = sample(n, blocks=(16 << 20)//n, damaged=None)
    table = bytearray(16384)
    for slot, start, end in slots:
        i = (slot-1)*128
        struct.pack_into(
            "<16s16sQQQ72s", table, i, UUID(edit.TYPES["basic"]).bytes_le,
            UUID(int=slot).bytes_le, start*edit.MIB//n, end*edit.MIB//n-1,
            1 << 60, "同名".encode("utf-16le"),
        )
    if dirty:
        table[128+63] = 34
    for pos, header in ((n*2, n), (len(raw)-n-16384, len(raw)-n)):
        raw[pos:pos+16384] = table
        struct.pack_into("<I", raw, header+88, zlib.crc32(table))
        recalc(raw, header)
    raw[4*edit.MIB:4*edit.MIB+1024] = b"S"*1024
    return raw


def create(start=1, length=2, name="新分区"):
    return dict(action="create", start=start*edit.MIB, length=length*edit.MIB,
                name=name, alignment="mib")


def delete(slot=8):
    return dict(action="delete", slot=slot, partition_guid=str(UUID(int=slot)))


def prepare(tmp_path, raw):
    path = tmp_path / "工作 & 副本.img"
    path.write_bytes(raw)
    disk = image.inspect(path)
    return disk, edit.begin(disk, local=os.name == "nt")


def check_tsk(path, n, expected):
    with path.open("rb") as stream:
        img = VolumeImage(SimpleNamespace(f=stream, base=0, length=path.stat().st_size, cancel=None))
        vs = tsk.Volume_Info(img, type=tsk.TSK_VS_TYPE_GPT)
        assert vs.info.block_size == n
        found = [(e.start*n, e.len*n) for e in vs if e.flags & tsk.TSK_VS_PART_FLAG_ALLOC]
        assert sorted(found) == [(a*edit.MIB,b*edit.MIB) for a,b in expected]


@WINDOWS
@pytest.mark.parametrize("n", [512,4096])
def test_batch_save_with_reused_space_and_unsorted_slots(tmp_path, n):
    raw = synthetic(n, dirty=True)
    d, base = prepare(tmp_path, raw)
    assert d.parts[0].offset == 4*edit.MIB and d.parts[1].offset == 10*edit.MIB
    check_tsk(d.path,n,[(4,3),(10,2)])
    ops = [delete(), create(3,5,"复用"), create(8,2,"相邻")]
    plan = base.plan(ops)
    report = plan.report()
    assert [item["slot"] for item in plan.queue] == [8,3,4]
    assert [x["slot"] for x in report["regions"]] == [None,3,4,1,None]
    assert report["operations"][0]["partition_guid"] == delete()["partition_guid"]
    assert report["write_bytes"] == 2*(n+16384)
    assert report["status"] == "pending" and plan.layout != base.original
    assert base.plan(ops).layout == plan.layout
    assert base.plan(ops[:-1]).queue == plan.queue[:-1]
    assert base.plan([]).layout == base.original
    assert d.path.read_bytes() == raw and list(tmp_path.iterdir()) == [d.path]
    saved = edit.save(d,ops,plan.confirmation(d))
    assert saved["status"] == "saved" and saved["verified"]
    assert saved["after_sha256"] == report["after_sha256"]
    backup = Path(saved["backup_path"])
    assert sha256(backup.read_bytes()).hexdigest() == saved["backup_sha256"]
    assert gps.Snapshot.decode(backup.read_bytes()).layout == base.original
    assert set(tmp_path.iterdir()) == {d.path,backup}
    after = d.path.read_bytes()
    assert after[:n] == raw[:n]
    assert after[2*n+16384:-n-16384] == raw[2*n+16384:-n-16384]
    assert after[2*n:2*n+256] == raw[2*n:2*n+256]  # unrelated slot and nonblank unused slot
    assert after[2*n+7*128:2*n+8*128] == bytes(128)
    assert after[2*n:2*n+16384] == after[-n-16384:-n]
    assert after[n:n*2+16384] == plan.layout.primary
    assert after[-n-16384:] == plan.layout.backup
    fresh = image.inspect(d.path)
    assert fresh.gpt_health["mirror_agreement"] and [p.name for p in fresh.parts] == ["复用","相邻","同名"]
    check_tsk(d.path,n,[(3,5),(8,2),(10,2)])
    assert gps.preflight(fresh,backup)["status"] == "blocked"  # different healthy layout
    with pytest.raises(ValueError):
        edit.save(fresh,ops,plan.confirmation(d))


@pytest.mark.parametrize("n", [512,4096])
def test_gpt_range_and_empty_image(tmp_path,n):
    raw = synthetic(n, ())
    d, base = prepare(tmp_path,raw)
    (gap,) = partition_map.regions(d)
    assert gap.index is None and gap.start == n*2+16384 and gap.end == len(raw)-n-16384
    op = dict(action="create", start=gap.start, length=gap.length, name="🚲"*18, kind="esp")
    plan = base.plan([op])
    (part,) = edit.regions(plan.layout)
    assert part["first_lba"] == gap.start//n and part["last_lba"] == gap.end//n-1
    assert part["type_guid"] == edit.TYPES["esp"] and part["name"] == op["name"]
    undo = dict(action="delete", slot=1, partition_guid=part["partition_guid"])
    cancelled = base.plan([op,undo])
    assert not cancelled.changed and cancelled.report()["writes"] == []
    with pytest.raises(ValueError):
        cancelled.confirmation(d)
    for invalid in (op|dict(start=gap.start-n),op|dict(length=gap.length+n)):
        with pytest.raises(ValueError, match="可用范围"):
            base.plan([invalid])
    assert d.path.read_bytes() == raw


def test_reject_invalid_actions_and_preserve_previous(tmp_path):
    raw = synthetic()
    d, base = prepare(tmp_path,raw)
    first = base.plan([create()])
    for bad in (
        None, {}, {"action":"format"}, create(1,1), create(5,2), create(9,2),
        create()|dict(offset=1024), create()|dict(length=0), create()|dict(start=-512),
        create()|dict(start=False), create()|dict(length=512.0), create()|dict(start="1"),
        create()|dict(start=3*edit.MIB+512), create()|dict(length=1025),
        create()|dict(kind="unsupported"), create()|dict(alignment="round"),
        create(name="bad\0text"),create(name="bad\u202etext"),create(name="\ud800"),
        create(name="🖥"*19), create(name="x"*37), delete(2), delete(129),
        delete()|dict(slot=True), delete()|dict(slot=1), delete()|dict(partition_guid="a"),
        delete()|dict(other=1), {"action":"delete","slot":1},
    ):
        with pytest.raises(ValueError, match="第 2 项"):
            base.plan([create(),bad])
    with pytest.raises(ValueError, match="32"):
        base.plan([delete()]*33)
    with pytest.raises(ValueError, match="已删除"):
        base.plan([delete(),delete()])
    with pytest.raises(ValueError, match="GUID"):
        base.plan([delete(1),create(10,2),delete(1)])
    assert base.plan([create()]) == first
    assert d.path.read_bytes() == raw and list(tmp_path.iterdir()) == [d.path]


def test_full_table(tmp_path):
    raw = synthetic(slots=())
    n = 512
    entries = bytearray(16384)
    for i in range(128):
        struct.pack_into("<16s16sQQ", entries,128*i,UUID(int=555).bytes_le,
                         UUID(int=i+1).bytes_le,64+i*2,64+i*2)
    for pos,header in ((2*n,n),(len(raw)-n-16384,len(raw)-n)):
        raw[pos:pos+16384] = entries
        struct.pack_into("<I",raw,header+88,zlib.crc32(entries))
        recalc(raw,header)
    d,base = prepare(tmp_path, raw)
    assert base.plan([]).report()["total_regions"] == 257
    assert len(base.plan([]).report(200,100)["regions"]) == 57
    with pytest.raises(ValueError,match="空白"):
        base.plan([create()])
    assert base.plan([delete(22),create()]).queue[-1]["slot"] == 22


@pytest.mark.parametrize("fault",["primary","backup","mbr","conflict","device","candidate","vhd"])
def test_reject_unsupported(tmp_path,fault):
    raw = sample(damaged=fault)
    if fault == "conflict":
        raw[512+56] ^= 1
        recalc(raw,512)
    if fault == "mbr":
        raw[466] = 1
    path = tmp_path/("test.vhdx" if fault == "vhd" else "test.img")
    path.write_bytes(raw)
    disk = image.inspect(path)
    if fault == "device":
        disk.number = 1
    if fault == "candidate":
        disk = image.CandidateDisk("mock",len(raw),"GPT",512,path=path,identity=disk.identity)
    for local in (True,False):
        with pytest.raises(ValueError):
            edit.begin(disk,local=local)
    assert path.read_bytes() == raw


@WINDOWS
@pytest.mark.parametrize("fault",["token","queue","metadata","data","exists","cancel","backup"])
def test_stale_or_unsaved(tmp_path, monkeypatch, fault):
    raw = synthetic()
    d,base = prepare(tmp_path, raw)
    ops = [delete(),create()]
    plan = base.plan(ops)
    backup = plan.backup_path(d)
    token = plan.confirmation(d)
    stop = Event()
    if fault == "token":
        token = "wrong"
    elif fault == "queue":
        ops.reverse()
        assert base.plan(ops).layout != plan.layout or base.plan(ops).queue != plan.queue
    elif fault in ("metadata","data"):
        raw[0 if fault=="metadata" else edit.MIB] ^= 1
        d.path.write_bytes(raw)
        os.utime(d.path,ns=(d.path.stat().st_atime_ns,d.identity[-1]))
    elif fault == "exists":
        backup.write_bytes(b"keep")
    elif fault == "cancel":
        stop.set()
    elif fault == "backup":
        def fail(*args):
            raise OSError("verify")
        monkeypatch.setattr(gps.target.Staged,"verify",fail)
    with pytest.raises((ValueError,OSError,CancelledError)):
        edit.save(d,ops,token,cancel=stop)
    assert d.path.read_bytes() == raw
    if fault=="exists":
        assert backup.read_bytes()==b"keep"
    else:
        assert list(tmp_path.iterdir()) == [d.path]


@WINDOWS
@pytest.mark.parametrize("failure",[1,2,3,4,"check","rollback"])
def test_atomic_batch_rollback(tmp_path,monkeypatch,failure):
    raw=synthetic()
    d,base=prepare(tmp_path,raw)
    ops=[delete(),create(3,6)]
    plan=base.plan(ops)
    write=edit.repair._write
    offsets=[]

    def inject(stream,offset,data):
        offsets.append(offset)
        if len(offsets)==failure or (failure=="rollback" and len(offsets) in (3,4)):
            stream.seek(offset)
            stream.write(data[:72])
            raise OSError("short write")
        return write(stream,offset,data)

    monkeypatch.setattr(edit.repair,"_write",inject)
    if failure=="check":
        monkeypatch.setattr(edit.repair,"_plan",lambda *a:SimpleNamespace(status="blocked"))
    text="无法确认已回滚" if failure=="rollback" else "保存更改失败，已回滚"
    with pytest.raises(OSError,match=text):
        edit.save(d,ops,plan.confirmation(d))
    assert offsets==offsets[::-1] and 0 not in offsets
    assert gps.Snapshot.decode(plan.backup_path(d).read_bytes()).layout==base.original
    if failure!="rollback":
        assert d.path.read_bytes()==raw
