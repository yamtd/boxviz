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

def safe_text_preview(s: str, limit: int = 80) -> str:
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = "".join(ch if ch.isprintable() else "�" for ch in s)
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

def parse_png(path: Path, text_preview_limit: int = 80) -> Node:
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

        # Recurse if container
        if btype in CONTAINER_BOXES and depth < max_depth:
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
    elif node.kind == "bmff_box":
        fb = node.info.get("fullbox")
        if isinstance(fb, dict):
            extra = f"  fullbox(v={fb.get('version')},flags={fb.get('flags')})"

    out = line_prefix + label + extra + "\n"

    child_indent = indent + ("   " if is_last else "│  ")
    for i, ch in enumerate(node.children):
        out += render_tree(ch, child_indent, i == (len(node.children) - 1))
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
    args = ap.parse_args()

    input_dir: Path = args.input_dir
    if not input_dir.exists():
        print("Input folder not found:", input_dir)
        return 2

    allowed_exts = {".png", ".avif", ".heic", ".heif"}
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
            elif is_bmff(path):
                root = parse_bmff(path, max_depth=args.max_depth)
            else:
                print("Unknown format (not PNG, not BMFF/AVIF).")
                exit_code = 2
                continue

            tree_text = render_tree(root, indent="", is_last=True)
            print(tree_text)
            tree_path = output_dir / f"{path.stem}.txt"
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
