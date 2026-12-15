"""Compact physical representation of a sealed Chinese workbook revision.

All hashes and patch identities stay unchanged. Copy unchanged compressed ZIP
members from the same day's base, keeping only literals and byte ranges.
Never apply a delta to another delta or write through to the base.
"""
import hashlib
import io
import struct
import re
from pathlib import Path
from zipfile import ZipFile

MASTER = "Action_Master.xlsx"
DELTA = "master.delta"
_HEADER = struct.Struct("<QQ")
_MAGIC = b"ACTION-XLSX-1\0"
_MAX = 256 * 1024**2


def _ranges(data):
    with ZipFile(io.BytesIO(data)) as book:
        for info in book.infolist():
            start = info.header_offset
            name, extra = struct.unpack_from("<HH", data, start + 26)
            offset = start + 30 + name + extra
            if info.compress_size > 64:
                yield offset, info.compress_size


def _bytes(path):
    if path.resolve() != path or path.stat().st_size > _MAX:
        raise ValueError("FILE_DELTA_INVALID_SOURCE")
    return path.read_bytes()


def encode(base, data):
    """One bounded pass. A zero offset marks literal bytes."""
    raw = _bytes(base)
    index = {raw[i:i+n]: i for i, n in _ranges(raw)}
    delta = bytearray(_MAGIC)
    pos = 0
    for i, n in sorted(_ranges(data)):
        ref = index.get(data[i:i+n])
        if ref:
            if pos < i:
                delta.extend(_HEADER.pack(0, i-pos) + data[pos:i])
            delta.extend(_HEADER.pack(ref, n))
            pos = i + n
    delta.extend(_HEADER.pack(0, len(data)-pos) + data[pos:])
    return delta


def decode(base, path, expected):
    raw = _bytes(base)
    data = _bytes(path)
    out = io.BytesIO()
    pos = len(_MAGIC)
    if not data.startswith(_MAGIC):
        raise ValueError("FILE_DELTA_INVALID_HEADER")
    while pos < len(data):
        if len(data) - pos < _HEADER.size:
            raise ValueError("FILE_DELTA_TRUNCATED")
        offset, size = _HEADER.unpack_from(data, pos)
        pos += _HEADER.size
        start, source = (offset, raw) if offset else (pos, data)
        if not size or start + size > len(source) or out.tell() + size > _MAX:
            raise ValueError("FILE_DELTA_INVALID_RANGE")
        out.write(source[start:start+size])
        if not offset:
            pos += size
    if hashlib.sha256(out.getbuffer()).hexdigest() != expected:
        raise ValueError("FILE_PIPELINE_FILE_CHANGED:" + MASTER)
    out.seek(0)
    return out


def base_dir(generation: Path, manifest: dict):
    if not (generation / DELTA).exists():
        return generation
    run = manifest["run_id"]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}_[a-f0-9]{12}", run):
        raise ValueError("FILE_DELTA_INVALID_RUN")
    base = generation.parent / run
    if (generation == base or not generation.name.startswith(run + "_zh_")
            or base.resolve() != base or not base.is_dir() or (base / DELTA).exists()
            or (generation / MASTER).exists() or (generation / "state").exists()):
        raise ValueError("FILE_DELTA_INVALID_BASE")
    return base


def master_source(generation, manifest):
    base = base_dir(generation, manifest)
    if base == generation:
        return base / MASTER
    return decode(base / MASTER, generation / DELTA, manifest["files"][MASTER])


def write_delta(stage, base, content, expected):
    path = stage / DELTA
    with path.open("xb") as dest:
        dest.write(encode(base / MASTER, content))
    return decode(base / MASTER, path, expected)
