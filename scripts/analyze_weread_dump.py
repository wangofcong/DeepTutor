#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Analyze a local WeRead probe dump without printing its content.

The probe can write chapter response bodies and one rendered text sample to a
local directory (``--dump-bodies``).  This script reports only structural
statistics -- size, hashes, magic bytes, UTF-8/JSON/base64 compatibility,
printable/CJK ratios, entropy -- and never echoes book text in the terminal.

The dump directory is sensitive, copyrighted, and personal.  Keep it outside
the repository, analyse it locally, then delete it.

Usage::

    python scripts/analyze_weread_dump.py /tmp/weread-dump
    python scripts/analyze_weread_dump.py /tmp/weread-dump --out /tmp/weread-analysis.json
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import math
import re
from collections import Counter
from pathlib import Path
from typing import Any

CJK_RE = re.compile(r"[㐀-䶿一-鿿豈-﫿]")
BASE64_RE = re.compile(r"^[A-Za-z0-9+/]*={0,2}$")
MAGIC_SIGNATURES = (
    (b"\x1f\x8b", "gzip"),
    (b"\x78\x01", "zlib"),
    (b"\x78\x9c", "zlib"),
    (b"\x78\xda", "zlib"),
    (b"PK\x03\x04", "zip"),
    (b"%PDF", "pdf"),
    (b"\x89PNG", "png"),
    (b"\xff\xd8\xff", "jpeg"),
    (b"\x7b", "json-brace"),
    (b"\x5b", "json-bracket"),
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _entropy(data: bytes) -> float:
    if not data:
        return 0.0
    counts = Counter(data)
    total = len(data)
    return -sum((count / total) * math.log2(count / total) for count in counts.values())


def _printable_ratio(text: str) -> float:
    if not text:
        return 0.0
    printable = sum(1 for char in text if char.isprintable() or char in "\n\r\t")
    return printable / len(text)


def _decode_utf8(data: bytes) -> str | None:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _json_shape(value: Any, depth: int = 0) -> Any:
    """Describe a JSON value without including any scalar content."""
    if depth > 2:
        return "<depth-limit>"
    if isinstance(value, dict):
        return {
            "<object>": {
                str(key): _json_shape(item, depth + 1)
                for key, item in list(value.items())[:40]
            }
        }
    if isinstance(value, list):
        return {"<list>": len(value), "items": [_json_shape(value[0], depth + 1)] if value else []}
    if isinstance(value, str):
        return {"<str>": len(value)}
    if isinstance(value, (int, float, bool)) or value is None:
        return f"<{type(value).__name__}>"
    return f"<{type(value).__name__}>"


def _base64_stats(text: str) -> dict[str, Any] | None:
    compact = re.sub(r"\s+", "", text)
    if len(compact) < 16 or not BASE64_RE.fullmatch(compact):
        return None

    attempts: list[tuple[str, str]] = []
    if len(compact) % 4 == 0:
        attempts.append(("padded", compact))
    body = compact.rstrip("=")
    attempts.append(("pad-appended", body + "=" * (-len(body) % 4)))
    if len(body) % 4 == 1 and body:
        attempts.append(
            ("drop-last", body[:-1] + "=" * (-len(body[:-1]) % 4))
        )

    for variant, candidate in attempts:
        try:
            decoded = base64.b64decode(candidate, validate=True)
        except (binascii.Error, ValueError):
            continue
        if not decoded:
            continue
        decoded_text = _decode_utf8(decoded)
        return {
            "variant": variant,
            "decoded_bytes": len(decoded),
            "decoded_entropy": round(_entropy(decoded), 3),
            "decoded_utf8": decoded_text is not None,
            "decoded_cjk_chars": (
                len(CJK_RE.findall(decoded_text)) if decoded_text is not None else 0
            ),
            "decoded_printable_ratio": round(
                _printable_ratio(decoded_text or ""), 3
            ),
        }
    return None


def analyze_bytes(name: str, data: bytes) -> dict[str, Any]:
    magic = next((label for sig, label in MAGIC_SIGNATURES if data.startswith(sig)), None)
    text = _decode_utf8(data)
    json_shape = None
    if text is not None:
        try:
            json_shape = _json_shape(json.loads(text))
        except (json.JSONDecodeError, ValueError):
            json_shape = None
    cjk = len(CJK_RE.findall(text)) if text is not None else 0
    printable = _printable_ratio(text) if text is not None else None
    base64_info = _base64_stats(text) if text is not None else None

    if json_shape is not None:
        classification = "json"
    elif data.startswith((b"\x1f\x8b", b"\x78\x01", b"\x78\x9c", b"\x78\xda", b"PK\x03\x04")):
        classification = "compressed-or-archive"
    elif text is not None and cjk >= 50 and (printable or 0) >= 0.8:
        classification = "likely_plaintext"
    elif base64_info and base64_info["decoded_cjk_chars"] >= 50:
        classification = "base64-plaintext"
    elif base64_info and base64_info["decoded_entropy"] >= 6.0:
        classification = "base64-like-binary"
    elif text is not None and (printable or 0) >= 0.9 and _entropy(data) < 5.0:
        classification = "likely_plaintext"
    elif _entropy(data) >= 7.0:
        classification = "high-entropy-binary-or-encrypted"
    else:
        classification = "unknown"

    return {
        "file": name,
        "bytes": len(data),
        "sha256": _sha256(data),
        "magic": magic,
        "entropy_bits_per_byte": round(_entropy(data), 3),
        "unique_bytes": len(set(data)),
        "null_bytes": data.count(0),
        "utf8": text is not None,
        "cjk_chars": cjk,
        "printable_ratio": round(printable, 3) if printable is not None else None,
        "json_shape": json_shape,
        "base64": base64_info,
        "classification": classification,
    }


def analyze_text_file(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8", errors="replace")
    cjk = len(CJK_RE.findall(text))
    printable = _printable_ratio(text)
    paragraphs = [line for line in text.splitlines() if line.strip()]
    return {
        "file": path.name,
        "chars": len(text),
        "lines": len(text.splitlines()),
        "non_empty_lines": len(paragraphs),
        "cjk_chars": cjk,
        "printable_ratio": round(printable, 3),
        "classification": (
            "likely_plaintext"
            if cjk >= 50 and printable >= 0.8
            else "unknown"
        ),
    }


def analyze_dump(dump_dir: Path, out_path: Path | None) -> dict[str, Any]:
    result: dict[str, Any] = {
        "dump_dir": str(dump_dir),
        "manifest": None,
        "bodies": [],
        "rendered": None,
        "recommendation": None,
    }

    manifest_path = dump_dir / "manifest.json"
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            manifest = None
        result["manifest"] = manifest

    body_files = sorted(dump_dir.glob("chapter_*.bin"))
    for path in body_files:
        data = path.read_bytes()
        result["bodies"].append(analyze_bytes(path.name, data))

    rendered_path = dump_dir / "rendered_largest_visible.txt"
    if rendered_path.exists():
        result["rendered"] = analyze_text_file(rendered_path)

    body_classes = {row["classification"] for row in result["bodies"]}
    rendered_ok = (
        result["rendered"] is not None
        and result["rendered"]["classification"] == "likely_plaintext"
    )
    if body_classes & {"json", "likely_plaintext", "base64-plaintext"}:
        result["recommendation"] = "http_direct-maybe"
    elif rendered_ok:
        result["recommendation"] = "browser_render"
    elif body_classes:
        result["recommendation"] = "browser_render-or-inspect"
    else:
        result["recommendation"] = "no-data"

    if out_path is not None:
        out_path.write_text(
            json.dumps(result, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        try:
            out_path.chmod(0o600)
        except OSError:
            pass
    return result


def _print_summary(result: dict[str, Any], out_path: Path | None) -> None:
    print("=== WeRead dump structural analysis (no content printed) ===")
    print(f"dump_dir: {result['dump_dir']}")
    print(f"bodies: {len(result['bodies'])}")
    for row in result["bodies"]:
        print(
            f"- {row['file']}: {row['bytes']} bytes, "
            f"entropy={row['entropy_bits_per_byte']}, "
            f"utf8={row['utf8']}, cjk={row['cjk_chars']}, "
            f"printable={row['printable_ratio']}, "
            f"magic={row['magic']}, class={row['classification']}"
        )
        if row["json_shape"] is not None:
            print(f"  json_shape: {json.dumps(row['json_shape'], ensure_ascii=False)}")
        if row["base64"] is not None:
            print(f"  base64: {json.dumps(row['base64'], ensure_ascii=False)}")
    rendered = result["rendered"]
    if rendered:
        print(
            f"- {rendered['file']}: {rendered['chars']} chars, "
            f"cjk={rendered['cjk_chars']}, lines={rendered['lines']}, "
            f"printable={rendered['printable_ratio']}, "
            f"class={rendered['classification']}"
        )
    else:
        print("- rendered sample: none")
    print(f"recommendation: {result['recommendation']}")
    if out_path is not None:
        print(f"analysis written: {out_path}")
    print("WARNING: dump content is local and sensitive; delete it after use.")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Analyze a local WeRead probe dump without printing content.",
    )
    parser.add_argument("dump_dir", help="directory written by --dump-bodies")
    parser.add_argument(
        "--out",
        default="",
        help="path for the JSON analysis (default: <dump_dir>/analysis.json)",
    )
    args = parser.parse_args()

    dump_dir = Path(args.dump_dir).expanduser().resolve()
    if not dump_dir.is_dir():
        print(f"not a directory: {dump_dir}")
        return 2
    out_path = (
        Path(args.out).expanduser().resolve()
        if args.out
        else dump_dir / "analysis.json"
    )
    result = analyze_dump(dump_dir, out_path)
    _print_summary(result, out_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
