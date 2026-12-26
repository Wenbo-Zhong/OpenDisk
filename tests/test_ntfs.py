import struct
import pytest
from opendisk import image
from opendisk.catalog import catalog


def resident(kind, data):
    a = bytearray((24 + len(data) + 7) // 8 * 8)
    struct.pack_into("<II", a, 0, kind, len(a))
    struct.pack_into("<IH", a, 16, len(data), 24)
    a[24 : 24 + len(data)] = data
    return a


def file(number, name, parent=5, flags=1, extra=b"", seq=1):
    raw = bytearray(1024)
    fn = bytearray(66)
    struct.pack_into("<Q", fn, 0, parent | (1 << 48))
    fn[64:66] = bytes([len(name), 1])
    fn.extend(name.encode("utf-16le"))
    attrs = resident(0x30, fn) + extra + b"\xff" * 4
    raw[56 : 56 + len(attrs)] = attrs
    struct.pack_into("<4sHH", raw, 0, b"FILE", 48, 3)
    struct.pack_into("<HHHHII", raw, 16, seq, 1, 56, flags, 56 + len(attrs), 1024)
    struct.pack_into("<I", raw, 44, number)
    raw[48:50] = raw[510:512] = raw[1022:1024] = b"XY"
    return raw


def sample(stale=False):
    raw = bytearray(128 * 512)
    raw[3:11] = b"NTFS    "
    raw[510:512] = b"\x55\xaa"
    struct.pack_into("<HB", raw, 11, 512, 1)
    struct.pack_into("<QQ", raw, 40, 128, 4)
    raw[64] = 246
    # Split record 17 over two extents.
    a = bytearray(72)
    struct.pack_into("<IIB", a, 0, 128, 72, 1)
    struct.pack_into("<QH", a, 24, 39, 64)
    struct.pack_into("<QQQ", a, 40, 20480, 20480, 20480)
    a[64:71] = bytes([17, 35, 4, 17, 5, 46, 0])
    stream = bytearray(20480)
    for index, entry in [
        (0, file(0, "$MFT", extra=a)),
        (5, file(5, ".", flags=3)),
        (16, file(16, "文档", flags=3, seq=2 if stale else 1)),
        (17, file(17, "报告.txt", 16, 0, resident(128, b"test"))),
        (18, file(18, "active.bin", extra=resident(128, b"12345"))),
    ]:
        stream[index * 1024 : (index + 1) * 1024] = entry
    raw[4 * 512 : 39 * 512] = stream[: 35 * 512]
    raw[50 * 512 : 55 * 512] = stream[35 * 512 :]
    return raw


@pytest.mark.parametrize("stale", [False, True])
def test_mft_paths(tmp_path, stale):
    p = tmp_path / "NTFS.img"
    raw = sample(stale)
    p.write_bytes(raw)
    d = image.inspect(p)
    result = catalog(d, deleted=True, contains=".TXT", minimum=4)
    assert result["filesystem"] == "NTFS" and not result["partial"]
    (row,) = result["files"]
    assert row["path"] == ("/[未关联]/报告.txt" if stale else "/文档/报告.txt")
    assert row["size"] == 4 and row["entry_offset"] == 38 * 512
    assert catalog(d)["matched"] == 3
    assert p.read_bytes() == raw


@pytest.mark.parametrize("offset", [4 * 512 + 510, 50 * 512 + 510])
def test_torn_record(tmp_path, offset):
    p = tmp_path / "broken.img"
    raw = sample()
    raw[offset] ^= 1
    p.write_bytes(raw)
    if offset < 4096:
        with pytest.raises(ValueError, match="更新序列"):
            catalog(image.inspect(p))
    else:
        result = catalog(image.inspect(p), deleted=True)
        assert result["invalid"] == 1 and not result["matched"]


def test_invalid_run(tmp_path):
    raw = sample()
    pos = raw.index(bytes([17, 35, 4, 17, 5, 46, 0]))
    raw[pos + 5] = 125
    p = tmp_path / "bad.img"
    p.write_bytes(raw)
    with pytest.raises(ValueError, match="数据段"):
        catalog(image.inspect(p))


def test_unsigned_run_length_and_negative_delta():
    from opendisk import ntfs
    from test_allocation import runs

    a = runs(10, 129 * 512, True)
    struct.pack_into("<Q", a, 24, 128)
    a[64:71] = bytes([17, 128, 10, 17, 1, 250, 0])
    attrs = ntfs.record(file(18, "high-bit", extra=a))[3]
    assert ntfs.mapping(ntfs.stream(attrs), 138) == ([(10, 128), (4, 1)], 129)


@pytest.mark.parametrize(
    "pairs",
    [
        [1, 1, 0],  # sparse
        [0x10, 1, 0],  # no count
        [0x91, 1, 0],  # oversized delta
        [0x11, 1, 10, 0x11, 1, 0, 0],  # overlapping
        [0x11, 1, 10, 0x11, 1, 245, 0],  # negative LCN
        [0x11, 1, 10, 0x13, 1, 0, 0, 4],  # missing terminator
    ],
)
def test_invalid_pairs_do_not_reach_dissect(pairs):
    from opendisk import ntfs
    from test_allocation import runs

    a = runs(10, 900, True)
    a[64:] = bytes(pairs).ljust(8, b"\0")
    attrs = ntfs.record(file(18, "bad", extra=a))[3]
    with pytest.raises(ValueError, match="数据段"):
        ntfs.mapping(ntfs.stream(attrs), 128)


def test_name_with_lone_surrogate(tmp_path):
    data = sample()
    i = data.index("报告".encode("utf-16le"))
    data[i : i + 2] = b"\0\xd8"
    path = tmp_path / "name.img"
    path.write_bytes(data)
    (row,) = catalog(image.inspect(path), deleted=True)["files"]
    assert row["path"] == "/文档/�告.txt"


def test_short_final_attribute():
    from opendisk import ntfs

    raw = file(18, "x", extra=resident(0x10, bytes(800)) + resident(128, b"tail"))
    struct.pack_into("<H", raw, 50, 0)
    assert ntfs.stream(ntfs.record(raw)[3]).data() == b"tail"
