import struct
import pytest
from opendisk import image
from opendisk.catalog import catalog
from opendisk.exfat import Reader


def rotate_sum(data, bits):
    result = 0
    for value in data:
        result = (result // 2 + (result % 2) * (2 ** (bits - 1)) + value) % (2**bits)
    return result


def group(name, first, length, directory=False, deleted=False):
    buf = bytearray(96)
    buf[0:2] = bytes([0x85, 2])
    buf[4] = 16 if directory else 32
    buf[32:36] = bytes([0xC0, 3, 0, len(name)])
    struct.pack_into("<Q", buf, 40, length)
    struct.pack_into("<IQ", buf, 52, first, length)
    buf[64] = 0xC1
    buf[66 : 66 + len(name) * 2] = name.encode("utf-16le")
    struct.pack_into("<H", buf, 2, rotate_sum(buf[:2] + buf[4:], 16))
    if deleted:
        for i in [0, 32, 64]:
            buf[i] &= 127
    return buf


def sample():
    raw = bytearray(128 * 512)
    raw[3:11] = b"EXFAT   "
    raw[510:512] = b"\x55\xaa"
    struct.pack_into("<QIIIII", raw, 72, 128, 24, 1, 25, 103, 2)
    raw[108:111] = bytes([9, 0, 1])
    crc = rotate_sum(
        [b for i, b in enumerate(raw[: 11 * 512]) if i not in (106, 107, 112)], 32
    )
    raw[11 * 512 : 12 * 512] = struct.pack("<I", crc) * 128
    struct.pack_into("<I", raw, 24 * 512 + 8, 5)
    struct.pack_into("<I", raw, 24 * 512 + 20, 0xFFFFFFFF)
    for i in range(15):
        raw[25 * 512 + i * 32] = 0x81
    folder = group("归档", 3, 512, True)
    raw[26 * 512 - 32 : 26 * 512] = folder[:32]
    raw[28 * 512 : 28 * 512 + 64] = folder[32:]
    raw[26 * 512 : 26 * 512 + 96] = group("记录.txt", 8, 42, deleted=True)
    return raw


def test_exfat(tmp_path):
    path = tmp_path / "exfat.img"
    raw = sample()
    path.write_bytes(raw)
    d = image.inspect(path)
    result = catalog(d, deleted=True)
    assert result["filesystem"] == "exFAT"
    (row,) = result["files"]
    assert row["path"] == "/归档/记录.txt" and row["size"] == 42
    assert row["entry_offset"] == 26 * 512
    assert catalog(d)["matched"] == 2
    assert path.read_bytes() == raw


@pytest.mark.parametrize("case", ["boot", "directory", "loop", "extent"])
def test_damage(tmp_path, case):
    raw = sample()
    if case == "boot":
        raw[320] ^= 1
    if case == "directory":
        raw[26 * 512 + 66] ^= 1
    if case == "loop":
        struct.pack_into("<I", raw, 24 * 512 + 8, 2)
    if case == "extent":
        struct.pack_into("<I", raw, 80, 1024)
    path = tmp_path / "bad.img"
    path.write_bytes(raw)
    if case == "directory":
        result = catalog(image.inspect(path), deleted=True)
        assert result["invalid"] == 1 and not result["matched"]
    else:
        with pytest.raises(ValueError):
            catalog(image.inspect(path))


@pytest.mark.parametrize("deleted", [False, True])
def test_name_split_across_surrogate_pair(tmp_path, deleted):
    raw = sample()
    name = "a" * 14 + "\U0001f4c1.txt"
    utf16 = name.encode("utf-16le")
    entry = group("a", 8, 42) + bytearray(32)
    entry[1] = 3
    entry[35] = len(utf16) // 2
    entry[66:96] = utf16[:30]
    entry[96] = 0xC1
    entry[98:128] = utf16[30:].ljust(30, b"\0")
    struct.pack_into("<H", entry, 2, rotate_sum(entry[:2] + entry[4:], 16))
    if deleted:
        for i in range(0, len(entry), 32):
            entry[i] &= 0x7F
    raw[26 * 512 : 26 * 512 + len(entry)] = entry
    path = tmp_path / "pair.img"
    path.write_bytes(raw)
    result = catalog(image.inspect(path), deleted=deleted, contains=".txt")
    (row,) = result["files"]
    assert row["path"] == "/归档/" + name
    assert row["deleted"] == deleted and result["invalid"] == 0


def test_second_fat_and_volume_offset(tmp_path):
    raw = sample()
    # The first FAT loops, only the second FAT links to the file's stream entry.
    raw[26 * 512 :] = raw[25 * 512 : -512]
    raw[25 * 512 : 26 * 512] = raw[24 * 512 : 25 * 512]
    struct.pack_into("<I", raw, 24 * 512 + 8, 2)
    struct.pack_into("<II", raw, 88, 26, 102)
    raw[106] = 1
    raw[110] = 2
    raw[26 * 512 + 1] = 1
    crc = rotate_sum(
        [b for i, b in enumerate(raw[: 11 * 512]) if i not in (106, 107, 112)], 32
    )
    raw[11 * 512 : 12 * 512] = struct.pack("<I", crc) * 128
    path = tmp_path / "partition.img"
    base = 4096
    path.write_bytes(bytes(base) + raw)
    with path.open("rb") as f:
        reader = Reader(f, base, len(raw), None)
        assert reader.table == base + 25 * 512
        assert reader.active_fat == 1
        folder, row = reader.records(with_stream=True)
        assert reader.bitmaps == [raw[26 * 512 : 26 * 512 + 32]]
        assert folder[5] == base + 27 * 512 - 32
        assert row == ("/归档/记录.txt", True, False, 8, 42, base + 27 * 512, True, 42)
        with pytest.raises(ValueError, match="布局越界"):
            Reader(f, base, len(raw) - 1, None)


@pytest.mark.parametrize("case", ["truncated", "mixed", "invalid-length", "overrun"])
def test_reject_broken_set(tmp_path, case):
    raw = sample()
    entry = group("bad.txt", 8, 42)
    if case == "truncated":
        entry[1] = 3
    if case == "mixed":
        entry[0] &= 0x7F
    if case == "invalid-length":
        struct.pack_into("<Q", entry, 40, 43)
    if case == "overrun":
        struct.pack_into("<I", entry, 52, 105)
    struct.pack_into("<H", entry, 2, rotate_sum(entry[:2] + entry[4:], 16))
    raw[26 * 512 : 26 * 512 + len(entry)] = entry
    path = tmp_path / "corrupt.img"
    path.write_bytes(raw)
    result = catalog(image.inspect(path))
    assert result["invalid"] == 1 and result["matched"] == 1


@pytest.mark.parametrize("count", [0, 1, 10])
def test_collect_root_bitmaps_after_deleted_record(tmp_path, count):
    raw = sample()
    root = 25 * 512
    raw[root : root + 96] = group("d", 8, 42, deleted=True)
    for i in range(3, 15):
        raw[root + i * 32] = 0xA0
    # A bitmap in a subdirectory cannot be used as a volume bitmap.
    raw[26 * 512 + 96] = 0x81
    start = 28 * 512 + 64
    for i in range(count):
        raw[start + 32 * i] = 0x81
    path = tmp_path / "bitmap.img"
    path.write_bytes(raw)
    with path.open("rb") as f:
        reader = Reader(f, 0, len(raw), None)
        records = reader.records()
        assert next(records)[0] == "/d"
        assert not reader.bitmaps
        assert len(list(records)) == 2
        assert len(reader.bitmaps) == min(2, count)
        assert reader.budget == (32 << 20) - 3 * 512
