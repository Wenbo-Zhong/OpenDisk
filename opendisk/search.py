"""Directory queries on immutable metadata. Date keys use the recorded calendar."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal
from unicodedata import normalize

from dissect.util.ts import dostimestamp


Kind = Literal["all", "file", "directory"]
Group = Literal["all", "linked", "unlinked"]
TimeState = Literal["all", "known", "unknown", "zoned", "unzoned"]
Sort = Literal["scan", "path", "name", "extension", "size", "modified", "entry_offset"]
SORT_KEYS = {
    "scan": "rowid",
    "path": "path_key",
    "name": "name_key",
    "extension": "extension",
    "size": "size",
    "modified": "modified",
    "entry_offset": "entry_offset",
}
BASIC = "path,deleted,directory,first_cluster,size,entry_offset"
STORED = "path,deleted,directory,first_cluster,size,modified,utc_offset_minutes,modified_source,unlinked,entry_offset"
DETAIL = BASIC + ",parent,name,modified,utc_offset_minutes,modified_source,unlinked"
UNKNOWN = None, None, None
ORPHANS = "/[未关联]"


def fold(value):
    return normalize("NFC", value.casefold())


def dos_modified(value, centis=0, zone=None):
    # Dissect maps zero months/days to January/1. Preserve missing dates instead.
    if not ((value >> 21) & 15 and (value >> 16) & 31) or not 0 <= centis <= 199:
        return UNKNOWN
    try:
        stamp = dostimestamp(value, centis)
    except ValueError:
        return UNKNOWN
    offset = None
    if zone is not None and zone & 128:
        offset = ((zone & 63) - (zone & 64)) * 15
    return (
        stamp.isoformat(timespec="microseconds") + "0",
        offset,
        "FAT" if zone is None else "exFAT",
    )


def ntfs_modified(standard, filename):
    # Avoid a floating-point round trip for 100 ns FILETIME ordering.
    for value, source in (
        (standard, "$STANDARD_INFORMATION"),
        (filename, "$FILE_NAME"),
    ):
        if value and value > 0:
            try:
                seconds, fraction = divmod(value, 10_000_000)
                stamp = datetime(1601, 1, 1) + timedelta(seconds=seconds)
                return f"{stamp.isoformat()}.{fraction:07d}", 0, source
            except OverflowError:
                continue
    return UNKNOWN


def valid_time(fs, stamp, offset, source):
    if stamp is None:
        return offset is None and source is None
    if not isinstance(stamp, str) or len(stamp) != 27 or stamp[-1] not in "0123456789":
        return False
    try:
        dt = datetime.fromisoformat(stamp[:-1])
    except ValueError:
        return False
    if dt.isoformat(timespec="microseconds") != stamp[:-1]:
        return False
    if offset is not None and type(offset) is not int:
        return False
    if fs == "NTFS":
        return (
            source in ("$STANDARD_INFORMATION", "$FILE_NAME")
            and offset == 0
            and stamp > "1601-01-01T00:00:00.0000000"
        )
    if not 1980 <= dt.year <= 2107:
        return False
    if fs == "exFAT":
        return (
            source == "exFAT"
            and stamp.endswith("00000")
            and (offset is None or (-960 <= offset <= 945 and offset % 15 == 0))
        )
    return (
        source == "FAT"
        and offset is None
        and stamp.endswith("0000000")
        and dt.second % 2 == 0
    )


def time_label(row):
    stamp = row.get("modified")
    if not stamp:
        return "未知"
    minutes = row["utc_offset_minutes"]
    zone = "时区未知" if minutes is None else "UTC"
    if minutes:
        h, m = divmod(abs(minutes), 60)
        zone += f"{'+' if minutes > 0 else '-'}{h:02d}:{m:02d}"
    return stamp.replace("T", " ").rstrip("0").rstrip(".") + " " + zone


def indexed(row):
    path = row[0]
    parent, _, name = path.rpartition("/")
    key = fold(name)
    prefix, _, suffix = key.rpartition(".")
    return (*row, parent or "/", name, fold(path), key, suffix if prefix else "")


def check_date(value):
    try:
        if value and date.fromisoformat(value).isoformat() != value:
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("修改日期须为有效的 YYYY-MM-DD") from None


@dataclass(frozen=True)
class FileQuery:
    parent: str = ""
    recursive: bool = False
    group: Group = "all"
    kind: Kind = "all"
    name: str = ""
    exclude: str = ""
    extension: str = ""
    max_size: int | None = None
    modified_from: str = ""
    modified_to: str = ""
    time_state: TimeState = "all"
    sort: Sort = "scan"
    descending: bool = False

    def __post_init__(self):
        if (
            self.kind not in ("all", "file", "directory")
            or self.group not in ("all", "linked", "unlinked")
            or self.sort not in SORT_KEYS
            or self.time_state not in ("all", "known", "unknown", "zoned", "unzoned")
        ):
            raise ValueError("无效的类型、分组、时间状态或排序字段")
        for text in (self.name, self.exclude, self.extension):
            if len(text) > 256 or "\0" in text:
                raise ValueError("名称及扩展名最多 256 字符，不能含空字符")
        if self.extension and (
            not self.extension.removeprefix(".")
            or any(x in self.extension.removeprefix(".") for x in "./\\")
        ):
            raise ValueError("请输入最后一级扩展名，如 txt 或 .txt")
        p = self.parent
        if p and (
            len(p) > 4096
            or not p.startswith("/")
            or "\0" in p
            or "//" in p
            or (p != "/" and p.endswith("/"))
        ):
            raise ValueError("父目录须为索引绝对路径，如 / 或 /文档")
        if self.recursive and not p:
            raise ValueError("递归查询须指定父目录")
        if self.max_size is not None and not 0 <= self.max_size < 2**63:
            raise ValueError("最大大小应为 0 至 9223372036854775807 字节")
        check_date(self.modified_from)
        check_date(self.modified_to)
        if self.modified_to and self.modified_from > self.modified_to:
            raise ValueError("起始日期不能晚于结束日期")
        if self.time_state == "unknown" and (self.modified_from or self.modified_to):
            raise ValueError("未知修改时间不能同时指定日期范围")

    def validate_size(self, minimum):
        if self.max_size is not None and self.max_size < minimum:
            raise ValueError("最大大小不能小于最小大小")

    def sql(self, deleted, contains, minimum):
        self.validate_size(minimum)
        clauses, values = [], []

        def add(expr, value):
            clauses.append(expr)
            values.append(value)

        if deleted:
            add("deleted=?", 1)
        if contains:
            add("instr(path_key,?)>0", fold(contains))
        if minimum:
            add("size>=?", minimum)
        if self.max_size is not None:
            add("size<=?", self.max_size)
        if self.parent:
            if self.recursive:
                add("instr(path,?)=1", self.parent.rstrip("/") + "/")
            else:
                add("parent=?", self.parent)
        if self.group != "all":
            add("unlinked=?", int(self.group == "unlinked"))
        if self.kind != "all":
            add("directory=?", int(self.kind == "directory"))
        if self.name:
            add("instr(name_key,?)>0", fold(self.name))
        if self.exclude:
            add("instr(name_key,?)=0", fold(self.exclude))
        if self.extension:
            add("extension=?", fold(self.extension.removeprefix(".")))
        if self.modified_from:
            add("modified>=?", self.modified_from)
        if self.modified_to:
            add("substr(modified,1,10)<=?", self.modified_to)
        if self.time_state != "all":
            clauses.append(
                "modified IS NULL"
                if self.time_state == "unknown"
                else "modified IS NOT NULL"
            )
            if self.time_state in ("zoned", "unzoned"):
                clauses.append(
                    "utc_offset_minutes IS NULL"
                    if self.time_state == "unzoned"
                    else "utc_offset_minutes IS NOT NULL"
                )
        order = SORT_KEYS[self.sort] + (" DESC" if self.descending else " ASC")
        if self.sort == "modified":
            order = "modified IS NULL, " + order
        if self.sort != "scan":
            order += ", rowid ASC"
        return (" WHERE " + " AND ".join(clauses) if clauses else ""), values, order
