#!/usr/bin/env python3
"""
deed_crop_and_enhance.py  -  ONE file: deed PDFs in -> cropped + enhanced images out.

SETUP (once):
    pip install pymupdf opencv-python numpy

RUN (VS Code: just press the Run button, or from a terminal):
    1. Put your deed PDFs in a folder called  deeds_in  next to this file.
    2. python deed_crop_and_enhance.py
    3. Results appear in  deeds_out/<pdf name>/
       (or pass your own folders:  python deed_crop_and_enhance.py my_pdfs my_results)

WHAT YOU GET for every PDF  (deeds_out/<pdf name>/):
    presentation_date.png   left strip of FIRST page   -> Presentation Date
    registration_date.png   left strip of LAST page    -> Registration Date
                            (also holds the red "page x to y" note = fallback Page No.)
    page_no_top.png         top strip of FIRST page    -> Page No. From (printed number, incl. header band)
    parties.png             top 7 rows of FIRST page   -> Executant / Claimant + relation names
    properties.png          bottom 12 rows of FIRST page-> Thana No / Khata No / Khesra No
    properties_continued.png top 7 rows of SECOND page -> rest of a stacked Khasra list
    manifest.json           what was cropped, layout warnings
    debug_first_page.jpg    first page with the crop boxes drawn (to eyeball the crops)
    debug_last_page.jpg     same for the last page
"""
from __future__ import annotations

import argparse
import json
import sys
import traceback
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np

try:
    import pymupdf as fitz            # newer PyMuPDF
except ImportError:                    # older PyMuPDF
    try:
        import fitz
    except ImportError:
        sys.exit("Missing PyMuPDF.  Run:  pip install pymupdf opencv-python numpy")

# =============================================================================
# SETTINGS  (edit these - everything is in one place)
# =============================================================================
SCRIPT_DIR = Path(__file__).resolve().parent
INPUT_PATH = SCRIPT_DIR / "deeds_in"        # folder of PDFs (or a single PDF)
OUTPUT_PATH = SCRIPT_DIR / "deeds_out"

RENDER_DPI = 250                # ~ native scan resolution of your PDFs

ROWS_PARTIES = 7                # rows cropped from the TOP of page 1
# rows cropped from the BOTTOM of page 1 (Thana/Khata can sit ~9 rows up)
ROWS_PROPERTIES = 12
# rows cropped from the TOP of page 2 (stacked Khasra continues there)
ROWS_CONTINUATION = 7
ROW_MARGIN_ABOVE = 0.7          # extra margin, in rows, above a row-based crop
ROW_MARGIN_BELOW = 1.0          # extra margin, in rows, below a row-based crop
SIDE_MARGIN = 0.02              # extra left margin (fraction of table width)
# extra right margin: clerk's English spellings spill past the table edge
SIDE_MARGIN_RIGHT = 0.06
# left strip extends this far (fraction of page width)
LEFT_STRIP_EXTRA = 0.07
# past the table's left edge, so nothing is clipped

# Enhancement per crop: "color" (default, keeps red+black ink), "red" (green-channel
# gray, max contrast for red ink), "bw" (harsh retry mode), or "none".
ENHANCE_MODE = {
    "presentation_date": "color",
    "registration_date": "color",
    "page_no_top": "color",
    "parties": "color",
    "properties": "color",
    "properties_continued": "color",
}

SAVE_RAW_CROPS = False          # also save un-enhanced crops into <out>/raw/
SAVE_DEBUG_IMAGES = True

# layout detection runs on a downscaled copy (speed)
WORK_WIDTH = 1400
# =============================================================================


# -----------------------------------------------------------------------------
# 1. IMAGE ENHANCEMENT
# -----------------------------------------------------------------------------
def _resize_for_model(img, min_short=700, max_long=2600):
    h, w = img.shape[:2]
    scale = 1.0
    if min(h, w) < min_short:
        scale = min_short / min(h, w)
    if max(h, w) * scale > max_long:
        scale = max_long / max(h, w)
    if abs(scale - 1.0) < 0.02:
        return img
    interp = cv2.INTER_CUBIC if scale > 1 else cv2.INTER_AREA
    return cv2.resize(img, None, fx=scale, fy=scale, interpolation=interp)


def _flatten_illumination(img):
    """Divide out the paper background (shadows / uneven light). Works on 1 or 3 channels."""
    h, w = img.shape[:2]
    k = max(15, (min(h, w) // 12) | 1)
    se = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))
    chans = [img] if img.ndim == 2 else [img[:, :, c]
                                         for c in range(img.shape[2])]
    out = []
    for ch in chans:
        bg = cv2.medianBlur(cv2.dilate(ch, se), min(k, 255) | 1)
        # dark photo borders stay dark
        bg = np.maximum(bg, 70)
        out.append(cv2.divide(ch, bg, scale=255))
    return out[0] if img.ndim == 2 else np.dstack(out)


def _stretch_levels(img, lo_pct=1.0, hi_pct=99.0):
    lo, hi = np.percentile(img, (lo_pct, hi_pct))
    if hi - lo < 10:
        return img
    f = (img.astype(np.float32) - lo) * (255.0 / (hi - lo))
    return np.clip(f, 0, 255).astype(np.uint8)


def _unsharp(img, sigma=1.4, amount=0.9):
    blur = cv2.GaussianBlur(img, (0, 0), sigma)
    return cv2.addWeighted(img, 1 + amount, blur, -amount, 0)


def enhance_crop(img, mode="color"):
    """Make a cropped region easier for a vision model to read."""
    if mode == "none":
        return img
    img = _resize_for_model(img)
    if mode == "color":
        img = _flatten_illumination(img)
        # tames paper grain, keeps strokes
        img = cv2.bilateralFilter(img, 5, 25, 5)
        img = _stretch_levels(img)
        lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)
        l, a, b = cv2.split(lab)
        l = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(l)
        img = cv2.cvtColor(cv2.merge((l, a, b)), cv2.COLOR_LAB2BGR)
        return _unsharp(img)
    if mode == "red":
        # red ink is darkest in green
        g = _flatten_illumination(img)[:, :, 1]
        g = _stretch_levels(g)
        g = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(g)
        g = _unsharp(g, sigma=1.2, amount=0.8)
        return cv2.cvtColor(g, cv2.COLOR_GRAY2BGR)
    if mode == "bw":
        gray = cv2.cvtColor(_flatten_illumination(img), cv2.COLOR_BGR2GRAY)
        gray = cv2.GaussianBlur(gray, (3, 3), 0)
        block = max(31, (min(gray.shape) // 15) | 1)
        bw = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                   cv2.THRESH_BINARY, block, 12)
        return cv2.cvtColor(bw, cv2.COLOR_GRAY2BGR)
    raise ValueError(f"unknown enhance mode: {mode}")


# -----------------------------------------------------------------------------
# 2. PDF -> page images
# -----------------------------------------------------------------------------
def render_pdf_pages(pdf_path: Path, dpi=RENDER_DPI):
    pages = []
    with fitz.open(str(pdf_path)) as doc:
        for page in doc:
            # honours page rotation
            pix = page.get_pixmap(dpi=dpi, alpha=False)
            arr = np.frombuffer(pix.samples, np.uint8).reshape(
                pix.height, pix.width, pix.n)
            pages.append(cv2.cvtColor(arr[:, :, :3].copy(), cv2.COLOR_RGB2BGR))
    return pages


# -----------------------------------------------------------------------------
# 3. LAYOUT DETECTION (find the ruled table, its rows, and any tilt)
# -----------------------------------------------------------------------------
@dataclass
class Layout:
    img: np.ndarray                 # deskewed full-resolution page
    tx0: float = 0                  # table left / right edge (full-res px)
    tx1: float = 0
    # y of the first ruled line found (incl. header lines)
    first_line: float = 0
    body_y0: float = 0              # y of the first body row line
    body_y1: float = 0              # y of the last body row line
    pitch: float = 0                # row height
    angle: float = 0.0
    warnings: list = field(default_factory=list)


def _estimate_skew(binary):
    """Tilt in degrees, found by maximising the sharpness of horizontal ruling lines."""
    h, w = binary.shape
    s = 900 / w
    small = cv2.resize(binary, (900, max(1, int(h * s))),
                       interpolation=cv2.INTER_AREA)
    small = (small > 64).astype(np.uint8) * 255
    hm = cv2.morphologyEx(small, cv2.MORPH_OPEN,
                          cv2.getStructuringElement(cv2.MORPH_RECT, (40, 1)))
    c = (hm.shape[1] / 2, hm.shape[0] / 2)
    best, best_a = -1.0, 0.0
    for a in np.arange(-5.0, 5.01, 0.25):
        M = cv2.getRotationMatrix2D(c, a, 1.0)
        r = cv2.warpAffine(hm, M, (hm.shape[1], hm.shape[0]))
        sc = float(np.var(r.sum(axis=1, dtype=np.float64)))
        if sc > best:
            best, best_a = sc, float(a)
    return best_a


def _rotate(img, angle, border=cv2.BORDER_REPLICATE):
    h, w = img.shape[:2]
    M = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1.0)
    return cv2.warpAffine(img, M, (w, h), flags=cv2.INTER_CUBIC, borderMode=border)


def _clusters(profile, thresh, gap=4):
    """Group neighbouring indices where profile >= thresh -> list of centres."""
    idx = np.where(profile >= thresh)[0]
    if idx.size == 0:
        return []
    groups, start, prev = [], idx[0], idx[0]
    for i in idx[1:]:
        if i - prev > gap:
            groups.append((start, prev))
            start = i
        prev = i
    groups.append((start, prev))
    return [(a + b) / 2.0 for a, b in groups]


def _profile_peaks(profile, min_lag, max_lag):
    """
    Find the ruling lines in a 1-D ink profile.
    Returns (line positions, spacing).  Spacing comes from autocorrelation, so a
    few missing / extra lines (faint pencil rules, handwriting) do not matter.
    """
    p = np.asarray(profile, np.float64)
    k = np.exp(-0.5 * (np.arange(-4, 5) / 1.2) ** 2)
    p = np.convolve(p, k / k.sum(), mode="same")
    win = 2 * max_lag + 1
    r = p - np.convolve(p, np.ones(win) / win, mode="same")
    r[r < 0] = 0
    if r.max() <= 0 or len(r) <= max_lag + 2:
        return [], None
    rc = r - r.mean()
    ac = np.correlate(rc, rc, mode="full")[len(rc) - 1:]
    seg = ac[min_lag:max_lag]
    if seg.size == 0 or seg.max() <= 0:
        return [], None
    cand = [i for i in range(1, len(seg) - 1)
            if seg[i] >= seg[i - 1] and seg[i] >= seg[i + 1] and seg[i] >= 0.6 * seg.max()]
    lag = min_lag + (cand[0] if cand else int(np.argmax(seg)))
    pos_vals = r[r > 0]
    # typical line height (ignores page-edge outliers)
    ref = np.percentile(pos_vals, 90)
    thr = max(0.45 * ref, r.mean() + 0.3 * r.std())
    return _clusters(r, thr, gap=2), float(lag)


def _regular_run(pos, pitch, min_lines, max_fill=3):
    """Longest run of evenly spaced lines (fills single missed lines).
    Returns (positions, refined_pitch) or None."""
    if not pos or not pitch:
        return None
    pos = sorted(pos)
    merged = [pos[0]]
    for y in pos[1:]:
        if y - merged[-1] < 0.5 * pitch:
            merged[-1] = (merged[-1] + y) / 2
        else:
            merged.append(y)
    filled = [merged[0]]
    for y in merged[1:]:
        gap = y - filled[-1]
        k = int(round(gap / pitch))
        if 2 <= k <= max_fill and abs(gap - k * pitch) <= 0.3 * pitch:
            base = filled[-1]
            for j in range(1, k):
                filled.append(base + j * gap / k)
        filled.append(y)
    if len(filled) < 2:
        return None
    d = np.diff(filled)
    ok = np.abs(d - pitch) <= 0.3 * pitch
    best, best_rng, cur = 0, None, None
    for i, flag in enumerate(list(ok) + [False]):
        if flag and cur is None:
            cur = i
        if not flag and cur is not None:
            if i - cur > best:
                best, best_rng = i - cur, (cur, i)
            cur = None
    if best_rng is None or best + 1 < min_lines:
        return None
    a, b = best_rng
    return filled[a:b + 1], float(np.median(d[a:b]))


def _paper_x_bounds(gray):
    """Left/right x of the bright paper area in a raw grayscale page photo."""
    frac = (gray > 110).mean(axis=0)
    idx = np.where(frac > 0.15)[0]
    if idx.size == 0:
        return 0, gray.shape[1] - 1
    return int(idx[0]), int(idx[-1])


def analyse_page(full_bgr, check_rows=True) -> Layout:
    H0, W0 = full_bgr.shape[:2]
    s = WORK_WIDTH / W0
    work = cv2.resize(full_bgr, (WORK_WIDTH, int(H0 * s)),
                      interpolation=cv2.INTER_AREA)
    raw_gray = cv2.cvtColor(work, cv2.COLOR_BGR2GRAY)
    gray = _flatten_illumination(raw_gray)

    def binarise(g):
        return cv2.adaptiveThreshold(g, 255, cv2.ADAPTIVE_THRESH_MEAN_C,
                                     cv2.THRESH_BINARY_INV, 41, 10)

    binary = binarise(gray)
    angle = _estimate_skew(binary)
    if abs(angle) >= 0.2:
        full_bgr = _rotate(full_bgr, angle)
        gray = _rotate(gray, angle)
        raw_gray = _rotate(raw_gray, angle)
        binary = binarise(gray)
    lay = Layout(img=full_bgr, angle=angle)
    h, w = binary.shape

    hm = cv2.morphologyEx(cv2.dilate(binary, np.ones((3, 1), np.uint8)), cv2.MORPH_OPEN,
                          cv2.getStructuringElement(cv2.MORPH_RECT, (45, 1)))
    vm = cv2.morphologyEx(cv2.dilate(binary, np.ones((1, 3), np.uint8)), cv2.MORPH_OPEN,
                          cv2.getStructuringElement(cv2.MORPH_RECT, (1, 35)))

    def find_rows(x0, x1):
        prof = hm[:, int(x0):int(x1)].sum(axis=1) / 255.0
        cents, lag = _profile_peaks(prof, 15, 90)
        return cents, _regular_run(cents, lag, 6)

    rcents, rows = find_rows(0.25 * w, 0.95 * w)
    cols = None
    if rows:
        y0, y1 = int(rows[0][0]), int(rows[0][-1]) + 1
        vprof = vm[y0:y1, :].sum(axis=0) / 255.0
        ccents, clag = _profile_peaks(vprof, 30, 160)
        pl, pr = _paper_x_bounds(raw_gray)
        ccents = [x for x in ccents if pl + 0.03 * w < x <
                  pr - 0.03 * w]   # ignore page-edge shadows
        cols = _regular_run(ccents, clag, 5)
        if cols:                                           # refine rows inside the table only
            rc2, rows2 = find_rows(cols[0][0], cols[0][-1])
            if rows2:
                rcents, rows = rc2, rows2

    if rows and cols:
        lay.tx0, lay.tx1 = cols[0][0] / s, cols[0][-1] / s
        lay.first_line = min(rcents) / s
        pitch = rows[1]
        y_top, y_bot = rows[0][0], rows[0][-1]
        # Row rules are often hidden by handwriting, but the COLUMN rules run the whole
        # table body.  Measure how many column rules are present at each height and use
        # that to find the real top (below any printed header) and bottom of the body.
        xs = [int(x) for x in cols[0]]
        present = np.zeros(h, np.float64)
        for x in xs:
            present += (vm[:, max(0, x - 3):x + 4].max(axis=1) > 0)
        frac = present / len(xs)
        win = max(3, int(pitch)) | 1
        sm = np.convolve(frac, np.ones(win) / win, mode="same")
        strong = np.where(sm >= 0.25)[0]
        if strong.size and (strong[-1] - strong[0]) > 6 * pitch:
            top = int(strong[0])
            # walk up while rules are still there
            while top > 0 and sm[top - 1] >= 0.06:
                top -= 1
            y_top = float(top)
            y_bot = float(min(h - 1, strong[-1] + 0.5 * pitch))
        # The first columns are often faint / warped, so the column rules there get missed and
        # the table edge lands too far right.  Row rules still run to the true left border,
        # so walk left from the detected edge while row-rule coverage stays table-like.
        x_left = float(cols[0][0])
        try:
            band = hm[int(y_top):int(y_bot) + 1, :] > 0
            hs = np.convolve(band.mean(axis=0), np.ones(15) / 15, mode="same")
            ref = float(np.median(hs[int(cols[0][0]):int(cols[0][-1])]))
            limit = max(int(pl + 0.03 * w), int(cols[0][0] - 6 * clag))
            x = int(cols[0][0])
            while x > limit and hs[x - 1] >= 0.5 * ref:
                x -= 1
            if ref > 0:
                x_left = float(x)
        except Exception:
            pass
        lay.tx0 = x_left / s
        lay.body_y0, lay.body_y1, lay.pitch = y_top / s, y_bot / s, pitch / s
    else:                                                  # fallback guesses
        lay.warnings.append(
            "table not detected - fallback proportions used, CHECK the debug image")
        lay.tx0, lay.tx1 = 0.17 * W0, 0.96 * W0
        lay.first_line = 0.12 * H0
        lay.body_y0, lay.body_y1 = 0.20 * H0, 0.93 * H0
        lay.pitch = (lay.body_y1 - lay.body_y0) / 20
    if check_rows and (lay.body_y1 - lay.body_y0) < (ROWS_PARTIES + 1) * lay.pitch:
        lay.warnings.append("few rows detected - row crops may be off")
    return lay


# -----------------------------------------------------------------------------
# 4. CROP BOXES
# -----------------------------------------------------------------------------
def _clip(box, W, H):
    x0, y0, x1, y1 = box
    return (int(max(0, x0)), int(max(0, y0)), int(min(W, x1)), int(min(H, y1)))


def _paper_left_edge(lay: Layout) -> float:
    """x where the paper starts (bound-volume photos have a dark background on the left)."""
    H, W = lay.img.shape[:2]
    part = lay.img[:, : int(0.35 * W)]
    small = cv2.cvtColor(cv2.resize(part, None, fx=0.25, fy=0.25, interpolation=cv2.INTER_AREA),
                         cv2.COLOR_BGR2GRAY)
    # share of bright (paper) pixels per column
    frac = (small > 110).mean(axis=0)
    idx = np.where(frac > 0.15)[0]
    return max(0.0, (idx[0] / 0.25 if idx.size else 0.0) - 0.01 * W)


def left_strip_box(lay: Layout):
    H, W = lay.img.shape[:2]
    # notes sit left of the table
    x1 = min(lay.tx0 + LEFT_STRIP_EXTRA * W, 0.30 * W)
    return _clip((_paper_left_edge(lay), 0, x1, H), W, H)


def page_no_box(lay: Layout):
    H, W = lay.img.shape[:2]
    # reach down through the printed header band (bound volumes carry the number there)
    y1 = max(lay.body_y0 + 0.2 * lay.pitch,
             lay.first_line + 0.7 * lay.pitch, 0.10 * H)
    return _clip((0, 0, W, y1), W, H)


def _table_x(lay: Layout):
    tw = lay.tx1 - lay.tx0
    return lay.tx0 - SIDE_MARGIN * tw, lay.tx1 + SIDE_MARGIN_RIGHT * tw


def parties_box(lay: Layout):
    H, W = lay.img.shape[:2]
    x0, x1 = _table_x(lay)
    y0 = lay.body_y0 - ROW_MARGIN_ABOVE * lay.pitch
    y1 = lay.body_y0 + (ROWS_PARTIES + ROW_MARGIN_BELOW) * lay.pitch
    return _clip((x0, y0, x1, y1), W, H)


def properties_box(lay: Layout):
    H, W = lay.img.shape[:2]
    x0, x1 = _table_x(lay)
    y0 = lay.body_y1 - (ROWS_PROPERTIES + ROW_MARGIN_ABOVE) * lay.pitch
    y1 = lay.body_y1 + ROW_MARGIN_BELOW * lay.pitch
    return _clip((x0, y0, x1, y1), W, H)


def continuation_box(lay: Layout):
    """Top rows of the NEXT page: stacked Khasra numbers often continue there."""
    H, W = lay.img.shape[:2]
    x0, x1 = _table_x(lay)
    y0 = lay.body_y0 - ROW_MARGIN_ABOVE * lay.pitch
    y1 = lay.body_y0 + (ROWS_CONTINUATION + ROW_MARGIN_BELOW) * lay.pitch
    return _clip((x0, y0, x1, y1), W, H)


def _draw_debug(lay: Layout, boxes: dict, path: Path):
    img = lay.img.copy()
    H, W = img.shape[:2]
    t = max(2, W // 700)
    cv2.rectangle(img, (int(lay.tx0), int(lay.body_y0)), (int(lay.tx1), int(lay.body_y1)),
                  (0, 160, 0), t)
    y = lay.body_y0
    while y <= lay.body_y1 + 1:
        cv2.line(img, (int(lay.tx0), int(y)),
                 (int(lay.tx1), int(y)), (255, 120, 0), 1)
        y += lay.pitch
    for name, (x0, y0, x1, y1) in boxes.items():
        cv2.rectangle(img, (x0, y0), (x1, y1), (0, 0, 255), t)
        cv2.putText(img, name, (x0 + 6, y0 + 28 * t), cv2.FONT_HERSHEY_SIMPLEX,
                    0.5 * t, (0, 0, 255), t)
    s = 1600 / W
    cv2.imwrite(str(path), cv2.resize(img, None, fx=s, fy=s, interpolation=cv2.INTER_AREA),
                [cv2.IMWRITE_JPEG_QUALITY, 85])


# -----------------------------------------------------------------------------
# 5. PROCESS ONE PDF / A FOLDER
# -----------------------------------------------------------------------------
def process_pdf(pdf_path: Path, out_root: Path) -> dict:
    out_dir = out_root / pdf_path.stem
    out_dir.mkdir(parents=True, exist_ok=True)
    pages = render_pdf_pages(pdf_path)
    if not pages:
        raise RuntimeError("PDF has no pages")

    first = analyse_page(pages[0])
    last = first if len(pages) == 1 else analyse_page(
        pages[-1], check_rows=False)
    if len(pages) == 1:
        second = None
    elif len(pages) == 2:
        second = last
    else:
        second = analyse_page(pages[1], check_rows=False)

    jobs = {                                      # name -> (layout, box, source label)
        "presentation_date": (first, left_strip_box(first), "first"),
        "page_no_top": (first, page_no_box(first), "first"),
        "parties": (first, parties_box(first), "first"),
        "properties": (first, properties_box(first), "first"),
        "registration_date": (last, left_strip_box(last), "last"),
    }
    if second is not None:
        jobs["properties_continued"] = (
            second, continuation_box(second), "second")

    manifest = {"pdf": pdf_path.name, "pages": len(
        pages), "crops": {}, "warnings": []}
    for tag, lay in (("first page", first), ("last page", last)):
        for w in lay.warnings:
            manifest["warnings"].append(f"{tag}: {w}")
        manifest.setdefault("skew_degrees", {})[tag] = round(lay.angle, 2)

    for name, (lay, (x0, y0, x1, y1), label) in jobs.items():
        crop = lay.img[y0:y1, x0:x1]
        if crop.size == 0:
            manifest["warnings"].append(f"{name}: empty crop")
            continue
        if SAVE_RAW_CROPS:
            (out_dir / "raw").mkdir(exist_ok=True)
            cv2.imwrite(str(out_dir / "raw" / f"{name}.png"), crop)
        enhanced = enhance_crop(crop, ENHANCE_MODE.get(name, "color"))
        cv2.imwrite(str(out_dir / f"{name}.png"), enhanced)
        manifest["crops"][name] = {
            "file": f"{name}.png",
            "source_page": label,
            "box_xyxy": [x0, y0, x1, y1],
            "enhance": ENHANCE_MODE.get(name, "color"),
        }

    # Additional Gemini 3.1 Pro Preview input: one enhanced, fully marked first
    # page plus the existing registration-date crop. The separate crops above
    # remain unchanged for all existing models and workflows.
    marked_page = enhance_crop(first.img, "color")
    mh, mw = marked_page.shape[:2]
    fh, fw = first.img.shape[:2]
    sx = mw / fw
    sy = mh / fh
    marked_boxes = [
        ("presentation_date", left_strip_box(first), (0, 0, 255)),
        ("page_no_top", page_no_box(first), (255, 0, 255)),
        ("parties", parties_box(first), (255, 180, 0)),
        ("properties", properties_box(first), (0, 255, 0)),
    ]
    thickness = max(2, mw // 450)
    legend_height = max(150, mw // 12)
    legend = np.full((legend_height, mw, 3), 255, dtype=np.uint8)
    font_scale = max(0.65, mw / 2600.0)
    legend_text_thickness = max(2, mw // 700)
    legend_x = mw // 4
    chip_size = max(24, min(54, legend_height // 3))
    chip_y = (legend_height - chip_size) // 2
    text_y = chip_y + chip_size - max(4, chip_size // 6)
    for index, (name, _, color) in enumerate(marked_boxes):
        chip_x = index * legend_x + 24
        cv2.rectangle(
            legend,
            (chip_x, chip_y),
            (chip_x + chip_size, chip_y + chip_size),
            color,
            -1,
        )
        cv2.putText(
            legend,
            name,
            (chip_x + chip_size + 18, text_y),
            cv2.FONT_HERSHEY_SIMPLEX,
            font_scale,
            (25, 25, 25),
            legend_text_thickness,
            cv2.LINE_AA,
        )
    marked_page = np.vstack((legend, marked_page))
    mh = marked_page.shape[0]

    for name, (x0, y0, x1, y1), color in marked_boxes:
        sx0, sy0 = int(x0 * sx), int(y0 * sy)
        sx1, sy1 = int(x1 * sx), int(y1 * sy)
        sy0 += legend_height
        sy1 += legend_height
        cv2.rectangle(marked_page, (sx0, sy0), (sx1, sy1), color, thickness)
    cv2.imwrite(
        str(out_dir / "first_page_marked.png"),
        marked_page,
        [cv2.IMWRITE_PNG_COMPRESSION, 3],
    )
    manifest["crops"]["first_page_marked"] = {
        "file": "first_page_marked.png",
        "source_page": "first",
        "enhance": "color",
        "marked_boxes": [
            {"name": name, "box_xyxy": [int(x0 * sx), int(y0 * sy) + legend_height,
                                        int(x1 * sx), int(y1 * sy) + legend_height]}
            for name, (x0, y0, x1, y1), _ in marked_boxes
        ],
    }

    registration_crop_path = out_dir / "registration_date.png"
    registration_crop = cv2.imread(str(registration_crop_path), cv2.IMREAD_COLOR)
    if registration_crop is None:
        raise RuntimeError(f"Could not read registration-date crop: {registration_crop_path}")
    rh, rw = registration_crop.shape[:2]
    registration_header_height = max(72, rw // 10)
    registration_marked = np.full(
        (rh + registration_header_height, rw, 3), 255, dtype=np.uint8
    )
    registration_marked[registration_header_height:] = registration_crop
    registration_color = (0, 210, 255)
    registration_thickness = max(3, rw // 250)
    cv2.rectangle(
        registration_marked,
        (registration_thickness // 2, registration_header_height),
        (rw - 1 - registration_thickness // 2,
         rh + registration_header_height - 1),
        registration_color,
        registration_thickness,
    )
    chip_size = max(24, registration_header_height // 2)
    chip_y = (registration_header_height - chip_size) // 2
    cv2.rectangle(
        registration_marked,
        (16, chip_y),
        (16 + chip_size, chip_y + chip_size),
        registration_color,
        -1,
    )
    cv2.putText(
        registration_marked,
        "REGISTRATION DATE - READ THE HANDWRITING INSIDE THE BOX",
        (32 + chip_size, registration_header_height * 2 // 3),
        cv2.FONT_HERSHEY_SIMPLEX,
        max(0.55, rw / 1700.0),
        (25, 25, 25),
        max(1, rw // 700),
        cv2.LINE_AA,
    )
    cv2.imwrite(
        str(out_dir / "registration_date_marked.png"),
        registration_marked,
        [cv2.IMWRITE_PNG_COMPRESSION, 3],
    )
    manifest["crops"]["registration_date_marked"] = {
        "file": "registration_date_marked.png",
        "source_page": "last",
        "enhance": "color",
        "box_color": "yellow",
    }

    if SAVE_DEBUG_IMAGES:
        groups = {}
        for name, (lay, box, label) in jobs.items():
            groups.setdefault(label, (lay, {}))[1][name] = box
        for label, (lay, boxes) in groups.items():
            _draw_debug(lay, boxes, out_dir / f"debug_{label}_page.jpg")

    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def main():
    ap = argparse.ArgumentParser(
        description="Crop + enhance handwritten deed PDFs")
    ap.add_argument("input", nargs="?", default=str(
        INPUT_PATH), help="PDF file or folder of PDFs")
    ap.add_argument("output", nargs="?", default=str(
        OUTPUT_PATH), help="output folder")
    a = ap.parse_args()

    src, dst = Path(a.input), Path(a.output)
    if not src.exists():
        src.mkdir(parents=True, exist_ok=True)
        print(
            f"Created folder: {src}\nPut your deed PDFs in it and run again.")
        return
    pdfs = [src] if src.is_file() else sorted(src.glob("*.pdf"))
    if not pdfs:
        print(f"No PDFs found in {src}")
        return
    dst.mkdir(parents=True, exist_ok=True)

    ok, bad = 0, []
    for i, pdf in enumerate(pdfs, 1):
        try:
            m = process_pdf(pdf, dst)
            flag = "  WARN: " + \
                "; ".join(m["warnings"]) if m["warnings"] else ""
            print(f"[{i}/{len(pdfs)}] {pdf.name}  ({m['pages']} pages) done{flag}")
            ok += 1
        except Exception as e:                       # keep going on a bad file
            bad.append(pdf.name)
            print(f"[{i}/{len(pdfs)}] {pdf.name}  FAILED: {e}")
            traceback.print_exc()
    print(f"\nFinished: {ok} ok, {len(bad)} failed. Output: {dst}")
    if bad:
        print("Failed:", ", ".join(bad))


if __name__ == "__main__":
    main()
