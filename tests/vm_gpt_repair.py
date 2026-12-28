"""Manual Windows VM test: use --disposable-vhd (512 B) or --disposable-vhdx (4 KiB).

No path or disk-number argument. The attachment belongs to our creation handle
and has neither a drive letter nor permanent lifetime. Never ship this script.
"""

from contextlib import contextmanager, ExitStack
import ctypes as c
from ctypes import wintypes as w
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
SIZE = 16 << 20
CHUNK = 1 << 20
TABLE = 16384


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def check(code):
    if code:
        raise c.WinError(code)


@contextmanager
def disposable_disk(folder, vhdx):
    from opendisk.virtual_disk import Sectors, check_mapping, ioctl, physical_path
    from opendisk.windows import kernel

    k = kernel()
    api = c.WinDLL("virtdisk")
    path = folder / ("new.vhdx" if vhdx else "new.vhd")
    vendor = UUID("ec984aec-a0f9-47e9-901f-71415a66345b").bytes_le
    storage = struct.pack("<I16s", 3 if vhdx else 2, vendor)
    # CREATE_VIRTUAL_DISK_PARAMETERS on x64. No parent or source.
    if vhdx:
        sector, access = 4096, 0  # Version 2 requires VIRTUAL_DISK_ACCESS_NONE
        params = struct.pack("<I4x16sQIII84x", 2, bytes(16), SIZE, 2 << 20, sector, sector)
    else:
        sector, access = 512, 0x003F0000
        params = struct.pack("<I4x16sQIIQQ", 1, bytes(16), SIZE, 0, sector, 0, 0)

    vhd = w.HANDLE()
    with ExitStack() as stack:
        check(api.CreateVirtualDisk(
            storage, str(path), access, None, 0, 0, params, None, c.byref(vhd)
        ))
        stack.callback(k.CloseHandle, vhd)
        check(api.AttachVirtualDisk(vhd, None, 2, 0, None, None))  # NO_DRIVE_LETTER
        stack.callback(lambda: check(api.DetachVirtualDisk(vhd, 0, 0)))
        name = physical_path(api, vhd)
        number = check_mapping(path, name, blank=True, geometry=(sector, SIZE))

        @contextmanager
        def opened(*, write=False, take_offline=False):
            require(physical_path(api, vhd) == name, "VHD detached or remapped")
            access = 0xC0000000 if write or take_offline else 0x80000000
            h = k.CreateFileW(name, access, 3, None, 3, 0, None)
            if h == w.HANDLE(-1).value:
                raise c.WinError(c.get_last_error())
            handle = w.HANDLE(h)
            try:
                # Only our freshly created virtual disk may be taken offline.
                require(
                    physical_path(api, vhd) == name
                    and struct.unpack_from("<II", ioctl(k, handle, 0x2D1080)) == (7, number)
                    and struct.unpack_from("<I", ioctl(k, handle, 0x2D1400, bytes(12)), 28)[0] == 15
                    and struct.unpack_from("<IQ", ioctl(k, handle, 0x700A0), 20) == (sector, SIZE),
                    "Device number, bus or geometry mismatch",
                )
                if take_offline:
                    # IOCTL_DISK_SET_DISK_ATTRIBUTES, offline only, Persist = FALSE.
                    ioctl(k, handle, 0x7C0F4, struct.pack("<I4xQQ16x", 40, 1, 1))

                def verify():
                    require(
                        physical_path(api, vhd) == name
                        and struct.unpack_from("<Q", ioctl(k, handle, 0x700F0), 8)[0] == 1,
                        "Lost VHD mapping or disk is not offline and writable",
                    )

                verify()
                yield Sectors(k, handle, verify, sector, SIZE)
            finally:
                k.CloseHandle(handle)

        with opened(take_offline=True):
            pass
        require(
            check_mapping(path, name, geometry=(sector, SIZE)) == number,
            "Lost VHD mapping after offline",
        )
        print(f"Verified {path.name} {name}, {SIZE} bytes, {sector} B sectors", flush=True)

        def compare(data, *, seed=False):
            # The CLI and GUI must open their own handles. Release ours first.
            require(len(data) == SIZE, "Unexpected fixture size")
            with opened(write=seed) as stream:
                if seed:
                    stream.seek(0)
                    for offset in range(0, SIZE, CHUNK):
                        require(stream.write(data[offset:offset + CHUNK]) == CHUNK, "Short write")
                    stream.flush()
                stream.seek(0)
                for offset in range(0, SIZE, CHUNK):
                    require(
                        stream.read(CHUNK) == data[offset:offset + CHUNK],
                        f"Whole disk comparison failed at chunk {offset}",
                    )

        yield path, number, sector, compare


def cli(path, *args, reject=False):
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "opendisk", "repair-virtual-gpt",
         str(path), *args],
        cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=120,
    )
    if reject:
        require(
            result.returncode == 1 and not result.stdout and "确认" in result.stderr
            and "Traceback" not in result.stderr,
            f"Expected a confirmation error, got {result.stderr!r}",
        )
        return
    require(result.returncode == 0, f"CLI failed: {result.stderr!r} {result.stdout!r}")
    return json.loads(result.stdout)


def backup_path(path, number, plan):
    require(
        plan["status"] == "ready" and plan["device_number"] == number
        and Path(plan["vhd_path"]) == path,
        "Plan does not identify our VHD",
    )
    backup = Path(plan["backup_path"])
    require(
        backup.parent == path.parent and backup != path and not backup.exists(),
        "Unexpected backup destination",
    )
    return backup


def check_rollback(path, number, expected, sector, compare):
    from opendisk import gpt_repair, virtual_gpt

    mirror = TABLE + sector
    damaged = expected.copy()
    damaged[sector:sector + mirror] = bytes(mirror)
    compare(damaged, seed=True)
    plan = virtual_gpt.preflight(path)
    backup = backup_path(path, number, plan)
    changes = [(2 * sector, TABLE), (sector, sector)]
    require(
        plan["writes"] == [dict(offset=offset, length=size) for offset, size in changes],
        "Unexpected rollback test plan",
    )
    calls = []
    original_write = gpt_repair._write

    def fail_after_header(stream, offset, data):
        original_write(stream, offset, data)
        calls.append((offset, len(data)))
        if len(calls) == 2:
            raise OSError("Injected failure after flushing the new header")

    with patch.object(gpt_repair, "_write", fail_after_header):
        try:
            virtual_gpt.execute(path, plan["confirmation"])
        except OSError as error:
            require("已回滚并核对" in str(error), str(error))
        else:
            raise RuntimeError("Injected failure was not reported")
    require(calls == changes + changes[::-1], "Expected two writes and reverse rollback")
    require(backup.read_bytes() == bytes(mirror), "Unexpected rollback backup")
    compare(damaged)
    print("Injected failure: both writes rolled back, backup and whole VHD verified")


def check_gui_commit(path, number, sector, expected, compare):
    """Submit only on our own VHD. The packaged smoke option stays read-only."""
    import time
    import wx
    from opendisk.gpt_repair_dialog import GPTRepairDialog
    from opendisk.gui import Frame

    damaged = expected.copy()
    damaged[SIZE - sector] ^= 1
    compare(damaged, seed=True)
    app = wx.GetApp() or wx.App(False)
    frame = Frame(load_devices=False)

    def wait(dialog):
        deadline = time.monotonic() + 60
        while dialog.pending and time.monotonic() < deadline:
            app.Yield()
            time.sleep(0.02)
        require(not dialog.pending, "GUI virtual disk task timed out")

    try:
        with GPTRepairDialog(frame, vhd_path=str(path)) as dialog:
            frame.repair_dialog = dialog
            wait(dialog)
            plan = dialog.plan
            require(
                plan and plan["status"] == "ready" and plan["device_number"] == number
                and Path(plan["vhd_path"]) == path and plan["size"] == SIZE
                and plan["target"] == "backup" and not dialog.commit.IsEnabled()
                and plan["writes"] == [{"offset": SIZE - sector, "length": sector}],
                f"Unexpected GUI preflight: {dialog.details.GetValue()}",
            )
            backup = backup_path(path, number, plan)
            compare(damaged)
            dialog.consent.SetValue(True)
            dialog.update()
            dialog.submit()
            wait(dialog)
            require(
                dialog.result and dialog.result["status"] == "repaired"
                and not dialog.commit.IsEnabled(),
                f"GUI execution failed: {dialog.details.GetValue()}",
            )
        require(backup.read_bytes() == damaged[-TABLE - sector:], "Wrong GUI backup")
        compare(expected)
        print("GUI confirmation, backup and whole virtual disk verified")
    finally:
        frame.repair_dialog = None
        frame.Close()
        app.Yield()


def exercise(path, number, sector, compare):
    from test_gpt_repair import sample

    mirror = TABLE + sector
    compare(bytes(SIZE))
    expected = sample(sector, SIZE // sector, damaged=None)
    for side in ("primary", "backup"):
        # Damage only the primary header CRC, then only the backup array.
        if side == "primary":
            damaged = sample(sector, SIZE // sector, damaged=side)
            offset = sector
        else:
            damaged = expected.copy()
            offset = SIZE - mirror
            damaged[offset + 56] ^= 1
        compare(damaged, seed=True)
        prior = set(path.parent.iterdir())
        plan = cli(path)
        count = sector if side == "primary" else TABLE
        require(
            plan["target"] == side
            and (plan["sector"], plan["size"]) == (sector, SIZE)
            and (plan["offset"], plan["length"]) == (offset, mirror)
            and plan["writes"] == [{"offset": offset, "length": count}],
            "Unexpected repair plan",
        )
        backup = backup_path(path, number, plan)
        if side == "primary" and (gui := os.getenv("OPENDISK_GUI_EXE")):
            gui = Path(gui).resolve(strict=True)
            require(gui.name.lower() == "opendisk.exe" and gui.is_file(), "Expected OpenDisk.exe")
            subprocess.run(
                [gui, "--smoke-test-virtual-gpt", str(path)], cwd=ROOT,
                check=True, timeout=120, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            print("Packaged GUI virtual GPT preview passed", flush=True)
        cli(path, "--confirm", "wrong", reject=True)
        require(set(path.parent.iterdir()) == prior, "Unconfirmed call created files")
        compare(damaged)
        result = cli(path, "--confirm", plan["confirmation"])
        require(
            result["status"] == "repaired" and result["write_bytes"] == count
            and result["writes"] == plan["writes"] and "confirmation" not in result
            and Path(result["backup_path"]) == backup,
            "Repair did not match the reviewed plan",
        )
        healthy = cli(path)
        require(
            healthy["status"] == "healthy" and not healthy["writes"]
            and "confirmation" not in healthy,
            "Expected healthy mirrors",
        )
        require(set(path.parent.iterdir()) == prior | {backup}, "Unexpected files")
        require(backup.read_bytes() == damaged[offset:offset + mirror], "Wrong backup")
        compare(expected)
        print(f"{side}: CLI confirmation, backup, health and whole VHD verified", flush=True)
    check_rollback(path, number, expected, sector, compare)
    if os.getenv("OPENDISK_GUI_EXE"):
        check_gui_commit(path, number, sector, expected, compare)


def main():
    require(
        sys.argv[1:] in (["--disposable-vhd"], ["--disposable-vhdx"]),
        "Specify --disposable-vhd or --disposable-vhdx only",
    )
    require(os.name == "nt" and c.sizeof(c.c_void_p) == 8, "Windows x64 required")
    import winreg

    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\BIOS") as key:
        model = winreg.QueryValueEx(key, "SystemProductName")[0]
    require(model.startswith(("VMware", "Virtual Machine", "VirtualBox", "KVM")), "VM required")
    require(c.WinDLL("shell32").IsUserAnAdmin(), "Elevated administrator required")
    sys.path.insert(0, str(ROOT))
    with TemporaryDirectory(prefix="opendisk-vm-") as temp:
        with disposable_disk(Path(temp), sys.argv[1] == "--disposable-vhdx") as fixture:
            exercise(*fixture)
    print("Detached and removed temporary VHD")


if __name__ == "__main__":
    main()
