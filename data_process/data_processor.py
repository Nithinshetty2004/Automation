import os
import re
import json
import time
import csv
import shutil
import argparse
import hashlib
from pathlib import Path

import cv2
from dotenv import load_dotenv
from google import genai
from google.genai import types

from deed_crop_and_enhance import process_pdf as crop_pdf


# ============================================================
# PATHS
# ============================================================

BASE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = BASE_DIR.parent

DOWNLOADS_DIR = PROJECT_DIR / "downloads"
OUTPUT_DIR = BASE_DIR / "output"
CROPS_DIR = BASE_DIR / "crops"  # crops/<pdf stem>/, rebuilt on every run
PROMPT_FILE = BASE_DIR / "prompt.txt"

load_dotenv(BASE_DIR / ".env")

API_KEY = os.getenv("GEMINI_API_KEY", "")


# ============================================================
# SETTINGS
# ============================================================

DEFAULT_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-flash")
CACHE_PROMPT_ENABLED = os.getenv("CACHE_PROMPT", "true").strip().lower() in {
    "1", "true", "yes", "on",
}
try:
    CACHE_HOURS = float(os.getenv("CACHE_HOURS", "1"))
except ValueError:
    CACHE_HOURS = 1.0
if CACHE_HOURS <= 0:
    CACHE_HOURS = 1.0
JPEG_QUALITY = 93

USD_TO_INR = 87.0

# Order must match the IMAGE numbers described in prompt.txt.
CROP_ORDER = [
    "presentation_date", "registration_date", "page_no_top",
    "parties", "properties", "properties_continued",
]
PRO_PREVIEW_CROP_ORDER = [
    "first_page_marked",
    "registration_date_marked",
]

# Reply format. The parser accepts JSON or the tagged lines (PD|, E|, ...).
# Set to None if prompt.txt asks for tagged lines.
RESPONSE_MIME_TYPE = "application/json"

# Thinking is always explicit. Each model gets an ordered list of levels;
# if every level is rejected the call fails instead of silently falling back
# to default thinking (which is billed).
THINKING_CHAINS = (
    # (model prefix, levels to try in order)
    ("gemini-3.1-pro", ("low",)),
    ("gemini-3.8-flash", ("low",)),   # no "minimal" on this model
    ("gemini-4-", ("low",)),
)
DEFAULT_THINKING_CHAIN = ("minimal", "low")

# Thinking tokens count against max_output_tokens.
MAX_OUTPUT_TOKENS = {"minimal": 2048, "low": 4096}


def thinking_chain(model):
    for prefix, chain in THINKING_CHAINS:
        if model.startswith(prefix):
            return chain
    return DEFAULT_THINKING_CHAIN


# Cached input rates differ by model. These are token-read rates only;
# cache storage charges (where applicable) are not included.
DEFAULT_CACHE_READ_FACTOR = 0.10
MODEL_CACHE_READ_FACTORS = {
    # Gemini 4 uses implicit caching only (5% of standard input price).
    "gemini-4-hydrogen": 0.05,
    "gemini-4-neon": 0.05,
    "gemini-4-carbon": 0.05,
    "gemini-4-argon": 0.05,
}

# Configured pricing in USD per 1 million tokens.
# Verified (ai.google.dev, <=200K prompts): 3.1 Pro 2/12, 3 Flash 0.50/3,
# 3.1 Flash-Lite 0.25/1.50. Everything else is unverified.
MODEL_PRICES = {
    "gemini-3.1-flash-lite": {"input": 0.25, "output": 1.50},
    "gemini-3.5-flash-lite": {"input": 0.30, "output": 2.50},
    "gemini-3.5-flash": {"input": 1.50, "output": 9.00},
    # 3.6/3.7 Flash: 0.75/3.75 is introductory pricing through 2026-12-31,
    # then 1.50/7.50 from 2027-01-01. 3.8 Flash is not confirmed.
    "gemini-3.6-flash": {"input": 0.75, "output": 3.75},
    "gemini-3.8-flash": {"input": 0.75, "output": 3.75},
    "gemini-3-flash-preview": {"input": 0.50, "output": 3.00},

    # Pro tier. Gemini 3.1 Pro has separate rates above 200K prompt tokens.
    "gemini-3.1-pro-preview": {
        "input": 2.00,
        "output": 12.00,
        "input_over_200k": 4.00,
        "output_over_200k": 18.00,
    },

    # Gemini 4. Carbon/Argon below were valid through 2026-11-30 and
    # Google's published rates rose on 2026-12-01: re-check before trusting.
    "gemini-4-hydrogen": {"input": 1.50, "output": 7.50},
    "gemini-4-neon": {"input": 3.00, "output": 15.00},
    "gemini-4-carbon": {"input": 2.00, "output": 10.00},
    "gemini-4-argon": {"input": 2.00, "output": 10.00},
}

MAX_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 3

# Running totals for the end-of-run summary (updated even when parsing fails,
# because the API call is billed either way).
RUN_TOTALS = {"inr": 0.0, "unpriced": 0}


# ============================================================
# PROMPT
# ============================================================

def load_prompt():
    if not PROMPT_FILE.exists():
        raise FileNotFoundError(f"Prompt file not found: {PROMPT_FILE}")

    prompt = PROMPT_FILE.read_text(encoding="utf-8-sig").strip()

    if not prompt:
        raise ValueError("prompt.txt is empty")

    return prompt


# ============================================================
# CROPS (deed_crop_and_enhance.py) -> request contents
# ============================================================

def prepare_crops(pdf_path):
    """Crop + enhance the PDF into crops/<stem>/ and return (deed_dir, page_count)."""
    deed_dir = CROPS_DIR / pdf_path.stem

    if deed_dir.exists():
        shutil.rmtree(deed_dir, ignore_errors=True)  # no stale crops from an earlier run

    manifest = crop_pdf(pdf_path, CROPS_DIR)

    for warning in manifest.get("warnings", []):
        print(f"Crop warning    : {warning}")

    return deed_dir, manifest.get("pages", 0)


def encode_jpeg(path):
    image = cv2.imread(str(path), cv2.IMREAD_COLOR)

    if image is None:
        raise RuntimeError(f"Could not read crop: {path}")

    ok, buffer = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, JPEG_QUALITY])

    if not ok:
        raise RuntimeError(f"Could not encode crop: {path}")

    return buffer.tobytes()


def build_contents(deed_dir, model=None):
    contents = []
    sent = 0
    crop_order = (
        PRO_PREVIEW_CROP_ORDER
        if model and model.startswith("gemini-3.1-pro-preview")
        else CROP_ORDER
    )
    mode = "compact 2-image" if model and model.startswith("gemini-3.1-pro-preview") else "legacy 6-image"
    print(f"Gemini payload mode: {mode}")

    for number, name in enumerate(crop_order, 1):
        path = deed_dir / f"{name}.png"

        if path.exists():
            contents.append(f"IMAGE {number} - {name}:")
            contents.append(types.Part.from_bytes(data=encode_jpeg(path), mime_type="image/jpeg"))
            sent += 1
            print(f"Gemini upload {number}/{len(crop_order)}: {path.name} (JPEG)")
        else:
            contents.append(f"IMAGE {number} - {name}: (not available)")
            print(f"Gemini upload {number}/{len(crop_order)}: SKIPPED {path.name} (crop not available)")

    if sent == 0:
        raise RuntimeError(f"No crops were produced in {deed_dir}")

    return contents, sent


# ============================================================
# PROMPT CACHE
# Only the prompt is cached. It is identical for every deed, so
# the cache is found again by name on the next run and reused.
# The crops are different every time and are never cached.
# ============================================================

def cache_key(model, prompt):
    digest = hashlib.sha1(prompt.encode("utf-8")).hexdigest()[:10]
    return f"deed-{model}-{digest}"


def get_or_create_cache(client, model, prompt, cache_hours=1.0):
    key = cache_key(model, prompt)
    ttl = f"{int(cache_hours * 3600)}s"

    try:
        for cache in client.caches.list():
            if getattr(cache, "display_name", None) == key:
                try:
                    client.caches.update(
                        name=cache.name,
                        config=types.UpdateCachedContentConfig(ttl=ttl),
                    )
                except Exception:
                    pass

                print(f"Cache reused: {cache.name}")
                return cache.name

    except Exception as e:
        print(f"Could not list caches: {str(e)[:150]}")

    try:
        count = client.models.count_tokens(model=model, contents=prompt)
        print(f"Prompt tokens: {count.total_tokens}")
    except Exception:
        pass

    try:
        cache = client.caches.create(
            model=model,
            config=types.CreateCachedContentConfig(
                system_instruction=prompt,
                ttl=ttl,
                display_name=key,
            ),
        )

        print(f"Cache created: {cache.name}")
        return cache.name

    except Exception as e:
        print(f"Cache not used ({str(e)[:200]})")
        print("Continuing without explicit cache.")
        return None


def delete_cache(client, cache_name):
    if not cache_name:
        return

    try:
        client.caches.delete(name=cache_name)
        print(f"Cache deleted: {cache_name}")

    except Exception as e:
        print(f"Cache deletion failed: {e}")


# ============================================================
# GEMINI REQUEST
# ============================================================

def build_config(prompt, cache_name, model, level):
    kwargs = {
        "max_output_tokens": MAX_OUTPUT_TOKENS[level],
        "thinking_config": types.ThinkingConfig(thinking_level=level),
    }

    # Gemini 4 models ignore or reject temperature, so it is left out for them.
    if not model.startswith("gemini-4-"):
        kwargs["temperature"] = 0

    if RESPONSE_MIME_TYPE:
        kwargs["response_mime_type"] = RESPONSE_MIME_TYPE

    if cache_name:
        kwargs["cached_content"] = cache_name
    else:
        kwargs["system_instruction"] = prompt

    return types.GenerateContentConfig(**kwargs)


def call_model(client, model, prompt, contents, cache_name=None):
    """Return (response, thinking level used)."""
    chain = thinking_chain(model)
    last_error = None

    for level in chain:
        config = build_config(prompt, cache_name, model, level)

        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                print(f"API attempt {attempt}/{MAX_ATTEMPTS} (thinking={level})")

                response = client.models.generate_content(
                    model=model,
                    contents=contents,
                    config=config,
                )

                return response, level

            except Exception as e:
                last_error = e
                message = str(e).lower()

                print(f"API attempt failed: {e}")

                # The cache expired or was deleted: retry once without it.
                if cache_name and "cachedcontent" in message.replace(" ", ""):
                    print("Cache unavailable, retrying without it.")
                    return call_model(client, model, prompt, contents, None)

                # This model rejected the thinking level: try the next one.
                if "thinking" in message:
                    print(f"{model} rejected thinking={level}")
                    break

                if attempt < MAX_ATTEMPTS:
                    time.sleep(RETRY_DELAY_SECONDS * attempt)
        else:
            raise RuntimeError(
                f"Gemini API failed after {MAX_ATTEMPTS} attempts: {last_error}"
            )

    raise RuntimeError(
        f"{model} rejected every thinking level {chain}. Not falling back to "
        f"default thinking (billed). Last error: {last_error}"
    )


# ============================================================
# REPLY -> THE JSON THE APP EXPECTS
#
# Gemini values-only JSON: [presentation date, registration date, page from,
#                           parties [[role, name, relation]],
#                           properties [[thana name, khata, khasra]]]
# Page To is calculated from Page From and the PDF page count.
#
# The parser also accepts the prior keyed JSON and tagged lines.
#
# or tagged lines:
# PF|<page no from>
# PD|<presentation date>
# RD|<registration date>
# E|<name>|<relation>
# C|<name>|<relation>
# P|<thana name>|<khata no>|<khasra no>
#
# The saved JSON keeps the structure extract.py and Returned.py read.
# A 3-value property row is read as [thana name, khata, khasra] and
# the Thana No slot is left empty (the app looks it up from the name).
# ============================================================

EMPTY_WORDS = {"null", "none", "n/a", "na", "nil", "-"}


def _clean(value):
    text = (value or "").strip().strip('"').strip()
    return "" if text.lower() in EMPTY_WORDS else text


def _property_from_dict(prop):
    return [
        _clean(str(prop.get("Thana Name", prop.get("Thana", "")))),
        _clean(str(prop.get("Thana No", ""))),
        _clean(str(prop.get("Khata No", prop.get("Khata", "")))),
        _clean(str(prop.get("Khasra No", prop.get("Khasra", "")))),
    ]


def parse_response(response_text, page_count=None):
    text = (response_text or "").strip()

    if not text:
        raise ValueError("Gemini returned an empty response")
    if page_count is not None and (not isinstance(page_count, int) or page_count < 1):
        raise ValueError(f"page_count must be a positive integer, got {page_count!r}")

    json_text = text
    if json_text.startswith("```"):
        json_text = re.sub(r"^```(?:json)?\s*", "", json_text, flags=re.IGNORECASE)
        json_text = re.sub(r"\s*```$", "", json_text)

    try:
        parsed = json.loads(json_text)
    except (json.JSONDecodeError, TypeError):
        parsed = None

    if isinstance(parsed, list) and len(parsed) == 1 and isinstance(parsed[0], dict):
        parsed = parsed[0]

    if (
        isinstance(parsed, list)
        and len(parsed) == 5
        and isinstance(parsed[0], str)
        and isinstance(parsed[1], str)
        and isinstance(parsed[2], str)
        and isinstance(parsed[3], list)
        and isinstance(parsed[4], list)
    ):
        parsed = {
            "Presentation Date": parsed[0],
            "Registration Date": parsed[1],
            "Page No. From": parsed[2],
            "Parties": parsed[3],
            "Properties": parsed[4],
        }

    if (
        isinstance(parsed, list)
        and len(parsed) == 4
        and isinstance(parsed[0], str)
        and isinstance(parsed[1], str)
        and isinstance(parsed[2], list)
        and isinstance(parsed[3], list)
    ):
        parsed = {
            "Presentation Date": parsed[0],
            "Registration Date": parsed[1],
            "Parties": parsed[2],
            "Properties": parsed[3],
        }

    if isinstance(parsed, dict):
        data = {
            "Presentation Date": _clean(parsed.get("Presentation Date", "")),
            "Registration Date": _clean(parsed.get("Registration Date", "")),
            "Page No. From": _clean(parsed.get("Page No. From", "")),
            "Page No. To": _clean(parsed.get("Page No. To", "")),
            "Parties": [],
            "Properties": [],
        }

        page_match = re.search(r"\d+", data["Page No. From"])
        data["Page No. From"] = page_match.group(0) if page_match else ""
        if page_count is not None and data["Page No. From"]:
            data["Page No. To"] = str(int(data["Page No. From"]) + page_count - 1)
        else:
            page_to_match = re.search(r"\d+", data["Page No. To"])
            data["Page No. To"] = page_to_match.group(0) if page_to_match else ""

        parties = parsed.get("Parties", [])
        if isinstance(parties, list):
            for party in parties:
                if isinstance(party, (list, tuple)):
                    values = list(party) + ["", "", ""]
                    role = _clean(str(values[0]))
                    name = _clean(str(values[1]))
                    relation = _clean(str(values[2]))
                elif isinstance(party, dict):
                    role = _clean(str(party.get("Role", party.get("Type", ""))))
                    name = _clean(str(party.get("Name", "")))
                    relation = _clean(str(party.get("Relation", "")))
                else:
                    continue

                if role or name or relation:
                    data["Parties"].append([role, name, relation])

        properties = parsed.get("Properties", [])
        if isinstance(properties, dict):
            properties = [properties]

        if isinstance(properties, list):
            for prop in properties:
                if isinstance(prop, (list, tuple)):
                    values = list(prop)
                    # App schema: [Thana Name, Thana No, Khata No, Khasra No]
                    if len(values) == 3:
                        values = [values[0], "", values[1], values[2]]
                    else:
                        values = (values + ["", "", "", ""])[:4]
                    data["Properties"].append([_clean(str(v)) for v in values])
                elif isinstance(prop, dict):
                    data["Properties"].append(_property_from_dict(prop))

        if any((
            data["Presentation Date"],
            data["Registration Date"],
            data["Page No. From"],
            data["Page No. To"],
            data["Parties"],
            data["Properties"],
        )):
            return data

    # Otherwise parse the compact tagged format.
    text = text.replace("```", "")

    data = {
        "Presentation Date": "",
        "Registration Date": "",
        "Page No. From": "",
        "Page No. To": "",
        "Parties": [],
        "Properties": [],
    }

    recognised = 0

    for raw_line in text.splitlines():
        line = raw_line.strip()

        if "|" not in line:
            continue

        tag, *values = [part.strip() for part in line.split("|")]
        tag = tag.upper()
        first = _clean(values[0]) if values else ""

        if tag == "PF":
            match = re.search(r"\d+", first)
            data["Page No. From"] = match.group(0) if match else ""

        elif tag == "PD":
            data["Presentation Date"] = first

        elif tag == "RD":
            data["Registration Date"] = first

        elif tag in ("E", "C"):
            values = (values + ["", ""])[:2]
            data["Parties"].append([
                "Executant" if tag == "E" else "Claimant",
                _clean(values[0]),
                _clean(values[1]),
            ])

        elif tag == "P":
            if data["Properties"]:
                print("WARNING: extra P line ignored (one property expected)")
                continue

            values = (values + ["", "", ""])[:3]
            data["Properties"].append([
                _clean(values[0]),
                "",
                _clean(values[1]),
                _clean(values[2]),
            ])

        else:
            continue

        recognised += 1

    if recognised == 0:
        raise ValueError(
            "Gemini response was neither valid extraction JSON nor recognised "
            f"tagged lines. Response starts with: {text[:300]!r}"
        )

    if page_count is not None and data["Page No. From"]:
        data["Page No. To"] = str(int(data["Page No. From"]) + page_count - 1)

    return data


# ============================================================
# TOKEN USAGE AND COST
# ============================================================

def get_usage(response):
    usage = getattr(response, "usage_metadata", None)

    def field(name):
        return (getattr(usage, name, 0) or 0) if usage is not None else 0

    input_tokens = field("prompt_token_count")
    cached_tokens = field("cached_content_token_count")
    output_tokens = field("candidates_token_count")
    thinking_tokens = field("thoughts_token_count")
    total_tokens = field("total_token_count")

    if total_tokens == 0:
        total_tokens = input_tokens + output_tokens + thinking_tokens

    return {
        "input_tokens": input_tokens,
        "cached_tokens": cached_tokens,
        "output_tokens": output_tokens,
        "thinking_tokens": thinking_tokens,
        "billable_output_tokens": output_tokens + thinking_tokens,
        "total_tokens": total_tokens,
    }


def calculate_cost(model, usage):
    prices = MODEL_PRICES.get(model)

    if prices is None:
        return None

    # Gemini 3.1 Pro has higher rates when the prompt exceeds 200K tokens.
    large_context = usage["input_tokens"] > 200_000
    input_rate = prices.get("input_over_200k", prices["input"]) if large_context else prices["input"]
    output_rate = prices.get("output_over_200k", prices["output"]) if large_context else prices["output"]
    cache_factor = MODEL_CACHE_READ_FACTORS.get(model, DEFAULT_CACHE_READ_FACTOR)

    fresh_input = max(0, usage["input_tokens"] - usage["cached_tokens"])

    input_usd = (
        fresh_input * input_rate
        + usage["cached_tokens"] * input_rate * cache_factor
    ) / 1_000_000

    output_usd = usage["billable_output_tokens"] * output_rate / 1_000_000

    total_usd = input_usd + output_usd

    return {
        "input_usd": input_usd,
        "output_usd": output_usd,
        "total_usd": total_usd,
        "total_inr": total_usd * USD_TO_INR,
    }


# ============================================================
# SAVE
# ============================================================

def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)

    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def append_usage_csv(output_dir, model, pdf_name, usage, cost, elapsed):
    usage_csv = output_dir / f"{model}_usage.csv"
    is_new = not usage_csv.exists() or usage_csv.stat().st_size == 0
    cost = cost or {}

    with open(usage_csv, "a", newline="", encoding="utf-8-sig" if is_new else "utf-8") as f:
        writer = csv.writer(f)

        if is_new:
            writer.writerow([
                "PDF", "Model", "Input Tokens", "Cached Tokens",
                "Output Tokens", "Thinking Tokens", "Total Tokens",
                "Final Cost USD", "Final Cost INR", "Time Seconds",
            ])

        writer.writerow([
            pdf_name, model,
            usage["input_tokens"], usage["cached_tokens"],
            usage["output_tokens"], usage["thinking_tokens"],
            usage["total_tokens"],
            cost.get("total_usd", ""), cost.get("total_inr", ""),
            round(elapsed, 2),
        ])

    return usage_csv


# ============================================================
# PROCESS ONE PDF
# ============================================================

def process_pdf(client, pdf_path, model, output_dir, cache_name):
    pdf_path = Path(pdf_path)

    print("\n" + "=" * 70)
    print(f"PDF   : {pdf_path.name}")
    print(f"MODEL : {model}")
    print("=" * 70)

    start_time = time.time()

    prompt = load_prompt()
    deed_dir, page_count = prepare_crops(pdf_path)
    contents, image_count = build_contents(deed_dir, model=model)

    print(f"Pages in PDF    : {page_count}")
    print(f"Images prepared : {image_count}")
    print(f"Gemini API call : model={model}, images={image_count}")

    response, level = call_model(
        client=client,
        model=model,
        prompt=prompt,
        contents=contents,
        cache_name=cache_name,
    )

    # The call is billed whether or not the reply parses, so log it first.
    usage = get_usage(response)
    cost = calculate_cost(model, usage)
    elapsed = time.time() - start_time

    append_usage_csv(output_dir, model, pdf_path.name, usage, cost, elapsed)

    if cost is None:
        RUN_TOTALS["unpriced"] += 1
    else:
        RUN_TOTALS["inr"] += cost["total_inr"]

    candidates = getattr(response, "candidates", None) or []
    finish = str(getattr(candidates[0], "finish_reason", "")) if candidates else ""
    if "MAX_TOKENS" in finish:
        print(f"WARNING: reply hit max_output_tokens ({MAX_OUTPUT_TOKENS[level]}); it is likely truncated")

    extracted_data = parse_response(response.text, page_count=page_count)

    deed_output_path = pdf_path.parent / f"{pdf_path.stem}_extracted.json"
    central_output_path = output_dir / model / f"{pdf_path.stem}.json"

    save_json(deed_output_path, extracted_data)
    save_json(central_output_path, extracted_data)

    print("\nEXTRACTED DATA:")
    print(json.dumps(extracted_data, indent=2, ensure_ascii=False))

    print("\nTOKEN USAGE")
    print("-" * 40)
    print(f"Thinking level  : {level}")
    print(f"Input tokens    : {usage['input_tokens']:,}")
    print(f"Cached tokens   : {usage['cached_tokens']:,}")
    print(f"Output tokens   : {usage['output_tokens']:,}")
    print(f"Thinking tokens : {usage['thinking_tokens']:,}")

    if cost:
        print(f"Cost USD        : {cost['total_usd']:.8f}")
        print(f"Cost INR        : {cost['total_inr']:.6f}")
    else:
        print("Pricing not configured for this model.")

    print(f"\nTime taken  : {elapsed:.2f} seconds")
    print(f"Saved deed  : {deed_output_path}")
    print(f"Saved output: {central_output_path}")


# ============================================================
# MAIN
# ============================================================

def main():
    parser = argparse.ArgumentParser(description="PDF deed extraction using Gemini")

    parser.add_argument("--input", default=str(DOWNLOADS_DIR),
                        help="PDF file or directory containing PDFs")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Gemini model ID")
    parser.add_argument("--dpi", type=int, default=None,
                        help="Ignored. Kept so existing callers don't break; "
                             "rendering uses RENDER_DPI in deed_crop_and_enhance.py")
    parser.add_argument(
        "--no-cache",
        action="store_true",
        default=not CACHE_PROMPT_ENABLED,
        help="Disable the prompt cache (default follows CACHE_PROMPT in .env)",
    )
    parser.add_argument("--cache-hours", type=float, default=CACHE_HOURS,
                        help="Cache lifetime. Extended on every run.")
    parser.add_argument("--delete-cache", action="store_true",
                        help="Delete the prompt cache after processing")

    args = parser.parse_args()

    if not API_KEY:
        raise RuntimeError("GEMINI_API_KEY missing from .env")

    input_path = Path(args.input)

    if not input_path.is_absolute():
        input_path = (Path.cwd() / input_path).resolve()

    if not input_path.exists():
        raise FileNotFoundError(f"Input path not found: {input_path}")

    if input_path.is_file() and input_path.suffix.lower() == ".pdf":
        pdfs = [input_path]
    elif input_path.is_dir():
        pdfs = sorted(
            p for p in input_path.rglob("*")
            if p.is_file() and p.suffix.lower() == ".pdf"
        )
    else:
        pdfs = []

    if not pdfs:
        print(f"No PDFs found in {input_path}")
        return

    client = genai.Client(api_key=API_KEY)

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    print(f"\nFound {len(pdfs)} PDF(s)")
    print(f"Model      : {args.model}")
    print(f"Thinking   : {' -> '.join(thinking_chain(args.model))}")
    print(f"Cache      : {'Disabled' if args.no_cache else 'Enabled'}")

    cache_name = None

    if not args.no_cache and not args.model.startswith("gemini-4-"):
        cache_name = get_or_create_cache(
            client, args.model, load_prompt(), args.cache_hours
        )
    elif args.model.startswith("gemini-4-"):
        print("Cache      : Implicit caching only (Google-managed)")

    failures = 0

    try:
        for pdf in pdfs:
            try:
                process_pdf(client, pdf, args.model, OUTPUT_DIR, cache_name)

            except Exception as e:
                failures += 1
                print(f"\nFAILED: {pdf.name}")
                print(f"Error: {e}")

    finally:
        if args.delete_cache:
            delete_cache(client, cache_name)

    print("\n" + "=" * 70)
    print("PROCESSING COMPLETED")
    print("=" * 70)
    print(f"Succeeded : {len(pdfs) - failures}")
    print(f"Failed    : {failures}")
    if RUN_TOTALS["unpriced"]:
        print(f"Total INR : INCOMPLETE ({RUN_TOTALS['unpriced']} call(s) had no configured pricing)")
    else:
        print(f"Total INR : {RUN_TOTALS['inr']:.6f}")

    # extract.py reads the exit code, so a failed deed must not exit 0.
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()