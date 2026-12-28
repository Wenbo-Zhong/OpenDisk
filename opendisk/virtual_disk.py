"""Win32 access to an already attached, offline, file-backed virtual disk.

Never attach, detach, dismount or change disk attributes here. The only
caller-facing identifier is a local VHD/VHDX file, never a device number.
"""

from contextlib import contextmanager, ExitStack
import ctypes as c
from ctypes import wintypes as w
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import stat
import struct
import subprocess
from uuid import UUID

from . import export_target as target

_VENDOR = UUID("ec984aec-a0f9-47e9-901f-71415a66345b").bytes_le
_TYPES = {".vhd": 2, ".vhdx": 3}
_MAX_TRANSFER = 1 << 20
_FILE_BACKED = 15


def _check(code):
    if code:
        raise c.WinError(code)


def physical_path(api, vhd):
    name = c.create_unicode_buffer(256)
    length = w.DWORD(c.sizeof(name))
    _check(api.GetVirtualDiskPhysicalPath(vhd, c.byref(length), name))
    return name.value


def _device_number(name):
    match = re.fullmatch(r"\\\\\.\\PhysicalDrive([1-9][0-9]{0,8})", name, re.I)
    if not match:
        raise ValueError("不能核实虚拟设备路径，磁盘 0 禁止操作")
    return int(match[1])


# The selected path never becomes executable text. Fail closed on missing
# properties, ambiguous relationships or unexpected output from Storage.
_MAPPING = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$image = @(Get-DiskImage -ImagePath $env:OPENDISK_VIRTUAL_PATH)
if ($image.Count -ne 1 -or $image[0].Attached -ne $true -or
    $image[0].DevicePath -ne $env:OPENDISK_VIRTUAL_DEVICE -or
    $image[0].ImagePath -ne $env:OPENDISK_VIRTUAL_PATH) { throw 'Unverified mapping' }
$disks = @($image[0] | Get-Disk)
if ($disks.Count -ne 1) { throw 'Ambiguous VHD mapping' }
$d = $disks[0]
[pscustomobject]@{
    number=$d.Number; bus=$d.psBase.CimInstanceProperties['BusType'].Value
    sector=$d.LogicalSectorSize; size=$d.Size; partitions=$d.NumberOfPartitions
    system=$d.IsSystem; boot=$d.IsBoot; readonly=$d.IsReadOnly; offline=$d.IsOffline
} | ConvertTo-Json -Compress
"""


def _storage(path, name):
    system = c.create_unicode_buffer(32768)
    if not 0 < c.WinDLL("kernel32").GetSystemDirectoryW(system, len(system)) < len(system):
        raise OSError("找不到 Windows 系统目录")
    ps = Path(system.value) / "WindowsPowerShell/v1.0/powershell.exe"
    env = dict(os.environ, OPENDISK_VIRTUAL_PATH=str(path), OPENDISK_VIRTUAL_DEVICE=name)
    env["PSModulePath"] = str(ps.parent / "Modules")
    try:
        data = subprocess.check_output(
            [ps, "-NoProfile", "-NonInteractive", "-Command", _MAPPING],
            cwd=ps.parent, env=env, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW, timeout=30,
        )
        if len(data) <= 4096:
            return json.loads(data)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ValueError("Windows 存储服务无法确认虚拟盘映射，请检查附加状态") from exc
    raise ValueError("Windows 存储服务返回的映射过长")


def check_mapping(path, name, *, blank=False, geometry=None):
    number = _device_number(name)
    disk = _storage(path, name)
    if not (
        isinstance(disk, dict)
        and type(disk.get("number")) is int and disk["number"] == number
        and disk.get("bus") == _FILE_BACKED and disk.get("system") is False
        and disk.get("boot") is False and disk.get("readonly") is False
        and type(disk.get("size")) is int and disk["size"] > 0
        and disk.get("sector") in (512, 4096)
        and (geometry is None or (disk["sector"], disk["size"]) == geometry)
        and (not blank or disk.get("partitions") == 0)
    ):
        raise ValueError("仅允许非系统、非启动、可写且映射一致的文件虚拟盘")
    if not blank and disk.get("offline") is not True:
        raise ValueError("虚拟磁盘尚未脱机。请先关闭相关程序，在磁盘管理中将目标虚拟盘脱机")
    return number


def ioctl(k, handle, code, data=b""):
    buf, used = c.create_string_buffer(4096), w.DWORD()
    if not k.DeviceIoControl(
        handle, code, data or None, len(data), buf, len(buf), c.byref(used), None
    ):
        raise c.WinError(c.get_last_error())
    return buf.raw[:used.value]


def _verify_handle(k, handle, number, sector, size):
    try:
        device = struct.unpack_from("<II", ioctl(k, handle, 0x2D1080))
        bus = struct.unpack_from("<I", ioctl(k, handle, 0x2D1400, bytes(12)), 28)[0]
        geometry = struct.unpack_from("<IQ", ioctl(k, handle, 0x700A0), 20)
        attributes = struct.unpack_from("<Q", ioctl(k, handle, 0x700F0), 8)[0]
    except struct.error as exc:
        raise ValueError("虚拟磁盘的设备信息不完整") from exc
    if (
        device != (7, number) or bus != _FILE_BACKED or geometry != (sector, size)
        or attributes != 1  # DISK_ATTRIBUTE_OFFLINE only, never READ_ONLY
    ):
        raise ValueError("虚拟盘句柄、总线、容量或脱机可写状态发生变化，已停止操作")


class Sectors:
    """Bounded sector I/O on a verified open handle. The caller owns its lifetime."""

    def __init__(self, k, handle, verify, sector, size):
        self.k, self.handle, self.verify = k, handle, verify
        self.sector, self.size = sector, size
        self.offset = None
        self.buffer = c.create_string_buffer(_MAX_TRANSFER + 4095)
        self.address = c.c_void_p((c.addressof(self.buffer) + 4095) & ~4095)

    def seek(self, offset):
        if not 0 <= offset <= self.size or offset % self.sector:
            raise ValueError("虚拟盘偏移越界或未按逻辑扇区对齐")
        self.offset = offset

    def _transfer(self, count, data=None):
        if (
            self.offset is None or not 0 < count <= min(_MAX_TRANSFER, self.size - self.offset)
            or count % self.sector
        ):
            raise ValueError("虚拟盘读写长度越界或未按逻辑扇区对齐")
        self.verify()
        action = self.k.ReadFile
        if data is not None:
            c.memmove(self.address, bytes(data), count)
            action = self.k.WriteFile
        if not self.k.SetFilePointerEx(self.handle, c.c_longlong(self.offset), None, 0):
            raise c.WinError(c.get_last_error())
        done = w.DWORD()
        if not action(self.handle, self.address, count, c.byref(done), None):
            raise c.WinError(c.get_last_error())
        if done.value != count:
            raise OSError("虚拟磁盘读写不完整")
        self.offset += count
        return count

    def write(self, data):
        return self._transfer(len(data), data)

    def read(self, count):
        self._transfer(count)
        return c.string_at(self.address, count)

    def flush(self):
        if not self.k.FlushFileBuffers(self.handle):
            raise c.WinError(c.get_last_error())


def _info(api, vhd, version, fmt):
    buf = c.create_string_buffer(64)
    struct.pack_into("<I", buf, 0, version)
    length = w.DWORD(len(buf))
    _check(api.GetVirtualDiskInformation(vhd, c.byref(length), buf, None))
    if length.value < 8 + struct.calcsize(fmt):
        raise ValueError("VHD/VHDX 身份信息不完整")
    return struct.unpack_from(fmt, buf, 8)


def _open_virtual(stack, k, path):
    api = c.WinDLL("virtdisk")
    api.OpenVirtualDisk.argtypes = [
        w.LPCVOID, w.LPCWSTR, w.DWORD, w.DWORD, w.LPCVOID, c.POINTER(w.HANDLE)
    ]
    storage = struct.pack("<I16s", _TYPES[path.suffix.lower()], _VENDOR)
    vhd = w.HANDLE()
    # Version 2, GetInfoOnly and ReadOnly. NO_PARENTS prevents resolving
    # a parent chain. The virtual-disk handle itself cannot attach or detach.
    params = struct.pack("<III16x", 2, 1, 1)
    code = api.OpenVirtualDisk(storage, str(path), 0, 1, params, c.byref(vhd))
    if code:
        raise ValueError(f"无法打开虚拟磁盘，请确认文件已附加且格式正确。Windows 错误 {code}")
    stack.callback(k.CloseHandle, vhd)
    try:
        name = physical_path(api, vhd)
    except OSError as exc:
        raise ValueError("找不到已附加的虚拟磁盘，请先在磁盘管理中附加并脱机") from exc
    if _info(api, vhd, 7, "<I")[0] not in (2, 3):  # fixed or dynamic
        raise ValueError("仅支持独立的固定或动态 VHD/VHDX，不支持差分盘")
    size, _, _, sector = _info(api, vhd, 1, "<QQII")
    guid = _info(api, vhd, 2, "<16s")[0]
    if not any(guid) or sector not in (512, 4096) or size == 0 or size % sector:
        raise ValueError("虚拟磁盘的标识、大小或逻辑扇区无效")
    return api, vhd, name, guid.hex(), sector, size


@dataclass(frozen=True)
class Device:
    path: Path
    number: int
    sector: int
    size: int
    identity: tuple
    stream: Sectors


def _instance(k, name):
    buf = c.create_unicode_buffer(4096)
    if not k.QueryDosDeviceW(name[4:], buf, len(buf)):
        raise c.WinError(c.get_last_error())
    if not re.fullmatch(r"\\Device\\Harddisk[0-9]+\\DR[0-9]+", buf.value, re.I):
        raise ValueError("设备别名未指向标准磁盘对象")
    return buf.value


def _file_id(path):
    s = path.stat(follow_symlinks=False)
    if (
        not stat.S_ISREG(s.st_mode) or not s.st_ino or s.st_nlink != 1
        or s.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError("只接受无链接、可核对身份的普通 VHD/VHDX 文件")
    return s.st_dev, s.st_ino


@contextmanager
def open_device(path, *, writable=False):
    path = target.local_path(path)
    if path.suffix.lower() not in _TYPES:
        raise ValueError("请选择已附加并脱机的本地 .vhd 或 .vhdx 文件")
    if not c.WinDLL("shell32").IsUserAnAdmin():
        raise ValueError("虚拟磁盘访问需要管理员权限，请以管理员身份启动 OpenDisk")
    with target.pinned_image(path), ExitStack() as stack:
        k = target._api()
        # Hold the file against deletion, without requesting container data access.
        target._handle(stack, k, path, 0x80, 3, 3, 0)
        key = _file_id(path)
        api, vhd, name, guid, sector, size = _open_virtual(stack, k, path)
        number = check_mapping(path, name, geometry=(sector, size))
        instance = _instance(k, name)
        access = 0xC0000000 if writable else 0x80000000
        handle = k.CreateFileW(name, access, 0 if writable else 3, None, 3, 0, None)
        if handle == w.HANDLE(-1).value:
            raise OSError(f"无法打开虚拟盘，可能已被占用。Windows 错误 {c.get_last_error()}")
        stack.callback(k.CloseHandle, handle)
        handle = w.HANDLE(handle)

        def verify():
            if (
                physical_path(api, vhd) != name or _instance(k, name) != instance
                or _file_id(path) != key
            ):
                raise ValueError("虚拟磁盘映射已变化，请关闭并重新预检")
            _verify_handle(k, handle, number, sector, size)

        verify()
        stream = Sectors(k, handle, verify, sector, size)
        yield Device(path, number, sector, size, (key, guid, instance), stream)
