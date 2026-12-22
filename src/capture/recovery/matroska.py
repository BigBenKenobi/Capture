"""Tell a finalised Matroska master from one whose writer died.

FFmpeg writes the Segment with an unknown size and fills in the real size, the
duration and the seek index only when it writes the trailer. A master whose
Segment size is still unknown was therefore never finalised. ffprobe cannot
tell: it estimates a duration for such a file and reports it like a real one.
"""

from pathlib import Path

EBML_ID = b"\x1a\x45\xdf\xa3"
SEGMENT_ID = b"\x18\x53\x80\x67"


def _size(data, position):
    """Decode an EBML data size. Returns ``(value or None if unknown, next position)``."""
    first = data[position]
    if first == 0:
        raise ValueError("invalid EBML size")
    length = 8 - first.bit_length() + 1
    raw = data[position : position + length]
    if len(raw) < length:
        raise ValueError("EBML size cut short")
    value = int.from_bytes(raw, "big") & ((1 << (7 * length)) - 1)
    unknown = value == (1 << (7 * length)) - 1
    return (None if unknown else value), position + length


def container_state(path):
    """Classify a master file without decoding it.

    ``state`` is one of ``missing``, ``empty``, ``not_matroska``, ``unfinalized``
    (writer never wrote the trailer), ``truncated`` (finalised, but shorter than
    its own header says) or ``finalized``.
    """
    path = Path(path)
    try:
        size = path.stat().st_size
        with path.open("rb") as source:
            head = source.read(4096)
    except FileNotFoundError:
        return {"state": "missing", "bytes": 0}
    except OSError as error:
        return {"state": "missing", "bytes": 0, "error": str(error)}
    result = {"bytes": size}
    if not size:
        return {**result, "state": "empty"}
    try:
        if head[:4] != EBML_ID:
            raise ValueError("no EBML header")
        header_size, position = _size(head, 4)
        position += header_size or 0
        if head[position : position + 4] != SEGMENT_ID:
            raise ValueError("no Segment")
        segment_size, position = _size(head, position + 4)
    except (ValueError, IndexError) as error:
        return {**result, "state": "not_matroska", "error": str(error)}
    if segment_size is None:
        return {**result, "state": "unfinalized"}
    declared = position + segment_size
    result["declared_bytes"] = declared
    return {**result, "state": "finalized" if size >= declared else "truncated"}
