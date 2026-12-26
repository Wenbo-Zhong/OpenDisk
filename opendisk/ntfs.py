"""Read a bounded prefix of the NTFS 3.x MFT."""

from concurrent.futures import CancelledError
from io import BytesIO

from dissect.ntfs.attr import AttributeHeader
from dissect.ntfs.c_ntfs import ATTRIBUTE_TYPE_CODE, c_ntfs
from dissect.ntfs.mft import MftRecord
from dissect.ntfs.util import segment_reference

from .search import ntfs_modified
from .image import read_at
from .streams import mft_records


def record(raw):
    if raw[:4] != b"FILE" or len(raw) < 512 or len(raw) % 512:
        raise ValueError("无效的 MFT 文件记录")
    try:
        mft = MftRecord.from_bytes(raw)
    except ValueError as exc:
        raise ValueError("MFT 更新序列不一致") from exc
    h = mft.header
    usa = h.MultiSectorHeader.UpdateSequenceArrayOffset
    count = h.MultiSectorHeader.UpdateSequenceArraySize
    pos, used = h.FirstAttributeOffset, h.BytesInUse
    if not (
        42 <= usa
        and usa + 2 * count <= min(pos, 510)
        and count == len(raw) // 512 + 1
        and pos % 8 == 0
        and pos + 4 <= used <= h.BytesAllocated == len(raw)
    ):
        raise ValueError("MFT 记录头越界")
    base = h.BaseFileRecordSegment
    link = segment_reference(base) | (base.SequenceNumber << 48)
    attrs = []
    # Use a record-local handle, never follow external attribute lists. Dissect
    # reads the entire form union even for a short resident header at the end.
    buf = mft.data
    fh = BytesIO(buf)
    while pos + 4 <= used:
        if buf[pos : pos + 4] == b"\xff" * 4:
            return h.SequenceNumber, h.Flags, link, attrs
        if pos + 24 > used:
            break
        if pos + len(c_ntfs._ATTRIBUTE_RECORD_HEADER) > len(buf):
            fh = BytesIO(buf + bytes(len(c_ntfs._ATTRIBUTE_RECORD_HEADER)))
        attr = AttributeHeader(fh, pos)
        length = attr.record_length
        if (
            attr.header.FormCode > 1
            or length < (24 if attr.resident else 64)
            or length % 8
            or pos + length > used
        ):
            break
        if attr.type in (
            ATTRIBUTE_TYPE_CODE.ATTRIBUTE_LIST,
            ATTRIBUTE_TYPE_CODE.REPARSE_POINT,
        ) or (attr.type == ATTRIBUTE_TYPE_CODE.DATA and attr.header.NameLength):
            # Keep these headers separate from the unnamed stream. Only inspect
            # a named attribute's payload after validating its own bounds.
            attrs.append(attr)
        elif attr.type == ATTRIBUTE_TYPE_CODE.STANDARD_INFORMATION:
            if attr.resident and not attr.header.NameLength and attr.size in (48, 72):
                start = attr.header.Form.Resident.ValueOffset
                if 24 <= start <= length - attr.size:
                    attrs.append(attr)
        elif not attr.header.NameLength and attr.type in (
            ATTRIBUTE_TYPE_CODE.FILE_NAME,
            ATTRIBUTE_TYPE_CODE.DATA,
        ):
            if attr.resident:
                start = attr.header.Form.Resident.ValueOffset
                if start < 24 or start + attr.size > length:
                    break
            elif attr.type == ATTRIBUTE_TYPE_CODE.FILE_NAME:
                break
            if not attr.lowest_vcn:
                attrs.append(attr)
        pos += length
    raise ValueError("MFT 属性范围异常")


def stream(attrs):
    values = [
        attr
        for attr in attrs
        if attr.type == ATTRIBUTE_TYPE_CODE.DATA and not attr.header.NameLength
    ]
    if len(values) != 1:
        raise ValueError("未找到唯一的未命名数据流")
    return values[0]


def mapping(attr, clusters):
    pos = attr.header.Form.Nonresident.MappingPairsOffset
    if not 64 <= pos < attr.record_length or attr.flags or attr.compression_unit:
        raise ValueError("不支持该 MFT 数据属性")
    # Dissect decodes variable-length deltas, but doesn't enforce the end of
    # this attribute. Require a terminator and reject sparse or oversized pairs.
    attr.fh.seek(attr.offset)
    raw = attr.fh.read(attr.record_length)
    widths = []
    while pos < len(raw) and raw[pos]:
        n, m = raw[pos] & 15, raw[pos] >> 4
        if not (1 <= n <= 8 and 1 <= m <= 8):
            raise ValueError("MFT 数据段编码异常")
        widths.append(n)
        pos += 1 + n + m
    if pos >= len(raw) or not widths:
        raise ValueError("MFT 数据段不完整")
    runs = []
    total = 0
    for (lcn, length), width in zip(attr.dataruns(), widths, strict=True):
        # 3.16 sign-extends both integers. Only the LCN delta is signed.
        if length < 0:
            length += 1 << (8 * width)
        if not 0 <= lcn < lcn + length <= clusters:
            raise ValueError("MFT 数据段越界")
        total += length
        runs.append((lcn, length))
    ordered = sorted(runs)
    if total != 1 + attr.highest_vcn or any(
        x + n > y for (x, n), (y, _) in zip(ordered, ordered[1:])
    ):
        raise ValueError("MFT 数据段不完整或重叠")
    return runs, total


def metadata(attrs, *, with_time=False):
    standard = None
    names = []
    size = None
    for attr in attrs:
        if attr.header.NameLength or attr.type in (
            ATTRIBUTE_TYPE_CODE.ATTRIBUTE_LIST,
            ATTRIBUTE_TYPE_CODE.REPARSE_POINT,
        ):
            continue
        if attr.type == ATTRIBUTE_TYPE_CODE.DATA:
            size = attr.size
            continue
        if attr.type == ATTRIBUTE_TYPE_CODE.STANDARD_INFORMATION:
            if with_time:
                standard = c_ntfs.STANDARD_INFORMATION_EX(
                    attr.data().ljust(72, b"\0")
                ).LastModificationTime
            continue
        data = attr.data()
        try:
            fn = c_ntfs.FILE_NAME(data)
        except EOFError:
            continue
        except UnicodeDecodeError:
            # Deleted records may contain lone surrogates. Preserve the name
            # with replacement characters and let Dissect parse the reference.
            text = data[66 : 66 + data[64] * 2].decode("utf-16le", "replace")
            fn = c_ntfs.FILE_NAME(data[:66] + text.encode("utf-16le"))
        name = str(fn.FileName)
        if not name or any(ord(c) < 32 or c in "/\\" for c in name):
            continue
        ref = fn.ParentDirectory
        names.append(
            (
                fn.Flags == 2,
                segment_reference(ref),
                ref.SequenceNumber,
                name,
                fn.FileSize,
                fn.LastModificationTime,
            )
        )
    if not names:
        return None
    _, parent, seq, name, fallback, modified = min(names, key=lambda row: row[0])
    length = fallback if size is None else size
    if not 0 <= length < 1 << 63:
        raise ValueError("NTFS 文件长度异常")
    if with_time:
        return parent, seq, name, length, ntfs_modified(standard, modified)
    return parent, seq, name, length


def is_named_data(attr):
    return attr.type == ATTRIBUTE_TYPE_CODE.DATA and bool(attr.header.NameLength)


def describe_stream(attr, reader):
    """Validate the name before Dissect reads it from the record-local handle."""
    header = attr.header
    first = header.NameOffset
    end = first + header.NameLength * 2
    minimum = 24 if attr.resident else 64
    if not minimum <= first < end <= attr.record_length or first % 2:
        raise ValueError("备用流名称越界")
    try:
        name = attr.name
    except UnicodeError as exc:
        raise ValueError("备用流名称编码异常") from exc
    if not name.isprintable() or attr.size < 0:
        raise ValueError("备用流名称或长度异常")
    reason = None
    if attr.resident:
        start = header.Form.Resident.ValueOffset
        if not end <= start <= start + attr.size <= attr.record_length:
            raise ValueError("备用流驻留内容越界或与名称重叠")
    else:
        form = header.Form.Nonresident
        if not end <= form.MappingPairsOffset <= attr.record_length:
            raise ValueError("备用流数据段越界或与名称重叠")
        if not 0 <= form.ValidDataLength <= attr.size:
            raise ValueError("备用流有效长度异常")
    if attr.flags or attr.compression_unit:
        reason = "暂不支持压缩、加密、稀疏或带其他标志的备用流"
    elif not attr.resident and attr.size:
        try:
            _, count = mapping(attr, reader.clusters)
            if count * reader.cluster < attr.size:
                reason = "基础记录中的数据段未覆盖完整备用流"
        except ValueError as exc:
            reason = str(exc)
    return dict(
        stream_id=attr.offset,
        name=name,
        size=attr.size,
        resident=attr.resident,
        flags=attr.flags,
        reason=reason,
    )


class Reader:
    filesystem = "NTFS"

    def __init__(self, f, base, length, cancel):
        self.f, self.base, self.cancel = f, base, cancel
        if length < 512:
            raise ValueError("NTFS 引导扇区不完整")
        boot = read_at(f, base, 512)
        header = c_ntfs.BOOT_SECTOR(boot)
        bps, spc = header.Bpb.BytesPerSector, header.Bpb.SectorsPerCluster & 0xFF
        sectors, mft = header.NumberSectors, header.MftStartLcn
        code = header.ClustersPerFileRecordSegment
        self.cluster = bps * spc
        self.clusters = sectors // spc if spc else 0
        self.unit = 1 << -code if code < 0 else code * self.cluster
        if not (
            header.Oem == b"NTFS    "
            and boot[510:] == b"\x55\xaa"
            and bps in (512, 1024, 2048, 4096)
            and spc in (1, 2, 4, 8, 16, 32, 64, 128)
            and sectors * bps <= length
            and 512 <= self.unit <= 65536
            and not self.unit & (self.unit - 1)
            and 0 < mft * self.cluster <= sectors * bps - self.unit
        ):
            raise ValueError("NTFS 引导参数异常或不支持")
        _, flags, link, attrs = record(read_at(f, base + mft * self.cluster, self.unit))
        data = stream(attrs)
        if not flags & 1 or link or data.resident:
            raise ValueError("无法定位 $MFT 数据属性")
        self.runs, total = mapping(data, self.clusters)
        size, initialized = data.size, data.header.Form.Nonresident.ValidDataLength
        if (
            self.runs[0][0] != mft
            or not self.unit <= initialized <= size <= sectors * bps
        ):
            raise ValueError("MFT 长度或位置异常")
        self.limit = min(
            initialized, total * self.cluster, 128 << 20, 100000 * self.unit
        )
        self.partial = self.limit < initialized or self.limit % self.unit != 0
        self.invalid = 0

    def raw_records(self):
        yield from mft_records(self)

    def file_attributes(self, offset):
        bitmap_record = None
        for number, (pos, raw) in enumerate(self.raw_records()):
            if number == 6:
                bitmap_record = raw
            if pos != offset or number < 16:
                continue
            _, flags, link, attrs = record(raw)
            if getattr(self, "ordinary_only", False):
                if c_ntfs._FILE_RECORD_SEGMENT_HEADER(raw).ReferenceCount > 1:
                    raise ValueError("不导出多链接文件")
                for a in attrs:
                    if a.type == ATTRIBUTE_TYPE_CODE.REPARSE_POINT:
                        raise ValueError("不导出重解析点")
                    if a.type in (
                        ATTRIBUTE_TYPE_CODE.STANDARD_INFORMATION,
                        ATTRIBUTE_TYPE_CODE.FILE_NAME,
                    ):
                        pos = (
                            32
                            if a.type == ATTRIBUTE_TYPE_CODE.STANDARD_INFORMATION
                            else 56
                        )
                        if int.from_bytes(a.data()[pos : pos + 4], "little") & 0x400:
                            raise ValueError("不导出重解析点")
            info = metadata(attrs)
            if link or flags & 2 or not info:
                raise ValueError("需要普通文件的基础记录")
            return info[2], not flags & 1, attrs, bitmap_record
        raise ValueError("扫描范围内没有此 MFT 记录")

    def find_file(self, offset, stream_id=None):
        name, deleted, attrs, bitmap = self.file_attributes(offset)
        if stream_id is None:
            return name, deleted, stream(attrs), bitmap
        # IDs only select headers discovered during this walk. They are
        # never used directly as seek positions or as host paths.
        for attr in attrs:
            if attr.offset == stream_id and is_named_data(attr) and not attr.lowest_vcn:
                item = describe_stream(attr, self)
                if item["reason"]:
                    raise ValueError(item["reason"])
                return name, deleted, attr, bitmap
        raise ValueError("该记录中没有对应的 NTFS 备用数据流")

    def records(self):
        nodes = {}
        progress = getattr(self, "progress", None)
        for number, (offset, raw) in enumerate(self.raw_records()):
            if progress and number % 512 == 0:
                progress("检查 MFT 记录", number)
            if number < 16 and number != 5 or raw[:4] == bytes(4):
                continue
            try:
                seq, flags, link, attrs = record(raw)
                if link:
                    continue
                info = metadata(attrs, with_time=True)
                if info:
                    nodes[number] = (seq, flags, offset, *info)
            except ValueError:
                self.invalid += 1
        for number, (_, flags, offset, parent, seq, name, size, stamp) in nodes.items():
            if number == 5:
                continue
            if self.cancel and self.cancel.is_set():
                raise CancelledError()
            unlinked = False
            path = [name]
            seen = {number}
            while True:
                ancestor = nodes.get(parent)
                if (
                    parent in seen
                    or not ancestor
                    or not ancestor[1] & 2
                    or ancestor[0] != seq
                    or len(seen) > 128
                ):
                    unlinked = True
                    path.append("[未关联]")
                    break
                if parent == 5:
                    break
                seen.add(parent)
                _, _, _, parent, seq, name, _, _ = ancestor
                path.append(name)
            yield (
                "/" + "/".join(reversed(path)),
                not flags & 1,
                bool(flags & 2),
                None,
                size,
                *(
                    (*stamp, unlinked)
                    if getattr(self, "include_metadata", False)
                    else ()
                ),
                offset,
            )
