"""Only disposable, synthetic, regular files enter the comparison reader."""

from concurrent.futures import CancelledError
from hashlib import sha256
import random
import re
from threading import Event

import pytest

from opendisk import compare, gpt_repair, image
from test_gpt_repair import sample


def pair(tmp_path, a, b):
    left, right = tmp_path / "左 & 1.raw", tmp_path / "右 2.dd"
    left.write_bytes(a)
    right.write_bytes(b)
    return image.inspect(left), image.inspect(right)


@pytest.mark.parametrize("sector", [512, 4096])
@pytest.mark.parametrize("side", ["primary", "backup"])
def test_gpt_repair_windows(tmp_path, sector, side):
    damaged = sample(sector, damaged=side)
    good = sample(sector, damaged=None)
    left, right = pair(tmp_path, damaged, good)
    plan = gpt_repair.preflight(left)
    start, length = plan["offset"], plan["length"]
    result = compare.compare_images(left, right, region=side)
    assert result["changed_bytes"] == result["total_runs"] == 1
    assert result["length"] == length and not result["equal"]
    (run,) = result["runs"]
    assert run["length"] == 1 and result["next_skip"] is None
    pos = (sector if side == "primary" else len(good) - sector) + 16
    for key, raw in (("left", damaged), ("right", good)):
        assert run[key] == dict(offset=pos, lba=pos // sector, within_sector=16,
                                hex=raw[pos:pos+1].hex())
        assert result[key] == dict(
            start=start, end=start + length, sector_size=sector,
            sha256=sha256(raw[start:start + length]).hexdigest(),
        )
    for region in {"mbr", "primary", "backup"} - {side}:
        same = compare.compare_images(left, right, region=region)
        assert same["equal"] and not same["runs"] and same["changed_bytes"] == 0
    assert left.path.read_bytes() == damaged and right.path.read_bytes() == good
    assert set(tmp_path.iterdir()) == {left.path, right.path}


def test_fixed_geometry_not_header_offsets(tmp_path):
    a, b = sample(), sample(blocks=145)
    a[-512+72:-512+80] = b"\xff" * 8
    left, right = pair(tmp_path, a, b)
    report = compare.compare_images(left, right, region="backup")
    for side, raw in (("left", a), ("right", b)):
        assert report[side]["end"] == len(raw)
        assert report[side]["start"] == len(raw) - 16896
    assert report["changed_bytes"] == sum(x != y for x, y in zip(a[-16896:], b[-16896:]))


def test_exact_reads_preview_and_paging(tmp_path, monkeypatch):
    # Distinct origins, a run continuing through two boundaries, and unequal
    # bytes just outside both requested windows.
    chunk = compare.CHUNK
    n = 3 * chunk + 1
    a, b = bytearray(n), bytearray(n)
    b[chunk - 1:2 * chunk] = b"X" * (chunk + 1)
    b[0] = b[-1] = 255
    left, right = pair(tmp_path, b"!!" + a + b"!", bytes(4095) + b + b"?")
    right = image.inspect(right.path, 4096)
    reads = []
    original = image.read_at

    def read(f, start, length):
        reads.append((f.name, start, length))
        return original(f, start, length)

    monkeypatch.setattr(image, "read_at", read)
    args = dict(start=2, right_start=4095, length=n, limit=2)
    page = compare.compare_images(left, right, **args)
    assert page["total_runs"] == 3 and page["changed_bytes"] == chunk + 3
    assert page["next_skip"] == 2
    first, middle = page["runs"]
    assert first["right"]["within_sector"] == 4095
    assert middle["length"] == chunk + 1
    assert middle["left"]["hex"] == "00" * 16 and middle["right"]["hex"] == "58" * 16
    assert middle["right"]["offset"] == 4095 + chunk - 1
    assert page["left"]["sha256"] == sha256(a).hexdigest()
    assert page["right"]["sha256"] == sha256(b).hexdigest()
    assert reads == [
        (str(d.path), offset + i, min(chunk, n - i))
        for i in range(0, n, chunk) for d, offset in ((left, 2), (right, 4095))
    ]
    last = compare.compare_images(left, right, skip=page["next_skip"], **args)
    assert last["next_skip"] is None and last["total_runs"] == 3
    assert last["runs"][0]["left"]["offset"] == n + 1
    assert last["runs"][0]["right"]["hex"] == "ff"
    assert not compare.compare_images(left, right, skip=3, **args)["runs"]


def test_maximum_fragmentation(tmp_path):
    n = compare.MAX_BYTES
    left, right = pair(tmp_path, bytes(n), b"\xff\x00" * (n // 2))
    result = compare.compare_images(left, right, start=0, length=n, skip=n // 2 - 1)
    assert result["total_runs"] == result["changed_bytes"] == n // 2
    assert result["next_skip"] is None and len(result["runs"]) == 1
    assert result["runs"][0]["left"]["offset"] == n - 2


def test_against_whole_buffer_oracle(tmp_path, monkeypatch):
    # Small odd blocks force many transitions between the optimized equal-block
    # path and the byte scanner, including previews spanning multiple reads.
    rng = random.Random(365)
    a = rng.randbytes(2048)
    b = bytearray(a)
    for _ in range(115):
        start = rng.randrange(len(b) - 26)
        n = rng.randrange(1, 27)
        b[start:start + n] = rng.randbytes(n)
    left, right = pair(tmp_path, a, b)
    mask = bytes(x != y for x, y in zip(a, b))
    spans = [m.span() for m in re.finditer(b"\x01+", mask)]
    for block in (1, 7, 31, 2048):
        monkeypatch.setattr(compare, "CHUNK", block)
        page = compare.compare_images(left, right, start=0, length=len(a), limit=100)
        assert page["changed_bytes"] == sum(mask) and page["total_runs"] == len(spans)
        for run, (i, j) in zip(page["runs"], spans, strict=True):
            assert run["length"] == j - i and run["left"]["offset"] == i
            assert run["left"]["hex"] == a[i:j][:16].hex()
            assert run["right"]["hex"] == b[i:j][:16].hex()


def test_invalid_before_read(tmp_path, monkeypatch):
    left, right = pair(tmp_path, sample(), sample(4096))
    virtual = tmp_path / "not-a-disk.VhDx"
    virtual.write_bytes(sample())
    container = image.inspect(virtual)
    candidate = image.CandidateDisk(
        "view", left.size, "RAW", 512, path=left.path, identity=left.identity,
    )
    device = image.Disk("mock", left.size, "RAW", 512, number=9)
    odd = image.Disk("short", 511, "RAW", 512, path=left.path, identity=left.identity)
    monkeypatch.setattr(image, "open_image", lambda *a, **kw: pytest.fail("invalid input opened"))
    for invalid in [device, candidate, container, None]:
        for sources in ((left, invalid), (invalid, right)):
            with pytest.raises(ValueError, match="RAW"):
                compare.compare_images(*sources, start=0, length=1)
    with pytest.raises(ValueError):
        compare.compare_images(left, right)
    for args in (
        dict(length=0), dict(start=-1), dict(start=True), dict(start=None),
        dict(right_start=False), dict(right_start=right.size), dict(length=1.0),
        dict(start=left.size), dict(length=compare.MAX_BYTES + 1),
        dict(limit=0), dict(limit=101), dict(skip=-1), dict(skip=True),
        dict(region="mbr"), dict(region="unknown", start=None, length=None),
    ):
        with pytest.raises(ValueError):
            compare.compare_images(left, right, **(dict(start=0, length=1) | args))
    with pytest.raises(ValueError, match="GPT"):
        compare.compare_images(left, right, region="backup")
    with pytest.raises(ValueError):
        compare.compare_images(left, odd, region="mbr")
    left.selected_path = virtual
    with pytest.raises(ValueError, match="RAW"):
        compare.compare_images(left, right, region="mbr")


def test_changed_cancelled_and_truncated(tmp_path):
    n = compare.CHUNK * 2
    left, right = pair(tmp_path, bytes(n), bytes(n))
    stop = Event()
    updates = []

    def progress(done, total):
        updates.append((done, total))
        stop.set()

    with pytest.raises(CancelledError):
        compare.compare_images(left, right, start=0, length=n, progress=progress, cancel=stop)
    assert updates == [(compare.CHUNK, n)]
    with pytest.raises(ValueError, match="变化"):
        compare.compare_images(
            left, right, start=0, length=512,
            progress=lambda *_: right.path.write_bytes(b"short"),
        )
    with pytest.raises(ValueError, match="变化"):
        compare.compare_images(left, right, region="mbr")
