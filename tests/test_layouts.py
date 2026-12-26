import struct
import zlib
import pytest
from opendisk.image import inspect
from test_core import gpt


def dual(n):
    raw = gpt(n)
    pos = 127 - 16384 // n
    raw[pos * n : 127 * n] = raw[2 * n : 2 * n + 16384]
    h = memoryview(raw)[127 * n : 127 * n + 92]
    h[:] = raw[n : n + 92]
    struct.pack_into("<QQ", h, 24, 127, 1)
    struct.pack_into("<Q", h, 72, pos)
    h[16:20] = bytes(4)
    struct.pack_into("<I", h, 16, zlib.crc32(h))
    return raw


@pytest.mark.parametrize("n", [512, 4096])
@pytest.mark.parametrize("bad", [None, 1, 127, "conflict"])
def test_backup(tmp_path, n, bad):
    path = tmp_path / "双表.img"
    raw = dual(n)
    if bad == "conflict":
        h = memoryview(raw)[127 * n : 127 * n + 92]
        h[56] ^= 1
        h[16:20] = bytes(4)
        struct.pack_into("<I", h, 16, zlib.crc32(h))
    elif bad:
        raw[n * bad] ^= 1
    path.write_bytes(raw)
    d = inspect(path)
    assert d.sector == n and d.style == "GPT"
    if bad == "conflict":
        assert "冲突" in d.warning and not d.parts
    else:
        assert d.parts[0].name == "文档"
        if bad:
            assert ("仅显示备份表" if bad == 1 else "仅显示主表") in d.warning
        else:
            assert not d.warning
    assert path.read_bytes() == raw


@pytest.mark.parametrize("mode", ["ok", "cycle", "outside", "overlap", "broken"])
def test_ebr(tmp_path, mode):
    raw = bytearray(100 * 512)
    for i in [0, 5, 35, 65]:
        raw[i * 512 + 510 : i * 512 + 512] = b"\x55\xaa"

    def item(lba, slot, kind, offset, count):
        struct.pack_into(
            "<B3xII", raw, lba * 512 + 450 + 16 * slot, kind, offset, count
        )

    item(0, 0, 0x0F, 5, 90)
    for i in [5, 35, 65]:
        item(i, 0, 7, 1, 20)
    item(5, 1, 5, 30, 60)
    item(35, 1, 5, 60, 30)
    if mode == "cycle":
        item(65, 1, 5, 30, 60)
    if mode == "outside":
        item(65, 0, 7, 1, 30)
    if mode == "overlap":
        item(5, 0, 7, 1, 30)
    if mode == "broken":
        raw[35 * 512 + 510] = 0
    path = tmp_path / "ebr.dd"
    path.write_bytes(raw)
    d = inspect(path)
    if mode == "ok":
        assert [p.offset // 512 for p in d.parts] == [6, 36, 66]
        assert not d.warning
    else:
        assert not d.parts and "EBR" in d.warning
