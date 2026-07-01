#!/usr/bin/env python3
"""
Checks the Nevada DMV Dash Pass booking portal for open appointment slots
at the Carson City office and sends a push notification (via ntfy.sh) when
one appears. Meant to be run on a schedule (cron / Task Scheduler) on your
own machine -- see SETUP notes at the bottom of this file.

IMPORTANT: The site-specific selectors below (see SITE_SELECTORS) are
best-effort guesses at a typical WaitWell/Dash Pass DMV portal layout.
They were NOT verified against the live site (no network access to
dmv.nv.gov was available while writing this). Run once with HEADLESS=false
to watch it navigate, and fix whichever selector it stalls on -- see the
troubleshooting notes at the bottom.
"""

import json
import logging
import os
import re
import sys
from datetime import datetime
from pathlib import Path

import requests
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

# --------------------------------------------------------------------------
# CONFIG - edit these or set the matching environment variable
# --------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent

CONFIG = {
    # Create a free, private topic name at https://ntfy.sh (just make one up,
    # e.g. "carson-dmv-t0ry-8k2p") and install the ntfy app on your phone,
    # then subscribe to that same topic name.
    "ntfy_topic": os.environ.get("NTFY_TOPIC", "CHANGE_ME_carson_dmv_topic"),
    "start_url": "https://dmv.nv.gov/appointments.htm",
    "office_name": os.environ.get("DMV_OFFICE", "Carson City"),
    "service_type": os.environ.get("DMV_SERVICE_TYPE", "Vehicle Registration"),
    "headless": os.environ.get("HEADLESS", "true").strip().lower() != "false",
    "nav_timeout_ms": 20_000,
    "state_file": BASE_DIR / "seen_slots.json",
    "log_file": BASE_DIR / "dmv_monitor.log",
    "debug_screenshot": BASE_DIR / "last_failure.png",
}

# --------------------------------------------------------------------------
# SITE-SPECIFIC SELECTORS (the part most likely to need fixing)
# --------------------------------------------------------------------------
SITE_SELECTORS = {
    "make_appointment_link": re.compile(r"make an appointment|schedule", re.I),
    "available_day": "button:not([disabled]).calendar-day, td.available:not(.disabled)",
    "time_slot": "button.time-slot, .slot-available, [data-available='true']",
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(CONFIG["log_file"]),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("dmv_monitor")


def send_push(message: str, title: str = "Carson City DMV") -> None:
    topic = CONFIG["ntfy_topic"]
    if topic == "CHANGE_ME_carson_dmv_topic":
        log.warning("NTFY_TOPIC is not configured -- skipping push, message was: %s", message)
        return
    try:
        requests.post(
            f"https://ntfy.sh/{topic}",
            data=message.encode("utf-8"),
            headers={"Title": title, "Priority": "urgent", "Tags": "car,dmv"},
            timeout=10,
        )
        log.info("Push notification sent: %s", message)
    except requests.RequestException as exc:
        log.error("Failed to send push notification: %s", exc)


def load_seen_slots() -> set:
    if CONFIG["state_file"].exists():
        try:
            return set(json.loads(CONFIG["state_file"].read_text()))
        except (json.JSONDecodeError, OSError):
            return set()
    return set()


def save_seen_slots(slots: set) -> None:
    CONFIG["state_file"].write_text(json.dumps(sorted(slots)))


def find_available_slots(page) -> list[str]:
    """Navigate the booking flow and return a list of human-readable
    available slot descriptions (e.g. "Tue Jul 7, 9:15 AM"). Raises on
    unexpected page structure so the caller can distinguish "no slots"
    from "the site changed and this script is broken"."""

    page.goto(CONFIG["start_url"], timeout=CONFIG["nav_timeout_ms"])

    link = page.get_by_text(SITE_SELECTORS["make_appointment_link"]).first
    link.click(timeout=CONFIG["nav_timeout_ms"])

    page.get_by_text(re.compile(re.escape(CONFIG["service_type"]), re.I)).first.click(
        timeout=CONFIG["nav_timeout_ms"]
    )

    page.get_by_text(re.compile(re.escape(CONFIG["office_name"]), re.I)).first.click(
        timeout=CONFIG["nav_timeout_ms"]
    )

    page.wait_for_load_state("networkidle", timeout=CONFIG["nav_timeout_ms"])

    available_days = page.query_selector_all(SITE_SELECTORS["available_day"])
    if not available_days:
        return []

    slots = []
    for day in available_days:
        day_label = (day.get_attribute("aria-label") or day.inner_text() or "").strip()
        day.click(timeout=CONFIG["nav_timeout_ms"])
        page.wait_for_timeout(500)
        time_buttons = page.query_selector_all(SITE_SELECTORS["time_slot"])
        for btn in time_buttons:
            time_label = (btn.get_attribute("aria-label") or btn.inner_text() or "").strip()
            slots.append(f"{day_label} {time_label}".strip())

    return slots


def run_check() -> None:
    seen = load_seen_slots()

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=CONFIG["headless"])
        page = browser.new_page()
        try:
            current_slots = find_available_slots(page)
        except (PlaywrightTimeoutError, Exception) as exc:  # noqa: BLE001
            log.error("Monitor failed to navigate the DMV site: %s", exc)
            try:
                page.screenshot(path=str(CONFIG["debug_screenshot"]))
                log.info("Saved failure screenshot to %s", CONFIG["debug_screenshot"])
            except Exception:  # noqa: BLE001
                pass
            _maybe_alert_broken(str(exc))
            return
        finally:
            browser.close()

    current_set = set(current_slots)
    new_slots = current_set - seen

    if new_slots:
        log.info("Found %d new slot(s): %s", len(new_slots), sorted(new_slots))
        preview = ", ".join(sorted(new_slots)[:3])
        send_push(
            f"{len(new_slots)} new Carson City DMV slot(s) open: {preview}. "
            f"Book now at dmv.nv.gov before it's gone."
        )
    else:
        log.info("Checked OK. %d slot(s) available, none new.", len(current_set))

    save_seen_slots(current_set)


def _maybe_alert_broken(error_text: str) -> None:
    """Send at most one 'the script is broken' alert per day so a site
    layout change doesn't get lost in silent failures, without spamming
    on every 5-minute cron run."""
    marker = CONFIG["state_file"].with_suffix(".broken_alert")
    today = datetime.now().date().isoformat()
    if marker.exists() and marker.read_text().strip() == today:
        return
    send_push(
        f"DMV monitor script hit an error and couldn't check appointments: {error_text[:150]}",
        title="DMV monitor needs attention",
    )
    marker.write_text(today)


if __name__ == "__main__":
    run_check()
