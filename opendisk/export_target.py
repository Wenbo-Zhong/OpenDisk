"""Local Windows destinations. Use handles for staging, cleanup and non-replacing commit."""

from contextlib import ExitStack, contextmanager
import ctypes as c
from ctypes import wintypes as w
import os
from pathlib import Path
import stat
from uuid import uuid4

from . import windows


def _api():
    if os.name != "nt":
        raise ValueError("受控写入仅支持 Windows 本地目录")
    k = windows.kernel()
    k.SetFileInformationByHandle.argtypes = [w.HANDLE, w.DWORD, w.LPVOID, w.DWORD]
    k.FlushFileBuffers.argtypes = [w.HANDLE]
    k.WriteFile.argtypes = [w.HANDLE, w.LPCVOID, w.DWORD, c.POINTER(w.DWORD), w.LPVOID]
    k.ReadFile.argtypes = [w.HANDLE, w.LPVOID, w.DWORD, c.POINTER(w.DWORD), w.LPVOID]
    k.SetFilePointerEx.argtypes = [w.HANDLE, c.c_longlong, w.LPVOID, w.DWORD]
    k.GetFileAttributesW.argtypes = [w.LPCWSTR]
    k.GetFileAttributesW.restype = w.DWORD
    return k


_OPEN_REPARSE = 0x00200000
_DIRECTORY = 0x02000000
_DELETE = 0x10000


def _handle(stack, k, path, access, share, mode, flags):
    h = k.CreateFileW(str(path), access, share, None, mode, flags | _OPEN_REPARSE, None)
    if h == w.HANDLE(-1).value:
        raise c.WinError(c.get_last_error())
    stack.callback(k.CloseHandle, h)
    return h


def _attributes(k, path):
    bits = k.GetFileAttributesW(str(path))
    if bits == 0xFFFFFFFF:
        raise c.WinError(c.get_last_error())
    if bits & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("路径含链接或重解析点")
    return bits


def local_path(folder):
    raw = os.fspath(folder)
    if (
        not raw
        or os.name != "nt"
        or raw.replace("/", "\\").startswith(("\\\\", "\\??\\"))
    ):
        raise ValueError("请选择独立的 Windows 本地目录")
    p = Path(raw)
    if ".." in p.parts or os.path.isreserved(raw) or ":" in os.path.splitdrive(raw)[1]:
        raise ValueError("路径含上级跳转、保留名或备用数据流")
    if p.drive and not p.is_absolute():
        raise ValueError("不支持驱动器相对路径")
    p = p.absolute()
    if len(p.drive) != 2 or not p.drive[0].isalpha() or not p.name:
        raise ValueError("不支持根目录或非本地路径")
    return p


def _pin(stack, k, folder):
    for path in [*reversed(folder.parents), folder]:
        if path == Path(path.anchor):
            continue
        # Deny delete sharing down the entire chain. Never resolve a reparse point.
        _handle(stack, k, path, 0x80, 3, 3, _DIRECTORY)
        if not _attributes(k, path) & stat.FILE_ATTRIBUTE_DIRECTORY:
            raise ValueError("目标路径不是普通目录")
    s = folder.stat(follow_symlinks=False)
    if not stat.S_ISDIR(s.st_mode) or not s.st_ino:
        raise ValueError("无法核实目录身份")
    return (s.st_dev, s.st_ino)


def recheck(folder, key):
    # Revalidate all components even when rename sharing has been denied.
    k = _api()
    for path in [*reversed(folder.parents), folder]:
        if path.name and not _attributes(k, path) & stat.FILE_ATTRIBUTE_DIRECTORY:
            raise ValueError("目标目录发生变化")
    s = folder.stat(follow_symlinks=False)
    if (s.st_dev, s.st_ino) != key:
        raise ValueError("目标目录身份已改变")


@contextmanager
def destination(folder, source):
    k = _api()
    folder = local_path(folder)
    with ExitStack() as stack:
        key = _pin(stack, k, folder)
        if folder.samefile(Path(source).parent):
            raise ValueError("请使用与源镜像所在目录分开的目标目录")
        yield folder, key


@contextmanager
def readonly_source(disk):
    """Hold a read-only, deny-write/deny-delete handle throughout a commit."""
    k = _api()
    path = local_path(disk.path)
    with ExitStack() as stack:
        _pin(stack, k, path.parent)
        _handle(stack, k, path, 0x80000000, 1, 3, 0)
        if _attributes(k, path) & stat.FILE_ATTRIBUTE_DIRECTORY:
            raise ValueError("仅支持普通镜像")
        yield


class _Rename(c.Structure):
    _fields_ = [
        ("replace", w.DWORD),
        ("root", w.HANDLE),
        ("length", w.DWORD),
        ("name", w.WCHAR * 1),
    ]


def _set(k, handle, kind, info):
    if not k.SetFileInformationByHandle(handle, kind, c.byref(info), c.sizeof(info)):
        raise c.WinError(c.get_last_error())


def _rename(k, handle, target):
    # FileRenameInfo, ReplaceIfExists = FALSE. Never fall back to replace or copy.
    encoded = str(target).encode("utf-16le")
    buf = c.create_string_buffer(c.sizeof(_Rename) + len(encoded))
    info = _Rename.from_buffer(buf)
    info.replace = 0
    info.length = len(encoded)
    c.memmove(c.addressof(buf) + _Rename.name.offset, encoded, len(encoded))
    _set(k, handle, 3, buf)


class Staged:
    def __init__(self, k, handle):
        self.k, self.handle = k, handle
        self.committed = False

    def write(self, block):
        written = w.DWORD()
        if not self.k.WriteFile(self.handle, block, len(block), c.byref(written), None):
            raise c.WinError(c.get_last_error())
        if written.value != len(block):
            raise OSError("临时文件写入不完整")

    def flush(self):
        if not self.k.FlushFileBuffers(self.handle):
            raise c.WinError(c.get_last_error())

    def read_at(self, offset, length):
        """Read from our exclusive staging handle, including after publication."""
        if not self.k.SetFilePointerEx(self.handle, offset, None, 0):
            raise c.WinError(c.get_last_error())
        buf, used = c.create_string_buffer(length), w.DWORD()
        if not self.k.ReadFile(self.handle, buf, len(buf), c.byref(used), None):
            raise c.WinError(c.get_last_error())
        if used.value != length:
            raise OSError("备份回读长度不符")
        return buf.raw

    def verify(self, expected):
        if self.read_at(0, len(expected)) != expected:
            raise OSError("备份回读核对失败")

    def publish(self, target):
        _rename(self.k, self.handle, target)
        self.committed = True


@contextmanager
def stage(folder, *, readable=False):
    k = _api()
    with ExitStack() as stack:
        path = folder / (".od-" + uuid4().hex + ".tmp")
        access = 0xC0000000 if readable else 0x40000000
        h = _handle(stack, k, path, access | _DELETE, 0, 1, 0x80)
        output = Staged(k, h)
        try:
            yield output
        finally:
            if not output.committed:
                try:
                    _set(
                        k, h, 4, w.BOOL(True)
                    )  # FileDispositionInfo on our own handle only.
                except OSError as exc:
                    raise OSError(f"临时文件清理失败，请核对 {path.name}") from exc


@contextmanager
def pinned_location(path):
    """Pin every parent of a local file, including a new non-replacing output."""
    k = _api()
    path = local_path(path)
    k.GetDriveTypeW.argtypes = [w.LPCWSTR]
    if k.GetDriveTypeW(path.anchor) != 3:  # DRIVE_FIXED
        raise ValueError("镜像修复只支持 Windows 本地固定磁盘上的普通文件")
    with ExitStack() as stack:
        key = _pin(stack, k, path.parent)
        yield path, key


@contextmanager
def pinned_image(path):
    """Hold every parent against rename while opening the image and its backup."""
    with pinned_location(path) as (path, _):
        k = _api()
        if _attributes(k, path) & stat.FILE_ATTRIBUTE_DIRECTORY:
            raise ValueError("仅支持普通镜像文件")
        yield path


@contextmanager
def locked_file(path, mode):
    """Unbuffered handle ownership passes to the CRT. Never truncate or follow a link."""
    import msvcrt

    k = _api()
    access, share = {
        "rb": (0x80000000, 1),   # GENERIC_READ, FILE_SHARE_READ
        "r+b": (0xC0000000, 0),
    }[mode]

    def opener(name, flags):
        h = k.CreateFileW(name, access, share, None, 3, _OPEN_REPARSE, None)
        if h == w.HANDLE(-1).value:
            raise c.WinError(c.get_last_error())
        try:
            return msvcrt.open_osfhandle(h, os.O_BINARY | (flags & os.O_RDWR))
        except BaseException:
            k.CloseHandle(h)
            raise

    with open(path, mode, buffering=0, opener=opener) as stream:
        s = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(s.st_mode) or s.st_nlink != 1 or not s.st_ino
            or s.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError("仅支持无链接、身份可核验的普通文件")
        yield stream
