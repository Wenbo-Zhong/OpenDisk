"""Windows metadata queries. Handles request zero read/write access."""

import ctypes as c
import re
import shutil
import struct
from ctypes import wintypes as w

from .image import Disk, Partition, Volume


def kernel():
    api = c.WinDLL("kernel32", use_last_error=True)
    api.CreateFileW.argtypes = [
        w.LPCWSTR,
        w.DWORD,
        w.DWORD,
        w.LPVOID,
        w.DWORD,
        w.DWORD,
        w.HANDLE,
    ]
    api.CreateFileW.restype = w.HANDLE
    api.DeviceIoControl.argtypes = [
        w.HANDLE,
        w.DWORD,
        w.LPVOID,
        w.DWORD,
        w.LPVOID,
        w.DWORD,
        c.POINTER(w.DWORD),
        w.LPVOID,
    ]
    api.CloseHandle.argtypes = [w.HANDLE]
    return api


def query(api, name, code):
    handle = api.CreateFileW("\\\\.\\" + name, 0, 3, None, 3, 0, None)
    if handle == w.HANDLE(-1).value:
        return b""
    try:
        buf, used = c.create_string_buffer(4096), w.DWORD()
        if api.DeviceIoControl(
            handle, code, None, 0, buf, len(buf), c.byref(used), None
        ):
            return buf.raw[: used.value]
        return b""
    finally:
        api.CloseHandle(handle)


def geometry(api):
    # QueryDosDeviceW may reject buffers larger than 64 KiB.
    names = c.create_unicode_buffer(32767)
    n = api.QueryDosDeviceW(None, names, len(names))
    disks = []
    for name in names[:n].split("\0"):
        match = re.fullmatch(r"PhysicalDrive(\d+)", name, re.I)
        if not match:
            continue
        buf = query(api, name, 0x700A0)  # IOCTL_DISK_GET_DRIVE_GEOMETRY_EX
        if len(buf) >= 32:
            sector, size = struct.unpack_from("<IQ", buf, 20)
            disks.append(Disk(name, size, "物理盘", sector, number=int(match[1])))
    return sorted(disks, key=lambda disk: disk.number)


def associate(disks, volumes):
    """Only attach a unique, bounded, non-overlapping single volume extent."""
    targets = {d.number: d for d in disks}
    pending = []
    for logical, data in volumes:
        if len(data) >= 32 and struct.unpack_from("<I", data)[0] == 1:
            number, start, length = struct.unpack_from("<I4xqq", data, 8)
            d = targets.get(number)
            if d and 0 <= start < start + length <= d.size and logical.size <= length:
                pending.append((d, logical, start, start + length))
                continue
        disks.append(logical)
    for d, logical, start, end in pending:
        if any(
            other is d and disk is not logical and a < end and start < b
            for other, disk, a, b in pending
        ):
            disks.append(logical)
            continue
        d.parts.append(
            Partition(logical.name, start, end - start, "卷范围", logical.volume)
        )
        d.parts.sort(key=lambda p: p.offset)
    return disks


def fallback():
    api = kernel()
    volumes = []
    mask = api.GetLogicalDrives()
    for i in range(26):
        drive = chr(65 + i) + ":\\"
        if not mask & (1 << i) or api.GetDriveTypeW(drive) not in (2, 3):
            continue
        try:
            usage = shutil.disk_usage(drive)
        except OSError:
            continue
        label, fs = c.create_unicode_buffer(261), c.create_unicode_buffer(261)
        v = Volume([drive], free=usage.free, capacity=usage.total)
        if api.GetVolumeInformationW(
            drive, label, len(label), None, None, None, fs, len(fs)
        ):
            v.label, v.filesystem = label.value, fs.value
        disk = Disk(drive, usage.total, "逻辑卷", 0, volume=v)
        # IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS, metadata only
        volumes.append((disk, query(api, drive[:2], 0x560000)))
    return associate(geometry(api), volumes)
