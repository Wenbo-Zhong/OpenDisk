"""Device policy and plan binding, without enumerating or opening a disk."""

from contextlib import contextmanager
import io
from pathlib import Path
import struct
from types import SimpleNamespace

import pytest

from opendisk import gpt_repair, image, virtual_disk as vd, virtual_gpt
from test_gpt_repair import sample

NAME = r"\\.\PhysicalDrive3"
SIZE = 128 * 512


@pytest.mark.parametrize("name", [
    "3", "PhysicalDrive3", r"\\.\PhysicalDrive0", r"\\?\PhysicalDrive3",
    r"\\.\PhysicalDrive03", r"\\.\PhysicalDrive3\foo", r"\\.\C:", "",
])
def test_number_rejected_before_storage(name, monkeypatch):
    monkeypatch.setattr(vd, "_storage", lambda *_: pytest.fail("unexpected query"))
    with pytest.raises(ValueError):
        vd.check_mapping(Path("fake.vhd"), name)


@pytest.mark.parametrize("bad", [
    {"boot": True}, {"system": True}, {"readonly": True}, {"number": 2},
    {"number": "3"}, {"offline": False}, {"offline": None}, {"system": 0},
    {"bus": 17}, {"bus": 14}, {"sector": 4096}, {"size": SIZE + 512},
])
def test_mapping_denies_unsafe_or_mismatched_device(bad, monkeypatch):
    data = dict(
        number=3, bus=15, boot=False, system=False, readonly=False,
        offline=True, sector=512, size=SIZE, partitions=1,
    )
    monkeypatch.setattr(vd, "_storage", lambda *_: data)
    assert vd.check_mapping(Path("a.vhd"), NAME, geometry=(512, SIZE)) == 3
    data.update(bad)
    with pytest.raises(ValueError):
        vd.check_mapping(Path("a.vhd"), NAME, geometry=(512, SIZE))


@pytest.mark.parametrize("code,bad", [
    (0x2D1080, struct.pack("<II", 7, 4)),
    (0x2D1080, struct.pack("<II", 2, 3)),
    (0x2D1400, bytes(28) + struct.pack("<I", 17)),
    (0x700A0, bytes(20) + struct.pack("<IQ", 4096, SIZE)),
    (0x700A0, bytes(20) + struct.pack("<IQ", 512, SIZE + 512)),
    (0x700F0, bytes(16)), (0x700F0, bytes(8) + struct.pack("<Q", 3)),
    (0x700F0, bytes(8)),
])
def test_open_handle_verified_before_transfer(code, bad, monkeypatch):
    responses = {
        0x2D1080: struct.pack("<II", 7, 3),
        0x2D1400: bytes(28) + struct.pack("<I", 15),
        0x700A0: bytes(20) + struct.pack("<IQ", 512, SIZE),
        0x700F0: bytes(8) + struct.pack("<Q", 1),
    }
    monkeypatch.setattr(vd, "ioctl", lambda k, h, c, *a: responses[c])

    def verify():
        vd._verify_handle(None, None, 3, 512, SIZE)

    verify()
    disk = vd.Sectors(None, None, verify, 512, SIZE)
    disk.seek(512)
    responses[code] = bad
    with pytest.raises(ValueError):
        disk.write(bytes(512))
    with pytest.raises(ValueError):
        disk.read(512)


@pytest.mark.parametrize("sector", [512, 4096])
def test_alignment_bounds_and_allowlist(sector):
    def never():
        pytest.fail("invalid transfer reached device")

    size = 4 << 20
    disk = vd.Sectors(None, None, never, sector, size)
    for pos in (-sector, 1, sector - 1, size + sector):
        with pytest.raises(ValueError):
            disk.seek(pos)
    disk.seek(size - sector)
    for count in (-sector, 0, sector - 1, 2 * sector):
        with pytest.raises(ValueError):
            disk.read(count)
    disk.seek(0)
    with pytest.raises(ValueError):
        disk.read((1 << 20) + sector)
    raw = sample(sector)
    plan = gpt_repair._plan(io.BytesIO(raw), sector, len(raw))
    scoped = virtual_gpt._RestrictedWriter(disk, plan)
    with pytest.raises(ValueError):
        scoped.write(plan.replacement[:sector])  # even correct bytes at LBA 0
    scoped.seek(sector)
    with pytest.raises(ValueError):
        scoped.write(bytes(sector))  # correct LBA, unapproved bytes


@pytest.mark.parametrize("change", ["path", "file", "guid", "instance", "number", "content"])
def test_confirmation_binds_device_and_source(monkeypatch, tmp_path, change):
    raw = sample()
    stream = io.BytesIO(raw)
    path = tmp_path / "test.vhd"
    dev = SimpleNamespace(
        path=path, stream=stream, size=len(raw), sector=512, number=3,
        identity=((123, 456), "guid", "instance"),
    )

    @contextmanager
    def opened(selected, *, writable=False):
        assert Path(selected) == dev.path
        yield dev

    monkeypatch.setattr(virtual_gpt, "open_device", opened)
    report = virtual_gpt.preflight(path)
    assert report["status"] == "ready" and report["device_number"] == 3
    assert report["vhd_path"] == str(path) and not list(tmp_path.iterdir())
    if change == "path":
        dev.path = tmp_path / "other.vhd"
    elif change == "number":
        dev.number += 1
    elif change == "content":
        raw[0] ^= 1
        stream.seek(0)
        stream.write(raw)
    else:
        values = list(dev.identity)
        values[["file", "guid", "instance"].index(change)] = "different"
        dev.identity = tuple(values)
    with pytest.raises(ValueError, match="确认"):
        virtual_gpt.execute(dev.path, report["confirmation"])
    assert stream.getvalue() == raw and not list(tmp_path.iterdir())


@pytest.mark.parametrize("suffix", [".Vhd", ".VHDX"])
def test_cross_entry_rejection(tmp_path, suffix):
    raw = sample()
    path = tmp_path / "sample.raw"
    path.write_bytes(raw)
    if vd.os.name == "nt":
        token = gpt_repair.preflight(image.inspect(path), local=True)["confirmation"]
    else:
        token = "invalid"
    vhd = path.rename(path.with_suffix(suffix))
    disk = image.inspect(vhd)
    with pytest.raises(ValueError, match="VHD"):
        gpt_repair.preflight(disk)
    with pytest.raises(ValueError, match="VHD"):
        gpt_repair.execute(disk, token)
    assert vhd.read_bytes() == raw and list(tmp_path.iterdir()) == [vhd]


@pytest.mark.parametrize("name", [
    r"\\.\PhysicalDrive1", r"\\?\C:\temp\a.vhd", r"\\host\share\a.vhd",
    r"C:\images\a.img:stream.vhd", "a.vmdk", "a.raw", "a.img", "1",
])
def test_no_direct_device_or_container_fallback(name, monkeypatch):
    monkeypatch.setattr(vd, "_open_virtual", lambda *a: pytest.fail("unexpected open"))
    with pytest.raises(ValueError):
        virtual_gpt.preflight(name)
    with pytest.raises(ValueError):
        virtual_gpt.execute(name, "invalid")
