# Deed Automation

This project reads a volume worklist, downloads deed PDFs from the Bihar
E-Nibandhan portal, extracts deed details with Gemini, fills the portal form,
and records the outcome so a run can be resumed. Portal submission can be
automatic or left for a person to review and submit.

## End-to-end flow

```text
worklist.xlsx
    -> read, validate, and sort volumes
    -> open Chrome, sign in, and find a portal volume
    -> select a deed from Pending / In-Progress
    -> download PDF and save portal metadata
    -> crop document images and send them to Gemini
    -> parse values-only response into the app's extracted JSON
    -> validate dates, parties, and property identifiers
    -> resolve Thana Name against THANA_NO.xlsx for this SRO
    -> save the resolved Thana Name and Thana No in the deed JSON
    -> calculate a non-overlapping page range from the PDF page count
    -> fill and verify Index, Party, and Property tabs
    -> stop for review, wait for manual submit, or submit automatically
    -> save deed/volume status and run logs
```

### 1. Worklist and volume selection

`main.py` starts the normal automation. `worklist.py` reads `worklist.xlsx`
(or `WORKLIST_FILE`) and looks for these columns:

| Required column | Purpose |
| --- | --- |
| `S. No.` | Worklist row identifier |
| `Registration Office` | SRO used to find the portal volume and scope Thana lookup |
| `Volume Year` | Volume year |
| `Volume No.` | Portal volume number |
| `Deed Count` | Worklist reference count |
| `Request Type` | Worklist request type |

`Book No.` is optional. The header may appear within the first three rows.
Invalid or incomplete rows stop worklist loading rather than being silently
skipped. Records are sorted by volume number and year and copied to
`returned_data/worklist.json`.

The browser is launched or attached through Chrome's remote-debugging
interface. The app signs in with the portal credentials, but CAPTCHA entry is
performed in the browser by a person. It opens each matching volume and checks
the configured deed lists, normally Pending (`P`) and In-Progress (`I`).

### 2. Download and per-deed files

For each deed, the app selects the deed number, fetches its portal metadata and
PDF, then creates a folder such as:

```text
downloads/deed_<deed-number>_<year>_vol<volume-id>/
    <volume-id>_<deed-number>_<year>.pdf
    meta.json
    details.json
    <volume-id>_<deed-number>_<year>_extracted.json
```

The folder name and exact values come from the portal response. `meta.json`
records identifiers and the original worklist row; `details.json` preserves the
portal details response. The extracted JSON is created during the extraction
step.

If a response is not a valid PDF, the raw stream is retained for diagnosis.
When the known PDF byte-encoding issue is detected, the downloader attempts to
repair it and preserves the unrepaired bytes if repair fails.

### 3. Gemini extraction and JSON contract

`extract.py` runs `data_process/data_processor.py` when the deed folder does not
already contain a usable extracted JSON file. The processor prepares focused,
enhanced document crops, sends them with `data_process/prompt.txt` to the
configured Gemini model, parses the answer, and saves:

- The deed JSON beside the PDF as `<pdf-name>_extracted.json`.
- A copy under `data_process/output/<model>/<pdf-name>.json`.
- Crop images under `data_process/crops/`.
- Token/cost usage in `data_process/output/<model>_usage.csv`.

Gemini is prompted to return a compact positional JSON array with **no field
names**:

```json
[
  "05-01-1988",
  "06-01-1988",
  [
    ["Executant", "Sisir Kumar Neogi", "Sushil Chandra Neogi"],
    ["Claimant", "Girja Devi", "Ram Singh"]
  ],
  [["Katihar", "342", "342, 36"]]
]
```

The top-level positions are Presentation Date, Registration Date, Parties, and
Properties. Party rows are `[role, name, relation name]`; property rows from
Gemini are `[Thana Name, Khata No, Khasra No]`. The parser reconstructs the
keyed JSON expected by the app and inserts the blank Thana No slot:

```json
{
  "Presentation Date": "05-01-1988",
  "Registration Date": "06-01-1988",
  "Page No. From": "",
  "Parties": [
    ["Executant", "Sisir Kumar Neogi", "Sushil Chandra Neogi"],
    ["Claimant", "Girja Devi", "Ram Singh"]
  ],
  "Properties": [["Katihar", "", "342", "342, 36"]]
}
```

The parser also accepts the prior keyed JSON and legacy tagged-line response.
Page No. From is not required in the values-only Gemini response; the
automation calculates the page range from the PDF and the ranges already
assigned in the volume.

Before filling, `extract.py` validates both dates (`DD-MM-YYYY`), party row
shape and roles, and required property fields. Missing or invalid values park
the deed for review rather than submitting incomplete data.

### 4. Thana lookup and saved correction

`Returned.py` reads the deed JSON and gets the Registration Office from the
deed metadata/details. `thana.py` uses that SRO to limit lookup in
`THANA_NO.xlsx`. It tries a normalized village-name match, then a whole-word
match in slash-delimited village-name segments, then fuzzy matching. If more
than one row matches the deterministic word rule, the first matching Excel row
is used. Fuzzy matching ranks candidates by the existing compact-text and
transliteration-normalized similarity score, using phonetic similarity to
break ties before Excel row order. It always selects the closest available
candidate. `THANA_FUZZY_MIN` and
`THANA_FUZZY_MARGIN` identify low-confidence or close-runner-up matches in a
review note; they do not prevent selecting the closest candidate.

After a successful lookup, the app updates the deed folder's extracted JSON
property row with the matched full village name and Thana No. The update is
written atomically. Lookup failures or fuzzy review notes are recorded so the
deed can be checked; they are not silently treated as a verified exact match.

### 5. Page assignment and form filling

The app reads the PDF page count. It uses a valid extracted starting-page hint
if available and the range does not overlap another deed in that volume;
otherwise it assigns the next range after the highest recorded range.
Page No. To is calculated as `Page No. From + PDF page count - 1`. If the
portal rejects the range as already assigned, the existing conflict handler
records the rejected range and tries the next available one.
The final assigned Page No. From and Page No. To, including any overlap shift,
are saved back only to the extracted JSON in that deed's `downloads` folder.

`fill.py` fills and verifies:

1. **Index** — Presentation Date, Registration Date, instrument type/subtype,
   and page range.
2. **Party** — Executant and Claimant rows.
3. **Property** — district, SRO, circle/village, Khata No., and Khasra No.

Comma-separated Khasra values in the extracted JSON are added as separate
portal property rows in the same order, repeating the associated Khata and
village details.

For an In-Progress deed, existing Party and Property rows are cleared before
refilling to avoid duplicates. Each fill/save step checks portal responses,
alerts, and resulting table rows.

### 6. Review, submission, and resume

Submission behavior is controlled by `AUTO_SUBMIT` and
`ALLOW_REVIEW_SUBMIT`:

- With `AUTO_SUBMIT=false`, the app fills and saves, then waits for a person to
  inspect and submit in the browser.
- With review notes and `ALLOW_REVIEW_SUBMIT=false`, the deed is not submitted
  and is marked `needs_review`.
- Automatic submission requires `AUTO_SUBMIT=true`; allowing submission despite
  review notes additionally requires `ALLOW_REVIEW_SUBMIT=true`.
- An automatic submit is considered confirmed only after a successful portal
  write, the success alert, and return to the Search Index page.

**Before the first run, inspect both flags in `.env`.** The checked-in
`.env.example` currently sets them to `true`; set them to `false` for a
supervised trial.

`downloads/state.json` stores per-deed and per-volume statuses, attempts, and
page ranges. The state is used to resume work and avoid repeating completed
deeds. `RETRY_NEEDS_REVIEW=true` allows previously reviewed volumes to be
retried; otherwise they are skipped by default.

Automatic submission is recorded as `submitted` only after the portal confirms
the write. In manual mode, the status is `filled_manual`, which does not prove
the portal accepted a submission. Check the portal lists before restarting a
manually handled deed to avoid duplicate work. Deeds that reach
`MAX_DEED_ATTEMPTS` are skipped. `returned_data/processing_report.csv` and
`returned_data/run_log.csv` provide human-readable status and run details.

When both Pending and In-Progress lists are confirmed empty, the volume is
marked completed. A partial list run does not mark the volume completed.

## Setup

### Requirements

- Windows 10/11.
- Python 3.10 or later (Python 3.11 recommended).
- Google Chrome.
- Authorized access to the portal and an authorized Gemini API key.
- Network access to the portal and Gemini API.

Create and activate a virtual environment from the repository root:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

If PowerShell blocks activation, use `.venv\Scripts\python.exe` in place of
`python`.

### Configure the portal and processor

Create the root application settings file:

```powershell
Copy-Item .env.example .env
notepad .env
```

Set `PORTAL_USERNAME` and `PORTAL_PASSWORD`. Check the run controls below before
starting the automation.

Create the processor settings file:

```powershell
Copy-Item data_process\.env.example data_process\.env
notepad data_process\.env
```

Set `GEMINI_API_KEY` and, optionally, `GEMINI_MODEL`. The root app and processor
load separate `.env` files. Standalone prompt-cache controls are command-line
options; the integrated runner uses the processor defaults. Never commit or
share either `.env` file.

Place the worklist at `worklist.xlsx` and the SRO-scoped village workbook at
`THANA_NO.xlsx`, or set their paths in the root `.env`. Check that the selected
worklist has the required columns and that the village workbook contains the
SRO Name, Circle Name, Thana No, and Village Name columns.

## Run the automation

From the repository root:

```powershell
python main.py
```

Chrome opens or attaches, and the operator completes CAPTCHA when prompted.
Start with a small `MAX_DEEDS` limit and manual submission until the extraction,
Thana matching, and portal form results have been reviewed.

### Download-only mode

To download a single volume's deeds without filling or submitting forms:

```powershell
python download_only.py `
  --office "Purnea Sadar" `
  --year 1989 `
  --volume 70 `
  --book 1 `
  --lists P,I `
  --max 0
```

Use `--lists P`, `--lists I`, or `--lists P,I`. `--max 0` means no download
limit. This mode tracks its downloads separately under `returned_data` and does
not use the main `downloads/state.json`; it writes
`returned_data/download_only_done.json` and
`returned_data/download_only_report.csv`.

### Run extraction on a PDF only

To run Gemini extraction without portal filling:

```powershell
python data_process\data_processor.py --input "C:\path\to\deed.pdf"
```

`--input` may be a PDF or a directory containing PDFs. The standalone
processor's default input is the repository's `downloads` directory. Usage and
cost depend on the configured Gemini project and model. Only upload documents
to an external API when authorized to do so.

## Configuration reference

Set options in the root `.env` unless noted. Defaults below describe the
application code; values explicitly set in `.env` take precedence.

| Setting | Default | Description |
| --- | --- | --- |
| `PORTAL_USERNAME`, `PORTAL_PASSWORD` | Required | Portal login credentials |
| `PORTAL_URL` | Bihar E-Nibandhan URL | Portal base URL |
| `CHROME_PATH` | Auto-detected | Chrome executable path |
| `DEBUG_PORT` | `9222` | Chrome remote-debugging port |
| `CHROME_PROFILE_DIR` | `chrome_profile` | Persistent Chrome profile |
| `WORKLIST_FILE` | `worklist.xlsx` | Excel worklist |
| `OUT_DIR` | `downloads` | Download folders and main `state.json` |
| `RETURNED_DIR` | `returned_data` | Worklist copy, logs, reports, lookup records |
| `THANA_FILE` | `THANA_NO.xlsx` | SRO / circle / Thana / village workbook |
| `THANA_SHEET` | Active worksheet | Optional worksheet name |
| `THANA_FUZZY_MIN` | `0.82` | Similarity below which the chosen match is noted as low-confidence |
| `THANA_FUZZY_MARGIN` | `0.05` | Lead below which the runner-up is noted as close |
| `AUTO_SUBMIT` | `false` | Submit automatically instead of waiting for manual action |
| `ALLOW_REVIEW_SUBMIT` | `false` | Permit auto-submit when review notes exist |
| `MAX_DEEDS` | `1` | Deed limit per run; `0` means unlimited |
| `MAX_VOLUMES` | `0` | Volume limit per run; `0` means unlimited |
| `ONLY_VOLUMES` | Empty | Optional comma-separated volume numbers |
| `LIST_ORDER` | `P,I` | Process Pending and In-Progress lists |
| `RETRY_NEEDS_REVIEW` | `false` | Whether to retry volumes marked for review |
| `MAX_DEED_ATTEMPTS` | `3` | Maximum attempts before a deed is skipped |
| `LEGACY_JSON_FALLBACK` | `true` | Copy an existing extraction JSON from legacy output folders |
| `PROCESSOR_ATTEMPTS` | `2` | Attempts to run the processor |
| `PROCESSOR_TIMEOUT_SECONDS` | `300` | Processor timeout |

The processor settings belong in `data_process/.env`: `GEMINI_API_KEY`,
`GEMINI_MODEL`, and the prompt file is `data_process/prompt.txt`. Standalone
cache controls are command-line options (`--no-cache`, `--cache-hours`, and
`--delete-cache`). See `data_process/.env.example` for the processor settings.

## Important files and outputs

| Path | Purpose |
| --- | --- |
| `main.py` | Normal download, extract, fill, and submit workflow |
| `download_only.py` | Download-only workflow |
| `worklist.xlsx` | Source list of volumes to process |
| `THANA_NO.xlsx` | SRO-scoped Thana/village lookup |
| `downloads/deed_*` | PDF, metadata, and extracted JSON for each deed |
| `downloads/state.json` | Main resumable deed, volume, and page-range state |
| `returned_data/worklist.json` | Normalized/sorted worklist snapshot |
| `returned_data/processing_report.csv` | State report for processed deeds and volumes |
| `returned_data/run_log.csv` | Timestamped activity log |
| `data_process/prompt.txt` | Gemini extraction instructions |
| `data_process/crops/` | Prepared document images |
| `data_process/output/` | Model JSON output and Gemini usage reports |

## Troubleshooting

- **Worklist error:** check the required headers, nonempty required cells, and
  selected workbook path.
- **Volume not found:** verify office, year, volume, and book values against
  both the worklist and the portal's list.
- **Extraction needs review:** open the deed folder's extracted JSON and check
  date format, party roles/names, Khata/Khasra, and Thana Name.
- **Thana not found:** verify the SRO in `meta.json`/`details.json` and confirm
  the name exists in the matching SRO rows of `THANA_NO.xlsx`. Adjust fuzzy
  thresholds only when appropriate; inspect every fuzzy match before
  permitting review submission.
- **Page conflict:** check the `pages` section of `downloads/state.json` and
  review the logged shifts. The runner records rejected ranges and retries with
  the next available range.
- **Portal session lost:** the runner attempts to sign in again and resume.
  Complete CAPTCHA in Chrome if prompted.
- **Submit unconfirmed:** do not blindly submit again. Check the portal Pending
  and In-Progress lists and the deed status in `downloads/state.json`.

Review all extracted legal-record data and the filled form before official
submission.
