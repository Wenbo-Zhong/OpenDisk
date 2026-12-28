"""Local-only GPT repair for attached offline virtual disks."""

from . import gpt_repair
from .virtual_disk import open_device


def _review(device):
    plan = gpt_repair._plan(device.stream, device.sector, device.size)
    report = gpt_repair._review(
        device.identity, device.path, plan,
        device_number=device.number, vhd_path=str(device.path),
    )
    return plan, report


class _RestrictedWriter:
    """Only the reviewed GPT changes or their original bytes may reach WriteFile."""

    def __init__(self, stream, plan):
        self.stream = stream
        self.allowed = {offset: (old, new) for offset, old, new in plan.changes()}

    def seek(self, offset):
        self.stream.seek(offset)

    def read(self, count):
        return self.stream.read(count)

    def write(self, data):
        if data not in self.allowed.get(self.stream.offset, ()):
            raise ValueError("拒绝写入确认范围以外的扇区或内容")
        return self.stream.write(data)

    def flush(self):
        self.stream.flush()


def preflight(path):
    with open_device(path) as device:
        return _review(device)[1]


def execute(path, confirmation):
    if not isinstance(confirmation, str) or not confirmation:
        raise ValueError("请先核对虚拟磁盘、修复范围并明确确认")
    with open_device(path, writable=True) as device:
        plan, report = _review(device)
        return gpt_repair._confirmed(
            _RestrictedWriter(device.stream, plan), plan, report, confirmation
        )
