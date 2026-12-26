"""Bounded preflight, then explicitly confirmed, per-file publication. No host paths from indexes."""

from collections import Counter
from concurrent.futures import CancelledError
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import unicodedata

from . import catalog, image, export_target as target
from .extents import mapped_file, blocked_candidate
from .search import fold

MAX_ITEMS = 100
MAX_BYTES = 64 << 20
NOTE = "仅普通文件默认流。导出成功仅表示按当前镜像完整复制所选字节，不能证明原内容已恢复。删除记录可能已被覆盖。"
LIMITS = {"items": MAX_ITEMS, "bytes": MAX_BYTES}
STATES = ("ready", "skipped", "failed", "not_processed", "success")


def _mark(row, status, code, reason):
    row.update(status=status, code=code, reason=reason)


def _finish(report, phase, cancelled=False):
    items = report["items"]
    counts = Counter(row["status"] for row in items)
    report.update(
        phase=phase,
        cancelled=cancelled,
        counts={key: counts[key] for key in STATES},
        selected_bytes=sum(r["size"] or 0 for r in items),
        unknown_sizes=sum(r["size"] is None for r in items),
        ready_bytes=sum(r["size"] for r in items if r["status"] == "ready"),
        exported_bytes=sum(r["size"] for r in items if r["status"] == "success"),
        partial=0 < counts["success"] < len(items),
    )
    return report


def _leaf(meta):
    raw = meta["name"]
    parts = raw.removeprefix("/").split("/")
    if meta["filesystem"] == "NTFS" and "/" in raw:
        raise ValueError("文件名含路径分隔符")
    if (
        meta["filesystem"].startswith("FAT")
        and meta["deleted"]
        and parts[-1].startswith("?")
    ):
        parts[-1] = f"_deleted_{meta['entry_offset']}_" + parts[-1][1:]
    for name in parts:
        if (
            not name
            or name[-1] in " ."
            or name in (".", "..")
            or "\ufffd" in name
            or any(
                ch in '<>:"/\\|?*' or unicodedata.category(ch) in ("Cc", "Cf", "Cs")
                for ch in name
            )
            or len(name.encode("utf-16le")) > 510
            or os.path.isreserved(name)
        ):
            raise ValueError("路径含跳转、链接流、无效字符或 Windows 保留名称")
    return parts[-1]


def _eligible(meta, segments):
    if meta["partial"] or meta["valid_bytes"] != meta["size"]:
        return "incomplete", "映射不完整、只覆盖首簇或存在未初始化区域"
    if meta["size"] and blocked_candidate(meta):
        return "allocation_blocked", meta["allocation"]["reason"]
    pos = 0
    for kind, start, n, addr, _ in segments:
        if (
            start != pos
            or kind not in ("data", "resident", "fixup")
            or addr is None
            or n <= 0
        ):
            return "incomplete", "数据段无法连续覆盖完整文件"
        pos += n
    if pos != meta["size"]:
        return "incomplete", "物理数据段长度与文件大小不符"
    return None


def _transfer(f, segments, cancel, output=None):
    digest = sha256()
    for _, _, n, addr, _ in segments:
        while n:
            catalog.checkpoint(cancel)
            count = min(n, 1 << 16)
            block = image.read_at(f, addr, count)
            if output is not None:
                output.write(block)
            digest.update(block)
            addr += count
            n -= count
    catalog.checkpoint(cancel)
    return digest.hexdigest()


def _digest(value):
    return sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _mapping(disk, offset, part, scan, cancel, carved):
    if carved is not None:
        return carved.mapping(disk, offset)
    return mapped_file(disk, offset, part, scan=scan, cancel=cancel, ordinary_only=True)


def _inspect(row, disk, part, scan, cancel, budget, carved=None):
    with _mapping(disk, row["entry_offset"], part, scan, cancel, carved) as (
        f,
        meta,
        segments,
    ):
        row.update(
            size=meta["size"],
            deleted=meta["deleted"],
            filesystem=meta["filesystem"],
            allocation=meta["allocation"]["status"],
            source_name=meta["name"],
        )
        issue = _eligible(meta, segments)
        if issue:
            _mark(row, "skipped", *issue)
            return
        try:
            row["name"] = _leaf(meta)
        except ValueError as exc:
            _mark(row, "skipped", "unsafe_name", str(exc))
            return
        if meta["size"] > MAX_BYTES - budget[0]:
            _mark(row, "skipped", "budget", "超出本批 64 MiB 读取预算")
            return
        budget[0] += meta["size"]
        row["mapping_sha256"] = _digest((meta, segments))
        row["sha256"] = _transfer(f, segments, cancel)
        if carved is not None and row["sha256"] != meta["expected_sha256"]:
            raise ValueError("源字节与深度扫描解码时不一致")
    _mark(row, "ready", "readable", "完整映射已核对，目标尚未检查")


def _names(folder, cancel):
    with os.scandir(folder) as entries:
        names = set()
        for i, entry in enumerate(entries):
            if i >= 100000:
                raise ValueError("目标目录超过 100000 项，无法核对名称")
            catalog.checkpoint(cancel)
            names.add(fold(entry.name))
    return names


def _exists(folder, name, names):
    if fold(name) in names:
        return True
    # Also catch short (8.3) aliases. Never follow the final entry.
    try:
        os.lstat(folder / name)
    except FileNotFoundError:
        return False
    return True


def _targets(report, folder, cancel):
    names = _names(folder, cancel)
    free = shutil.disk_usage(folder).free
    report.update(target_checked=True, free_bytes=free)
    for row in report["items"]:
        if row["status"] != "ready":
            continue
        if _exists(folder, row["name"], names):
            _mark(row, "skipped", "exists", "目标已有同名文件、目录、链接或别名")
        elif row["size"] > free:
            _mark(row, "skipped", "no_space", "剩余可用空间不足")
        else:
            free -= row["size"]
            _mark(row, "ready", "ready", "读取和目标预检通过，等待确认")


@dataclass
class Plan:
    disk: image.Disk
    part: int | None
    scan: catalog.Scan | None
    folder: Path | None
    key: tuple | None
    report: dict
    carved: object | None = None

    def token(self):
        # Bind command-line confirmation to the exact preview. Available space
        # can fluctuate, but decisions, offsets, identities and bytes cannot.
        return _digest(
            (
                self.disk.identity,
                str(self.disk.path),
                self.disk.sector,
                self.part,
                getattr(self.disk, "volume_start", None),
                getattr(self.disk, "boot_sha256", None),
                str(self.folder),
                self.key,
                self.report["items"],
            )
        )


def preflight(
    disk,
    entries,
    part=None,
    *,
    destination=None,
    scan=None,
    cancel=None,
    progress=None,
    carved=None,
):
    if not disk.path or disk.identity is None:
        raise ValueError("仅支持已核实的普通镜像")
    if not 1 <= len(entries) <= MAX_ITEMS or any(
        type(i) is not int or not 0 <= i < 2**63 for i in entries
    ):
        raise ValueError("请提供 1–100 个非负整数记录偏移")
    items = [
        dict(
            entry_offset=i,
            name=None,
            source_name=None,
            size=None,
            deleted=None,
            filesystem=None,
            allocation=None,
            sha256=None,
            mapping_sha256=None,
            status="not_processed",
            code="pending",
            reason="尚未处理",
        )
        for i in entries
    ]
    report = dict(
        items=items,
        limits=LIMITS.copy(),
        note=NOTE,
        target_checked=False,
        free_bytes=None,
        target_error=None,
        confirmation=None,
        candidate=isinstance(disk, image.CandidateDisk),
    )
    if carved is not None:
        from .deep import Batch, EXPORT_NOTE

        if not isinstance(carved, Batch) or part is not None or scan is not None:
            raise ValueError("深度扫描候选不能混用分区和目录索引")
        report.update(candidate=True, carved=True, note=EXPORT_NOTE)
    plan = Plan(disk, part, scan, None, None, report, carved)
    cancelled = False
    budget = [0]
    try:
        catalog.checkpoint(cancel)
        if getattr(disk, "selected_path", disk.path) != Path(disk.path):
            raise ValueError("镜像路径含链接或别名，请直接选择源文件")
        with image.open_image(disk) as f:
            if scan:
                scan.verify(f, disk, part)
        for i, row in enumerate(items):
            if progress:
                progress(i, len(items))
            catalog.checkpoint(cancel)
            try:
                _inspect(row, disk, part, scan, cancel, budget, carved)
            except (ValueError, EOFError, OverflowError) as exc:
                _mark(row, "skipped", "invalid_mapping", str(exc))
            except OSError as exc:
                _mark(row, "failed", "read_error", str(exc))
        keys = Counter(fold(r["name"]) for r in items if r["name"])
        for row in items:
            if row["name"] and keys[fold(row["name"])] > 1 and row["status"] == "ready":
                _mark(
                    row,
                    "skipped",
                    "collision",
                    "批内同名、大小写或 Unicode 规范化冲突，均不导出",
                )
        if destination is not None:
            try:
                with target.destination(destination, disk.path) as (folder, key):
                    _targets(report, folder, cancel)
                    plan.folder, plan.key = folder, key
            except (OSError, ValueError) as exc:
                report.update(target_checked=False, target_error=str(exc))
                for row in items:
                    if row["status"] == "ready":
                        _mark(row, "skipped", "unsafe_target", str(exc))
        if progress:
            progress(len(items), len(items))
        catalog.checkpoint(cancel)
    except (CancelledError, KeyboardInterrupt):
        cancelled = True
        for row in items:
            if row["status"] in ("ready", "not_processed"):
                _mark(row, "not_processed", "cancelled", "预检取消，未导出")
    _finish(report, "preflight", cancelled)
    if not cancelled and plan.folder and report["counts"]["ready"]:
        report["confirmation"] = plan.token()
    return plan


def _copy(plan, row, cancel):
    folder = plan.folder
    name = row["name"]
    if _exists(folder, name, _names(folder, cancel)):
        _mark(row, "skipped", "exists", "预检后目标已出现")
        return
    if shutil.disk_usage(folder).free < row["size"]:
        _mark(row, "skipped", "no_space", "可用空间不足")
        return
    target.recheck(folder, plan.key)
    with target.stage(folder) as staged:
        with _mapping(
            plan.disk,
            row["entry_offset"],
            plan.part,
            plan.scan,
            cancel,
            plan.carved,
        ) as (f, meta, segments):
            if (
                _eligible(meta, segments)
                or _leaf(meta) != name
                or _digest((meta, segments)) != row["mapping_sha256"]
            ):
                raise ValueError("预检后文件、映射或占用状态变化")
            if _transfer(f, segments, cancel, staged) != row["sha256"]:
                raise ValueError("预检后文件内容变化")
        staged.flush()
        if _exists(folder, name, _names(folder, cancel)):
            _mark(row, "skipped", "exists", "提交前目标已出现")
            return
        target.recheck(folder, plan.key)
        catalog.checkpoint(cancel)
        try:
            staged.publish(folder / name)
        except FileExistsError:
            _mark(row, "skipped", "exists", "提交时目标已出现，未覆盖")
            return
        _mark(row, "success", "exported", "已提交，复制字节与预检摘要相同")


def execute(plan, confirmation, *, cancel=None, progress=None):
    report = deepcopy(plan.report)
    items = report["items"]
    pending = [r for r in items if r["status"] == "ready"]
    for row in pending:
        _mark(row, "not_processed", "pending", "未处理")
    cancelled = False
    report["confirmation"] = None
    try:
        if (
            not confirmation
            or not plan.folder
            or confirmation != plan.report["confirmation"]
            or confirmation != plan.token()
        ):
            raise ValueError("确认码不匹配或清单已变化，请重新预检")
        catalog.checkpoint(cancel)
        with ExitStack() as stack:
            stack.enter_context(target.readonly_source(plan.disk))
            with image.open_image(plan.disk) as f:
                if plan.scan:
                    plan.scan.verify(f, plan.disk, plan.part)
            folder, key = stack.enter_context(
                target.destination(plan.folder, plan.disk.path)
            )
            if key != plan.key or folder != plan.folder:
                raise ValueError("目标目录身份已改变，请重新预检")
            for i, row in enumerate(pending):
                if progress:
                    progress(i, len(pending))
                catalog.checkpoint(cancel)
                try:
                    _copy(plan, row, cancel)
                except (ValueError, OverflowError, EOFError) as exc:
                    _mark(row, "failed", "source_changed", str(exc))
                except OSError as exc:
                    _mark(row, "failed", "io_error", str(exc))
            if progress:
                progress(len(pending), len(pending))
    except (CancelledError, KeyboardInterrupt):
        cancelled = True
        for row in pending:
            if row["status"] == "not_processed":
                _mark(row, "not_processed", "cancelled", "已取消，未提交")
    except (OSError, ValueError) as exc:
        report["error"] = str(exc)
        for row in pending:
            if row["status"] == "not_processed":
                _mark(row, "not_processed", "blocked", str(exc))
    return _finish(report, "export", cancelled)
