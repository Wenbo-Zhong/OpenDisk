from concurrent.futures import CancelledError
from io import BytesIO
from random import Random
from threading import Event
from types import SimpleNamespace
import pytest
from opendisk.streams import mft_records, prefix, run_stream


def test_split_mft():
    rng = Random(42)
    runs = [(5, 2047), (3, 1), (2055, 5)]
    raw = rng.randbytes(2060 * 512)
    data = b"".join(raw[i * 512 : (i + n) * 512] for i, n in runs)
    reader = SimpleNamespace(
        f=BytesIO(b"X" * 513 + raw),
        base=513,
        clusters=2060,
        cluster=512,
        runs=runs,
        limit=len(data),
        unit=1024,
        cancel=Event(),
    )
    rows = list(mft_records(reader))
    assert len(rows) == 1026
    assert rows[1023][0] == 513 + 2051 * 512
    assert rows[1024][0] == 513 + 2055 * 512
    assert b"".join(row[1] for row in rows) == data[:-512]
    reader.cancel.set()
    with pytest.raises(CancelledError):
        next(mft_records(reader))


def test_random_extents():
    rng = Random(41)
    for _ in range(250):
        unit = rng.choice([512, 1024, 4096])
        raw = rng.randbytes(16 * unit)
        ids = rng.sample(range(16), rng.randint(1, 16))
        want = rng.randint(1, min(4096, unit * len(ids)))
        valid = rng.randint(0, want)
        expected = b"".join(raw[i * unit : (i + 1) * unit] for i in ids)
        result = prefix(
            BytesIO(b"abc" + raw), 3, 16, unit, [(i, 1) for i in ids], valid, want
        )
        assert result == expected[:valid].ljust(want, b"\0")


@pytest.mark.parametrize("runs", [[(-1, 1)], [(2, 1)], [(1, 2)], [(0, 0)], []])
def test_invalid(runs):
    with pytest.raises(ValueError):
        run_stream(BytesIO(), 0, 2, 512, runs, 1)


def test_short_read_and_padding():
    with pytest.raises(ValueError):
        prefix(BytesIO(b"a"), 0, 1, 512, [(0, 1)], 2, 2)
    assert prefix(BytesIO(), 0, 1, 512, [], 0, 3) == bytes(3)
    f = BytesIO(b"yesSECRET")
    assert prefix(f, 0, 1, 512, [(0, 1)], 3, 6) == b"yes\0\0\0"
    assert f.tell() == 3
