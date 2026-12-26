import json
import os
import shutil
import subprocess
from pathlib import Path

from .image import Disk, Partition, Volume, regular
from . import smartmontools

INVENTORY = r"""
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
$rows = @(foreach($disk in Get-Disk) {
  $parts = @(foreach($p in (Get-Partition -DiskNumber $disk.Number -ErrorAction SilentlyContinue | Where-Object { $_.DiskNumber -eq $disk.Number })) {
    $v = $null
    try { $v = Get-Volume -Partition $p -ErrorAction Stop | Select-Object -First 1 } catch {}
    $mounts = @($p.AccessPaths | Where-Object { $_ -and $_ -notlike '\\?\Volume*' })
    $vol = $null
    if($v -or $mounts.Count) {
      $vol = [pscustomobject]@{mounts=$mounts; filesystem=[string]$v.FileSystem;
        label=[string]$v.FileSystemLabel; free=$v.SizeRemaining; capacity=$v.Size}
    }
    [pscustomobject]@{name=if($p.DriveLetter -match '^[a-z]$'){"$($p.DriveLetter):"}else{"#$($p.PartitionNumber)"}
        offset=$p.Offset; size=$p.Size; kind=[string]$p.Type; volume=$vol}
  })
  [pscustomobject]@{number=$disk.Number; name=$disk.FriendlyName; size=$disk.Size;
    sector=$disk.LogicalSectorSize; style=[string]$disk.PartitionStyle; parts=$parts;
    bus=[string]$disk.BusType; physical_sector=$disk.PhysicalSectorSize}
})
ConvertTo-Json -InputObject $rows -Depth 7 -Compress
"""


def run(args, timeout=30, cwd=None):
    return subprocess.run(
        args,
        capture_output=True,
        timeout=timeout,
        cwd=cwd,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def decode_inventory(raw):
    disks = []
    for row in json.loads(raw):
        parts = []
        for p in row.pop("parts"):
            if p.get("volume"):
                p["volume"] = Volume(**p["volume"])
            parts.append(Partition(**p))
        parts.sort(key=lambda p: p.offset)
        disks.append(
            Disk(**row, parts=parts, warning="" if parts else "无分区或未能读取布局")
        )
    return disks


def inventory():
    if os.name != "nt":
        return [], "当前平台仅支持镜像"
    ps = (
        Path(os.environ["SystemRoot"])
        / "System32/WindowsPowerShell/v1.0/powershell.exe"
    )
    try:
        result = run([ps, "-NoProfile", "-NonInteractive", "-Command", INVENTORY])
        if not result.returncode:
            devices = decode_inventory(result.stdout)
            if devices:
                return devices, ""
        reason = result.stderr.decode("utf8", "replace").strip()
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        reason = str(e)
    from .windows import fallback

    disks = fallback()
    detail = reason.splitlines()[0][:160] if reason else ""
    return disks, "分区查询受限，已切换到 Win32。仅显示可验证的卷和范围。\n" + detail


def tool(name):
    if name == "smartctl":
        return smartmontools.executable()
    names = [name + "_win", name]
    for candidate in names:
        path = shutil.which(candidate + (".exe" if os.name == "nt" else ""))
        if path:
            return str(Path(path).resolve())
    raise FileNotFoundError(f"请安装 {name} 并加入 PATH")


def smartctl_info():
    """The only offline invocation. No device argument, scan, service or elevation."""
    info = smartmontools.info()
    result = run([tool("smartctl"), "-j", "-V"], timeout=8)
    try:
        report = json.loads(result.stdout)["smartctl"]
        if (
            result.returncode
            or report["exit_status"] != 0
            or ".".join(map(str, report["version"])) != info["version"]
            or report["svn_revision"] != info["revision"]
            or not report["platform_info"].startswith("x86_64-w64-mingw32")
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise ValueError("内置 smartctl 版本自检失败") from exc
    info["executed"] = True
    return info


def smart(number):
    if type(number) is not int or number < 0:
        raise ValueError("请选择物理磁盘")
    result = run([tool("smartctl"), "-a", "-j", f"/dev/pd{number}"])
    try:
        data = json.loads(result.stdout)
    except ValueError:
        raise ValueError(
            "smartctl 未返回 JSON，" + result.stderr.decode(errors="replace")[:300]
        )
    if not isinstance(data, dict):
        raise ValueError("smartctl 报告结构异常")

    def field(section, key):
        node = data.get(section)
        return node.get(key) if isinstance(node, dict) else None

    status = field("smart_status", "passed")
    if type(status) is not bool:
        status = None
    return {
        "型号": data.get("model_name"),
        "SMART 健康状态": {True: "通过", False: "未通过"}.get(status, "未知"),
        "温度 °C": field("temperature", "current"),
        "通电小时": field("power_on_time", "hours"),
        "通电次数": data.get("power_cycle_count"),
        "退出码": result.returncode,
        "原始报告": data,
    }


def list_image(path):
    result = run([tool("testdisk"), "/list", str(regular(path))], timeout=120)
    return f"TestDisk 退出码 {result.returncode}\n" + (
        result.stdout + result.stderr
    ).decode(errors="replace")


def recover(path, destination):
    import tempfile

    source = regular(path)
    exe = tool("photorec")
    folder = Path(
        tempfile.mkdtemp(prefix="OpenDisk-", dir=Path(destination).resolve(strict=True))
    )
    process = subprocess.Popen(
        [exe, "/d", str(folder / "recup_dir"), str(source)],
        cwd=folder,
        creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
    )
    return process, folder
