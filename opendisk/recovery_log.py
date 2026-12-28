"""Small local write-ahead records for verified RAW GPT/FAT operations.

The log contains digests and optional plan inputs, never disk sectors or
authoritative write addresses.
Append and flush before each write. Only the last intent may be in flight.
"""

from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re

from . import export_target as target, gpt_edit as edit, gpt_snapshot as gps, image


MAX_LOG = 4 << 20
RESERVE = 256 << 10
HEX = re.compile("[a-f0-9]{64}")


def _path(digest, *, create=False):
    root = os.environ.get("LOCALAPPDATA", "")
    if not Path(root).is_absolute() or not HEX.fullmatch(digest):
        raise ValueError("无法确定本机中断日志目录")
    folder = target.local_path(root)
    for part in ("OpenDisk", "Recovery"):
        folder /= part
        if create:
            with target.pinned_location(folder):
                folder.mkdir(exist_ok=True)
    # Keep paths short on Windows. The full digest binds every record below.
    return folder / (digest[:32] + ".odlog")


def _check(ok):
    if not ok:
        raise ValueError("中断日志不完整、内容不匹配或已超出限制，禁止恢复写入")


@dataclass(frozen=True)
class State:
    direction: str
    expected: dict
    spans: dict
    last: tuple | None
    active: bool
    token: str
    plan: dict | None = None


def _load(stream, seed):
    size = image.identity(stream)[2]
    _check(0 < size <= MAX_LOG)
    data = image.read_at(stream, 0, size)
    _check(data.endswith(b"\n"))
    chain = seed
    direction = None
    active = False
    last = None
    expected = {}
    plan = None
    for line in data.splitlines():
        _check(66 <= len(line) <= 65536)
        raw, sig = line[:-64], line[-64:]
        chain = sha256(chain + raw).digest()
        _check(sig == chain.hex().encode("ascii"))
        entry = json.loads(raw)
        _check(type(entry) is list and entry and raw == edit._canonical(entry))
        if entry[0] == "plan":
            _check(plan is None and direction is None and len(entry) == 2 and type(entry[1]) is dict)
            plan = entry[1]
        elif entry[0] == "begin":
            _check(len(entry) == 3 and entry[1] in ("save", "undo", "recovery"))
            direction, rows = entry[1:]
            _check(type(rows) is list and len(rows) <= 165)
            active, last, expected, spans = True, None, {}, {}
            for row in rows:
                _check(type(row) is list and len(row) in (2, 4))
                pos, value = row[:2]
                _check(type(pos) is int and pos >= 0 and pos not in expected and HEX.fullmatch(value))
                expected[pos] = value
                if len(row) == 4:
                    a, b = row[2:]
                    _check(type(a) is type(b) is int and 0 <= a < b <= 17 << 20)
                    spans[pos] = (a, b)
        elif entry[0] == "intent":
            _check(active and len(entry) == 5)
            pos, length, before, after = entry[1:]
            _check(type(pos) is type(length) is int and 0 <= pos and 0 < length <= 17 << 20
                   and HEX.fullmatch(before) and HEX.fullmatch(after))
            if last:
                expected[last[0]] = last[3]
            last = pos, length, before, after
            _check(len(expected) <= 165)
        else:
            _check(active and entry == ["verified"])
            active = False
    _check(direction is not None)
    return State(direction, expected, spans, last, active, chain.hex(), plan)


def _seed(disk, digest):
    return b"OpenDisk-local-record-v1\0" + gps._binding(disk) + bytes.fromhex(digest)


def read(disk, digest):
    """Read only. Never create a directory from a preview."""
    path = _path(digest)
    if not path.exists(follow_symlinks=False):
        return None
    with target.pinned_image(path), target.locked_file(path, "rb") as stream:
        try:
            return _load(stream, _seed(disk, digest))
        except (TypeError, RecursionError, ValueError) as exc:
            raise ValueError("本机中断日志校验失败，不能写入") from exc


class _Journal:
    def __init__(self, stream, source, chain, direction):
        self.stream = stream
        self.source = source
        self.chain = chain
        self.direction = direction

    def append(self, entry):
        raw = edit._canonical(entry)
        _check(len(raw) + 64 <= 65536)
        chain = sha256(self.chain + raw).digest()
        data = raw + chain.hex().encode("ascii") + b"\n"
        pos = self.stream.seek(0, os.SEEK_END)
        if pos + len(data) > MAX_LOG or self.stream.write(data) != len(data):
            raise OSError("本机中断日志写入不完整")
        self.stream.flush()
        os.fsync(self.stream.fileno())
        if image.read_at(self.stream, pos, len(data)) != data:
            raise OSError("本机中断日志回读校验失败")
        self.chain = chain

    def intent(self, pos, data):
        before = sha256(image.read_at(self.source, pos, len(data))).hexdigest()
        self.append(["intent", pos, len(data), before, sha256(data).hexdigest()])

    def verified(self):
        self.append(["verified"])

    def rolled_back(self):
        # A failed recovery returns to an interrupted state that still needs
        # recovery. A clean rollback of save/undo returns to a known endpoint.
        if self.direction != "recovery":
            self.verified()


@contextmanager
def record(stream, disk, digest, direction, *, token=None, initial=(), plan=None):
    """The image is already locked exclusively. Only append to verified logs."""
    path = _path(digest, create=True)
    seed = _seed(disk, digest)
    with target.pinned_location(path):
        if not path.exists(follow_symlinks=False):
            if token is not None:
                raise ValueError("预览后中断日志已丢失")
            with path.open("xb"):
                pass
            new = True
        else:
            new = False
        with target.locked_file(path, "r+b") as log:
            size = image.identity(log)[2]
            _check(size <= MAX_LOG - RESERVE)
            if new:
                _check(size == 0)
                chain = seed
            else:
                _check(plan is None)
                state = _load(log, seed)
                if token is not None and (not state.active or state.token != token):
                    raise ValueError("预览后中断日志已变化")
                chain = bytes.fromhex(state.token)
            journal = _Journal(log, stream, chain, direction)
            if plan is not None:
                journal.append(["plan", plan])
            journal.append(["begin", direction, list(initial)])
            yield journal


def operation_key(disk, backup, digest):
    # RAW initialization backups are all zero. A content hash alone would
    # alias different files, formats or repeated initializations of one file.
    return sha256(
        b"OpenDisk-single-v1\0" + gps._binding(disk)
        + edit._canonical([disk.size, disk.sector, backup.name, digest])
    ).hexdigest()


def operation(stream, disk, backup, original, kind, stamp, planned, **details):
    key = operation_key(disk, backup, sha256(original).hexdigest())
    plan = dict(operation=kind, stamp=stamp.hex(), after=sha256(planned).hexdigest(), **details)
    return record(stream, disk, key, "save", plan=plan)
