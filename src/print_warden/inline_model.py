"""Checks on a model file sent to the warden, inside an MCP call or through an upload link. JSON has no binary type, so OpenSCAD source and ASCII STL travel as text and
binary STL or 3MF as base64, gzipped first if the caller likes. A model that types a file out can drop or change
characters, so what arrives is checked for completeness before it is stored."""

from __future__ import annotations

import base64
import binascii
import hashlib
import io
import math
import re
import struct
import zipfile
import zlib
from collections.abc import Iterable, Iterator
from typing import Any

_VERTEX = re.compile(rb"^\s*vertex\s+(\S+)\s+(\S+)\s+(\S+)\s*$", re.MULTILINE)
_FACET = re.compile(rb"^\s*facet\s+normal\b", re.MULTILINE)
_END = re.compile(rb"^\s*endsolid\b", re.MULTILINE)


def decode(content: str, encoding: str, max_bytes: int) -> bytes:
    """The file's bytes. Gzip inside base64 is unpacked, never past `max_bytes`."""
    if encoding == "text":
        data = content.encode()
    elif encoding == "base64":
        try:
            data = base64.b64decode("".join(content.split()), validate=True)
        except (binascii.Error, ValueError) as e:
            raise ValueError(f"content is not valid base64: {e}") from None
        if data[:2] == b"\x1f\x8b":
            data = _gunzip(data, max_bytes)
    else:
        raise ValueError(f"encoding {encoding!r}: use 'text' or 'base64'")
    if len(data) > max_bytes:
        raise ValueError(f"model exceeds {max_bytes >> 20} MB")
    return data


def _gunzip(data: bytes, max_bytes: int) -> bytes:
    d = zlib.decompressobj(wbits=31)
    try:
        out = d.decompress(data, max_bytes + 1)
    except zlib.error as e:
        raise ValueError(f"gzip data is damaged: {e}") from None
    if len(out) > max_bytes:
        raise ValueError(f"model exceeds {max_bytes >> 20} MB")
    if not d.eof:
        raise ValueError("gzip data is cut short")
    return out


def inspect(suffix: str, data: bytes, sha256: str | None = None) -> dict[str, Any]:
    """What arrived: bytes, sha256 and, for an STL, triangles and size_mm. Raises ValueError when the file is
    incomplete, is not what its name says, or does not match `sha256`."""
    if not data.strip():
        raise ValueError("the file is empty")
    digest = hashlib.sha256(data).hexdigest()
    if sha256 and sha256.strip().lower() != digest:
        raise ValueError(
            f"sha256 mismatch: received {len(data)} bytes hashing to {digest}; the content changed on the way"
        )
    facts: dict[str, Any] = {"bytes": len(data), "sha256": digest}
    if suffix == ".stl":
        facts |= _stl(data)
    elif suffix == ".3mf":
        if not zipfile.is_zipfile(io.BytesIO(data)):
            raise ValueError(
                "not a complete 3mf (zip) file; a 3mf is sent as base64, never as text"
            )
    else:
        try:
            data.decode()
        except UnicodeDecodeError:
            raise ValueError("OpenSCAD source must be UTF-8 text") from None
    return facts


def _stl(data: bytes) -> dict[str, Any]:
    count = struct.unpack_from("<I", data, 80)[0] if len(data) >= 84 else 0
    if count and len(data) == 84 + 50 * count:
        _, size = _extent(
            v[i : i + 3]
            for v in struct.iter_unpack("<12x9f2x", memoryview(data)[84:])
            for i in (0, 3, 6)
        )
    elif _FACET.search(data):
        count = sum(1 for _ in _FACET.finditer(data))
        ended = _END.search(data) is not None
        seen, size = _extent(_ascii_vertices(data))
        if seen != 3 * count or not ended:
            raise ValueError(
                f"ASCII STL is incomplete: {count} facets, {seen} vertices, "
                f"{'an' if ended else 'no'} endsolid line"
            )
    elif len(data) >= 84 and not data.isascii():
        raise ValueError(
            f"binary STL is incomplete or damaged: its header says {count} triangles ({84 + 50 * count} bytes), "
            f"{len(data)} bytes arrived"
        )
    else:
        raise ValueError(
            "no STL geometry found; a binary STL needs encoding='base64' in send_model"
        )
    return {"triangles": count, "size_mm": size}


def _ascii_vertices(data: bytes) -> Iterator[tuple[float, ...]]:
    for m in _VERTEX.finditer(data):
        try:
            yield float(m[1]), float(m[2]), float(m[3])
        except ValueError as e:
            raise ValueError(f"ASCII STL has a bad vertex: {e}") from None


def _extent(vertices: Iterable[tuple[float, ...]]) -> tuple[int, list[float]]:
    """How many vertices and the box around them, without holding them: a 100 MB STL has six million."""
    n, lo, hi = 0, [math.inf] * 3, [-math.inf] * 3
    for v in vertices:
        n += 1
        for axis, c in enumerate(v):
            if not math.isfinite(c):
                raise ValueError("STL has a vertex that is not a finite number")
            lo[axis] = min(lo[axis], c)
            hi[axis] = max(hi[axis], c)
    return n, [round(b - a, 2) for a, b in zip(lo, hi, strict=True)] if n else []
