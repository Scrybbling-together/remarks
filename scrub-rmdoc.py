#!/usr/bin/env python3
"""scrub-rmdoc: make a reMarkable .rmdoc safe to share for debugging librm_lines.

    python scrub-rmdoc  file-in.rmdoc  outdir

Writes  outdir/<original name>.scrubbed.rmdoc  (always .rmdoc, even for .rmn input) and prints a report.

Design (why this does not depend on librm_lines / rmscene)
---------------------------------------------------------
The files this tool is for are exactly the ones the real parsers choke on, so
it must not use them. It is stdlib-only (PyMuPDF is imported lazily, only to
blank an embedded PDF) and works in layers, each of which fails safe:

1. Block framing. A v6 .rm file is a 43-byte header followed by blocks of
   `u32 length, u8 0, u8 min_ver, u8 cur_ver, u8 type, <length bytes>`.
   Only this is needed to walk the file, and it survives most corruption.
2. Per-block-type scrubbing. Only the handful of known sensitive blocks are
   touched, by walking the generic tag stream (`varuint tag = idx<<4 | type`,
   with 5 value kinds) down to the sensitive field: the raw point array of
   lines, highlight text, typed text and layer names. Everything else
   (ids, lengths, versions, unknown tags, trailing bytes) is copied verbatim,
   so whatever breaks librm_lines is still broken in the output.
3. Redactions are length- and structure-preserving. Points are replaced by
   synthetic points of the same count and encoding; strings by same-byte-length
   filler with the same code-point/UTF-8 shape (whitespace is kept).
4. Fail closed. If a sensitive block cannot be walked, its whole body is
   zeroed (length kept, so framing stays intact) and the report says so.
   Unknown block types are zeroed the same way (--keep-unknown-blocks keeps
   them verbatim, which is only safe if you know the new block holds no
   user content). Unknown files in the archive are dropped, not copied.

Known limits: word lengths/whitespace of typed text, stroke point counts,
page structure and timestamps are kept on purpose, since they are what
reproduces parser bugs.
"""

from __future__ import annotations

import argparse
import json
import re
import struct
import sys
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

HEADER_V6 = b"reMarkable .lines file, version=6          "

# Block types (see rmscene.scene_stream)
(
    BT_MIGRATION,
    BT_SCENE_TREE,
    BT_TREE_NODE,
    BT_GLYPH,
    BT_GROUP,
    BT_LINE,
    BT_TEXT_ITEM,
    BT_ROOT_TEXT,
    BT_TOMBSTONE,
    BT_AUTHOR_IDS,
    BT_PAGE_INFO,
    BT_SCENE_INFO,
) = (
    0x00,
    0x01,
    0x02,
    0x03,
    0x04,
    0x05,
    0x06,
    0x07,
    0x08,
    0x09,
    0x0A,
    0x0D,
)
# Block types that contain no user content and are copied verbatim.
PASSTHROUGH_BLOCKS = {
    BT_MIGRATION,
    BT_SCENE_TREE,
    BT_GROUP,
    BT_TEXT_ITEM,
    BT_TOMBSTONE,
    BT_AUTHOR_IDS,
    BT_PAGE_INFO,
    BT_SCENE_INFO,
}

# Tag value kinds
T_BYTE1, T_BYTE4, T_BYTE8, T_LEN4, T_ID = 0x1, 0x4, 0x8, 0xC, 0xF


class ScrubError(Exception):
    """A block could not be walked; the caller zeroes it."""


@dataclass
class Report:
    notes: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def note(self, msg: str) -> None:
        self.notes.append(msg)

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)


# --------------------------------------------------------------------------
# Tag-stream walking (the only "parser" in here)
# --------------------------------------------------------------------------


def _varuint(buf: bytes | bytearray, pos: int, end: int) -> tuple[int, int]:
    result = shift = 0
    while True:
        if pos >= end or shift > 63:
            raise ScrubError("bad varuint")
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        shift += 7
        if not b & 0x80:
            return result, pos


def walk_tags(buf, start: int, end: int):
    """Yield (index, kind, value_start, value_end) for consecutive tagged values.

    For T_LEN4 the range is the subblock payload (without the length prefix).
    Raises ScrubError on anything that does not fit.
    """
    pos = start
    while pos < end:
        tag, pos = _varuint(buf, pos, end)
        idx, kind = tag >> 4, tag & 0xF
        if kind in (T_BYTE1, T_BYTE4, T_BYTE8):
            size = {T_BYTE1: 1, T_BYTE4: 4, T_BYTE8: 8}[kind]
            vstart, vend = pos, pos + size
        elif kind == T_ID:
            _, p = _varuint(buf, pos + 1, end) if pos < end else (0, end)
            vstart, vend = pos, p
        elif kind == T_LEN4:
            if pos + 4 > end:
                raise ScrubError("truncated length")
            (n,) = struct.unpack_from("<I", buf, pos)
            vstart, vend = pos + 4, pos + 4 + n
        else:
            raise ScrubError(f"unknown tag kind {kind:#x} at {pos - 1}")
        if vend > end:
            raise ScrubError(f"value at {vstart} overruns its container")
        yield idx, kind, vstart, vend
        pos = vend


def find_sub(buf, start: int, end: int, idx: int) -> tuple[int, int] | None:
    for i, kind, s, e in walk_tags(buf, start, end):
        if i == idx and kind == T_LEN4:
            return s, e
    return None


# --------------------------------------------------------------------------
# Redaction primitives
# --------------------------------------------------------------------------

# One replacement per UTF-8 byte-length class, so byte length *and* code point
# count both survive.
_FILLER = {1: "x", 2: "\u00e9", 3: "\u4e00", 4: "\U0001f600"}
_KEEP = " \t\r\n"


def redact_text(s: str) -> str:
    return "".join(
        (
            c
            if c in _KEEP
            else (
                _FILLER[len(c.encode("utf-8"))]
                if not 0xD800 <= ord(c) <= 0xDFFF
                else "x"
            )
        )
        for c in s
    )


def redact_utf8(b: bytes) -> bytes:
    """Same-length replacement for UTF-8 bytes; invalid bytes become 'x'."""
    s = b.decode("utf-8", errors="surrogateescape")
    out = redact_text(s).encode("utf-8")
    assert len(out) == len(b)
    return out


def redact_string_payload(buf: bytearray, s: int, e: int) -> None:
    """Payload of a string subblock: varuint len, bool, `len` bytes, [extras]."""
    n, p = _varuint(buf, s, e)
    p += 1  # the "is ascii" bool
    if p + n > e:
        raise ScrubError("string overruns subblock")
    buf[p : p + n] = redact_utf8(bytes(buf[p : p + n]))


def synth_points(count: int, version: int) -> bytes:
    out = bytearray()
    for i in range(count):
        x = y = 100.0 + i
        if version == 1:
            out += struct.pack("<6f", x, y, 0.0, 0.0, 5.0, 0.5)
        else:
            out += struct.pack("<ffHHBB", x, y, 0, 20, 0, 128)
    return bytes(out)


# --------------------------------------------------------------------------
# Per-block scrubbers: mutate `buf[s:e]` (the block body) in place
# --------------------------------------------------------------------------


def _item_value(buf, s: int, e: int) -> tuple[int, int]:
    """Scene item blocks: value subblock is tag 6; its first byte is the item type."""
    sub = find_sub(buf, s, e, 6)
    if sub is None:
        raise _NoValue
    return sub[0] + 1, sub[1]


class _NoValue(Exception):
    pass


def scrub_line(buf: bytearray, s: int, e: int, version: int, report: Report) -> None:
    try:
        vs, ve = _item_value(buf, s, e)
    except _NoValue:
        return
    pts = find_sub(buf, vs, ve, 5)
    if pts is None:
        raise ScrubError("line has no point array")
    ps, pe = pts
    size = {1: 24, 2: 14}.get(version)
    if size is None or (pe - ps) % size:
        # Do NOT normalise: a misaligned/unknown-version array may be the bug.
        report.warn(
            f"line with {pe - ps} point bytes, version {version}: zeroed instead of synthesised"
        )
        buf[ps:pe] = bytes(pe - ps)
        return
    buf[ps:pe] = synth_points((pe - ps) // size, version)


def scrub_glyph(buf: bytearray, s: int, e: int, version: int, report: Report) -> None:
    try:
        vs, ve = _item_value(buf, s, e)
    except _NoValue:
        return
    text = find_sub(buf, vs, ve, 5)
    if text is None:
        raise ScrubError("glyph has no text")
    redact_string_payload(buf, *text)


def scrub_tree_node(
    buf: bytearray, s: int, e: int, version: int, report: Report
) -> None:
    label = find_sub(buf, s, e, 2)  # LWW string: {1: id, 2: string}
    if label is None:
        raise ScrubError("tree node has no label")
    text = find_sub(buf, label[0], label[1], 2)
    if text is None:
        raise ScrubError("tree node label has no string")
    redact_string_payload(buf, *text)


def scrub_root_text(
    buf: bytearray, s: int, e: int, version: int, report: Report
) -> None:
    node = find_sub(buf, s, e, 2)
    for idx in (1, 1):  # 2 -> 1 -> 1 -> [varuint count][items]
        if node is None:
            raise ScrubError("root text layout not recognised")
        node = find_sub(buf, node[0], node[1], idx)
    if node is None:
        raise ScrubError("root text layout not recognised")
    count, p = _varuint(buf, node[0], node[1])
    items = list(walk_tags(buf, p, node[1]))
    if len(items) != count or any(i != 0 or k != T_LEN4 for i, k, _, _ in items):
        raise ScrubError("root text items do not match their count")
    for _, _, istart, iend in items:
        text = find_sub(buf, istart, iend, 6)
        if text is not None:
            redact_string_payload(buf, *text)


SCRUBBERS = {
    BT_LINE: scrub_line,
    BT_GLYPH: scrub_glyph,
    BT_TREE_NODE: scrub_tree_node,
    BT_ROOT_TEXT: scrub_root_text,
}


# --------------------------------------------------------------------------
# .rm file
# --------------------------------------------------------------------------


def scrub_rm(
    data: bytes, name: str, report: Report, keep_unknown: bool = False
) -> bytes | None:
    """Return the scrubbed .rm bytes, or None if the file can't be made safe."""
    if not data.startswith(HEADER_V6):
        report.warn(f"{name}: not a v6 .rm file (header {data[:43]!r}); dropped")
        return None
    buf = bytearray(data)
    pos = len(HEADER_V6)
    while pos < len(buf):
        if pos + 8 > len(buf):
            report.warn(
                f"{name}: {len(buf) - pos} trailing bytes after last block; zeroed"
            )
            buf[pos:] = bytes(len(buf) - pos)
            break
        length, _unk, _minv, curv, btype = struct.unpack_from("<IBBBB", buf, pos)
        body, end = pos + 8, pos + 8 + length
        if end > len(buf):
            report.warn(
                f"{name}: block type {btype:#x} at {pos} overruns file; remainder zeroed"
            )
            buf[pos + 8 :] = bytes(len(buf) - pos - 8)
            break
        scrubber = SCRUBBERS.get(btype)
        if scrubber is not None:
            work = bytearray(buf)  # so a half-done scrub can't leave a partial result
            try:
                scrubber(work, body, end, curv, report)
                buf = work
            except ScrubError as exc:
                report.warn(
                    f"{name}: block type {btype:#x} at {pos} not walkable ({exc}); body zeroed"
                )
                buf[body:end] = bytes(length)
        elif btype not in PASSTHROUGH_BLOCKS:
            if keep_unknown:
                report.warn(
                    f"{name}: unknown block type {btype:#x} at {pos} kept verbatim"
                )
            else:
                report.warn(
                    f"{name}: unknown block type {btype:#x} at {pos}; body zeroed"
                )
                buf[body:end] = bytes(length)
        pos = end
    return bytes(buf)


# --------------------------------------------------------------------------
# JSON-ish side files
# --------------------------------------------------------------------------

_UUID = re.compile(r"^[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")
_PLAIN = re.compile(
    r"^(-?[0-9.]+|[0-9]+:[0-9]+)$"
)  # numbers, CRDT timestamps like "1:15"
# ISO 8601 date, time or date-time, e.g. 2025-10-15, 2025-10-15T18:29:00.123+02:00, 18:29:00Z
_ISO8601 = re.compile(
    r"^(\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2}([.,]\d+)?)?(Z|[+-]\d{2}(:?\d{2})?)?)?"
    r"|\d{2}:\d{2}(:\d{2}([.,]\d+)?)?(Z|[+-]\d{2}(:?\d{2})?)?)$"
)
_SAFE_KEYS = {
    "fileType",
    "orientation",
    "template",
    "fontName",
    "textAlignment",
    "zoomMode",
    "type",
    "source",
    "customZoomOrientation",
    "LastTool",
    "LastPen",
    "LastPencil",
}


def scrub_json(obj, key: str = "", parent: str = ""):
    if isinstance(obj, dict):
        return {k: scrub_json(v, k, key) for k, v in obj.items()}
    if isinstance(obj, list):
        return [scrub_json(v, key, parent) for v in obj]
    if isinstance(obj, str):
        keep = (
            _UUID.match(obj)
            or _PLAIN.match(obj)
            or _ISO8601.match(obj)
            or obj == ""
            or key in _SAFE_KEYS
            or key.startswith(("Last", "Secondary"))
            or parent == "idx"  # CRDT sort keys; their exact value orders pages
        )
        return obj if keep else redact_text(obj)
    return obj


def scrub_json_bytes(data: bytes) -> bytes:
    return json.dumps(
        scrub_json(json.loads(data)), indent=2, ensure_ascii=False
    ).encode()


def blank_pdf(data: bytes, report: Report) -> bytes | None:
    """Same page count, sizes and rotation; no content."""
    try:
        import pymupdf as fitz  # PyMuPDF
    except ImportError:
        report.warn("PyMuPDF not installed: embedded PDF dropped")
        return None
    try:
        src = fitz.open(stream=data, filetype="pdf")
        out = fitz.open()
        for page in src:
            new = out.new_page(width=page.rect.width, height=page.rect.height)
            new.set_rotation(page.rotation)
        return out.tobytes()
    except Exception as exc:  # noqa: BLE001 - any failure means "drop it"
        report.warn(f"embedded PDF unreadable ({exc}); dropped")
        return None


# --------------------------------------------------------------------------
# Archive
# --------------------------------------------------------------------------

_FIXED_DATE = (2000, 1, 1, 0, 0, 0)


def _scrub_entry(
    name: str, suffix: str, data: bytes, report: Report, keep_unknown: bool
) -> bytes | None:
    """Scrub one archive member; None means drop it (reason is in the report)."""
    if suffix == ".rm":
        return scrub_rm(data, name, report, keep_unknown)
    if suffix == ".content":
        return scrub_json_bytes(data)
    if suffix == ".metadata":
        meta = json.loads(data)
        meta = scrub_json(meta)
        meta["visibleName"] = "scrubbed"
        return json.dumps(meta, indent=2).encode()
    if suffix == ".json" and (
        "highlights" in Path(name).parts or name.endswith("-metadata.json")
    ):
        return scrub_json_bytes(data)
    if suffix == ".pagedata":
        return b"".join(b"Blank\n" for _ in data.splitlines())
    if suffix == ".pdf":
        return blank_pdf(data, report)
    report.warn(f"{name}: unrecognised file type; dropped")
    return None


def scrub_archive(
    src: Path, outdir: Path, keep_unknown: bool = False
) -> tuple[Path, Report]:
    report = Report()
    out_entries: list[tuple[str, bytes]] = []

    with zipfile.ZipFile(src) as zin:
        for info in zin.infolist():
            if info.is_dir():
                continue
            name = info.filename
            data = zin.read(name)
            suffix = Path(name).suffix
            try:
                new = _scrub_entry(name, suffix, data, report, keep_unknown)
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                report.warn(f"{name}: unparseable JSON ({exc}); dropped")
                continue
            if new is None:
                continue
            out_entries.append((name, new))
            report.note(f"{name}: scrubbed")

    outdir.mkdir(parents=True, exist_ok=True)
    dest = outdir / f"{src.stem}.scrubbed.rmdoc"
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zout:
        for name, data in out_entries:
            zi = zipfile.ZipInfo(name, _FIXED_DATE)  # no timestamps leaked
            zi.compress_type = zipfile.ZIP_DEFLATED
            zout.writestr(zi, data)
    return dest, report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Scrub strokes and typed text from a .rmdoc so it can be shared."
    )
    ap.add_argument("file_in", type=Path)
    ap.add_argument("outdir", type=Path)
    ap.add_argument(
        "--keep-unknown-blocks",
        action="store_true",
        help="copy unknown .rm block types verbatim instead of zeroing them (may leak content)",
    )
    ap.add_argument(
        "-v", "--verbose", action="store_true", help="list every scrubbed file"
    )
    args = ap.parse_args(argv)

    try:
        dest, report = scrub_archive(
            args.file_in, args.outdir, args.keep_unknown_blocks
        )
    except (zipfile.BadZipFile, OSError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if args.verbose:
        for n in report.notes:
            print(n)
    for w in report.warnings:
        print(f"warning: {w}", file=sys.stderr)
    print(f"wrote {dest}")
    print(
        "Review the output before sharing: scrubbing is best-effort.", file=sys.stderr
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
