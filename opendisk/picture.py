"""Bounded image checks. Only annotated metadata and a freshly encoded thumbnail leave here."""

from concurrent.futures import CancelledError
import json
from multiprocessing.shared_memory import SharedMemory
from pathlib import Path
import subprocess
import sys
from uuid import uuid4
from threading import BoundedSemaphore
from time import monotonic

from .catalog import checkpoint
from .extents import mapped_file, blocked_candidate, MappingError, UnsupportedStream
from .image import read_at

from .picture_codec import (
    MAX_INPUT,
    DECODE_SECONDS,
    LIMITS,
    identify,
    skipped,
    MAX_RESULT,
    HEADER,
    WORKER_FLAG,
)

SLOT = BoundedSemaphore(1)
NOTE = (
    "仅检查所选流的可读字节。识别、缩略图或解码通过均不能证明原文件完整或已成功恢复。"
)


def _command(name):
    # Only the bundled application or this project's isolated decoder. No shell,
    # image path, file name or user-provided switches are passed to a viewer.
    cmd = [sys.executable]
    if not getattr(sys, "frozen", False):
        cmd.extend(["-I", str(Path(__file__).with_name("picture_codec.py"))])
    return [*cmd, WORKER_FLAG, name]


def _isolated(data, thumbnail, cancel):
    failure = skipped("worker_error", "解码进程不可用或异常退出")
    try:
        block = SharedMemory(
            "odpic_" + uuid4().hex,
            create=True,
            size=HEADER.size + max(MAX_RESULT, len(data)),
        )
    except OSError:
        return skipped("memory_budget", "无法分配受限解码缓冲区")
    try:
        HEADER.pack_into(block.buf, 0, b"ODP1", len(data), int(thumbnail))
        block.buf[HEADER.size : HEADER.size + len(data)] = data
        checkpoint(cancel)
        deadline = monotonic() + DECODE_SECONDS
        with subprocess.Popen(
            _command(block.name),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ) as worker:
            try:
                while True:
                    checkpoint(cancel)
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        return skipped("timeout", "解码进程超过时间预算")
                    try:
                        code = worker.wait(timeout=min(0.04, remaining))
                        break
                    except subprocess.TimeoutExpired:
                        continue
            finally:
                if worker.poll() is None:
                    worker.kill()
            magic, size, _ = HEADER.unpack_from(block.buf)
            if code or magic != b"ODR1" or not 0 < size <= MAX_RESULT:
                return failure
            return json.loads(bytes(block.buf[HEADER.size : HEADER.size + size]))
    except (OSError, ValueError):
        return failure
    finally:
        block.close()
        block.unlink()


def decode_candidate(data, cancel=None):
    """Use the same single-worker budget for already framed in-memory candidates."""
    checkpoint(cancel)
    if not 0 < len(data) <= MAX_INPUT or not identify(data):
        raise ValueError("图片候选输入超限或格式不支持")
    if not SLOT.acquire(blocking=False):
        raise ValueError("已有图片检查任务，请稍后用原检查点重试")
    try:
        return _isolated(data, False, cancel)
    finally:
        SLOT.release()


def _read(f, segments, limit, cancel):
    buf = bytearray()
    for kind, pos, length, addr, _ in segments:
        if len(buf) >= limit:
            break
        if kind not in ("data", "resident", "fixup") or addr is None or pos != len(buf):
            break
        n = min(length, limit - pos)
        while n:
            checkpoint(cancel)
            # Stop non-images at the signature, even on a fragmented stream.
            count = min(n, 8 - len(buf) if len(buf) < 8 else 65536)
            buf.extend(read_at(f, addr, count))
            if len(buf) == 8 and not identify(buf):
                break
            addr += count
            n -= count
    return bytes(buf)


def _inspect(disk, entry_offset, part, stream_id, scan, thumbnail, cancel, result):
    with mapped_file(
        disk, entry_offset, part, stream_id=stream_id, scan=scan, cancel=cancel
    ) as (f, meta, segments):
        for key in (
            "name",
            "stream_name",
            "filesystem",
            "size",
            "deleted",
            "allocation",
            "valid_bytes",
        ):
            result[key] = meta[key]
        if blocked_candidate(meta):
            return skipped("allocation_blocked", meta["allocation"]["reason"])
        size = meta["size"]
        # Partial FAT deletion mappings stop at the first cluster. Logical zeroes
        # are not substituted for unavailable original file bytes.
        partial = meta["partial"] or meta["valid_bytes"] != size
        limit = min(size, 8 if partial or size > MAX_INPUT else MAX_INPUT)
        data = _read(f, segments, limit, cancel)
        result["bytes_read"] = len(data)
        result["format"] = kind = identify(data)
        name = meta["stream_name"] or meta["name"]
        suffix = (
            name.rsplit("/", 1)[-1].rpartition(".")[2].casefold()
            if "." in name.rsplit("/", 1)[-1]
            else ""
        )
        if kind and suffix:
            result["extension_matches"] = suffix in (
                ("jpg", "jpeg", "jpe", "jfif") if kind == "JPEG" else ("png",)
            )
        if not size or partial or len(data) < min(limit, 8):
            return skipped("incomplete", "空流、仅首簇可读或有效数据不足，未送入解码器")
        if size > MAX_INPUT:
            return skipped("input_budget", "文件超过 4 MiB 输入上限，仅检查签名")
        if not kind:
            return skipped("unsupported", "未识别到支持的 JPEG 或 PNG 签名")
        if len(data) != size:
            return skipped("incomplete", "可读取的数据段未覆盖完整文件")
        checkpoint(cancel)
        return _isolated(data, thumbnail, cancel)


def check_image(
    disk,
    entry_offset,
    part=None,
    *,
    stream_id=None,
    scan=None,
    thumbnail=False,
    cancel=None,
):
    result = dict(
        entry_offset=entry_offset,
        part=part,
        stream_id=stream_id,
        name=None,
        stream_name=None,
        filesystem=None,
        deleted=None,
        allocation=None,
        size=None,
        valid_bytes=None,
        bytes_read=0,
        format=None,
        width=None,
        height=None,
        extension_matches=None,
        thumbnail=None,
        limits=LIMITS.copy(),
        note=NOTE,
    )
    try:
        checkpoint(cancel)
        if not SLOT.acquire(blocking=False):
            return {**result, **skipped("busy", "已有图片检查正在运行，请稍后重试")}
        try:
            outcome = _inspect(
                disk, entry_offset, part, stream_id, scan, thumbnail, cancel, result
            )
            checkpoint(cancel)
            return {**result, **outcome}
        finally:
            SLOT.release()
    except (CancelledError, KeyboardInterrupt):
        return {**result, **skipped("cancelled", "已取消图片检查")}
    except MappingError as exc:
        return {**result, **skipped("invalid_mapping", str(exc))}
    except UnsupportedStream as exc:
        return {**result, **skipped("unsupported", str(exc))}
