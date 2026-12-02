import csv
import difflib
import os
import re
import time
from pathlib import Path

from dotenv import load_dotenv
from openpyxl import load_workbook

from util import log

load_dotenv(Path(__file__).resolve().parent / ".env")

THANA_FILE = Path(os.getenv("THANA_FILE", "THANA_NO.xlsx"))
THANA_SHEET = os.getenv("THANA_SHEET", "").strip() or None
RETURNED_DIR = Path(os.getenv("RETURNED_DIR", "returned_data"))
MISSING_CSV = RETURNED_DIR / "missing_thana.csv"
COLUMNS = {"sro name": "sro", "circle name": "circle", "thana no": "thana", "village name": "village"}
# Fuzzy village matching always chooses the closest available match; FUZZY_MIN and FUZZY_MARGIN
# identify low-confidence and close-runner-up matches in review notes.
FUZZY_MIN = float(os.getenv("THANA_FUZZY_MIN", "0.82"))
FUZZY_MARGIN = float(os.getenv("THANA_FUZZY_MARGIN", "0.05"))

_by_key = {}  # (sro, thana) -> {circle: [villages]} in Excel order
_by_village = {}  # (sro, normalized village) -> set of Thana numbers
_villages_by_sro = {}  # sro -> normalized village names in first-seen Excel order
_village_rows_by_sro = {}  # sro -> rows in Excel order
_sros = set()
_loaded = False


class ThanaNotFound(ValueError):
    pass


def base_thana(value):
    """'341 / 3' -> '341'; 24.0 -> '24'; '025' -> '25'."""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value).split("/")[0].strip()
    return str(int(text)) if text.isdigit() else text.casefold()


def norm_sro(value):
    text = re.sub(r"\s*\(\d+\)\s*$", "", str(value or ""))
    return re.sub(r"\s+", " ", text).strip().casefold()


def norm_village(value):
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def village_names(value):
    text = _clean(value)
    return list(dict.fromkeys(
        norm_village(name)
        for name in (text, *text.split("/"))
        if norm_village(name)
    ))


def _matching_words(query, candidate):
    query_words = re.findall(r"[a-z0-9]+", str(query).casefold())
    candidate_words = re.findall(r"[a-z0-9]+", str(candidate).casefold())
    width = len(query_words)
    return bool(width) and any(
        candidate_words[index:index + width] == query_words
        for index in range(len(candidate_words) - width + 1)
    )


def _match_after_slash(query, value):
    for segment in _clean(value).split("/")[1:]:
        segment = segment.strip()
        if _matching_words(query, segment):
            return segment
    return None


def _matching_village_name(value, target):
    text = _clean(value)
    for name in (text, *text.split("/")):
        name = name.strip()
        if norm_village(name) == target:
            return name
    return None


def _clean(value):
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return re.sub(r"\s+", " ", str(value if value is not None else "")).strip()


def load():
    """Read THANA_NO.xlsx. Called at every start of main.py."""
    global _loaded
    if not THANA_FILE.is_file():
        raise FileNotFoundError(f"Thana Excel not found: {THANA_FILE.resolve()}")
    wb = load_workbook(THANA_FILE, read_only=True, data_only=True)
    count = 0
    try:
        ws = wb[THANA_SHEET] if THANA_SHEET else wb.active
        rows = ws.iter_rows(values_only=True)
        headers = [re.sub(r"[\s._-]+", " ", str(h or "")).strip().casefold() for h in next(rows)]
        missing = [h for h in COLUMNS if h not in headers]
        if missing:
            raise ValueError(f"{THANA_FILE.name}: missing columns {missing}. Found: {headers}")
        idx = {COLUMNS[h]: headers.index(h) for h in COLUMNS}
        _by_key.clear()
        _by_village.clear()
        _villages_by_sro.clear()
        _village_rows_by_sro.clear()
        _sros.clear()
        village_name_sets = {}
        for row in rows:
            rec = {k: _clean(row[i]) if i < len(row) else "" for k, i in idx.items()}
            rec["thana"] = base_thana(row[idx["thana"]] if idx["thana"] < len(row) else None)
            if not (rec["sro"] and rec["thana"] and rec["circle"] and rec["village"]):
                continue
            count += 1
            sro = norm_sro(rec["sro"])
            _sros.add(sro)
            villages = _by_key.setdefault((sro, rec["thana"]), {}).setdefault(rec["circle"], [])
            if rec["village"] not in villages:
                villages.append(rec["village"])
            _village_rows_by_sro.setdefault(sro, []).append({
                "thana": rec["thana"],
                "circle": rec["circle"],
                "village": rec["village"],
            })
            for name in village_names(rec["village"]):
                village_key = (sro, name)
                _by_village.setdefault(village_key, set()).add(rec["thana"])
                seen_names = village_name_sets.setdefault(sro, set())
                if name not in seen_names:
                    seen_names.add(name)
                    _villages_by_sro.setdefault(sro, []).append(name)
    finally:
        wb.close()
    _loaded = True
    multi = sum(1 for c in _by_key.values() if len(c) > 1)
    log(f"Thana map loaded from {THANA_FILE.name}: {count} rows, {len(_by_key)} keys, "
        f"{multi} keys with 2+ circles (tried one by one), {len(_sros)} SROs")


def _compact(value):
    """Letters and digits only, lower case: 'Bhawani Pur' and 'bhawanipur' become the same."""
    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())


_PHONETIC = (
    ("z", "j"), ("chh", "c"), ("ch", "c"), ("sh", "s"), ("ph", "f"), ("bh", "b"), ("dh", "d"),
    ("gh", "g"), ("kh", "k"), ("th", "t"), ("jh", "j"), ("ee", "i"), ("oo", "u"), ("aa", "a"),
    ("w", "v"), ("y", "i"),
)


def _phonetic(value):
    """Rough sound key for transliteration variants (Kazha/Kajha, Bhawani/Bavani)."""
    text = _compact(value)
    for old, new in _PHONETIC:
        text = text.replace(old, new)
    return re.sub(r"(.)\1+", r"\1", text)


def _phonetic_similarity(a, b):
    pa, pb = _phonetic(a), _phonetic(b)
    return difflib.SequenceMatcher(None, pa, pb).ratio()


def _similarity(a, b):
    ca, cb = _compact(a), _compact(b)
    if ca and ca == cb:
        return 1.0
    pa, pb = _phonetic(a), _phonetic(b)
    if pa and pa == pb:
        return 0.97
    return max(
        difflib.SequenceMatcher(None, ca, cb).ratio(),
        _phonetic_similarity(a, b),
    )


def _fuzzy_village(sro_key, village_name):
    """Return the best SRO-scoped village, using sound similarity to break score ties."""
    scored = [
        (_similarity(village_name, name), _phonetic_similarity(village_name, name), name)
        for name in _villages_by_sro.get(sro_key, ())
    ]
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    top = [(name, round(score, 2)) for score, _, name in scored[:3]]
    if not scored:
        return None, top
    best_score, _, best = scored[0]
    return (best, best_score), top


def _missing(sro, lookup_value, deed, volume, reason):
    try:
        MISSING_CSV.parent.mkdir(parents=True, exist_ok=True)
        new = not MISSING_CSV.exists() or MISSING_CSV.stat().st_size == 0
        with MISSING_CSV.open("a", newline="", encoding="utf-8-sig" if new else "utf-8") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["timestamp", "volume_id", "deed", "sro", "lookup_value", "reason"])
            w.writerow([time.strftime("%Y-%m-%d %H:%M:%S"), volume, deed, sro, lookup_value, reason])
    except OSError as exc:
        log(f"WARNING: could not write {MISSING_CSV}: {exc}")
    log(f"Thana lookup failed: {reason}")
    return reason


def resolve(sro, prop, deed="", volume=""):
    """Return {thana_no, candidates:[{circle, villages}], note}, or raise ThanaNotFound."""
    if not _loaded:
        load()
    sro_key = norm_sro(sro)
    village_name = _clean(prop.get("Thana Name"))
    thana_raw = _clean(prop.get("Thana No"))
    base = base_thana(thana_raw)
    lookup_value = village_name or thana_raw

    if sro_key not in _sros:
        raise ThanaNotFound(_missing(
            sro, lookup_value, deed, volume, f"SRO {sro_key!r} is not in {THANA_FILE.name}"
        ))

    if village_name:
        note = None
        target = norm_village(village_name)
        rows = _village_rows_by_sro.get(sro_key, [])
        matches = []
        match_kind = "exact"

        for row in rows:
            matched_name = _matching_village_name(row["village"], target)
            if matched_name:
                matches.append((row, matched_name))

        if not matches:
            match_kind = "slash-word"
            for row in rows:
                matched_name = _match_after_slash(village_name, row["village"])
                if matched_name:
                    matches.append((row, matched_name))

        if not matches:
            match_kind = "fuzzy"
            hit, top = _fuzzy_village(sro_key, village_name)
            if not hit:
                raise ThanaNotFound(_missing(
                    sro, village_name, deed, volume,
                    f"Village {village_name!r} not found for SRO {sro_key!r} in {THANA_FILE.name}; "
                    f"closest: {top}",
                ))
            target, score = hit
            for row in rows:
                matched_name = _matching_village_name(row["village"], target)
                if matched_name:
                    matches.append((row, matched_name))
            if not matches:
                raise ThanaNotFound(_missing(
                    sro, village_name, deed, volume,
                    f"Fuzzy village match {target!r} has no corresponding Excel row for SRO {sro_key!r}",
                ))
            log(f"Thana lookup: {village_name!r} matched {target!r} ({score:.0%}) for SRO {sro_key!r}")
            if score < 1.0:
                note = (
                    f"Thana Name {village_name!r} fuzzy-matched to village {target!r} "
                    f"({score:.0%}) for SRO {sro_key!r}"
                )
                if score < FUZZY_MIN:
                    note += f"; below THANA_FUZZY_MIN ({FUZZY_MIN:.0%}), but closest match selected"
                if len(top) > 1 and score - top[1][1] < FUZZY_MARGIN:
                    note += f"; closest match chosen over {top[1][0]!r} ({top[1][1]:.0%})"

        matching_thanas = {row["thana"] for row, _ in matches}
        if base and base not in matching_thanas:
            raise ThanaNotFound(_missing(
                sro, village_name, deed, volume,
                f"Village {village_name!r} maps to Thana No(s) {sorted(matching_thanas)}, "
                f"not extracted Thana No {base}",
            ))
        selected_row, selected_name = next(
            (row, name) for row, name in matches
            if not base or row["thana"] == base
        )
        thana_no = base or selected_row["thana"]
        target = norm_village(selected_name)

        candidate_villages = {}
        for row, name in matches:
            if row["thana"] != thana_no or norm_village(name) != target:
                continue
            villages = candidate_villages.setdefault(row["circle"], [])
            if name not in villages:
                villages.append(name)
        candidates = [
            {"circle": circle, "villages": villages}
            for circle, villages in candidate_villages.items()
        ]

        log(
            f"Thana lookup: SRO {sro_key!r} village {village_name!r} -> "
            f"Excel match {selected_name!r} ({match_kind}), Thana {thana_no}, "
            f"{[(c['circle'], c['villages']) for c in candidates]}"
        )
        return {
            "thana_name": selected_name,
            "thana_no": thana_no,
            "candidates": candidates,
            "note": note,
        }

    circles = _by_key.get((sro_key, base)) if base else None
    if not circles:
        raise ThanaNotFound(_missing(
            sro, thana_raw, deed, volume,
            f"Thana No {thana_raw or 'missing'} not found for SRO {sro_key!r} in {THANA_FILE.name}",
        ))
    candidates = [{"circle": c, "villages": v} for c, v in circles.items()]
    log(f"Thana lookup: SRO {sro_key!r} thana {base} -> {[(c['circle'], c['villages']) for c in candidates]}")
    return {"thana_no": base, "candidates": candidates, "note": None}