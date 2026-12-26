import json
import struct
import subprocess
import zlib
import pytest

from opendisk import backend, image


def gpt(sector):
    data = bytearray(sector * 128)
    h = memoryview(data)[sector : sector + 92]
    t = memoryview(data)[2 * sector : 2 * sector + 16384]
    t[:16] = bytes(range(16))
    struct.pack_into("<QQ", t, 32, 40, 48)
    t[56:60] = "文档".encode("utf-16le")
    struct.pack_into(
        "<8sIIII4Q16sQIII",
        h,
        0,
        b"EFI PART",
        65536,
        92,
        0,
        0,
        1,
        127,
        34,
        94,
        bytes(16),
        2,
        128,
        128,
        zlib.crc32(t),
    )
    struct.pack_into("<I", h, 16, zlib.crc32(h))
    return data


@pytest.mark.parametrize("sector", [512, 4096])
def test_gpt(tmp_path, sector):
    path = tmp_path / "测试.img"
    data = gpt(sector)
    path.write_bytes(data)
    disk = image.inspect(path)
    assert disk.style == "GPT" and disk.sector == sector
    (p,) = disk.parts
    assert (p.name, p.offset, p.size) == ("文档", 40 * sector, 9 * sector)
    assert "EFI PART" in image.page(disk, 1)
    assert path.read_bytes() == data


@pytest.mark.parametrize("offset", [512 + 16, 1024 + 88])
def test_crc(tmp_path, offset):
    path = tmp_path / "crc.img"
    data = gpt(512)
    data[offset] ^= 1
    path.write_bytes(data)
    disk = image.inspect(path)
    assert not disk.parts and "CRC" in disk.warning
    assert image.page(disk, 1)


@pytest.mark.parametrize("start", [3, 4, 9])
def test_mbr(tmp_path, start):
    data = bytearray(10 * 512)
    data[510:512] = b"\x55\xaa"
    struct.pack_into("<B3xII", data, 450, 7, 1, 3)
    struct.pack_into("<B3xII", data, 466, 12, start, 2)
    path = tmp_path / "disk.dd"
    path.write_bytes(data)
    disk = image.inspect(path)
    assert disk.style == "MBR"
    if start == 4:
        assert [p.offset for p in disk.parts] == [512, 2048]
    else:
        assert disk.warning and not disk.parts


def test_raw(tmp_path):
    path = tmp_path / "raw"
    path.write_bytes(bytes(512) + b"tail")
    disk = image.inspect(path)
    assert image.page(disk, 1).endswith("tail")
    for i in (-1, 2):
        with pytest.raises(ValueError):
            image.page(disk, i)
    path.write_bytes(b"")
    with pytest.raises(ValueError):
        image.inspect(path)
    with pytest.raises(ValueError):
        image.inspect(tmp_path)


def test_inventory():
    raw = [
        {
            "name": "SSD",
            "number": 3,
            "sector": 512,
            "size": 4096,
            "style": "GPT",
            "parts": [{"name": "Z:", "offset": 512, "size": 1024, "kind": "Basic"}],
        }
    ]
    (disk,) = backend.decode_inventory(json.dumps(raw))
    assert disk.parts[0].name == "Z:" and disk.number == 3


def test_smart_warning(monkeypatch):
    monkeypatch.setattr(backend, "tool", lambda name: name)

    def fake(args):
        assert args == ["smartctl", "-a", "-j", "/dev/pd3"]
        return subprocess.CompletedProcess(
            args, 8, b'{"smart_status":{"passed":false}}'
        )

    monkeypatch.setattr(backend, "run", fake)
    result = backend.smart(3)
    assert result["退出码"] == 8 and result["SMART 健康状态"] == "未通过"
    with pytest.raises(ValueError):
        backend.smart(-1)


def test_external_tools(tmp_path, monkeypatch):
    path = tmp_path / "test & data.img"
    path.write_bytes(b"sample")
    calls = []

    def fake(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, b"listed", b"")

    monkeypatch.setattr(backend, "tool", lambda name: name)
    monkeypatch.setattr(backend, "run", fake)
    monkeypatch.setattr(subprocess, "Popen", fake)
    assert "listed" in backend.list_image(path)
    _, folder = backend.recover(path, tmp_path)
    assert calls[0][0] == ["testdisk", "/list", str(path.resolve())]
    assert calls[1][0] == [
        "photorec",
        "/d",
        str(folder / "recup_dir"),
        str(path.resolve()),
    ]
    assert calls[1][1]["cwd"] == folder and folder.is_dir()
    assert path.read_bytes() == b"sample"
