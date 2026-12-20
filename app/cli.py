"""The dashboard's usage view as text: ``docker exec -t codervis python -m app.cli``.

For an operator already in a shell on the host, this is the dashboard without the tunnel and
the browser. It asks the running server for ``/api/usage`` over loopback inside the container --
the same payload the browser is served -- and prints it.

**It reads that payload and nothing else.** It never reads a credential file, never builds a
quota client or an activity reader, and never calls upstream: the refreshers in ``app/main.py``
own the cadence at which a token is sent upstream (CLAUDE.md, "Payload I/O runs in refreshers"),
and a CLI that fetched for itself would be a second cadence, in the hands of whoever runs it.
``tests/test_cli.py`` pins that from this module's imports.

**Nothing the payload chose reaches the terminal unfiltered.** The server's ``_text`` boundary
already serves bounded, printable strings, but a terminal acts on what a DOM would only display,
so every payload string is passed through ``clean()`` here as well, and every number is checked
against the payload's schema before it is formatted.

The wording is the dashboard's own, so the two read alike: percentages as ``toFixed(1)`` gives
them, reset and activity times as ``formatRelative`` and ``formatAgo`` in ``app/static/app.js``
word them, and colour on ``colorFor``'s lime -> amber -> coral ramp.
"""

from __future__ import annotations

import argparse
import colorsys
import http.client
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal

from app import budget

# The server's own listener inside the container: the image's CMD serves on this port whatever
# DASHBOARD_BIND and DASHBOARD_PORT publish it as on the host.
USAGE_URL = "http://127.0.0.1:8000/api/usage"
LOOPBACK = "127.0.0.1"
# The server's own name for its Host allow-list, which the container's environment carries.
ALLOWED_HOSTS_ENV = "DASHBOARD_ALLOWED_HOSTS"
# A new read gets a byte cap and a deadline (CLAUDE.md). The live payload is about 2 KB.
MAX_BYTES = 256 * 1024
DEADLINE_SECONDS = 5.0

# The longest any payload string may print as. The fixed vocabulary's longest message is 42.
TEXT_LIMIT = 80

PROVIDERS = (("claude", "Claude Code"), ("codex", "Codex"))

DASH = "—"
RESET = "\x1b[0m"
# Wide enough for "100.0%".
PERCENT_WIDTH = 6


# ---------------------------------------------------------------------------- the payload's values


def clean(value: object, limit: int = TEXT_LIMIT) -> str | None:
    """A payload string as it may reach a terminal, or None.

    Drops every character ``str.isprintable()`` rejects -- C0 and C1 controls, ESC, DEL, and the
    format characters that reorder or hide text, like U+202E -- rather than replacing them, so
    an escape sequence loses the byte that makes it one.
    """
    if not isinstance(value, str):
        return None
    kept = "".join(ch for ch in value if ch.isprintable())[:limit].strip()
    return kept or None


def _percent(value: object) -> float | None:
    """A percentage the payload's schema admits -- finite, 0 to 100, not a bool -- or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    if not math.isfinite(number) or not 0 <= number <= 100:
        return None
    return number


def format_percent(value: object) -> str | None:
    """As the dashboard shows it: ``toFixed(1)``, which rounds a true tie up, then ``%``."""
    number = _percent(value)
    if number is None:
        return None
    return f"{Decimal(number).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)}%"


def _moment(value: object) -> datetime | None:
    """An ISO-8601 instant, naive ones read as UTC (as ``app.main._iso`` writes them)."""
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def _seconds(span: float) -> int:
    """Whole seconds as JavaScript's ``Math.round`` gives them: a half rounds up."""
    return math.floor(span + 0.5)


def _parts(seconds: int) -> tuple[int, int, int, int]:
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    return days, hours, minutes, secs


def format_relative(value: object, now: datetime) -> str:
    """How long until ``value``, worded as the dashboard's ``formatRelative``."""
    moment = _moment(value)
    if moment is None:
        return DASH
    delta = _seconds((moment - now).total_seconds())
    if delta <= 0:
        return "now"
    d, h, m, s = _parts(delta)
    if d > 0:
        return f"in {d}d {h}h"
    if h > 0:
        return f"in {h}h {m}m"
    if m > 0:
        return f"in {m}m {s}s"
    return f"in {s}s"


def format_ago(value: object, now: datetime) -> str:
    """How long since ``value``, worded as the dashboard's ``formatAgo``."""
    moment = _moment(value)
    if moment is None:
        return DASH
    d, h, m, s = _parts(max(0, _seconds((now - moment).total_seconds())))
    if d > 0:
        return f"{d}d {h}h ago"
    if h > 0:
        return f"{h}h {m}m ago"
    if m > 0:
        return f"{m}m {s}s ago"
    return f"{s}s ago"


def ansi_colour(percent: float) -> str:
    """``colorFor(percent)`` from ``app/static/app.js``, as a 24-bit ANSI foreground colour."""
    p = max(0.0, min(100.0, float(percent)))
    hue = 90 - (p / 60) * 45 if p <= 60 else 45 - ((p - 60) / 40) * 40
    sat = 70 + (p / 100) * 15
    lit = 55 - (p / 100) * 5
    r, g, b = colorsys.hls_to_rgb(hue / 360, lit / 100, sat / 100)
    return f"\x1b[38;2;{round(r * 255)};{round(g * 255)};{round(b * 255)}m"


# ---------------------------------------------------------------------------- the view


def _section(payload: object, key: str) -> dict:
    section = payload.get(key) if isinstance(payload, dict) else None
    return section if isinstance(section, dict) else {}


def _enabled(section: dict) -> bool:
    # As the browser's first-visit default does: only an explicit false turns a provider off.
    return section.get("enabled") is not False


def _header(title: str, section: dict, now: datetime) -> str:
    plan = clean(section.get("subscription_type")) or DASH
    if section.get("source") == "live":
        state = "live"
    else:
        error = clean(section.get("source_error"))
        state = f"unavailable: {error}" if error else "unavailable"
    if _moment(section.get("last_activity")) is None:
        activity = "no activity seen"
    else:
        activity = f"active {format_ago(section.get('last_activity'), now)}"
    return f"{title}  {plan} · {state} · {activity}"


def _rows(section: dict, now: datetime) -> list[tuple[str, float | None, str | None]]:
    """(heading, percent, reset wording) for each window the section serves."""
    windows = section.get("windows")
    rows = []
    for window in windows if isinstance(windows, list) else []:
        if not isinstance(window, dict):
            continue
        heading = clean(window.get("label")) or clean(window.get("name")) or DASH
        percent = _percent(window.get("percent"))
        reset = None
        if percent is not None and _moment(window.get("resets_at")) is not None:
            reset = format_relative(window.get("resets_at"), now)
        rows.append((heading, percent, reset))
    return rows


def _row(heading: str, percent: float | None, reset: str | None, *, width: int,
         colour: bool) -> str:
    text = format_percent(percent) or DASH
    cell = " " * (PERCENT_WIDTH - len(text))
    cell += f"{ansi_colour(percent)}{text}{RESET}" if colour and percent is not None else text
    line = f"  {heading:<{width}}  {cell}"
    return f"{line}   resets {reset}" if reset else line


def render(payload: dict, *, now: datetime, colour: bool) -> str:
    """The whole view: one block per provider, in ``PROVIDERS`` order, a blank line between."""
    sections = [(title, _section(payload, key)) for key, title in PROVIDERS]
    rows = {title: _rows(section, now) for title, section in sections if _enabled(section)}
    width = max((len(heading) for table in rows.values() for heading, _, _ in table), default=0)

    blocks = []
    for title, section in sections:
        if not _enabled(section):
            blocks.append(f"{title}  disabled")
            continue
        lines = [_header(title, section, now)]
        lines += [_row(*row, width=width, colour=colour) for row in rows[title]]
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def exit_status(payload: dict) -> int:
    """0 when every enabled provider is live, 2 when one is not."""
    for key, _ in PROVIDERS:
        section = _section(payload, key)
        if _enabled(section) and section.get("source") != "live":
            return 2
    return 0


# ---------------------------------------------------------------------------- asking the server


class FetchError(Exception):
    """The dashboard could not be asked, or did not answer with a usage payload.

    ``message`` is fixed text per ``kind``, never an exception's own: a status code is the only
    thing in it that came from the other end.
    """

    MESSAGES = {
        "unreachable": "could not connect to the dashboard's server in this container",
        "deadline": "the dashboard did not answer in time",
        "too-large": "the dashboard's answer was larger than a usage payload can be",
        "invalid": "the dashboard's answer was not a usage payload",
    }

    def __init__(self, kind: str, status: int | None = None) -> None:
        super().__init__(kind)
        self.kind = kind
        self.status = status

    @property
    def message(self) -> str:
        if self.kind == "status":
            return f"the dashboard answered HTTP {self.status} rather than its usage"
        return self.MESSAGES.get(self.kind, self.MESSAGES["invalid"])


def _bare_host(entry: str) -> str:
    """An allow-list entry as ``app.main._normalise_host`` compares it."""
    host = entry.strip().lower()
    if host.startswith("["):
        address, closed, _ = host.partition("]")
        host = address[1:] if closed else ""
    elif host.count(":") == 1:
        host = host.partition(":")[0]
    return host.rstrip(".")


def choose_host(setting: str | None) -> str:
    """A ``Host`` the server serves, given its ``DASHBOARD_ALLOWED_HOSTS``.

    Loopback when the setting admits it, which the default does; otherwise the first name the
    operator listed, since the server matches names whole and has no notion of "local".
    """
    entries = (setting or "").replace(",", " ").split()
    if not entries or "*" in entries or any(_bare_host(e) == LOOPBACK for e in entries):
        return LOOPBACK
    for entry in entries:
        # Skip what the server drops (a pattern, or an entry it reduces to nothing, like a stray
        # "[" or ":8765") and what a Host header cannot carry (a browser sends punycode).
        if "*" in entry or not entry.isascii() or not _bare_host(entry):
            continue
        if entry.count(":") > 1 and not entry.startswith("["):
            return f"[{entry}]"  # an IPv6 literal, written as a Host header must carry it
        return entry
    return LOOPBACK


def _refuse_constant(name: str) -> None:
    raise ValueError(f"{name} is not JSON the server sends")


def _payload(body: bytes) -> dict:
    try:
        payload = json.loads(body.decode("utf-8"), parse_constant=_refuse_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise FetchError("invalid") from None
    if not isinstance(payload, dict):
        raise FetchError("invalid")
    return payload


def fetch_usage(
    url: str = USAGE_URL,
    *,
    host: str,
    max_bytes: int = MAX_BYTES,
    deadline_seconds: float = DEADLINE_SECONDS,
) -> dict:
    """The server's ``/api/usage``, read under a byte cap and a total deadline.

    Proxies are switched off rather than left to ``NO_PROXY``: the container's environment
    names the egress proxy for every request, and that proxy refuses plain ``http://``.
    """
    deadline = budget.deadline_in(deadline_seconds)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, headers={"Host": host, "Accept": "application/json"})
    try:
        with opener.open(request, timeout=budget.remaining(deadline, deadline_seconds)) as resp:
            if resp.status != 200:
                raise FetchError("status", resp.status)
            body = budget.read_capped(resp, max_bytes=max_bytes, deadline=deadline)
    except FetchError:
        raise
    except urllib.error.HTTPError as exc:
        exc.close()
        raise FetchError("status", exc.code) from None
    except budget.BudgetExceeded:
        # Which bound tripped, from the clock rather than from the exception's text.
        raise FetchError("deadline" if time.monotonic() >= deadline else "too-large") from None
    except TimeoutError:
        raise FetchError("deadline") from None
    except urllib.error.URLError as exc:
        timed_out = isinstance(exc.reason, TimeoutError)
        raise FetchError("deadline" if timed_out else "unreachable") from None
    except OSError:
        raise FetchError("unreachable") from None
    except http.client.HTTPException:
        raise FetchError("invalid") from None
    except ValueError:
        # http.client refuses a header it cannot encode before it sends anything.
        raise FetchError("unreachable") from None
    return _payload(body)


# ---------------------------------------------------------------------------- the command


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        # argparse's own status is 2, which here means "a provider is unavailable".
        self.print_usage(sys.stderr)
        self.exit(1, f"{self.prog}: error: {message}\n")


def _parser() -> argparse.ArgumentParser:
    return _Parser(
        prog="python -m app.cli",
        description=(
            "Print the dashboard's usage view: each provider's plan, state, last activity and "
            "quota windows, read from the running server in this container. Exit status: 0 "
            "when every enabled provider is live, 2 when one is unavailable, 1 when the "
            "dashboard could not be read."
        ),
    )


def _use_colour() -> bool:
    return sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def main(argv: list[str] | None = None) -> int:
    _parser().parse_args(argv)
    host = choose_host(os.environ.get(ALLOWED_HOSTS_ENV))
    try:
        payload = fetch_usage(host=host)
    except FetchError as exc:
        print(f"codervis: {exc.message}", file=sys.stderr)
        return 1
    print(render(payload, now=datetime.now(timezone.utc), colour=_use_colour()))
    return exit_status(payload)


if __name__ == "__main__":
    sys.exit(main())
