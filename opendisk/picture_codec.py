"""In-memory, single-use Pillow worker. No filesystem access to the input."""

from base64 import b64encode
from io import BytesIO
import json
from multiprocessing.shared_memory import SharedMemory
import re
import struct
import sys

MAX_INPUT = 4 << 20
MAX_PIXELS = 16_000_000
MAX_SIDE = 16_384
THUMB_SIDE = 256
MAX_THUMB = 320 << 10
DECODE_SECONDS = 8
LIMITS = dict(
    input_bytes=MAX_INPUT,
    pixels=MAX_PIXELS,
    side=MAX_SIDE,
    thumbnail_side=THUMB_SIDE,
    thumbnail_bytes=MAX_THUMB,
    decode_seconds=DECODE_SECONDS,
)
PNG = b"\x89PNG\r\n\x1a\n"
JPEG = b"\xff\xd8\xff"


def identify(data):
    if data.startswith(PNG):
        return "PNG"
    if data.startswith(JPEG):
        return "JPEG"
    return None


def skipped(reason, message):
    return dict(status="not_checked", reason=reason, message=message)


def _decode(data, kind, thumbnail):
    """Runs only in a disposable child. Never change the GUI/server's Pillow globals."""
    import warnings
    from PIL import Image, ImageFile, PngImagePlugin

    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    ImageFile.LOAD_TRUNCATED_IMAGES = False
    PngImagePlugin.MAX_TEXT_CHUNK = 256 << 10
    PngImagePlugin.MAX_TEXT_MEMORY = 1 << 20
    warnings.simplefilter("error", Image.DecompressionBombWarning)
    budget = skipped("pixel_budget", "图像像素数或边长超过上限")
    dimensions = {}
    try:
        with Image.open(BytesIO(data), formats=(kind,)) as probe:
            dimensions = dict(width=probe.width, height=probe.height)
            if (
                probe.format != kind
                or getattr(probe, "n_frames", 1) != 1
                or getattr(probe, "is_animated", False)
            ):
                return {
                    **dimensions,
                    **skipped("unsupported", "仅支持单幅 JPEG 和 PNG"),
                }
            if max(probe.size) > MAX_SIDE or probe.width * probe.height > MAX_PIXELS:
                return {**dimensions, **budget}
            if kind == "PNG":
                # Pillow verifies the chunks up to, but not including, IEND.
                contents = probe.fp
                probe.verify()
                end = contents.tell()
                if data[end - 8 : end + 4] != b"\0\0\0\0IEND\xaeB\x60\x82":
                    raise OSError("Invalid IEND")
        # Image.open and verify do not decode pixels. Reopen the original bytes
        # and force a full, non-draft decode before resizing anything.
        with Image.open(BytesIO(data), formats=(kind,)) as im:
            im.load()
            if kind == "JPEG" and b"\xff\xd9" not in data:
                raise OSError("Missing EOI")
            result = dict(
                **dimensions,
                status="decoded",
                reason="full_decode",
                message="预算内完整像素解码通过",
            )
            if thumbnail:
                im.thumbnail((THUMB_SIDE, THUMB_SIDE), Image.Resampling.LANCZOS)
                # Do not copy EXIF, text, profiles, or other original metadata.
                clean = Image.new("RGBA", im.size)
                clean.paste(im.convert("RGBA"))
                buf = BytesIO()
                clean.save(buf, format="PNG")
                if buf.tell() > MAX_THUMB:
                    return skipped("output_budget", "缩略图输出超过上限")
                result["thumbnail"] = dict(
                    format="PNG",
                    width=im.width,
                    height=im.height,
                    base64=b64encode(buf.getvalue()).decode("ascii"),
                )
            return result
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        return budget
    except MemoryError:
        return skipped("memory_budget", "解码内存不足")
    except (
        OSError,
        ValueError,
        SyntaxError,
        OverflowError,
        IndexError,
        TypeError,
    ) as exc:
        if "MAX_TEXT" in str(exc) or "Too much memory" in str(exc):
            return skipped("metadata_budget", "PNG 元数据超过解压预算")
        return dict(
            **dimensions,
            status="decode_failed",
            reason="invalid_data",
            message="已取得完整逻辑输入，但结构校验或像素解码失败，数据可能截断或损坏",
        )


HEADER = struct.Struct("<4sIB")
MAX_RESULT = 512 << 10
WORKER_FLAG = "--opendisk-picture-worker"


def worker_main(name):
    if not re.fullmatch("odpic_[a-f0-9]{32}", name):
        return 2
    block = SharedMemory(name, track=False)
    try:
        magic, length, thumbnail = HEADER.unpack_from(block.buf)
        if (
            magic != b"ODP1"
            or not 1 <= length <= MAX_INPUT
            or thumbnail > 1
            or block.size < HEADER.size + max(MAX_RESULT, length)
        ):
            return 2
        data = bytes(block.buf[HEADER.size : HEADER.size + length])
        kind = identify(data)
        if not kind:
            return 2
        payload = json.dumps(_decode(data, kind, thumbnail)).encode("ascii")
        if len(payload) > MAX_RESULT:
            return 2
        block.buf[HEADER.size : HEADER.size + len(payload)] = payload
        HEADER.pack_into(block.buf, 0, b"ODR1", len(payload), 0)
        return 0
    except Exception:
        # A decoder crash is not evidence against the file. Keep exception
        # dialogs and diagnostic text out of the GUI and MCP transport.
        return 3
    finally:
        block.close()


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != WORKER_FLAG:
        sys.exit(2)
    sys.exit(worker_main(sys.argv[2]))
