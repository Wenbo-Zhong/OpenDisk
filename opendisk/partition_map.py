"""Byte extents and display geometry for the read-only partition strip."""

from dataclasses import dataclass
from . import image

TYPES = {
    "c12a7328-f81f-11d2-ba4b-00a0c93ec93b": "ESP",
    "e3c9e316-0b5c-4db8-817d-f92df00215ae": "MSR",
    "de94bba4-06d1-4d40-a16a-bfd50179d6ac": "恢复分区",
    "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7": "基本数据",
    "system": "ESP",
    "reserved": "MSR",
    "basic": "基本数据",
    "recovery": "恢复分区",
    "0xef": "ESP",
    "0x0b": "FAT32",
    "0x0c": "FAT32",
    "0x06": "FAT16",
    "0x0e": "FAT16",
}
COLORS = {
    "NTFS": "#a35205",
    "FAT32": "#2556c5",
    "FAT": "#2556c5",
    "FAT16": "#176c9a",
    "EXFAT": "#087567",
    "MSR": "#59544b",
    "ESP": "#5652c6",
    "恢复分区": "#874579",
    "EXT4": "#646720",
}


def open_for_display(path, sector=None):
    """Read bounded hints in the open-image job, never in paint or on devices."""
    from .discovery import boot_signature, boot_geometry

    disk = image.inspect(path, sector)
    with image.open_image(disk) as f:
        for p in disk.parts[:256] or [disk]:
            if p.size < 512:
                continue
            head = image.read_at(f, getattr(p, "offset", 0), 512)
            kind = boot_signature(head)
            if kind in (None, "55AA") or head[510:] != b"\x55\xaa":
                continue
            try:
                bps, count = boot_geometry(kind, head)
            except (ValueError, OverflowError, EOFError):
                continue
            if bps in (512, 1024, 2048, 4096) and 0 < count * bps <= p.size:
                if kind == "FAT":
                    if head[82:90] == b"FAT32   ":
                        kind = "FAT32"
                    elif head[54:62] in (b"FAT12   ", b"FAT16   "):
                        kind = head[54:59].decode("ascii")
                # Presentation hint only. Do not manufacture a Volume or persist it.
                p.boot_hint = kind + "?"
    return disk


def caption(p):
    v = p.volume
    name = p.name
    if v:
        drive = next(
            (s[:2] for s in v.mounts if len(s) in (2, 3) and s[1:2] == ":"), ""
        )
        if drive:
            name = drive
        if v.label and name != v.label:
            name = f"{v.label} ({name})"
    return " ".join(name.split())


def filesystem(p):
    return (p.volume and p.volume.filesystem) or getattr(p, "boot_hint", "")


def kind(p):
    key = getattr(p, "kind", getattr(p, "style", "")).removeprefix("逻辑 ")
    return TYPES.get(key.lower(), key)


def color(p):
    role = kind(p)
    key = role if role in ("ESP", "MSR") else filesystem(p).rstrip("?").upper() or role
    return COLORS.get(key, "#41658b")


def logical(p):
    return getattr(p, "kind", "").lower().startswith(("逻辑", "logical"))


@dataclass(frozen=True)
class Usage:
    capacity: int
    free: int

    @property
    def used(self):
        return self.capacity - self.free

    def used_width(self, width):
        """Round only once, in pixels. Both sides share the same boundary."""
        return (width * self.used + self.capacity // 2) // self.capacity

    @property
    def percent(self):
        tenths = self.used_width(1000)
        if self.used and tenths == 0:
            return "<0.1%"
        if self.free and tenths == 1000:
            return ">99.9%"
        return f"{tenths / 10:g}%"


def usage(p):
    """Use the existing volume snapshot, never the enclosing partition as a fallback."""
    v = p.volume
    if not v or type(v.capacity) is not int or type(v.free) is not int:
        return None
    if not 0 < v.capacity <= p.size or not 0 <= v.free <= v.capacity:
        return None
    return Usage(v.capacity, v.free)


@dataclass(frozen=True)
class Region:
    index: int | None  # -1 for a whole source, None for a gap
    start: int
    end: int
    label: str = ""
    extended: bool = False

    @property
    def length(self):
        return self.end - self.start


def regions(d):
    if not d or not d.size:
        return []
    whole = [Region(-1, 0, d.size)]
    if not d.parts and not d.gpt_usable:
        return whole
    # Partition, EBR and GPT metadata all use half-open byte ranges.
    lo, hi = d.gpt_usable or (0, d.size)
    if d.style == "MBR" and d.sector:
        lo, hi = d.sector, d.size // d.sector * d.sector
    blocks = [(p.offset, p.offset + p.size, i) for i, p in enumerate(d.parts)]
    blocks.extend((x, x + d.sector, -1) for x in d.ebr_offsets)
    result = []
    known = bool(d.gpt_usable or (d.path and d.style == "MBR"))

    def gap(a, b):
        cuts = [a, *[x for x in (d.extended_bounds or ()) if a < x < b], b]
        for start, end in zip(cuts, cuts[1:]):
            if end <= start:
                continue
            ext = bool(
                d.extended_bounds
                and d.extended_bounds[0] <= start < d.extended_bounds[1]
            )
            result.append(Region(None, start, end, "空闲" if known else "未映射", ext))

    pos = lo
    for start, end, i in sorted(blocks):
        if not pos <= start < end <= hi:
            return [Region(-1, 0, d.size, "布局范围异常")]
        gap(pos, start)
        if i >= 0:
            result.append(Region(i, start, end))
        pos = end
    gap(pos, hi)
    return result


def geometry(items, width, minimum=13):
    """Clamp small partitions only, then divide remaining pixels proportionally."""
    if not items or width <= 0:
        return []
    parts = [i for i, r in enumerate(items) if r.index is not None]
    floor = min(minimum, width // max(1, len(parts)))
    fixed = set()
    space = width
    total = sum(r.length for r in items)
    for i in sorted(parts, key=lambda k: items[k].length):
        if items[i].length * space >= floor * total:
            break
        fixed.add(i)
        total -= items[i].length
        space -= floor
    out = []
    used = left = extra = 0
    for i, r in enumerate(items):
        if i in fixed:
            extra += floor
        else:
            used += r.length
        right = extra + (used * space + total // 2) // total
        if right > left:
            out.append((r, left, right))
        left = right
    return out
