import json
import os
import re
import secrets
import shlex
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from curl_cffi import requests

IST = ZoneInfo("Asia/Kolkata")
WINDOW_START = (8, 30)   # 8:30 AM IST
WINDOW_END = (9, 28)     # 9:28 AM IST (2-min safety buffer before 9:30 AM)
HARD_CUTOFF = (9, 30)    # Never execute after 9:30 AM IST

SKIP_HEADERS = {
    "host",
    "content-length",
    "accept-encoding",
    "connection",
}


def get_curl_command() -> str:
    """Read raw 'Copy as cURL (bash)' from env var or local naukri_curl.txt."""
    curl_cmd = os.getenv("NAUKRI_CURL", "").strip()
    if not curl_cmd:
        local_file = Path(__file__).with_name("naukri_curl.txt")
        if local_file.exists():
            curl_cmd = local_file.read_text(encoding="utf-8").strip()

    if not curl_cmd:
        raise RuntimeError(
            "NAUKRI_CURL is empty. Add your Chrome 'Copy as cURL (bash)' to "
            "GitHub Secrets (NAUKRI_CURL) or a local naukri_curl.txt file."
        )
    if "curl ^" in curl_cmd:
        raise ValueError(
            "Detected Windows CMD cURL format. In Chrome DevTools, choose "
            "'Copy as cURL (bash)' instead of 'Copy as cURL (cmd)'."
        )
    return curl_cmd


def _decode_ansi_c(match: re.Match) -> str:
    raw = match.group(1)
    replacements = {
        r"\'": "'",
        r'\"': '"',
        r"\\": "\\",
        r"\n": "\n",
        r"\r": "\r",
        r"\t": "\t",
    }
    decoded = re.sub(
        r"\\(['\"\\nrt])",
        lambda m: replacements[m.group(0)],
        raw,
    )
    return shlex.quote(decoded)


def parse_curl(curl_cmd: str) -> tuple[str, str, dict[str, str], str | None]:
    """Parse a Chrome DevTools 'Copy as cURL (bash)' command."""
    # Join multiline bash continuations and normalize $'...' quoting
    normalized = re.sub(r"\\\r?\n", " ", curl_cmd).strip()
    normalized = re.sub(r"\$'((?:[^'\\]|\\.)*)'", _decode_ansi_c, normalized)

    tokens = shlex.split(normalized, posix=True)
    if not tokens or tokens[0] != "curl":
        raise ValueError("NAUKRI_CURL must start with 'curl '.")

    method = None
    url = None
    headers: dict[str, str] = {}
    body = None

    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("-X", "--request") and i + 1 < len(tokens):
            method = tokens[i + 1].upper()
            i += 2
        elif tok in ("-H", "--header") and i + 1 < len(tokens):
            header_line = tokens[i + 1]
            if ":" in header_line and not header_line.startswith(":"):
                k, v = header_line.split(":", 1)
                if k.strip().lower() not in SKIP_HEADERS:
                    headers[k.strip()] = v.strip()
            i += 2
        elif tok in ("-b", "--cookie") and i + 1 < len(tokens):
            headers["Cookie"] = tokens[i + 1]
            i += 2
        elif tok in ("--data-raw", "--data-binary", "--data", "-d") and i + 1 < len(tokens):
            body = tokens[i + 1]
            i += 2
        elif tok.startswith(("http://", "https://")) and url is None:
            url = tok
            i += 1
        else:
            i += 1

    if not url:
        raise ValueError("Could not find request URL inside NAUKRI_CURL.")
    if not method:
        method = "POST" if body is not None else "GET"

    return method, url, headers, body


def _toggle_headline(obj, add_dot: bool) -> bool:
    """Clean ASCII typos and alternate trailing dot so Naukri sees a fresh edit."""
    changed = False
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == "resumeHeadline" and isinstance(v, str):
                clean = (
                    v.replace("control?plane", "control-plane")
                    .replace("lock?free", "lock-free")
                    .replace(",SQLite", ", SQLite")
                    .strip()
                )
                base = clean.rstrip(".")
                obj[k] = f"{base}." if add_dot else base
                changed = True
            elif isinstance(v, (dict, list)):
                if _toggle_headline(v, add_dot):
                    changed = True
    elif isinstance(obj, list):
        for item in obj:
            if _toggle_headline(item, add_dot):
                changed = True
    return changed


def prepare_payload(body: str | None) -> bytes | None:
    if body is None:
        return None
    try:
        parsed = json.loads(body)
        add_dot = datetime.now(IST).timetuple().tm_yday % 2 == 0
        if _toggle_headline(parsed, add_dot):
            return json.dumps(parsed, ensure_ascii=True).encode("utf-8")
    except json.JSONDecodeError:
        pass
    return body.encode("utf-8")


def wait_for_random_ist_slot() -> None:
    """Guarantee execution happens at a random minute strictly within 8:30-9:30 AM IST."""
    if os.getenv("SKIP_WINDOW_CHECK", "false").lower() == "true":
        print(f"[Manual Test] Skipping 8:30-9:30 AM IST wait. Current IST: {datetime.now(IST):%I:%M:%S %p}")
        return

    now = datetime.now(IST)
    start_dt = now.replace(hour=WINDOW_START[0], minute=WINDOW_START[1], second=0, microsecond=0)
    end_dt = now.replace(hour=WINDOW_END[0], minute=WINDOW_END[1], second=0, microsecond=0)
    cutoff_dt = now.replace(hour=HARD_CUTOFF[0], minute=HARD_CUTOFF[1], second=0, microsecond=0)

    # Reject runs triggered too early (>15 min before 8:30) or after 9:30 AM IST
    if now < start_dt - timedelta(minutes=15) or now >= cutoff_dt:
        print(
            f"[Skipped] Current IST time ({now:%I:%M:%S %p}) is outside the "
            f"8:30 AM - 9:30 AM IST window. Exiting safely."
        )
        sys.exit(0)

    # If triggered slightly early (e.g. 8:25 AM), wait until 8:30 AM first
    if now < start_dt:
        pre_wait = int((start_dt - now).total_seconds())
        print(f"Waiting {pre_wait}s until 8:30 AM IST window opens...")
        time.sleep(pre_wait)
        now = datetime.now(IST)

    remaining = int((end_dt - now).total_seconds())
    if remaining > 30:
        delay = secrets.randbelow(remaining - 29) + 30
        target_time = now + timedelta(seconds=delay)
        print(
            f"Current IST: {now:%I:%M:%S %p} | Sleeping {delay // 60}m {delay % 60}s "
            f"-> Will update at {target_time:%I:%M:%S %p} IST"
        )
        time.sleep(delay)
    else:
        print(f"Running immediately inside closing window at {now:%I:%M:%S %p} IST.")


def update_profile() -> None:
    wait_for_random_ist_slot()

    curl_cmd = get_curl_command()
    method, url, headers, body = parse_curl(curl_cmd)
    payload = prepare_payload(body)

    print(f"[{datetime.now(IST):%Y-%m-%d %I:%M:%S %p} IST] Sending {method} -> {url}")

    resp = requests.request(
        method=method,
        url=url,
        headers=headers,
        data=payload,
        impersonate="chrome",
        timeout=30,
    )

    print(f"HTTP Status: {resp.status_code}")
    print(f"Response Preview: {resp.text[:300]}")

    if resp.status_code in (401, 403):
        raise RuntimeError(
            f"Auth/Firewall rejected ({resp.status_code}). Refresh NAUKRI_CURL "
            "from Chrome DevTools, or run locally on your Windows PC if GitHub's "
            "non-Indian IP is being blocked."
        )
    if resp.status_code == 406:
        raise RuntimeError(
            "HTTP 406 Not Acceptable — Naukri rejected a header/token. "
            "Re-capture NAUKRI_CURL from Chrome DevTools."
        )
    if not (200 <= resp.status_code < 300):
        raise RuntimeError(f"Update failed with HTTP {resp.status_code}: {resp.text[:300]}")

    print(f"Profile updated successfully at {datetime.now(IST):%I:%M:%S %p} IST!")


if __name__ == "__main__":
    update_profile()
