"""
checker.py
==========

Core Cyprus road tax renewal checking logic. This is the original
(non-proxy) batch-checker logic, refactored into an importable module so
it can be driven by the Flask web app in app.py.

This module has no knowledge of Flask, HTTP, or the browser UI - it just
knows how to read a list of REGNO:REFNO lines and check each one against
the official RTD website using Playwright.
"""

import re
import time
from dataclasses import dataclass
from typing import Optional, Callable

from playwright.sync_api import (
    sync_playwright,
    Page,
    BrowserContext,
    TimeoutError as PlaywrightTimeoutError,
)

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

RENEWAL_PERIOD = "Dec 2026"
HEADLESS = True
DELAY_SECONDS = 2
MAX_RETRIES = 2
TIMEOUT_MS = 30000

TARGET_URL = (
    "https://rtd.mcw.gov.cy/WebPhase1/RoadTaxLicenceRenewal/"
    "LicenceRenewalServlet?lang=en"
)

# --------------------------------------------------------------------------
# Data structures
# --------------------------------------------------------------------------


@dataclass
class CheckResult:
    input_line: str
    status: str
    fields: dict

    def to_dict(self) -> dict:
        return {
            "input_line": self.input_line,
            "status": self.status,
            "fields": self.fields,
        }


# --------------------------------------------------------------------------
# Input parsing
# --------------------------------------------------------------------------


def parse_input_line(raw_line: str) -> Optional[dict]:
    """
    Parses a single line of input in the form REGNO:REFNO.

    Returns a dict with 'reg_no' and 'ref_no' if the line is well formed,
    or None if the line is malformed (caller should treat this as
    BAD_FORMAT).
    """
    line = raw_line.strip()
    if not line:
        return None

    if ":" not in line:
        return None

    parts = line.split(":", 1)
    if len(parts) != 2:
        return None

    reg_no_raw, ref_no_raw = parts
    reg_no = reg_no_raw.strip().upper()
    ref_no = ref_no_raw.strip()

    if not reg_no:
        return None

    if not re.fullmatch(r"\d{3}", ref_no):
        return None

    return {"reg_no": reg_no, "ref_no": ref_no}


def read_input_lines(path: str) -> list:
    """Reads all non-empty, trimmed lines from the input file."""
    with open(path, "r", encoding="utf-8") as f:
        raw_lines = f.readlines()

    lines = []
    for raw in raw_lines:
        stripped = raw.strip()
        if stripped:
            lines.append(stripped)
    return lines


# --------------------------------------------------------------------------
# Output writing
# --------------------------------------------------------------------------


def write_result_block(output_path: str, result: CheckResult) -> None:
    """
    Appends a single formatted result block to the output file.
    Writes incrementally so partial progress isn't lost.
    """
    lines = ["-" * 30, f"Input: {result.input_line}", f"Status: {result.status}"]

    for key, value in result.fields.items():
        lines.append(f"{key}: {value}")

    lines.append("-" * 30)
    block = "\n".join(lines) + "\n"

    with open(output_path, "a", encoding="utf-8") as f:
        f.write(block)


def make_bad_format_result(input_line: str) -> CheckResult:
    return CheckResult(
        input_line=input_line,
        status="BAD_FORMAT",
        fields={
            "Message": "Expected format REGNO:REFNO where REFNO is exactly 3 digits"
        },
    )


def make_error_result(input_line: str, message: str) -> CheckResult:
    return CheckResult(
        input_line=input_line,
        status="ERROR",
        fields={"Message": message},
    )


def make_blocked_result(input_line: str, message: str) -> CheckResult:
    return CheckResult(
        input_line=input_line,
        status="CAPTCHA_OR_BLOCKED",
        fields={"Message": message},
    )


def make_invalid_result(input_line: str, message: str) -> CheckResult:
    return CheckResult(
        input_line=input_line,
        status="INVALID",
        fields={"Message": message},
    )


def make_valid_result(
    input_line: str, reg_no: str, ref_no: str, renewal_period: str, renewal_info: str
) -> CheckResult:
    return CheckResult(
        input_line=input_line,
        status="VALID",
        fields={
            "Vehicle registration number": reg_no,
            "Owners reference number": ref_no,
            "Selected renewal period": renewal_period,
            "Renewal info": renewal_info,
        },
    )


# --------------------------------------------------------------------------
# Page detection helpers
# --------------------------------------------------------------------------

BLOCKED_KEYWORDS = [
    "captcha",
    "challenge",
    "verify you are human",
    "unusual traffic",
    "access denied",
    "blocked",
    "cloudflare",
    "security check",
    "are you a robot",
    "please verify",
    "checking your browser",
]

INVALID_KEYWORDS = [
    "invalid vehicle",
    "invalid combination",
    "invalid vehicle/owners ref",
    "please try again",
]

VALID_KEYWORDS = [
    "already renewed",
    "licence for the vehicle above",
    "renewed until",
]


def detect_blocked(page_text: str, page_title: str) -> Optional[str]:
    """
    Returns a descriptive message if the page looks like a captcha/blocked
    page, otherwise None.
    """
    haystack = f"{page_title}\n{page_text}".lower()
    for keyword in BLOCKED_KEYWORDS:
        if keyword in haystack:
            return f"Detected blocking indicator: '{keyword}' (title: {page_title})"
    return None


def detect_invalid(page_text: str) -> Optional[str]:
    """
    Returns the exact-ish visible invalid message if the page clearly
    shows an invalid combination result, otherwise None.
    """
    lowered = page_text.lower()
    for keyword in INVALID_KEYWORDS:
        if keyword in lowered:
            for line in page_text.splitlines():
                if keyword in line.lower():
                    return line.strip()
            return "INVALID VEHICLE/OWNERS REF. NUMBER COMBINATION. PLEASE TRY AGAIN"
    return None


def detect_valid(page_text: str) -> Optional[str]:
    """
    Returns the renewal info line if the page clearly shows a valid
    successful result, otherwise None.
    """
    lowered = page_text.lower()
    for keyword in VALID_KEYWORDS:
        if keyword in lowered:
            for line in page_text.splitlines():
                if keyword in line.lower():
                    return line.strip()
            return "The licence for the vehicle above is already renewed."
    return None


# --------------------------------------------------------------------------
# Session / page management
# --------------------------------------------------------------------------


def open_fresh_page(context: BrowserContext) -> Page:
    """
    Opens a brand new page/tab in the given context and navigates to the
    target URL. Used both for the very first check and whenever we need
    to recover from an unstable/blocked state.
    """
    page = context.new_page()
    page.set_default_timeout(TIMEOUT_MS)
    page.goto(TARGET_URL, wait_until="domcontentloaded")
    return page


def reset_to_form(page: Page, context: BrowserContext) -> Page:
    """
    Attempts to reset the current page back to the main renewal form so
    that previous results do not leak into the next check.

    First tries a simple navigation back to the target URL. If that fails
    for any reason (page crashed, navigation error, stuck state), closes
    the page and opens a fresh one in the same context.
    """
    try:
        page.goto(TARGET_URL, wait_until="domcontentloaded")
        return page
    except Exception:
        try:
            page.close()
        except Exception:
            pass
        return open_fresh_page(context)


# --------------------------------------------------------------------------
# Form interaction
# --------------------------------------------------------------------------


def fill_and_submit_form(page: Page, reg_no: str, ref_no: str, renewal_period: str) -> None:
    """
    Fills in the registration number, owner reference number, and selects
    the renewal period, then submits the form.

    Uses robust selectors: placeholders/labels first, with fallback to
    generic input/select locators since the exact DOM structure of the
    government site may vary or change over time.
    """
    # --- Registration number field ---
    reg_input = None
    for locator_fn in (
        lambda: page.get_by_label(re.compile("registration", re.I)),
        lambda: page.get_by_placeholder(re.compile("reg", re.I)),
        lambda: page.locator("input[name*='reg' i]"),
        lambda: page.locator("input[id*='reg' i]"),
    ):
        try:
            candidate = locator_fn()
            if candidate.count() > 0:
                reg_input = candidate.first
                break
        except Exception:
            continue

    if reg_input is None:
        reg_input = page.locator("input[type='text']").first

    reg_input.click()
    reg_input.fill("")
    reg_input.type(reg_no, delay=20)

    # --- Owner reference number field ---
    ref_input = None
    for locator_fn in (
        lambda: page.get_by_label(re.compile("reference", re.I)),
        lambda: page.get_by_placeholder(re.compile("reference|last three|3 digits", re.I)),
        lambda: page.locator("input[name*='ref' i]"),
        lambda: page.locator("input[id*='ref' i]"),
    ):
        try:
            candidate = locator_fn()
            if candidate.count() > 0:
                ref_input = candidate.first
                break
        except Exception:
            continue

    if ref_input is None:
        text_inputs = page.locator("input[type='text']")
        if text_inputs.count() > 1:
            ref_input = text_inputs.nth(1)
        else:
            raise RuntimeError("Could not locate owner reference number field")

    ref_input.click()
    ref_input.fill("")
    ref_input.type(ref_no, delay=20)

    # --- Renewal period dropdown ---
    select_el = None
    for locator_fn in (
        lambda: page.get_by_label(re.compile("renewal period", re.I)),
        lambda: page.locator("select[name*='period' i]"),
        lambda: page.locator("select[id*='period' i]"),
        lambda: page.locator("select"),
    ):
        try:
            candidate = locator_fn()
            if candidate.count() > 0:
                select_el = candidate.first
                break
        except Exception:
            continue

    if select_el is None:
        raise RuntimeError("Could not locate renewal period dropdown")

    selected = False
    try:
        select_el.select_option(label=renewal_period)
        selected = True
    except Exception:
        pass

    if not selected:
        options = select_el.locator("option")
        option_count = options.count()
        for i in range(option_count):
            option_text = options.nth(i).inner_text().strip()
            if renewal_period.lower() in option_text.lower():
                value = options.nth(i).get_attribute("value")
                if value is not None:
                    select_el.select_option(value=value)
                else:
                    select_el.select_option(label=option_text)
                selected = True
                break

    if not selected:
        raise RuntimeError(f"Could not select renewal period option: {renewal_period}")

    # --- Submit ---
    submit_button = None
    for locator_fn in (
        lambda: page.get_by_role("button", name=re.compile("submit|search|check|renew", re.I)),
        lambda: page.get_by_role("button"),
        lambda: page.locator("input[type='submit']"),
        lambda: page.locator("button[type='submit']"),
    ):
        try:
            candidate = locator_fn()
            if candidate.count() > 0:
                submit_button = candidate.first
                break
        except Exception:
            continue

    if submit_button is None:
        raise RuntimeError("Could not locate submit button")

    # Click and wait for either a navigation or the DOM to settle, since
    # this form may submit via full page reload or via AJAX.
    try:
        with page.expect_navigation(wait_until="domcontentloaded", timeout=TIMEOUT_MS):
            submit_button.click()
    except PlaywrightTimeoutError:
        page.wait_for_load_state("networkidle", timeout=TIMEOUT_MS)


# --------------------------------------------------------------------------
# Core per-record processing
# --------------------------------------------------------------------------


def process_one_vehicle(
    page: Page,
    context: BrowserContext,
    input_line: str,
    reg_no: str,
    ref_no: str,
):
    """
    Processes a single vehicle check, with retries. Returns
    (CheckResult, page), since a broken page may need to be swapped out
    for a fresh one mid-way.
    """
    last_error_message = "Unknown error"

    for attempt in range(1, MAX_RETRIES + 2):  # initial try + retries
        try:
            fill_and_submit_form(page, reg_no, ref_no, RENEWAL_PERIOD)

            page_text = page.inner_text("body")
            page_title = page.title()

            blocked_message = detect_blocked(page_text, page_title)
            if blocked_message:
                result = make_blocked_result(input_line, blocked_message)
                page = reset_to_form(page, context)
                return result, page

            invalid_message = detect_invalid(page_text)
            if invalid_message:
                result = make_invalid_result(input_line, invalid_message)
                page = reset_to_form(page, context)
                return result, page

            valid_message = detect_valid(page_text)
            if valid_message:
                result = make_valid_result(
                    input_line, reg_no, ref_no, RENEWAL_PERIOD, valid_message
                )
                page = reset_to_form(page, context)
                return result, page

            # Neither clearly valid, invalid, nor blocked - don't guess.
            last_error_message = (
                "Page did not return a recognizable valid/invalid/blocked result"
            )

        except PlaywrightTimeoutError as e:
            last_error_message = f"Timeout: {e}"
        except Exception as e:
            last_error_message = f"{type(e).__name__}: {e}"

        # Recover for the next attempt so a stuck/partially-filled form
        # doesn't carry over.
        page = reset_to_form(page, context)

        if attempt <= MAX_RETRIES:
            time.sleep(DELAY_SECONDS)

    result = make_error_result(input_line, last_error_message)
    return result, page


# --------------------------------------------------------------------------
# Batch runner (importable entry point used by the Flask app)
# --------------------------------------------------------------------------


def run_batch(
    input_path: str,
    output_path: str,
    progress_callback: Optional[Callable[[CheckResult, int, int, dict], None]] = None,
) -> dict:
    """
    Runs the full batch check.

    - Reads lines from input_path.
    - Launches Playwright once and reuses one browser/context for the
      whole batch (only the page is reset between checks).
    - Writes each result to output_path incrementally.
    - Calls progress_callback(result, index, total, summary) after each
      line is processed, if provided, so a caller (e.g. the Flask app)
      can report live progress.

    Returns the final summary dict:
    {"total": int, "valid": int, "invalid": int, "bad_format": int,
     "blocked": int, "error": int}
    """
    lines = read_input_lines(input_path)

    # Start the output file fresh for this run.
    open(output_path, "w", encoding="utf-8").close()

    summary = {
        "total": 0,
        "valid": 0,
        "invalid": 0,
        "bad_format": 0,
        "blocked": 0,
        "error": 0,
    }

    total = len(lines)
    if total == 0:
        return summary

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=HEADLESS)
        context = browser.new_context()
        page = open_fresh_page(context)

        for index, raw_line in enumerate(lines, start=1):
            parsed = parse_input_line(raw_line)

            if parsed is None:
                result = make_bad_format_result(raw_line)
            else:
                try:
                    result, page = process_one_vehicle(
                        page, context, raw_line, parsed["reg_no"], parsed["ref_no"]
                    )
                except Exception as e:
                    # Safety net so one bad record never kills the batch.
                    result = make_error_result(raw_line, f"Unhandled exception: {e}")
                    try:
                        page = reset_to_form(page, context)
                    except Exception:
                        page = open_fresh_page(context)

            write_result_block(output_path, result)

            summary["total"] += 1
            status_key = result.status.lower()
            if status_key == "valid":
                summary["valid"] += 1
            elif status_key == "invalid":
                summary["invalid"] += 1
            elif status_key == "bad_format":
                summary["bad_format"] += 1
            elif status_key == "captcha_or_blocked":
                summary["blocked"] += 1
            elif status_key == "error":
                summary["error"] += 1

            if progress_callback:
                progress_callback(result, index, total, dict(summary))

            time.sleep(DELAY_SECONDS)

        context.close()
        browser.close()

    return summary
