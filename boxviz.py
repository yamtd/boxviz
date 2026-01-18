#!/usr/bin/env python3
from __future__ import annotations

import argparse
import io
import json
import os
import struct
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import BinaryIO, List, Optional, Tuple, Dict

PNG_SIG = b"\x89PNG\r\n\x1a\n"
JPEG_SOI = b"\xff\xd8"

# ISO BMFF "full boxes" (have version+flags right after header)
FULL_BOXES = {
    b"meta", b"pitm", b"iloc", b"iinf", b"infe", b"iref", b"ipma", b"dref"
}

# Boxes that commonly contain child boxes (not exhaustive; good enough for viz)
CONTAINER_BOXES = {
    b"meta", b"moov", b"trak", b"mdia", b"minf", b"stbl",
    b"edts", b"udta", b"dinf", b"iprp", b"ipco", b"iinf", b"iref"
}

def hexdump_preview(b: bytes, limit: int = 32) -> str:
    b = b[:limit]
    return " ".join(f"{x:02x}" for x in b) + (" ..." if len(b) == limit else "")

def safe_text_preview(s: str, limit: Optional[int] = None) -> str:
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = "".join(ch if ch.isprintable() else "�" for ch in s)
    if limit is None:
        return s
    return s[:limit] + ("…" if len(s) > limit else "")

@dataclass
class Node:
    kind: str               # "png_chunk" or "bmff_box"
    type: str               # e.g. "IHDR", "tEXt", "meta"
    offset: int
    size: int               # total size (including header/crc where applicable)
    data_size: int          # payload size
    info: Dict[str, object]
    children: List["Node"]

def read_exact(f: BinaryIO, n: int) -> bytes:
    b = f.read(n)
    if len(b) != n:
        raise EOFError("Unexpected EOF")
    return b

# ---------------- JPEG ----------------

JPEG_MARKERS = {
    0xFFD8: "SOI",
    0xFFD9: "EOI",
    0xFFDA: "SOS",
    0xFFDB: "DQT",
    0xFFC0: "SOF0",
    0xFFC1: "SOF1",
    0xFFC2: "SOF2",
    0xFFC4: "DHT",
    0xFFDD: "DRI",
    0xFFFE: "COM",
}

JPEG_STANDALONE = {
    0xFFD8,  # SOI
    0xFFD9,  # EOI
    0xFF01,  # TEM
    0xFFD0, 0xFFD1, 0xFFD2, 0xFFD3, 0xFFD4, 0xFFD5, 0xFFD6, 0xFFD7,  # RST
}

def jpeg_marker_name(marker: int) -> str:
    if 0xFFE0 <= marker <= 0xFFEF:
        return f"APP{marker - 0xFFE0}"
    return JPEG_MARKERS.get(marker, f"MARKER_{marker:04X}")

def parse_jpeg(path: Path) -> Node:
    size = os.path.getsize(path)
    with path.open("rb") as f:
        sig = read_exact(f, 2)
        if sig != JPEG_SOI:
            raise ValueError("Not a JPEG (SOI mismatch)")

        root = Node(
            kind="jpeg",
            type="JPEG",
            offset=0,
            size=size,
            data_size=size,
            info={},
            children=[]
        )

        pos = 2
        while pos < size:
            f.seek(pos)
            b = f.read(1)
            if not b:
                break
            if b != b"\xff":
                pos += 1
                continue
            marker_byte = f.read(1)
            while marker_byte == b"\xff":
                marker_byte = f.read(1)
            if not marker_byte:
                break
            if marker_byte == b"\x00":
                pos += 2
                continue
            marker = 0xFF00 | marker_byte[0]
            off = f.tell() - 2

            if marker in JPEG_STANDALONE:
                node = Node(
                    kind="jpeg_segment",
                    type=jpeg_marker_name(marker),
                    offset=off,
                    size=2,
                    data_size=0,
                    info={},
                    children=[]
                )
                root.children.append(node)
                pos = off + 2
                if marker == 0xFFD9:
                    break
                continue

            length_bytes = read_exact(f, 2)
            length = int.from_bytes(length_bytes, "big")
            data_size = max(0, length - 2)
            data = read_exact(f, data_size) if data_size else b""
            info: Dict[str, object] = {}

            if marker == 0xFFFE:
                try:
                    info["comment"] = safe_text_preview(data.decode("latin-1", errors="ignore"), None)
                except Exception:
                    pass
            if marker == 0xFFE1:
                if data.startswith(b"Exif\x00\x00"):
                    user_comment = decode_exif_user_comment(data)
                    if user_comment:
                        info["exif_user_comment"] = safe_text_preview(user_comment, None)
                elif data.startswith(b"http://ns.adobe.com/xap/1.0/\x00"):
                    xmp = data.split(b"\x00", 1)[-1]
                    info["xmp"] = safe_text_preview(xmp.decode("utf-8", errors="ignore"), None)
            if marker == 0xFFE2 and data.startswith(b"ICC_PROFILE\x00"):
                info["icc_profile"] = True

            node = Node(
                kind="jpeg_segment",
                type=jpeg_marker_name(marker),
                offset=off,
                size=2 + length,
                data_size=data_size,
                info=info,
                children=[]
            )
            root.children.append(node)
            pos = off + 2 + length

            if marker == 0xFFDA:
                scan_start = pos
                while pos < size:
                    f.seek(pos)
                    b = f.read(1)
                    if not b:
                        pos = size
                        break
                    if b == b"\xff":
                        next_b = f.read(1)
                        if not next_b:
                            pos = size
                            break
                        if next_b in (b"\x00", b"\xff"):
                            pos += 2
                            continue
                        pos = f.tell() - 2
                        break
                    pos += 1
                scan_len = max(0, pos - scan_start)
                if scan_len:
                    root.children.append(Node(
                        kind="jpeg_segment",
                        type="SCAN",
                        offset=scan_start,
                        size=scan_len,
                        data_size=scan_len,
                        info={},
                        children=[]
                    ))

        return root

# ---------------- PNG ----------------

def png_chunk_flags(chunk_type: bytes) -> Dict[str, bool]:
    # PNG chunk type letters define properties by case.
    # 1st: critical(upper) / ancillary(lower)
    # 2nd: public(upper) / private(lower)
    # 3rd: reserved (must be upper in valid PNG)
    # 4th: unsafe-to-copy(upper) / safe-to-copy(lower)
    def is_lower(c: int) -> bool:
        return 97 <= c <= 122  # a-z
    def is_upper(c: int) -> bool:
        return 65 <= c <= 90   # A-Z
    a, b, c, d = chunk_type
    return {
        "critical": is_upper(a),
        "ancillary": is_lower(a),
        "public": is_upper(b),
        "private": is_lower(b),
        "reserved_upper": is_upper(c),
        "safe_to_copy": is_lower(d),
    }

def parse_png(path: Path, text_preview_limit: Optional[int] = None) -> Node:
    with path.open("rb") as f:
        sig = f.read(8)
        if sig != PNG_SIG:
            raise ValueError("Not a PNG (signature mismatch)")

        root = Node(
            kind="png",
            type="PNG",
            offset=0,
            size=os.path.getsize(path),
            data_size=os.path.getsize(path),
            info={},
            children=[]
        )

        while True:
            off = f.tell()
            try:
                length_bytes = f.read(4)
                if not length_bytes:
                    break
                if len(length_bytes) != 4:
                    raise EOFError
                length = int.from_bytes(length_bytes, "big")
                ctype = read_exact(f, 4)
                data = read_exact(f, length)
                crc = read_exact(f, 4)  # not validated

                ctype_str = ctype.decode("ascii", errors="replace")
                flags = png_chunk_flags(ctype)
                info: Dict[str, object] = {"flags": flags}

                # Light parsing for text chunks
                if ctype == b"tEXt":
                    if b"\x00" in data:
                        k, v = data.split(b"\x00", 1)
                        key = k.decode("latin-1", errors="ignore")
                        val = v.decode("latin-1", errors="ignore")
                        info["text"] = {"key": key, "preview": safe_text_preview(val, text_preview_limit)}
                elif ctype == b"zTXt":
                    # key\0 compression_method(1) compressed_data
                    if b"\x00" in data and len(data) > 2:
                        k, rest = data.split(b"\x00", 1)
                        key = k.decode("latin-1", errors="ignore")
                        info["text"] = {"key": key, "compressed": True, "preview": "(zTXt compressed)"}
                elif ctype == b"iTXt":
                    # Minimal hint; iTXt structure is more complex
                    if b"\x00" in data:
                        key = data.split(b"\x00", 1)[0].decode("latin-1", errors="ignore")
                        info["text"] = {"key": key, "preview": "(iTXt text)"}
                elif ctype in (b"iCCP", b"eXIf"):
                    info["payload_preview_hex"] = hexdump_preview(data, 24)

                node = Node(
                    kind="png_chunk",
                    type=ctype_str,
                    offset=off,
                    size=4 + 4 + length + 4,
                    data_size=length,
                    info=info,
                    children=[]
                )
                root.children.append(node)

                if ctype == b"IEND":
                    break
            except EOFError:
                # truncated file
                root.info["warning"] = "File truncated while reading chunks"
                break

        return root

# ---------------- ISOBMFF / AVIF ----------------

def read_u32(f: BinaryIO) -> int:
    return struct.unpack(">I", read_exact(f, 4))[0]

def read_u64(f: BinaryIO) -> int:
    return struct.unpack(">Q", read_exact(f, 8))[0]

def read_uint(f: BinaryIO, n: int) -> int:
    if n <= 0:
        return 0
    return int.from_bytes(read_exact(f, n), "big")

def parse_bmff_boxes(f: BinaryIO, start: int, end: int, depth: int, max_depth: int) -> List[Node]:
    nodes: List[Node] = []
    pos = start
    f.seek(pos)

    while pos < end:
        off = f.tell()
        if end - off < 8:
            break

        size32 = read_u32(f)
        btype = read_exact(f, 4)
        header_size = 8
        box_size = size32

        if size32 == 1:
            # extended size
            box_size = read_u64(f)
            header_size = 16
        elif size32 == 0:
            # extends to end of file/parent box
            box_size = end - off

        if box_size < header_size or off + box_size > end:
            # invalid; stop
            nodes.append(Node(
                kind="bmff_box",
                type=btype.decode("ascii", errors="replace"),
                offset=off,
                size=max(0, end - off),
                data_size=max(0, end - off - header_size),
                info={"warning": "invalid box size"},
                children=[]
            ))
            break

        payload_start = off + header_size
        payload_end = off + box_size

        info: Dict[str, object] = {}
        children: List[Node] = []

        # Some boxes are "full boxes": version+flags (4 bytes) after header
        if btype in FULL_BOXES and (payload_end - payload_start) >= 4:
            f.seek(payload_start)
            vf = read_exact(f, 4)
            version = vf[0]
            flags = int.from_bytes(vf[1:], "big")
            info["fullbox"] = {"version": version, "flags": flags}
            payload_start += 4

        # iinf has entry_count before child boxes; skip it to avoid misaligned types.
        if btype == b"iinf" and depth < max_depth:
            version = 0
            fb = info.get("fullbox")
            if isinstance(fb, dict) and isinstance(fb.get("version"), int):
                version = fb["version"]
            count_size = 2 if version == 0 else 4
            if payload_end - payload_start >= count_size:
                f.seek(payload_start)
                entry_count = int.from_bytes(read_exact(f, count_size), "big")
                info["entry_count"] = entry_count
                children = parse_bmff_boxes(
                    f, payload_start + count_size, payload_end, depth + 1, max_depth
                )
        elif btype == b"iloc":
            try:
                f.seek(payload_start)
                size_byte = read_exact(f, 1)[0]
                offset_size = (size_byte >> 4) & 0x0F
                length_size = size_byte & 0x0F
                size_byte2 = read_exact(f, 1)[0]
                base_offset_size = (size_byte2 >> 4) & 0x0F
                index_size = size_byte2 & 0x0F

                version = 0
                fb = info.get("fullbox")
                if isinstance(fb, dict) and isinstance(fb.get("version"), int):
                    version = fb["version"]

                item_count = read_uint(f, 4 if version == 2 else 2)
                items = []
                for _ in range(item_count):
                    item_id = read_uint(f, 4 if version == 2 else 2)
                    if version in (1, 2):
                        read_uint(f, 2)  # construction_method (ignored)
                    data_reference_index = read_uint(f, 2)
                    base_offset = read_uint(f, base_offset_size)
                    extent_count = read_uint(f, 2)
                    extents = []
                    for _ in range(extent_count):
                        if version in (1, 2) and index_size > 0:
                            read_uint(f, index_size)  # extent_index (ignored)
                        extent_offset = read_uint(f, offset_size)
                        extent_length = read_uint(f, length_size)
                        extents.append(
                            {
                                "offset": base_offset + extent_offset,
                                "length": extent_length,
                            }
                        )
                    items.append(
                        {
                            "item_id": item_id,
                            "data_reference_index": data_reference_index,
                            "extents": extents,
                        }
                    )
                info["items"] = items
            except Exception as exc:
                info["warning"] = f"iloc parse failed: {exc}"
        # Recurse if container
        elif btype in CONTAINER_BOXES and depth < max_depth:
            children = parse_bmff_boxes(f, payload_start, payload_end, depth + 1, max_depth)

        node = Node(
            kind="bmff_box",
            type=btype.decode("ascii", errors="replace"),
            offset=off,
            size=box_size,
            data_size=payload_end - payload_start,
            info=info,
            children=children
        )
        nodes.append(node)

        pos = off + box_size
        f.seek(pos)

    return nodes

def is_bmff(path: Path) -> bool:
    with path.open("rb") as f:
        head = f.read(16)
        # BMFF starts with a box; often ftyp early.
        return len(head) >= 12 and head[4:8] == b"ftyp"

def parse_bmff(path: Path, max_depth: int = 3) -> Node:
    size = os.path.getsize(path)
    with path.open("rb") as f:
        root = Node(
            kind="bmff",
            type="BMFF",
            offset=0,
            size=size,
            data_size=size,
            info={},
            children=parse_bmff_boxes(f, 0, size, 0, max_depth)
        )
    return root

# ---------------- Rendering ----------------

def render_tree(node: Node, indent: str = "", is_last: bool = True) -> str:
    line_prefix = indent + ("└─ " if is_last else "├─ ")
    label = f"{node.type}  off={node.offset}  size={node.size}  data={node.data_size}"
    extra = ""

    # show a little info
    if node.kind == "png_chunk":
        flags = node.info.get("flags")
        if isinstance(flags, dict):
            extra = f"  [{ 'C' if flags.get('critical') else 'A' }/{ 'safe' if flags.get('safe_to_copy') else 'unsafe' }]"
        txt = node.info.get("text")
        if isinstance(txt, dict):
            extra += f"  text:{txt.get('key')}={txt.get('preview')}"
    elif node.kind == "jpeg_segment":
        comment = node.info.get("comment")
        if isinstance(comment, str) and comment:
            extra += f"  comment:{comment}"
        xmp = node.info.get("xmp")
        if isinstance(xmp, str) and xmp:
            extra += f"  xmp:{xmp}"
        exif_uc = node.info.get("exif_user_comment")
        if isinstance(exif_uc, str) and exif_uc:
            extra += f"  exif_user_comment:{exif_uc}"
    elif node.kind == "bmff_box":
        fb = node.info.get("fullbox")
        if isinstance(fb, dict):
            extra = f"  fullbox(v={fb.get('version')},flags={fb.get('flags')})"
        if node.type == "iloc":
            items = node.info.get("items")
            if isinstance(items, list):
                extra += f"  items={len(items)}"

    out = line_prefix + label + extra + "\n"

    child_indent = indent + ("   " if is_last else "│  ")
    for i, ch in enumerate(node.children):
        out += render_tree(ch, child_indent, i == (len(node.children) - 1))
    return out

def detect_payload_type(data: bytes) -> Optional[str]:
    if data.startswith(b"Exif\x00\x00"):
        return "exif"
    if len(data) >= 10 and data[4:10] == b"Exif\x00\x00":
        return "exif"
    if data.startswith(b"<?xpacket") or data.startswith(b"<x:xmpmeta"):
        return "xmp"
    return None

def read_u16_endian(b: bytes, offset: int, endian: str) -> int:
    return int.from_bytes(b[offset:offset + 2], endian)

def read_u32_endian(b: bytes, offset: int, endian: str) -> int:
    return int.from_bytes(b[offset:offset + 4], endian)

def decode_exif_user_comment(exif_bytes: bytes) -> Optional[str]:
    if not exif_bytes.startswith(b"Exif\x00\x00") or len(exif_bytes) < 14:
        return None
    tiff_start = 6
    endian_tag = exif_bytes[tiff_start:tiff_start + 2]
    if endian_tag == b"II":
        endian = "little"
    elif endian_tag == b"MM":
        endian = "big"
    else:
        return None
    if read_u16_endian(exif_bytes, tiff_start + 2, endian) != 0x2A:
        return None
    ifd0_offset = read_u32_endian(exif_bytes, tiff_start + 4, endian)
    if ifd0_offset <= 0:
        return None
    ifd0_offset += tiff_start
    if ifd0_offset + 2 > len(exif_bytes):
        return None
    entry_count = read_u16_endian(exif_bytes, ifd0_offset, endian)
    cursor = ifd0_offset + 2

    exif_ifd_offset = None
    for _ in range(entry_count):
        if cursor + 12 > len(exif_bytes):
            return None
        tag = read_u16_endian(exif_bytes, cursor, endian)
        if tag == 0x8769:
            exif_ifd_offset = read_u32_endian(exif_bytes, cursor + 8, endian)
            break
        cursor += 12

    if exif_ifd_offset is None:
        return None
    exif_ifd_offset += tiff_start
    if exif_ifd_offset + 2 > len(exif_bytes):
        return None
    exif_count = read_u16_endian(exif_bytes, exif_ifd_offset, endian)
    cursor = exif_ifd_offset + 2
    for _ in range(exif_count):
        if cursor + 12 > len(exif_bytes):
            return None
        tag = read_u16_endian(exif_bytes, cursor, endian)
        if tag == 0x9286:  # UserComment
            data_type = read_u16_endian(exif_bytes, cursor + 2, endian)
            count = read_u32_endian(exif_bytes, cursor + 4, endian)
            value_or_offset = exif_bytes[cursor + 8:cursor + 12]
            if data_type != 7 or count == 0:
                return None
            if count <= 4:
                data = value_or_offset[:count]
            else:
                value_offset = read_u32_endian(exif_bytes, cursor + 8, endian)
                value_offset += tiff_start
                if value_offset + count > len(exif_bytes):
                    return None
                data = exif_bytes[value_offset:value_offset + count]
            prefix = data[:8]
            body = data[8:]
            if prefix.startswith(b"UNICODE"):
                if body.startswith(b"\xff\xfe") or body.startswith(b"\xfe\xff"):
                    try:
                        return body.decode("utf-16", errors="ignore").rstrip("\x00")
                    except Exception:
                        return None
                candidates = []
                for enc in ("utf-16le", "utf-16be"):
                    try:
                        decoded = body.decode(enc, errors="ignore").rstrip("\x00")
                        candidates.append(decoded)
                    except Exception:
                        continue
                if not candidates:
                    return None
                def score_text(text: str) -> float:
                    if not text:
                        return 0.0
                    printable = sum(1 for ch in text if ch.isprintable())
                    ascii_like = sum(1 for ch in text if ch.isascii() and ch.isprintable())
                    return (printable + ascii_like * 0.5) / max(len(text), 1)
                return max(candidates, key=score_text)
            if prefix.startswith(b"ASCII"):
                return body.decode("ascii", errors="ignore").rstrip("\x00")
            if prefix.startswith(b"JIS"):
                return body.decode("shift_jis", errors="ignore").rstrip("\x00")
            return body.decode("utf-8", errors="ignore").rstrip("\x00")
        cursor += 12
    return None

def collect_iloc_items(node: Node) -> List[dict]:
    items: List[dict] = []
    if node.kind == "bmff_box" and node.type == "iloc":
        node_items = node.info.get("items")
        if isinstance(node_items, list):
            items.extend(node_items)
    for ch in node.children:
        items.extend(collect_iloc_items(ch))
    return items

def annotate_iloc_items(path: Path, root: Node, preview_len: int = 32) -> List[dict]:
    items = collect_iloc_items(root)
    if not items:
        return []
    size = os.path.getsize(path)
    with path.open("rb") as f:
        for item in items:
            extents = item.get("extents") if isinstance(item, dict) else None
            if not extents:
                continue
            first = extents[0]
            offset = first.get("offset")
            length = first.get("length")
            if not isinstance(offset, int) or not isinstance(length, int):
                continue
            if offset < 0 or length <= 0 or offset + length > size:
                item["preview"] = {"warning": "invalid extent range"}
                continue
            f.seek(offset)
            data = read_exact(f, min(preview_len, length))
            detected = detect_payload_type(data)
            preview = {
                "offset": offset,
                "length": length,
                "detected": detected,
                "preview_hex": hexdump_preview(data, limit=preview_len),
            }
            if detected == "exif" and len(data) >= 10 and data[4:10] == b"Exif\x00\x00":
                preview["header_skip"] = 4
                preview["payload_preview_hex"] = hexdump_preview(data[4:], limit=preview_len)
            if detected == "exif":
                exif_full = data
                if length > len(data) and length <= 256 * 1024:
                    f.seek(offset)
                    exif_full = read_exact(f, length)
                exif_data = (
                    exif_full[4:]
                    if len(exif_full) >= 10 and exif_full[4:10] == b"Exif\x00\x00"
                    else exif_full
                )
                user_comment = decode_exif_user_comment(exif_data)
                if user_comment:
                    preview["user_comment"] = safe_text_preview(user_comment, None)
            if detected == "xmp":
                try:
                    preview["preview_text"] = safe_text_preview(data.decode("utf-8", errors="ignore"), None)
                except Exception:
                    pass
            item["preview"] = preview
    return items

def render_item_payloads(items: List[dict]) -> str:
    if not items:
        return ""
    out = "\nItem payloads (from iloc)\n"
    out += "-" * 30 + "\n"
    for item in items:
        item_id = item.get("item_id")
        preview = item.get("preview") if isinstance(item, dict) else None
        if not isinstance(preview, dict):
            continue
        detected = preview.get("detected") or "unknown"
        out += f"item_id={item_id}  type={detected}  off={preview.get('offset')}  len={preview.get('length')}\n"
        if preview.get("user_comment"):
            out += f"  user_comment={preview.get('user_comment')}\n"
        elif preview.get("preview_text"):
            out += f"  text={preview.get('preview_text')}\n"
        elif preview.get("payload_preview_hex"):
            out += f"  hex={preview.get('payload_preview_hex')}\n"
        else:
            out += f"  hex={preview.get('preview_hex')}\n"
    return out

def to_json(node: Node) -> dict:
    d = asdict(node)
    # dataclass recursion already handled by asdict
    return d

def main() -> int:
    ap = argparse.ArgumentParser(description="Visualize PNG chunks or AVIF/HEIF (ISOBMFF) boxes as a tree.")
    ap.add_argument("--input-dir", type=Path, default=Path("input"), help="Input folder (default: ./input)")
    ap.add_argument("--max-depth", type=int, default=3, help="Max recursion depth for BMFF containers (default: 3)")
    ap.add_argument("--output-dir", type=Path, default=Path("output"), help="Output folder for tree text (default: ./output)")
    ap.add_argument("--json", type=Path, help="Write parsed structure as JSON (file or directory)")
    ap.add_argument("--dump-items", action="store_true", help="Dump iloc item payload previews")
    ap.add_argument("--item-preview", type=int, default=32, help="Preview bytes for item dump (default: 32)")
    args = ap.parse_args()

    input_dir: Path = args.input_dir
    if not input_dir.exists():
        print("Input folder not found:", input_dir)
        return 2

    allowed_exts = {".png", ".avif", ".heic", ".heif", ".jpg", ".jpeg"}
    files = sorted([
        p for p in input_dir.iterdir()
        if p.is_file() and p.suffix.lower() in allowed_exts
    ])
    if not files:
        print("No input files found in:", input_dir)
        return 2

    json_path: Optional[Path] = args.json
    multiple = len(files) > 1
    output_dir: Path = args.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    if json_path:
        is_json_file = json_path.suffix.lower() == ".json"
        if multiple and is_json_file and not json_path.is_dir():
            print("When multiple inputs exist, --json must be a directory.")
            return 2
        if json_path.exists() and json_path.is_file() and multiple:
            print("When multiple inputs exist, --json must be a directory.")
            return 2
        if not is_json_file:
            json_path.mkdir(parents=True, exist_ok=True)

    exit_code = 0
    for i, path in enumerate(files):
        try:
            if i > 0:
                print("\n" + "=" * 80)
            print("File:", path)

            with path.open("rb") as f:
                sig = f.read(8)

            if sig == PNG_SIG:
                root = parse_png(path)
            elif sig[:2] == JPEG_SOI:
                root = parse_jpeg(path)
            elif is_bmff(path):
                root = parse_bmff(path, max_depth=args.max_depth)
            else:
                print("Unknown format (not PNG, not BMFF/AVIF).")
                exit_code = 2
                continue

            items = []
            if args.dump_items and root.kind == "bmff":
                items = annotate_iloc_items(path, root, preview_len=args.item_preview)

            tree_text = render_tree(root, indent="", is_last=True)
            if items:
                tree_text += render_item_payloads(items)
            print(tree_text)
            suffix = path.suffix.lower().lstrip(".")
            name_suffix = f"_{suffix}" if suffix else ""
            tree_path = output_dir / f"{path.stem}{name_suffix}.txt"
            tree_path.write_text(tree_text, encoding="utf-8-sig")
            print(f"Wrote tree: {tree_path}")

            if json_path:
                if json_path.suffix.lower() == ".json" and not json_path.is_dir():
                    out_path = json_path
                else:
                    out_path = json_path / f"{path.stem}.json"
                out_path.write_text(json.dumps(to_json(root), ensure_ascii=False, indent=2), encoding="utf-8")
                print(f"\nWrote JSON: {out_path}")
        except Exception as e:
            print("Error:", e)
            exit_code = 1

    return exit_code

if __name__ == "__main__":
    raise SystemExit(main())
