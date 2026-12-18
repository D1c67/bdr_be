"""One-time template patch: move the proposal's office address.

The "From:" block in the top left of every proposal changes from

    1951 Stella Lake St., #34
    Las Vegas, NV 89106

to

    2309 N Decatur Blvd
    Las Vegas, NV 89108

Only the two text runs in word/document.xml change. Every other zip entry is
copied byte-for-byte, and document.xml keeps its formatting (each address line
is a single run in the template, so a plain text swap is exact).

Run from bdr_be:  uv run python scripts/patch_proposal_template_address.py
Output:           app/assets/proposal_template.docx  (review, then commit)

The script refuses to run twice (it aborts if the new address is already there).
"""

from __future__ import annotations

import io
import sys
import zipfile
from pathlib import Path

ASSET = Path(__file__).resolve().parents[1] / "app" / "assets" / "proposal_template.docx"

REPLACEMENTS = [
    ("<w:t>1951 Stella Lake St., #34</w:t>", "<w:t>2309 N Decatur Blvd</w:t>"),
    (
        '<w:t xml:space="preserve">Las Vegas, NV 89106  </w:t>',
        '<w:t xml:space="preserve">Las Vegas, NV 89108  </w:t>',
    ),
]


def patch(data: bytes) -> bytes:
    src = zipfile.ZipFile(io.BytesIO(data))
    xml = src.read("word/document.xml").decode("utf-8")
    if "2309 N Decatur Blvd" in xml:
        sys.exit("Template already carries the new address; nothing to do.")
    for old, new in REPLACEMENTS:
        count = xml.count(old)
        if count != 1:
            sys.exit(f"Expected exactly one {old!r} in document.xml, found {count}.")
        xml = xml.replace(old, new)

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as dst:
        for info in src.infolist():
            body = xml.encode("utf-8") if info.filename == "word/document.xml" else src.read(info)
            dst.writestr(info, body, compress_type=info.compress_type)
    return out.getvalue()


def main() -> None:
    ASSET.write_bytes(patch(ASSET.read_bytes()))
    print(f"Patched {ASSET}")


if __name__ == "__main__":
    main()
