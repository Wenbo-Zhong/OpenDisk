import os
from pathlib import Path
import pytest
from opendisk import backend


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell only")
def test_query_script():
    ps = (
        Path(os.environ["SystemRoot"])
        / "System32/WindowsPowerShell/v1.0/powershell.exe"
    )
    fake = r"""
function Get-Disk {
  [pscustomobject]@{Number=4; FriendlyName='测试盘'; Size=10485760; BusType='USB';
    LogicalSectorSize=512; PhysicalSectorSize=4096; PartitionStyle='GPT'}
}
function Get-Partition {
  param($DiskNumber)
  [pscustomobject]@{DiskNumber=$DiskNumber; PartitionNumber=2; DriveLetter='X'; Size=2097152;
    Offset=4194304; Type='Basic'; AccessPaths=@('X:\','\\?\Volume{fake}\')}
  [pscustomobject]@{DiskNumber=$DiskNumber; PartitionNumber=1; DriveLetter=[char]0; Size=1048576;
    Offset=1048576; Type='Reserved'}
}
function Get-Volume {
  param($Partition)
  if($Partition.PartitionNumber -eq 1){throw 'no volume'}
  [pscustomobject]@{FileSystem='NTFS'; FileSystemLabel='数据'; SizeRemaining=0; Size=2097152}
}
"""
    result = backend.run(
        [ps, "-NoProfile", "-NonInteractive", "-Command", fake + backend.INVENTORY]
    )
    assert result.returncode == 0, result.stderr
    (disk,) = backend.decode_inventory(result.stdout)
    assert disk.bus == "USB" and disk.name == "测试盘" and disk.physical_sector == 4096
    hidden, data = disk.parts
    assert hidden.name == "#1" and hidden.volume is None
    assert data.name == "X:" and data.volume.mounts == ["X:\\"]
    assert data.volume.free == 0 and data.volume.label == "数据"
