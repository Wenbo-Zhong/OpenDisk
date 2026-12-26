import json
import struct
import sys
import subprocess
from concurrent.futures import CancelledError
from threading import Event

import pytest

from opendisk import image
from opendisk.catalog import catalog
from test_ntfs import sample as ntfs
from test_exfat import sample as exfat


@pytest.mark.parametrize(
    "source,fs,name,magic",
    [(ntfs, "NTFS", "报告.txt", b"FILE"), (exfat, "exFAT", "记录.txt", b"\x05")],
)
def test_partition_cli_and_record_offset(tmp_path, source, fs, name, magic):
    data = source()
    mbr = bytearray(4096)
    mbr[510:512] = b"\x55\xaa"
    struct.pack_into("<B3xII", mbr, 450, 7, 8, len(data) // 512)
    path = tmp_path / "disk.img"
    path.write_bytes(mbr + data)
    output = subprocess.check_output(
        [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "opendisk",
            "files",
            str(path),
            "--part",
            "1",
            "--deleted",
            "--contains",
            "TXT",
            "--min-size",
            "4",
        ]
    )
    result = json.loads(output)
    assert result["filesystem"] == fs
    (row,) = result["files"]
    assert row["path"].endswith(name)
    assert path.read_bytes()[row["entry_offset"] :].startswith(magic)
    assert path.read_bytes() == mbr + data
    event = Event()
    event.set()
    with pytest.raises(CancelledError):
        catalog(image.inspect(path), 1, cancel=event)


def test_partial_mft(tmp_path):
    data = ntfs()
    pos = data.index(bytes([17, 35, 4, 17, 5, 46, 0]))
    struct.pack_into("<QQ", data, pos - 16, 22 * 1024, 22 * 1024)
    path = tmp_path / "partial.img"
    path.write_bytes(data)
    result = catalog(image.inspect(path), limit=1)
    assert result["partial"] and result["truncated"]
    assert result["matched"] == 3 and len(result["files"]) == 1
