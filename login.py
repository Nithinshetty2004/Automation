import os
import re
import time
from pathlib import Path

import cv2
import numpy as np

from config import (
    LOGIN_ATTEMPTS,
    LOGIN_URL,
    LOGIN_WAIT_SECONDS,
    PASSWORD,
    USERNAME,
)
from util import log


CAPTCHA_DIR = Path(__file__).resolve().parent / "captcha"

AUTO_CAPTCHA = os.getenv("AUTO_CAPTCHA", "false").strip().lower() in ("1", "true", "yes")

LOGIN_BUTTON_SELECTOR = os.getenv("LOGIN_BUTTON_SELECTOR") or "#btn"

CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
MIN_GAP = 2        # empty-column runs narrower than this are bridged
COL_INK = 2        # columns with <= this many ink pixels count as empty
MIN_W = 6          # segments narrower than this are dropped as noise
EXPECTED_N = 5     # force this many segments via valley splitting; None to disable
OCR_TRIES = 3

_dd = None


def _get_ocr():
    global _dd
    if _dd is None:
        import ddddocr
        _dd = ddddocr.DdddOcr(show_ad=False)
    return _dd


def enhance_image(image_path):
    """Grayscale, CLAHE, 4x upscale. Saves <name>_enhanced.png and returns its path."""
    image_path = str(image_path)
    image = cv2.imread(image_path)

    if image is None:
        log(f"Cannot read image for enhancement: {image_path}")
        return None

    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)

    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(4, 4))
    enhanced = clahe.apply(gray)

    enlarged = cv2.resize(
        enhanced,
        None,
        fx=4,
        fy=4,
        interpolation=cv2.INTER_CUBIC,
    )

    output_path = os.path.splitext(image_path)[0] + "_enhanced.png"
    cv2.imwrite(output_path, enlarged)

    log(f"Enhanced CAPTCHA saved: {output_path}")

    return Path(output_path)


def _split_valley(seg, counts):
    x0, x1 = seg
    w = x1 - x0 + 1
    lo, hi = x0 + int(w * 0.25), x1 - int(w * 0.25)
    if hi <= lo:
        return None
    m = lo + int(np.argmin(counts[lo:hi + 1]))
    return [x0, m - 1], [m + 1, x1]

def _merge_to_n(merged, n):
    while len(merged) > n:
        widths = [merged[i + 1][1] - merged[i][0] for i in range(len(merged) - 1)]
        i = min(range(len(widths)), key=widths.__getitem__)
        merged[i:i + 2] = [[merged[i][0], merged[i + 1][1]]]
    return merged

def _segment(path):
    g = cv2.imread(str(path), cv2.IMREAD_GRAYSCALE)
    _, ink = cv2.threshold(g, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    counts = (ink > 0).sum(axis=0)
    has_ink = counts > COL_INK

    runs, start = [], None
    for x, v in enumerate(has_ink):
        if v and start is None:
            start = x
        elif not v and start is not None:
            runs.append([start, x - 1])
            start = None
    if start is not None:
        runs.append([start, len(has_ink) - 1])

    merged = []
    for r in runs:
        if merged and r[0] - merged[-1][1] - 1 < MIN_GAP:
            merged[-1][1] = r[1]
        else:
            merged.append(r)
    merged = [r for r in merged if r[1] - r[0] + 1 >= MIN_W]

    if EXPECTED_N:
        while merged and len(merged) < EXPECTED_N:
            i = max(range(len(merged)), key=lambda k: merged[k][1] - merged[k][0])
            parts = _split_valley(merged[i], counts)
            if not parts:
                break
            merged = _merge_to_n(merged, EXPECTED_N)

    crops = []
    for x0, x1 in merged:
        c = ink[:, x0:x1 + 1]
        ys = np.where((c > 0).sum(axis=1) > 1)[0]
        if len(ys) == 0:
            continue
        crops.append(c[ys[0]:ys[-1] + 1])
    return crops


def _prep(c, h=96):
    s = h / c.shape[0]
    c = cv2.resize(c, None, fx=s, fy=s, interpolation=cv2.INTER_CUBIC)
    c = cv2.dilate(c, np.ones((3, 3), np.uint8))
    c = cv2.copyMakeBorder(c, 30, 30, 30, 30, cv2.BORDER_CONSTANT, value=0)
    return 255 - c


def solve_captcha(image_path):
    try:
        log("OCR: loading model")
        dd = _get_ocr()
        log("OCR: model ready, segmenting")
        crops = _segment(image_path)
        log(f"OCR: {len(crops)} segments")

        result = ""
        for i, crop in enumerate(crops):
            img = _prep(crop)
            d = dd.classification(cv2.imencode(".png", img)[1].tobytes()).upper()
            d = re.sub(r"[^A-Z0-9]", "", d)
            log(f"OCR: segment {i} -> {d or '?'}")
            result += d[:1] if d and d[0] in CHARS else "?"

        return result
    except Exception as exc:
        log(f"CAPTCHA OCR failed: {exc}")
        return ""


def _token(page):
    """Return the login token from sessionStorage."""
    try:
        return page.evaluate("sessionStorage.getItem('token')")
    except Exception:
        return None


def _wait_for_login(page):
    """
    Wait for login success.

    Returns:
        True  - login successful
        False - login page returned to blank state
    """
    deadline = time.time() + LOGIN_WAIT_SECONDS

    while time.time() < deadline:
        if _token(page):
            return True

        try:
            current_url = page.url.lower()

            if "users/login" not in current_url:
                return True

            username_value = page.locator("#user_name").input_value()

            if not username_value.strip():
                return False

        except Exception:
            pass

        page.wait_for_timeout(500)

    return bool(_token(page))


def _delete_captcha_screenshot(image_path):
    """Remove the temporary CAPTCHA screenshot."""
    try:
        if image_path and image_path.exists():
            image_path.unlink()
    except Exception as exc:
        log(f"Could not delete CAPTCHA screenshot: {exc}")


def _capture_captcha(page, attempt):
    """Capture the CAPTCHA image, enhance it, and return the enhanced path."""
    CAPTCHA_DIR.mkdir(parents=True, exist_ok=True)

    captcha_image = page.locator("#captchagenerate")
    captcha_image.wait_for(state="visible", timeout=10000)

    page.wait_for_function(
        """() => {
            const img = document.querySelector("#captchagenerate");
            return img && img.complete && img.naturalWidth > 0;
        }""",
        timeout=10000,
    )

    raw_path = CAPTCHA_DIR / f"captcha_attempt_{attempt}.png"

    captcha_image.screenshot(path=str(raw_path))

    log(f"CAPTCHA screenshot saved: {raw_path}")

    enhanced_path = enhance_image(raw_path)

    if enhanced_path is None:
        return raw_path

    _delete_captcha_screenshot(raw_path)

    return enhanced_path


def _refresh_captcha(page):
    """
    Click the reload icon next to the CAPTCHA.

    Wait until the CAPTCHA image source changes.
    Does not reload the page.
    """
    captcha_image = page.locator("#captchagenerate")

    refresh_button = page.locator(
        'img[alt="reset"][onclick="generatecaptcha();"]'
    )

    refresh_button.wait_for(state="visible", timeout=10000)

    old_src = captcha_image.get_attribute("src")

    refresh_button.click()

    page.wait_for_function(
        """oldSrc => {
            const img = document.querySelector("#captchagenerate");
            return img && img.getAttribute("src") !== oldSrc;
        }""",
        arg=old_src,
        timeout=10000,
    )

    page.wait_for_timeout(500)

    log("CAPTCHA refreshed successfully.")


def _fill_credentials(page):
    page.locator("#user_name").fill(USERNAME)
    page.locator("#password").fill(PASSWORD)

    # Trigger blur if the portal validates on focus change.
    page.locator("#password").press("Tab")

    page.wait_for_timeout(1000)

def _valid_guess(guess):
    return len(guess) == 5 and "?" not in guess


def _read_captcha(page, attempt):
    """
    Capture + OCR. In auto mode, refresh the CAPTCHA and retry until the guess
    is valid or OCR_TRIES is used up. Returns (image_path, guess).
    """
    image_path, guess = None, ""

    for n in range(1, OCR_TRIES + 1):
        if n > 1:
            _delete_captcha_screenshot(image_path)
            log(f"Bad OCR guess '{guess}', refreshing CAPTCHA ({n}/{OCR_TRIES})")
            _refresh_captcha(page)

        image_path = _capture_captcha(page, f"{attempt}_{n}")
        guess = solve_captcha(image_path)
        log(f"OCR guess ({n}/{OCR_TRIES}): {guess or '(none)'}")

        if not AUTO_CAPTCHA or _valid_guess(guess):
            break

    return image_path, guess

def login(page, force=False):
    """
    Login using CAPTCHA.

    AUTO_CAPTCHA=false: OCR guess is printed, user types CAPTCHA and clicks LOGIN.
    AUTO_CAPTCHA=true:  OCR guess is autofilled and LOGIN is clicked automatically.

    On retry, refreshes CAPTCHA using the reload icon
    instead of reloading the complete page.
    """

    if not force and _token(page):
        log("Already logged in. Skipping login.")
        return True

    CAPTCHA_DIR.mkdir(parents=True, exist_ok=True)

    for attempt in range(1, LOGIN_ATTEMPTS + 1):
        image_path = None

        try:
            log(f"Login attempt {attempt}/{LOGIN_ATTEMPTS}")

            # Open login page only for the first attempt.
            if attempt == 1:
                page.goto(
                    LOGIN_URL,
                    wait_until="domcontentloaded",
                )

                # Clear existing session token.
                page.evaluate(
                    """() => {
                        sessionStorage.removeItem("token");
                    }"""
                )

                page.locator("#user_name").wait_for(
                    state="visible",
                    timeout=15000,
                )

                _fill_credentials(page)

            else:
                # Retry: refresh only the CAPTCHA image.
                _refresh_captcha(page)

                # Clear previous CAPTCHA input.
                page.locator("#txtCaptcha").fill("")

                # Portal may clear the form after a failed attempt.
                if not page.locator("#user_name").input_value().strip():
                    _fill_credentials(page)

            # Capture + enhance current CAPTCHA image.
            image_path, guess = _read_captcha(page, attempt)


            page.locator("#txtCaptcha").wait_for(
                state="visible",
                timeout=10000,
            )

            page.locator("#txtCaptcha").click()

            auto_ok = AUTO_CAPTCHA and _valid_guess(guess)
            

            print()
            print("=" * 55)
            print(f"LOGIN ATTEMPT {attempt}/{LOGIN_ATTEMPTS}")
            print("=" * 55)
            print(f"OCR guess: {guess or '(none)'}")
            if auto_ok:
                print("CAPTCHA autofilled. Clicking LOGIN automatically.")
            else:
                print("Enter the CAPTCHA displayed in the browser.")
                print("Then click the LOGIN button in the browser.")
            print("=" * 55)

            if auto_ok:
                page.locator("#txtCaptcha").fill(guess)
                log("CAPTCHA autofilled.")

                page.locator(LOGIN_BUTTON_SELECTOR).first.click(timeout=5000)
                log("LOGIN button clicked.")

            # Wait for login to complete (auto or manual).
            if _wait_for_login(page):
                log("Login successful.")
                return True

            log("Login was not successful.")

        except Exception as exc:
            log(f"Login attempt failed: {exc}")

        finally:
            # Delete this attempt's enhanced screenshot.
            _delete_captcha_screenshot(image_path)

        if attempt < LOGIN_ATTEMPTS:
            log("Preparing next attempt using CAPTCHA refresh...")
            page.wait_for_timeout(1000)

    log("All login attempts failed.")
    return False