#!/usr/bin/env python3
"""Recompute the language snapshot fallback in README.md from the GitHub API.

The snapshot mirrors what github-readme-stats renders for the top-languages
card: language bytes summed across public, non-fork repositories. It only
exists because that third-party card is intermittently unavailable (503).

The block between the markers is rewritten only when the percentages change,
so a scheduled run with unchanged languages leaves no diff behind and the
snapshot date keeps meaning "when these numbers were last confirmed".
"""

from __future__ import annotations

import html
import http.client
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

README = Path("README.md")
CARD = Path("assets/top-languages.svg")
START = "<!-- languages-snapshot:start -->"
END = "<!-- languages-snapshot:end -->"
API = "https://api.github.com"
MAX_LANGUAGES = 5
MAX_ATTEMPTS = 3
BACKOFF_SECONDS = 2.0
MAX_BACKOFF_SECONDS = 30.0
# The job has a 10 minute budget: waiting longer than this per attempt would
# spend the whole run inside one Retry-After, so fail fast instead.
MAX_RETRY_AFTER_SECONDS = 120.0
TRANSIENT_STATUS = frozenset({429, 500, 502, 503, 504})
TRANSIENT_EXCEPTIONS = (
    urllib.error.URLError,
    socket.timeout,
    TimeoutError,
    ConnectionError,
    http.client.HTTPException,
    json.JSONDecodeError,
)
BLOCK_RE = re.compile(re.escape(START) + r".*?" + re.escape(END), re.DOTALL)
ALT_RE = re.compile(r'alt="([^"]*)"')
CARD_DATE_RE = re.compile(r"snapshot (\d{4}-\d{2}-\d{2})")
PALETTE = ("#ffc857", "#8ac926", "#2f81f7", "#f78166", "#a371f7")
SVG_FONT = "-apple-system,BlinkMacSystemFont,Segoe UI,Helvetica,Arial,sans-serif"


def retry_after_seconds(error: Exception) -> float | None:
    headers = getattr(error, "headers", None)
    value = headers.get("Retry-After") if headers else None
    text = str(value).strip() if value is not None else ""
    # isascii() first: isdigit() also accepts non-ASCII digits that float() rejects.
    return float(text) if text.isascii() and text.isdigit() else None


def retry_delay(attempt: int, error: Exception) -> float:
    advertised = retry_after_seconds(error)
    if advertised is None:
        return min(BACKOFF_SECONDS * attempt, MAX_BACKOFF_SECONDS)
    if advertised > MAX_RETRY_AFTER_SECONDS:
        raise SystemExit(
            f"GitHub API asked to wait {advertised:.0f}s (Retry-After), more than the "
            f"{MAX_RETRY_AFTER_SECONDS:.0f}s this run allows; failing instead of retrying"
        )
    return advertised


def api_get(url: str, token: str):
    """GET a JSON endpoint, retrying transient failures only.

    Rate limits and 5xx answers are worth a retry; a 401 or 404 is not, so it
    propagates immediately instead of burning attempts.
    """
    last_error: Exception | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "User-Agent": "pepegrillo79-readme-snapshot",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            if error.code not in TRANSIENT_STATUS:
                raise
            last_error = error
        except TRANSIENT_EXCEPTIONS as error:
            last_error = error
        if attempt < MAX_ATTEMPTS:
            delay = retry_delay(attempt, last_error)
            print(f"transient API failure ({last_error}); retrying in {delay:.0f}s", file=sys.stderr)
            time.sleep(delay)
    raise SystemExit(f"GitHub API failed after {MAX_ATTEMPTS} attempts: {last_error}")


def list_public_non_fork_repos(owner: str, token: str) -> list[dict]:
    repos: list[dict] = []
    page = 1
    while True:
        batch = api_get(f"{API}/users/{owner}/repos?per_page=100&page={page}", token)
        if not isinstance(batch, list) or not batch:
            break
        repos.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return [repo for repo in repos if not repo.get("fork")]


def language_bytes(repos: list[dict], token: str) -> dict[str, int]:
    totals: dict[str, int] = {}
    for repo in repos:
        languages = api_get(f"{API}/repos/{repo['full_name']}/languages", token)
        for name, count in languages.items():
            totals[name] = totals.get(name, 0) + count
    return totals


def percentages(totals: dict[str, int]) -> list[tuple[str, float]]:
    grand_total = sum(totals.values())
    if grand_total <= 0:
        raise SystemExit("no language bytes found; refusing to write an empty snapshot")
    ordered = sorted(totals.items(), key=lambda item: (-item[1], item[0]))[:MAX_LANGUAGES]
    return [(name, round(count / grand_total * 100, 2)) for name, count in ordered]


def alt_text(entries: list[tuple[str, float]]) -> str:
    return "Most used languages: " + ", ".join(f"{name} {pct:.2f}%" for name, pct in entries)


def alt_from_block(block: str) -> str | None:
    match = ALT_RE.search(block)
    return html.unescape(match.group(1)) if match else None


def escape_attribute(value: str) -> str:
    return xml_escape(value, {'"': "&quot;"})


def snapshot_date_from_card(card: str | None) -> str | None:
    if not card:
        return None
    match = CARD_DATE_RE.search(card)
    return match.group(1) if match else None


def today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def read_card() -> str | None:
    """Return the committed card, or None when it is missing or not UTF-8.

    Reading is attempted directly instead of checking existence first: the file
    can vanish in between, and a missing card is simply regenerated. Undecodable
    bytes mean the card was corrupted or replaced, so they also route through
    the regenerate path. Any other I/O failure (permissions, a directory in its
    place) propagates so the run fails loudly instead of rewriting a healthy
    card.
    """
    try:
        return CARD.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except UnicodeDecodeError:
        return None


def render_card_svg(entries: list[tuple[str, float]], updated: str) -> str:
    width, row_height, first_row = 495, 30, 60
    height = first_row + row_height * len(entries) + 28
    track_x, track_width = 130, width - 130 - 80
    alt = escape_attribute(alt_text(entries))
    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-label="{alt}">',
        '<rect width="100%" height="100%" rx="8" fill="#151515" stroke="#30363d"/>',
        f'<text x="24" y="34" fill="#daf7dc" font-family="{SVG_FONT}" font-size="16" '
        'font-weight="600">Most used languages</text>',
    ]
    for index, (name, pct) in enumerate(entries):
        y = first_row + index * row_height
        colour = PALETTE[index % len(PALETTE)]
        bar_width = max(2.0, track_width * pct / 100.0)
        label = xml_escape(name)
        lines.append(
            f'<text x="24" y="{y + 11}" fill="#daf7dc" font-family="{SVG_FONT}" '
            f'font-size="13">{label}</text>'
        )
        lines.append(
            f'<rect x="{track_x}" y="{y}" width="{track_width}" height="14" rx="7" fill="#21262d"/>'
        )
        lines.append(
            f'<rect x="{track_x}" y="{y}" width="{bar_width:.2f}" height="14" rx="7" fill="{colour}"/>'
        )
        lines.append(
            f'<text x="{width - 24}" y="{y + 11}" fill="#8b949e" font-family="{SVG_FONT}" '
            f'font-size="12" text-anchor="end">{pct:.2f}%</text>'
        )
    lines.append(
        f'<text x="24" y="{height - 12}" fill="#8b949e" font-family="{SVG_FONT}" font-size="11">'
        f"snapshot {updated} · regenerated weekly by this repository's workflow</text>"
    )
    lines.append("</svg>")
    return "\n".join(lines) + "\n"


def main() -> int:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        print("GH_TOKEN or GITHUB_TOKEN is required", file=sys.stderr)
        return 1
    owner = os.environ.get("OWNER") or os.environ.get("GITHUB_REPOSITORY_OWNER")
    if not owner:
        print("OWNER or GITHUB_REPOSITORY_OWNER is required", file=sys.stderr)
        return 1

    text = README.read_text(encoding="utf-8")
    match = BLOCK_RE.search(text)
    if not match:
        print("snapshot markers are missing from README.md", file=sys.stderr)
        return 1

    totals = language_bytes(list_public_non_fork_repos(owner, token), token)
    entries = percentages(totals)
    alt = alt_text(entries)
    current_alt = alt_from_block(match.group(0))
    card_text = read_card()
    card_date = snapshot_date_from_card(card_text)

    # The card has to be regenerated when its bytes are not exactly what this
    # script would produce today for the current numbers and its own date:
    # that repairs a hand-edited or outdated template instead of trusting it.
    data_changed = current_alt != alt
    card_current = (
        card_text is not None
        and card_date is not None
        and card_text == render_card_svg(entries, card_date)
    )
    if not data_changed and card_current:
        print("snapshot already up to date")
        return 0

    card_date = today() if (data_changed or card_date is None) else card_date
    CARD.parent.mkdir(parents=True, exist_ok=True)
    CARD.write_text(render_card_svg(entries, card_date), encoding="utf-8")
    if not data_changed:
        print("card regenerated; README already current")
        return 0

    block = (
        f"{START}\n"
        '<p align="center">\n'
        f'  <img src="{CARD.as_posix()}" alt="{escape_attribute(alt)}">\n'
        "</p>\n"
        f"{END}"
    )
    updated = BLOCK_RE.sub(lambda _match: block, text, count=1)
    README.write_text(updated, encoding="utf-8")
    print("snapshot updated to: " + ", ".join(f"{name} {pct:.2f}%" for name, pct in entries))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
