"""Read verified NTFS and exFAT runs using Dissect."""

from concurrent.futures import CancelledError

from dissect.util.stream import RangeStream, RunlistStream


def run_stream(f, base, clusters, cluster, runs, length):
    if base < 0 or clusters <= 0 or cluster <= 0:
        raise ValueError("卷参数异常")
    if any(
        start < 0 or count <= 0 or start + count > clusters for start, count in runs
    ):
        raise ValueError("数据段越界")
    if not 0 <= length <= sum(count for _, count in runs) * cluster:
        raise ValueError("数据段不足")
    # Byte alignment prevents prefetch beyond initialized data.
    volume = RangeStream(f, base, clusters * cluster, align=1)
    return RunlistStream(volume, runs, length, cluster, align=1)


def prefix(f, base, clusters, cluster, runs, valid, want, *, start=0):
    if not (0 <= valid <= want <= 4096 and start >= 0):
        raise ValueError("预览范围异常")
    if not valid:
        run_stream(f, base, clusters, cluster, runs, 0)
        return bytes(want)
    stream = run_stream(f, base, clusters, cluster, runs, start + valid)
    stream.seek(start)
    data = stream.read(valid)
    if len(data) != valid:
        raise ValueError("镜像不完整或读取过程中发生变化")
    return data.ljust(want, b"\0")


def mft_ranges(reader):
    """Absolute image start, exclusive end, and logical MFT start, in bytes."""
    logical = 0
    for lcn, count in reader.runs:
        start = reader.base + lcn * reader.cluster
        length = count * reader.cluster
        yield start, start + length, logical
        logical += length


def mft_records(reader):
    stream = run_stream(
        reader.f,
        reader.base,
        reader.clusters,
        reader.cluster,
        reader.runs,
        reader.limit,
    )
    # Logical bytes come from Dissect. Keep physical starts for entry_offset.
    runs = mft_ranges(reader)
    boundary = delta = 0
    unit = reader.unit
    limit = reader.limit - reader.limit % unit
    for start in range(0, limit, 1 << 20):
        if reader.cancel and reader.cancel.is_set():
            raise CancelledError()
        n = min(1 << 20, limit - start)
        chunk = stream.read(n)
        if len(chunk) != n:
            raise ValueError("MFT 读取不完整")
        for i in range(0, n, unit):
            if reader.cancel and reader.cancel.is_set():
                raise CancelledError()
            pos = start + i
            while pos >= boundary:
                physical, end, logical = next(runs)
                delta = physical - logical
                boundary = end - delta
            yield pos + delta, chunk[i : i + unit]
