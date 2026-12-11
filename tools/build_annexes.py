"""Build the standard proposal annexes (default content of every new proposal) from a PDF.

    python tools/build_annexes.py "<proposal.pdf>" --start 68

Writes:
  templates/standard_annexes.html          editor HTML (text and tables stay editable)
  ../tea_frontend/public/proposal/annex/   the pictures (photos, scanned certificates, datasheets)
The repeated header logo and the tender-specific footer ("Tender Response | ... | x of N") are dropped.
Re-run it whenever the source PDF changes, then redeploy the backend and frontend.
"""
import argparse
import html
import io
import os
import re
import shutil
import sys

import fitz  # PyMuPDF
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from api.doc_to_html import _tidy  # noqa: E402

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_HTML = os.path.join(BACKEND, "templates", "standard_annexes.html")
OUT_IMG = os.path.join(os.path.dirname(BACKEND), "tea_frontend", "public", "proposal", "annex")
URL_PREFIX = "/proposal/annex/"

LOGO_SIZE = (1222, 356)      # the GREEN logo repeated in every page header
MAX_IMG_PX = 1200            # stored image width
MAX_SHOW_PX = 620            # shown width in the editor / Word (A4 text column ≈ 627 px)
FOOTER = re.compile(r"^(Tender Response \|.*|\d+ of \d+)$")


def esc(t: str) -> str:
    return html.escape(t, quote=False)


def clean(t: str) -> str:
    """Zero-width spaces in this PDF stand in for real spaces."""
    return re.sub(r"\s+", " ", (t or "").replace("\u200b", " ")).strip()


# Table borders here are drawn as many tiny filled rectangles. Different tables need different
# settings, so try both and keep the result that captures the most text.
TABLE_SETTINGS = (
    dict(strategy="lines", snap_tolerance=6, join_tolerance=6, edge_min_length=2, intersection_tolerance=6),
    dict(strategy="lines_strict"),
)


def best_tables(page):
    best, best_score = [], 0
    for kw in TABLE_SETTINGS:
        try:
            found = []
            for t in page.find_tables(**kw).tables:
                rows = t.extract()
                if rows and len(rows) >= 1 and len(rows[0]) >= 2:
                    found.append((t.bbox, rows))
        except Exception:  # noqa: BLE001
            continue
        # prefer the most filled cells (a setting that crams a row into one cell fills few)
        score = sum(1 for _, rows in found for row in rows for c in row if clean(c))
        if score > best_score:
            best, best_score = found, score
    return best


def overlap_ratio(a, b) -> float:
    """Share of rect a's area that lies inside rect b."""
    x0, y0, x1, y1 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    if x1 <= x0 or y1 <= y0:
        return 0.0
    area = (a[2] - a[0]) * (a[3] - a[1]) or 1
    return (x1 - x0) * (y1 - y0) / area


def body_font_size(pdf, pages) -> float:
    sizes: dict[float, int] = {}
    for i in pages:
        for b in pdf[i].get_text("dict")["blocks"]:
            for line in b.get("lines", []):
                for s in line["spans"]:
                    t = s["text"].strip("​ ")
                    if t:
                        k = round(s["size"], 1)
                        sizes[k] = sizes.get(k, 0) + len(t)
    return max(sizes, key=sizes.get) if sizes else 11


def save_image(pdf, xref: int, name: str) -> tuple[int, int] | None:
    try:
        info = pdf.extract_image(xref)
        img = Image.open(io.BytesIO(info["image"]))
        if info.get("smask"):  # transparency mask -> composite on white
            mask = Image.open(io.BytesIO(pdf.extract_image(info["smask"])["image"])).convert("L")
            if mask.size == img.size:
                base = Image.new("RGB", img.size, "white")
                base.paste(img.convert("RGB"), mask=mask)
                img = base
        img = img.convert("RGB")
    except Exception as exc:  # noqa: BLE001
        print(f"  ! image {xref}: {exc}")
        return None
    if img.width > MAX_IMG_PX:
        img = img.resize((MAX_IMG_PX, round(img.height * MAX_IMG_PX / img.width)), Image.LANCZOS)
    img.save(os.path.join(OUT_IMG, name), "JPEG", quality=72, optimize=True, progressive=True)
    return img.size


def table_html(rows) -> str:
    trs = []
    for r_i, row in enumerate(rows):
        tag = "th" if r_i == 0 else "td"
        cells = "".join(
            f"<{tag}><p>{esc(clean(c))}</p></{tag}>" for c in row
        )
        trs.append(f"<tr>{cells}</tr>")
    return f"<table><tbody>{''.join(trs)}</tbody></table>"


def page_html(pdf, page_no: int, body: float) -> str:
    page = pdf[page_no]
    # (top, left, html, heading level or 0, bottom, plain text) -> sorted into reading order
    items: list[tuple[float, float, str, int, float, str]] = []

    # pictures (skip the header logo)
    img_boxes = []
    for k, info in enumerate(page.get_image_info(xrefs=True)):
        if (info["width"], info["height"]) == LOGO_SIZE or not info["xref"]:
            continue
        bbox = info["bbox"]
        name = f"p{page_no + 1}-{k + 1}.jpg"
        size = save_image(pdf, info["xref"], name)
        if not size:
            continue
        img_boxes.append(bbox)
        show_w = min(MAX_SHOW_PX, round((bbox[2] - bbox[0]) * 96 / 72))
        show_h = round(show_w * size[1] / size[0])
        items.append((bbox[1], bbox[0],
                      f'<img src="{URL_PREFIX}{name}" width="{show_w}" height="{show_h}" alt="">', 0, bbox[3], ""))

    # tables
    tbl_boxes = []
    for bbox, rows in best_tables(page):
        tbl_boxes.append(bbox)
        items.append((bbox[1], bbox[0], table_html(rows), 0, bbox[3], ""))

    # text blocks outside tables and pictures
    for b in page.get_text("dict")["blocks"]:
        if b.get("type") != 0:
            continue
        if any(overlap_ratio(b["bbox"], box) > 0.6 for box in tbl_boxes + img_boxes):
            continue
        lines, max_size, all_bold = [], 0.0, True
        for line in b.get("lines", []):
            text = clean("".join(s["text"] for s in line["spans"]))
            if not text:
                continue
            lines.append(text)
            for s in line["spans"]:
                if s["text"].strip("​ "):
                    max_size = max(max_size, s["size"])
                    all_bold &= bool(s["flags"] & 16)
        if not lines:
            continue
        text = re.sub(r"\s+", " ", " ".join(lines)).strip()
        if FOOTER.match(text):
            continue
        short = len(text) < 120
        level = 2 if short and max_size >= body * 1.35 else 3 if short and (max_size >= body * 1.12 or all_bold) else 0
        # a heading that wraps onto a second block: join it to the one just above
        prev = items[-1] if items else None
        gap = b["bbox"][1] - prev[4] if prev else -1
        lettered = re.match(r"^[A-Z]\.\s", text)  # "A. Kese ..." starts a new sub-heading
        if level and prev and prev[3] == level and 0 <= gap < max_size * 0.9 and not lettered:
            items[-1] = (prev[0], prev[1], f"<h{level}>{esc(prev[5] + ' ' + text)}</h{level}>", level, b["bbox"][3], prev[5] + " " + text)
            continue
        if level == 2:
            h = f"<h2>{esc(text)}</h2>"
        elif level == 3:
            h = f"<h3>{esc(text)}</h3>"
        elif all(re.match(r"^[•●▪◦\-–]\s*", ln) for ln in lines):
            h = "<ul>" + "".join(
                f"<li><p>{esc(re.sub(r'^[•●▪◦\-–]\s*', '', ln))}</p></li>" for ln in lines
            ) + "</ul>"
        else:
            # one PDF line per block: join it to the paragraph above when it continues it
            if prev and prev[3] == -1 and 0 <= gap < max_size * 0.8 and abs(b["bbox"][0] - prev[1]) < 4:
                joined = prev[5] + " " + text
                items[-1] = (prev[0], prev[1], f"<p>{esc(joined)}</p>", -1, b["bbox"][3], joined)
                continue
            items.append((b["bbox"][1], b["bbox"][0], f"<p>{esc(text)}</p>", -1, b["bbox"][3], text))
            continue
        items.append((b["bbox"][1], b["bbox"][0], h, level, b["bbox"][3], text))

    items.sort(key=lambda x: (round(x[0] / 6), x[1]))
    return "".join(it[2] for it in items)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pdf")
    ap.add_argument("--start", type=int, default=68, help="first page (1-based)")
    ap.add_argument("--end", type=int, default=0, help="last page (1-based, default: last)")
    args = ap.parse_args()

    pdf = fitz.open(args.pdf)
    first, last = args.start - 1, (args.end or pdf.page_count) - 1
    pages = range(first, last + 1)

    shutil.rmtree(OUT_IMG, ignore_errors=True)
    os.makedirs(OUT_IMG, exist_ok=True)
    os.makedirs(os.path.dirname(OUT_HTML), exist_ok=True)

    body = body_font_size(pdf, pages)
    parts = []
    for i in pages:
        parts.append(page_html(pdf, i, body))
        print(f"page {i + 1}/{last + 1}", end="\r")
    out = _tidy("".join(parts))
    with open(OUT_HTML, "w", encoding="utf-8") as f:
        f.write(out)
    total = sum(os.path.getsize(os.path.join(OUT_IMG, n)) for n in os.listdir(OUT_IMG))
    print(f"\nwrote {OUT_HTML} ({len(out):,} chars) and {len(os.listdir(OUT_IMG))} images "
          f"({total / 1e6:.1f} MB) in {OUT_IMG}")


if __name__ == "__main__":
    main()
