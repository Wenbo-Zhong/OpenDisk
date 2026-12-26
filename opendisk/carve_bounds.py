"""Frame consecutive bytes for an isolated decoder. Never search for a bare end marker."""

import re
import zlib
from . import catalog
from .picture_codec import PNG

MAX_MARKERS = 65536
_FILL = re.compile(rb"\xff+")


class Short(Exception):
    """A required byte is outside the available contiguous prefix."""


class Unsupported(Exception):
    """Recognized, but outside the narrow single-picture framing policy."""


def _png(data, cancel):
    pos = len(PNG)
    pixels = False
    view = memoryview(data)
    for index in range(MAX_MARKERS):
        catalog.checkpoint(cancel)
        if pos + 8 > len(data):
            raise Short
        n = int.from_bytes(data[pos : pos + 4], "big")
        tag = data[pos + 4 : pos + 8]
        # PNG reserves bit 5 of the third chunk-type byte. Check this before
        # trusting a length that may itself straddle a break in the file.
        if not tag.isalpha() or not 65 <= tag[2] <= 90 or n >= 1 << 31:
            raise ValueError("PNG 块类型或长度无效")
        if (index == 0) != (tag == b"IHDR") or (tag == b"IHDR" and n != 13):
            raise ValueError("PNG 缺少有效的首个 IHDR 块或出现重复块")
        crc = pos + 8 + n
        if crc + 4 > len(data):
            raise Short
        if zlib.crc32(view[pos + 4 : crc]) != int.from_bytes(
            data[crc : crc + 4], "big"
        ):
            raise ValueError("PNG 块 CRC 不匹配")
        if tag == b"IDAT":
            pixels = True
        if tag == b"IEND":
            if n or not pixels:
                raise ValueError("PNG 缺少 IDAT 或 IEND 长度异常")
            return crc + 4
        pos = crc + 4
    raise Unsupported("PNG 块数超限")


def _jpeg(data, cancel):
    # Pillow is the decoder. Only walk the outer marker lengths and entropy
    # escapes here: embedded thumbnails and EXIF payloads can contain FF D9.
    pos = 2
    frame = scans = entropy = False
    for index in range(MAX_MARKERS):
        if index % 128 == 0:
            catalog.checkpoint(cancel)
        if entropy:
            pos = data.find(b"\xff", pos)
        if pos < 0 or pos >= len(data):
            raise Short
        fill = _FILL.match(data, pos)
        if not fill:
            raise ValueError("JPEG 段标记错位")
        pos = fill.end()
        if pos == len(data):
            raise Short
        code = data[pos]
        pos += 1
        if entropy and (not code or 0xD0 <= code <= 0xD7):
            continue
        entropy = False
        if code == 0xD9:
            if not scans:
                raise ValueError("JPEG 缺少图像扫描段")
            return pos
        if code == 0xD8 or code < 0xC0 or 0xD0 <= code <= 0xD7:
            raise ValueError("JPEG 标记异常或遇到另一张图的起点")
        if pos + 2 > len(data):
            raise Short
        n = int.from_bytes(data[pos : pos + 2], "big")
        if n < 2:
            raise ValueError("JPEG 段长无效")
        if pos + n > len(data):
            raise Short
        if code in (0xC0, 0xC1, 0xC2):
            if frame or n < 11 or n != 8 + 3 * data[pos + 7]:
                raise ValueError("JPEG 帧头异常")
            frame = True
        elif code == 0xDA:
            if not frame or n < 8 or n != 6 + 2 * data[pos + 2]:
                raise ValueError("JPEG 扫描头异常")
            scans = entropy = True
        elif code not in (0xC4, 0xDB, 0xDD, 0xFE) and not 0xE0 <= code <= 0xEF:
            raise Unsupported("不支持的 JPEG 标记")
        pos += n
    raise Unsupported("JPEG 标记数超限")


def length(data, kind, cancel):
    return (_png if kind == "PNG" else _jpeg)(data, cancel)
