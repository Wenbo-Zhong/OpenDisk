from concurrent.futures import CancelledError
from pathlib import Path
from threading import Event
import json
import struct
import pytest
from opendisk import image, backend, windows
from opendisk.jobs import Scheduler, resources


def test_changed_image(tmp_path):
    path = tmp_path / "disk.img"
    path.write_bytes(bytes(4096))
    disk = image.inspect(path)
    other = tmp_path / "other.img"
    other.write_bytes(b"a" * 4096)
    other.replace(path)
    with pytest.raises(ValueError, match="变化"):
        image.page(disk, 0)
    with pytest.raises(ValueError, match="变化"):
        image.search(disk, b"a")


def test_changed_while_searching(tmp_path):
    path = tmp_path / "disk.img"
    path.write_bytes(bytes(4096))
    disk = image.inspect(path)

    def append(pos, total):
        if pos == 1024:
            with path.open("ab") as f:
                f.write(b"x")

    with pytest.raises(ValueError, match="变化"):
        image.search(disk, b"z", chunk=1024, progress=append)


def test_parallel_and_serial():
    pool = Scheduler(2)
    gate = Event()
    started = Event()
    log = []
    try:

        def first():
            started.set()
            assert gate.wait(5)
            log.append(1)

        one = pool.submit(first, ["A"])
        assert started.wait(2)
        two = pool.submit(lambda: log.append(2), ["A", "B"])
        three = pool.submit(lambda: log.append(3), ["B"])
        skip = pool.submit(lambda: log.append(99), ["A"])
        assert skip.cancel()
        pool.submit(lambda: log.append(0), ["C"]).result(2)
        assert log == [0]
        gate.set()
        for job in (one, two, three):
            job.result(2)
        assert log == [0, 1, 2, 3]
        fail = pool.submit(lambda: 1 / 0, ["B"])
        with pytest.raises(ZeroDivisionError):
            fail.result(2)
        assert pool.submit(lambda: 42, ["B"]).result(2) == 42
    finally:
        gate.set()
        pool.shutdown()
    with pytest.raises(RuntimeError):
        pool.submit(lambda: 0)


def test_path_mapping(tmp_path):
    def device(n, path):
        return {
            "number": n,
            "name": "SSD",
            "size": 2500,
            "style": "GPT",
            "sector": 512,
            "parts": [
                {
                    "name": "a",
                    "size": 512,
                    "offset": 512,
                    "kind": "Data",
                    "volume": {"filesystem": "NTFS", "mounts": [str(path)], "free": 0},
                }
            ],
        }

    disks = backend.decode_inventory(
        json.dumps([device(1, tmp_path), device(2, tmp_path / "mounted")])
    )
    assert disks[0].parts[0].volume.free == 0
    d = image.Disk("test", 1, "RAW", 512, path=tmp_path / "mounted" / "a.img")
    assert set(resources(d, disks)) & set(resources(disks[1], disks))
    assert resources(d, []) == (("image", d.path),)


@pytest.mark.parametrize(
    "mode", ["ok", "truncated", "multi", "overlap", "outside", "unknown"]
)
def test_extents(mode):
    drive = image.Disk("SSD", 10000, "物理盘", 512, number=0)

    def extent(number=0, offset=512, count=1):
        return struct.pack("<I4xI4xqq", count, number, offset, 2048)

    buf = {
        "truncated": b"x",
        "multi": extent(count=2),
        "outside": extent(offset=9999),
        "unknown": extent(1),
    }.get(mode, extent())
    vols = [(image.Disk("C", 1800, "逻辑卷", 0, volume=image.Volume(["C"])), buf)]
    if mode == "overlap":
        vols.append((image.Disk("D", 1800, "逻辑卷", 0), extent(offset=1024)))
    disks = windows.associate([drive], vols)
    if mode == "ok":
        assert len(disks) == 1 and drive.parts[0].volume.mounts == ["C"]
    else:
        assert not drive.parts and len(disks) == 1 + len(vols)


@pytest.mark.parametrize("chunk", [1, 3, 4, 512, 1024])
def test_search(tmp_path, chunk):
    path = Path(tmp_path) / "x.raw"
    raw = bytes(510) + b"abcdefabcdef"
    path.write_bytes(raw)
    d = image.inspect(path)
    assert image.search(d, b"abcdef", chunk=chunk) == 510
    assert image.search(d, b"abcdef", 511, chunk=chunk) == 516
    assert image.search(d, b"x", chunk=chunk) is None
    assert image.search(d, b"f", chunk=chunk) == 515
    event = Event()
    with pytest.raises(CancelledError):
        image.search(
            d, b"x", cancel=event, chunk=4, progress=lambda pos, n: event.set()
        )
    assert path.read_bytes() == raw
