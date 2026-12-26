"""Pinned, unmodified Windows smartmontools payload. Never search PATH or the CWD."""

from hashlib import sha256
from pathlib import Path
import os
import stat

ROOT = Path(__file__).resolve().parent / "vendor" / "smartmontools"
VERSION = "7.5"
REVISION = "5714"
LICENSE = "GPL-2.0-or-later"
SOURCE = "smartmontools-7.5.tar.gz"
PAYLOAD = {
    "smartctl.exe": "b5db94e5082c042be44994b7a4fa8f7b5c8e713b2ab1c9a560d8f7a7995ea27d",
    "drivedb.h": "dd39c6a520d38895da61923fe26fe7c9c5eb3f42325f2e4477a06ed7a61966d0",
}
DISTRIBUTION = {
    SOURCE: "690b83ca331378da9ea0d9d61008c4b22dde391387b9bbad7f29387f2595f76e",
    "COPYING.txt": "8177f97513213526df2cf6184d8ff986c675afb514d4e68a404010521b880643",
    "AUTHORS.txt": "eef123d33d2e00aca7dfe66def1252feb03711e5f89a2da49da7820371794eb6",
    "README.txt": "c70687f883e574596b80573a99b3fae7ac205dbce9d81c9950ca4842f48cfded",
    "INSTALL.txt": "2e6fbf67994b133d16352d372e1c287d9e6d4167bcaf754c9885339f16166b37",
}


def verify(*, packaging=False):
    files = PAYLOAD | DISTRIBUTION if packaging else PAYLOAD
    for name, expected in files.items():
        path = ROOT / name
        try:
            info = path.lstat()
            if (
                not stat.S_ISREG(info.st_mode)
                or getattr(info, "st_file_attributes", 0)
                & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or info.st_size > 2 << 20
                or sha256(path.read_bytes()).hexdigest() != expected
            ):
                raise ValueError(f"内置 {name} 校验失败，请重新解压可信的 OpenDisk 包")
        except OSError as exc:
            raise ValueError(
                f"内置 {name} 缺失或无法读取，请重新解压 OpenDisk 包"
            ) from exc
    if os.path.lexists(ROOT / "drivedb-add.h"):
        raise ValueError("内置目录存在额外的设备数据库，已停止调用 smartctl")


def executable():
    if os.name != "nt":
        raise ValueError("内置 smartctl 仅适用于 Windows x64")
    verify()
    return str(ROOT / "smartctl.exe")


def info():
    verify()
    return dict(
        version=VERSION,
        revision=REVISION,
        platform="windows-x64",
        license=LICENSE,
        bundled=True,
        sha256=PAYLOAD.copy(),
        verified=True,
        executed=False,
        device_access=False,
    )


if __name__ == "__main__":
    verify(packaging=True)
