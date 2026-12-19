import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

try:
    from zoneinfo import ZoneInfo

    MOUNTAIN_TZ = ZoneInfo("America/Denver")
except Exception:  # no tzdata on the runner; groomed alerts are a winter feature
    MOUNTAIN_TZ = timezone(timedelta(hours=-7), "MST")

import requests
from bs4 import BeautifulSoup

URL = "https://www.snowbasin.com/the-mountain/mountain-report/"
STATE_FILE = os.environ.get("STATE_FILE", "snowbasin_state.json")
BOT_CONFIG_FILE = os.environ.get("BOT_CONFIG_FILE", "bot_config.json")

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

# The external pinger calls this workflow every minute (the finest cadence we support);
# the actual "is it time for a real check yet" decision happens here, driven by
# bot_config.json's interval_minutes, which anyone in the chat can change by texting
# the bot. This keeps the pinger dumb and fixed while frequency stays user-adjustable.
DEFAULT_INTERVAL_MINUTES = 5
MIN_INTERVAL_MINUTES = 1
TWICE_DAILY_MINUTES = 12 * 60
MAX_INTERVAL_MINUTES = 24 * 60  # "daily", the loosest setting we support

# Make it look more like a browser (sometimes helps with anti-bot / alternate markup)
USER_AGENT = os.environ.get(
    "USER_AGENT",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)
DEBUG = os.environ.get("DEBUG", "0") == "1"

# The mountain report renders each lift/trail/gate as its own little card whose text,
# once flattened, comes out as a run of separate lines: Name, then zero or more "extra"
# lines (hours, lift type, a note like "Downhill biking only"), then a status line that
# is one of the tokens below (nothing else on the page matches these exactly), then
# sometimes a trailing "Suitable for ..." descriptor. The column layout has changed
# between the summer and winter versions of the report (and may change again), but this
# Name -> ... -> Status pattern is what both versions share, so we key off of it instead
# of assuming a fixed number/order of columns.
STATUS_TOKENS = {
    "Lift Open": "lifts",
    "Lift Closed": "lifts",
    "Lift On Hold": "lifts",
    "Lift Scheduled": "lifts",
    "Lift Delayed": "lifts",
    "Trail Open": "trails",
    "Trail Closed": "trails",
    "Trail Expected": "trails",
    "Trail Delayed": "trails",
    # Winter access gates have historically been rendered with the same markup as
    # trails ("Trail Open"/"Trail Closed"); these "Gate ..." variants are kept as a
    # fallback in case that changes.
    "Gate Open": "gates",
    "Gate Closed": "gates",
    "Gate On Hold": "gates",
    "Gate Scheduled": "gates",
    "Gate Delayed": "gates",
}

# Column-header labels that show up as their own line in the flattened text; never
# treat these as a lift/trail/gate name.
HEADER_LABELS = {
    "Lift Name", "Trail Name", "Gate Name", "Status", "Hours", "Lift Type", "Gate Type",
}

GATE_NAME_REGEX = re.compile(r".*\bGate$", re.IGNORECASE)
GATE_SPECIAL_NAMES = {"The Wallow"}  # historically shows up in the Access Gates list

# The lift table has a trailing "Hours" column (e.g. "9:00 AM – 4:00 PM") that renders
# *after* the Status cell, so it lands in the buffer for the *next* item's name unless
# skipped. It has no fixed prefix like "Suitable for", so match it by shape instead.
HOUR_RANGE_REGEX = re.compile(
    r"^\d{1,2}(:\d{2})?\s*[AaPp]\.?[Mm]\.?\s*[-–]\s*\d{1,2}(:\d{2})?\s*[AaPp]\.?[Mm]\.?$"
)


def normalize_text(s: str) -> str:
    # Drop icon-font glyphs (private-use area, e.g. the groomed "G" U+E911 and
    # difficulty markers) so lines read as plain words: "Groomed", "Trail Open".
    s = re.sub(r"[\ue000-\uf8ff]", " ", s)
    # Normalize non-breaking spaces and a couple other common "special spaces"
    s = s.replace("\xa0", " ").replace("\u2009", " ").replace("\u202f", " ")
    # Collapse whitespace
    s = re.sub(r"\s+", " ", s).strip()
    return s


def fetch_lines() -> Tuple[List[str], str]:
    r = requests.get(
        URL,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
        timeout=25,
    )
    r.raise_for_status()

    soup = BeautifulSoup(r.text, "html.parser")
    raw_html = r.text
    text = soup.get_text("\n")
    text = text.replace("\xa0", " ")  # important: normalize before splitting/regex
    lines = [normalize_text(ln) for ln in text.splitlines()]
    return [ln for ln in lines if ln], raw_html


def print_diagnostics(lines: List[str], raw_html: str) -> None:
    # Printed only when parsing comes back empty, so the next time the site changes the
    # Actions log shows exactly what the runner received instead of just "0 parsed".
    soup = BeautifulSoup(raw_html, "html.parser")
    title = soup.title.get_text(strip=True) if soup.title else "(no <title>)"
    print("---- parse diagnostics ----")
    print(f"HTML length: {len(raw_html)}  text lines: {len(lines)}  title: {title!r}")
    for marker in ["Toggle accordion", "Lift Open", "Lift Closed", "Trail Open", "Trail Closed",
                   "Needles Gondola", "Littlecat", "cf-challenge", "Just a moment", "captcha"]:
        print(f"  {marker!r}: text={sum(marker in ln for ln in lines)} html={raw_html.count(marker)}")
    for i, ln in enumerate(lines):
        if ln in ("Lifts", "Trails") or "Needles Gondola" in ln or "Toggle" in ln:
            print(f"  context around line {i}:")
            for j in range(max(0, i - 4), min(len(lines), i + 12)):
                print(f"    {j}: {ln if j == i else lines[j]!r}"[:200])
            break
    idx = raw_html.find("Needles Gondola")
    if idx != -1:
        print("  raw HTML around 'Needles Gondola':")
        print(raw_html[max(0, idx - 1500): idx + 1500])
    print("---------------------------")


def is_gate_row(group: str, name: str) -> bool:
    if GATE_NAME_REGEX.match(name):
        return True
    if name in GATE_SPECIAL_NAMES:
        return True
    if "gate" in group.lower():
        return True
    return False


# Per-trail attribute lines that render AFTER the status line (3rd/4th cell of
# the trail row). They describe the trail above them; they are never a name.
# Before this was handled, "Groomed" became the next trail's name, which both
# created bogus "{group} :: Groomed" state entries and hid every trail that
# followed a groomed one from open alerts.
ATTRIBUTE_LINES = {"Groomed", "Snowmaking in Effect"}


def parse_report(lines: List[str]) -> Tuple[Dict[str, str], Dict[str, str], Dict[str, str], List[str]]:
    """
    Walks the flattened page text and pulls out (lifts, trails, gates) dicts of
    "{group} :: {name}" -> status, plus the sorted list of groomed trail keys.

    Each accordion section on the page is preceded by a "Toggle accordion" line whose
    header (the group name, e.g. "Lifts", "Trails", "Bike Park", "Access Gates") is the
    line immediately before it. Within a section, entries appear as a run of lines
    ending in one of STATUS_TOKENS; the first line of that run is the item's name.
    """
    lifts: Dict[str, str] = {}
    trails: Dict[str, str] = {}
    gates: Dict[str, str] = {}
    groomed: List[str] = []

    group: Optional[str] = None
    prev_line = ""
    buffer: List[str] = []
    last_trail_key: Optional[str] = None  # trail whose status line we just read

    for ln in lines:
        if ln == "Toggle accordion":
            group = prev_line
            buffer = []
            last_trail_key = None
            prev_line = ln
            continue

        prev_line = ln

        if group is None:
            continue

        if ln in HEADER_LABELS:
            continue

        if ln.startswith("Suitable for"):
            continue

        if HOUR_RANGE_REGEX.match(ln):
            continue

        if ln in ATTRIBUTE_LINES:
            # Only attach when it directly follows a trail status line. The
            # Trail Key legend also contains a bare "Groomed" line, but there
            # last_trail_key is None (reset at the accordion header).
            if ln == "Groomed" and last_trail_key and last_trail_key not in groomed:
                groomed.append(last_trail_key)
            continue

        token_kind = STATUS_TOKENS.get(ln)
        if token_kind is None:
            buffer.append(ln)
            continue

        if not buffer:
            # A status line with no preceding name; nothing sensible to record.
            continue

        name = buffer[0]
        buffer = []
        key = f"{group} :: {name}"

        if token_kind == "gates" or is_gate_row(group, name):
            gates[key] = ln
            last_trail_key = None
        elif token_kind == "lifts":
            lifts[key] = ln
            last_trail_key = None
        else:
            trails[key] = ln
            last_trail_key = key

    return lifts, trails, gates, sorted(groomed)


def load_state() -> Dict:
    if not os.path.exists(STATE_FILE):
        return {"lifts": {}, "trails": {}, "gates": {}, "groomed": None}
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        state = json.load(f)
    state.setdefault("lifts", {})
    state.setdefault("trails", {})
    state.setdefault("gates", {})
    # No "groomed" key = state written by the pre-groomed parser. Keep it None
    # (not []) so main() can run one silent migration pass: the fixed parser
    # suddenly sees ~14 already-open trails the old one hid, and without this
    # they would all fire as false "newly open" alerts.
    state.setdefault("groomed", None)
    return state


def save_state(state: Dict) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True)


def configured_chat_ids() -> List[str]:
    # TELEGRAM_CHAT_ID may be a single chat/group ID or a comma-separated list of them,
    # so this one bot can notify a group chat and/or several individual chats.
    return [c.strip() for c in TELEGRAM_CHAT_ID.split(",") if c.strip()]


def telegram_notify(text: str, chat_ids: Optional[List[str]] = None) -> None:
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("Missing TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID; skipping notification.")
        print(text)
        return

    errors = []
    for chat_id in chat_ids if chat_ids is not None else configured_chat_ids():
        resp = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            timeout=20,
            data={
                "chat_id": chat_id,
                "text": text,
                "disable_web_page_preview": "true",
            },
        )
        try:
            resp.raise_for_status()
        except requests.HTTPError as e:
            errors.append(f"{chat_id}: {e}")

    if errors:
        raise RuntimeError("Telegram send failed for: " + "; ".join(errors))


def load_bot_config() -> Dict:
    cfg = {"interval_minutes": DEFAULT_INTERVAL_MINUTES, "last_checked": None, "last_update_id": 0}
    if os.path.exists(BOT_CONFIG_FILE):
        with open(BOT_CONFIG_FILE, "r", encoding="utf-8") as f:
            cfg.update(json.load(f))
    return cfg


def save_bot_config(cfg: Dict) -> None:
    with open(BOT_CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, sort_keys=True)


def telegram_get_updates(offset: int) -> List[Dict]:
    if not TELEGRAM_BOT_TOKEN:
        return []
    resp = requests.get(
        f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates",
        params={"offset": offset, "timeout": 0},
        timeout=20,
    )
    resp.raise_for_status()
    return resp.json().get("result", [])


FREQ_COMMAND_REGEX = re.compile(r"^/freq(?:uency)?(?:@\w+)?\s*(.*)$", re.IGNORECASE)
TWICE_DAILY_REGEX = re.compile(r"twice\s*(a\s*)?day|twice\s*daily", re.IGNORECASE)
DAILY_REGEX = re.compile(r"\bdaily\b|\bonce\s*(a\s*)?day\b", re.IGNORECASE)


def parse_frequency_minutes(text: str) -> Optional[int]:
    """Returns a clamped interval in minutes, or None if `text` doesn't ask for one."""
    t = text.strip()
    m = FREQ_COMMAND_REGEX.match(t)
    arg = m.group(1).strip() if m else t
    if not arg:
        return None
    # Check "twice daily" before plain "daily" since the latter matches the former's text too.
    if TWICE_DAILY_REGEX.search(arg):
        return TWICE_DAILY_MINUTES
    if DAILY_REGEX.search(arg):
        return MAX_INTERVAL_MINUTES
    if re.search(r"\bevery\s*minute\b", arg, re.IGNORECASE):
        return MIN_INTERVAL_MINUTES
    num_m = re.search(r"\d+", arg)
    if num_m:
        return max(MIN_INTERVAL_MINUTES, min(MAX_INTERVAL_MINUTES, int(num_m.group())))
    return None


def process_telegram_commands(cfg: Dict) -> Dict:
    """
    Polls Telegram for new messages since the last processed update, honors any
    /freq commands from chats we're configured to notify, and replies. Always
    advances last_update_id so we never reprocess the same message twice, even
    for messages we ignore (wrong chat, unrecognized text).
    """
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return cfg

    allowed = set(configured_chat_ids())

    try:
        updates = telegram_get_updates(cfg.get("last_update_id", 0) + 1)
    except requests.RequestException as e:
        print(f"Telegram getUpdates failed, skipping command check this run: {e}")
        return cfg

    for update in updates:
        cfg["last_update_id"] = update["update_id"]

        message = update.get("message") or update.get("edited_message")
        if not message or "text" not in message:
            continue

        chat_id = str(message["chat"]["id"])
        if chat_id not in allowed:
            continue

        text = message["text"]
        lowered = text.lower()
        if not FREQ_COMMAND_REGEX.match(text) and not any(w in lowered for w in ("twice", "daily", "every")):
            continue

        m = FREQ_COMMAND_REGEX.match(text)
        arg = (m.group(1).strip() if m else text.strip())

        if m and not arg:
            telegram_notify(f"Checking every {cfg['interval_minutes']} min.", chat_ids=[chat_id])
            continue

        minutes = parse_frequency_minutes(arg)
        if minutes is None:
            telegram_notify(
                f"Didn't catch that. Send /freq <1-{MAX_INTERVAL_MINUTES}> (minutes), /freq daily, or "
                f"/freq twice daily. Currently every {cfg['interval_minutes']} min.",
                chat_ids=[chat_id],
            )
            continue

        cfg["interval_minutes"] = minutes
        telegram_notify(f"Checking every {minutes} min.", chat_ids=[chat_id])

    return cfg


def display_name(key: str) -> str:
    return key.split(" :: ", 1)[-1]


# Above this many newly-opened items, naming each one gets too long to glance at or
# have read aloud, so switch to a count-per-category summary instead.
MAX_NAMED_ITEMS = 6


def build_notification_text(newly_open_lifts: List[str], newly_open_trails: List[str], newly_open_gates: List[str]) -> str:
    total = len(newly_open_lifts) + len(newly_open_trails) + len(newly_open_gates)
    if total <= MAX_NAMED_ITEMS:
        names = [display_name(k) for k in newly_open_lifts + newly_open_trails + newly_open_gates]
        return "Open: " + ", ".join(names)

    def count_label(items: List[str], noun: str) -> Optional[str]:
        if not items:
            return None
        return f"{len(items)} {noun}{'s' if len(items) != 1 else ''}"

    counts = [
        c for c in (
            count_label(newly_open_lifts, "lift"),
            count_label(newly_open_trails, "trail"),
            count_label(newly_open_gates, "gate"),
        ) if c
    ]
    return "Open: " + ", ".join(counts)


def build_groomed_text(groomed: List[str]) -> str:
    names = [display_name(k) for k in groomed]
    return f"Groomed ({len(names)}): " + ", ".join(names)


# Groomed alerts are capped to once each morning (Chris, Dec 18, 2026). The
# tracker checks every few minutes and Snowbasin may post the groomed list
# incrementally, so a change is held as "pending" until the set has been
# stable for GROOMED_STABLE_MINUTES (or GROOMED_MAX_DELAY_MINUTES since the
# first change, whichever comes first), then sent once inside the morning
# window. Changes detected outside the window, or after that morning's alert
# already went out, stay pending and go out the next morning if the set still
# differs from the last alerted one -- held, not lost, and never more than
# one groomed alert per Denver calendar day.
GROOMED_WINDOW_START_HOUR = 6
GROOMED_WINDOW_END_HOUR = 12
GROOMED_STABLE_MINUTES = 30
GROOMED_MAX_DELAY_MINUTES = 90


def _local_dt(epoch: float) -> datetime:
    return datetime.fromtimestamp(epoch, tz=MOUNTAIN_TZ)


def baseline_groomed(bot_cfg: Dict, groomed: List[str]) -> None:
    """First run / migration: today's list is the baseline, not an alert."""
    bot_cfg["groomed_alerted_set"] = list(groomed)
    for field in ("groomed_pending_since", "groomed_pending_last_change", "groomed_pending_set"):
        bot_cfg.pop(field, None)


def update_groomed_pending(bot_cfg: Dict, groomed: List[str], now: float) -> bool:
    """Record a groomed-set change as pending; True if an alert is owed."""
    if not groomed:
        # Empty parse is a layout/summer artifact, never a change.
        return bool(bot_cfg.get("groomed_pending_since"))
    alerted = bot_cfg.get("groomed_alerted_set")
    if alerted is not None and set(groomed) == set(alerted):
        for field in ("groomed_pending_since", "groomed_pending_last_change", "groomed_pending_set"):
            bot_cfg.pop(field, None)
        return False
    if bot_cfg.get("groomed_pending_set") != list(groomed):
        if not bot_cfg.get("groomed_pending_since"):
            bot_cfg["groomed_pending_since"] = now
        bot_cfg["groomed_pending_last_change"] = now
        bot_cfg["groomed_pending_set"] = list(groomed)
    return True


def groomed_alert_due(bot_cfg: Dict, now: float) -> bool:
    since = bot_cfg.get("groomed_pending_since")
    if not since:
        return False
    local = _local_dt(now)
    if bot_cfg.get("groomed_alert_date") == local.date().isoformat():
        return False  # already sent this morning
    last_change = bot_cfg.get("groomed_pending_last_change", since)
    settled = (
        now - last_change >= GROOMED_STABLE_MINUTES * 60
        or now - since >= GROOMED_MAX_DELAY_MINUTES * 60
    )
    if not settled:
        return False
    if GROOMED_WINDOW_START_HOUR <= local.hour < GROOMED_WINDOW_END_HOUR:
        return True
    # A change that began this morning but only settled after noon still goes
    # out today; anything first seen in the afternoon/evening waits for the
    # next morning window.
    since_local = _local_dt(since)
    return (
        since_local.date() == local.date()
        and GROOMED_WINDOW_START_HOUR <= since_local.hour < GROOMED_WINDOW_END_HOUR
        and local.hour >= GROOMED_WINDOW_END_HOUR
    )


def mark_groomed_alerted(bot_cfg: Dict, groomed: List[str], now: float) -> None:
    bot_cfg["groomed_alert_date"] = _local_dt(now).date().isoformat()
    baseline_groomed(bot_cfg, groomed)


def report_problem(bot_cfg: Dict, problem: str) -> None:
    # Logged as a GitHub warning (visible in the run, but the run still succeeds) and sent
    # to Telegram only once per outage, so a broken site can't spam anyone.
    print(f"::warning::Snowbasin check skipped: {problem}")
    if not bot_cfg.get("problem_reported"):
        bot_cfg["problem_reported"] = True
        save_bot_config(bot_cfg)
        telegram_notify(f"⚠️ Snowbasin watcher: {problem}. I'll keep trying and let you know when it's working again.")


def main():
    if os.environ.get("FORCE_TEST_NOTIFY", "").lower() in ("1", "true"):
        telegram_notify("Snowbasin test ✅")
        print("Test notification sent.")
        return

    # The external pinger fires this every minute regardless; commands need to be
    # checked every time so replies feel prompt, even on runs that end up skipping
    # the actual mountain-report fetch below.
    bot_cfg = process_telegram_commands(load_bot_config())

    now = time.time()
    last_checked = bot_cfg.get("last_checked")
    interval_minutes = bot_cfg.get("interval_minutes", DEFAULT_INTERVAL_MINUTES)
    due = last_checked is None or (now - last_checked) / 60 >= interval_minutes

    if due:
        bot_cfg["last_checked"] = now
    save_bot_config(bot_cfg)

    if not due:
        elapsed = (now - last_checked) / 60
        print(f"Not due yet ({elapsed:.1f} of {interval_minutes} min); skipping mountain report check.")
        return

    # From here on, a failure must not crash the job: the commit step only runs after a
    # clean exit, so a crash would leave last_checked unsaved, the next minute's ping
    # would consider the check due again, and every run would fail (one GitHub email
    # per minute). Instead, warn the chat once and exit cleanly so last_checked sticks.
    try:
        lines, raw_html = fetch_lines()
    except requests.RequestException as e:
        report_problem(bot_cfg, f"couldn't load the mountain report ({e.__class__.__name__})")
        return

    lifts, trails, gates, groomed = parse_report(lines)

    if DEBUG:
        print(f"Total lines: {len(lines)}")
        print(f"Parsed lifts: {len(lifts)}")
        print(f"Parsed trails (excluding gates): {len(trails)}")
        print(f"Parsed gates: {len(gates)}")
        print(f"Parsed groomed: {len(groomed)}")
        print("Sample parsed lifts:", list(lifts.items())[:5])
        print("Sample parsed trails:", list(trails.items())[:5])
        print("Sample parsed gates:", list(gates.items())[:10])

    # If everything is empty, that usually means the runner got a different "shell" page / blocked page,
    # or the site's markup changed again and the parser needs another look. Keep the previous state
    # untouched so we don't fire a flood of "now open" alerts once parsing works again.
    if len(lifts) == 0 and len(trails) == 0 and len(gates) == 0:
        print_diagnostics(lines, raw_html)
        report_problem(bot_cfg, "the mountain report page loaded but no lifts/trails could be read (site layout may have changed)")
        return

    if bot_cfg.pop("problem_reported", None):
        save_bot_config(bot_cfg)
        telegram_notify("Snowbasin watcher is reading the mountain report again ✅")

    current = {"lifts": lifts, "trails": trails, "gates": gates, "groomed": groomed}

    prev = load_state()
    first_run = (not prev["lifts"] and not prev["trails"] and not prev["gates"])
    # One silent pass when upgrading from pre-groomed state (see load_state).
    migrating = prev.get("groomed") is None and not first_run

    newly_open_lifts = sorted(k for k, v in lifts.items() if v == "Lift Open" and prev["lifts"].get(k) != v)
    newly_open_trails = sorted(k for k, v in trails.items() if v == "Trail Open" and prev["trails"].get(k) != v)
    newly_open_gates = sorted(
        k for k, v in gates.items()
        if v in ("Gate Open", "Trail Open", "Lift Open") and prev["gates"].get(k) != v
    )

    save_state(current)

    if first_run:
        baseline_groomed(bot_cfg, groomed)
        save_bot_config(bot_cfg)
        print("Initialized state; no notification on first run.")
        return

    if migrating:
        baseline_groomed(bot_cfg, groomed)
        save_bot_config(bot_cfg)
        print("Migrated state to groomed-aware format; no notification this pass.")
        return

    # Full groomed list, capped to once each morning (see groomed_alert_due).
    # An empty parse never alerts: that is a layout/summer-report artifact,
    # not "nothing is groomed".
    groomed_pending = update_groomed_pending(bot_cfg, groomed, now)
    groomed_due = groomed_pending and groomed_alert_due(bot_cfg, now)
    if groomed_due:
        mark_groomed_alerted(bot_cfg, groomed, now)
    # Persist pending/alerted bookkeeping even when nothing is sent, so a
    # held groomed change survives to the next check (and the next morning).
    save_bot_config(bot_cfg)

    if not newly_open_lifts and not newly_open_trails and not newly_open_gates and not groomed_due:
        if groomed_pending:
            print("No new opens; groomed list changed, holding for the once-each-morning alert.")
        else:
            print("No new opens; groomed list unchanged.")
        return

    parts = []
    if newly_open_lifts or newly_open_trails or newly_open_gates:
        parts.append(build_notification_text(newly_open_lifts, newly_open_trails, newly_open_gates))
    if groomed_due:
        parts.append(build_groomed_text(groomed))
    telegram_notify("\n".join(parts))
    print("Notification sent.")


if __name__ == "__main__":
    main()
