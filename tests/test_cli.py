"""`python -m app.cli`: the dashboard's usage view, as text, for an operator in a shell.

The CLI reads the running server's own `/api/usage` and nothing else, so what it can get wrong
is how it shows that payload and how it asks for it. The rendering tests pin the dashboard's own
wording (`app/static/app.js`'s `toFixed(1)`, `formatRelative`, `formatAgo` and `colorFor`) with
hand-derived literals, and treat every string in the payload as hostile: the server's `_text`
boundary already bounds them, but a terminal is a worse place than a DOM for one that slipped by.
"""

from __future__ import annotations

import json
import socket
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from app import cli, main

REPO = Path(__file__).resolve().parent.parent

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


def _at(delta: timedelta) -> str:
    return (NOW + delta).isoformat()


def live_payload() -> dict:
    """The shape the running dashboard served on 2026-12-20, with times fixed against NOW."""
    weekly_reset = _at(timedelta(days=4, hours=8, seconds=30))
    return {
        "claude": {
            "data_root_exists": True,
            "enabled": True,
            "last_activity": _at(-timedelta(minutes=3, seconds=12)),
            "source": "live",
            "source_error": None,
            "subscription_type": "ultra",
            "windows": [
                {"name": "five_hour", "label": "5-Hour Window", "percent": None,
                 "resets_at": None, "detail": None},
                {"name": "seven_day", "label": "Weekly Window", "percent": 7.0,
                 "resets_at": weekly_reset, "detail": None},
                {"name": "seven_day_fable", "label": "Weekly Window (Fable)", "percent": 2.0,
                 "resets_at": weekly_reset, "detail": None},
            ],
        },
        "codex": {
            "data_root_exists": True,
            "enabled": True,
            "last_activity": _at(-timedelta(hours=2, minutes=5)),
            "source": "live",
            "source_error": None,
            "subscription_type": "plus",
            "windows": [
                {"name": "five_hour", "label": "5-Hour Window", "percent": 0.0,
                 "resets_at": _at(timedelta(hours=4, minutes=12)), "detail": None},
                {"name": "seven_day", "label": "Weekly Window", "percent": 0.0,
                 "resets_at": _at(timedelta(days=6, hours=23)), "detail": None},
            ],
        },
        "server_time": NOW.isoformat(),
    }


def _blocks(out: str) -> list[str]:
    return out.split("\n\n")


# ---------------------------------------------------------------------------------- layout


def test_a_live_payload_renders_every_window() -> None:
    out = cli.render(live_payload(), now=NOW, colour=False)
    claude, codex = _blocks(out)

    assert claude.startswith("Claude Code  ultra · live · active 3m 12s ago\n")
    assert codex.startswith("Codex  plus · live · active 2h 5m ago\n")
    for label in ("5-Hour Window", "Weekly Window", "Weekly Window (Fable)"):
        assert label in claude
    five_hour = next(line for line in claude.splitlines() if "5-Hour Window" in line)
    assert five_hour.rstrip().endswith("—")
    weekly = next(line for line in claude.splitlines() if "Weekly Window " in line
                  and "Fable" not in line)
    assert "7.0%" in weekly and weekly.rstrip().endswith("resets in 4d 8h")
    assert "2.0%" in claude
    assert "resets in 4h 12m" in codex and "resets in 6d 23h" in codex
    assert cli.exit_status(live_payload()) == 0


def test_an_unavailable_provider_shows_its_error() -> None:
    payload = live_payload()
    payload["codex"].update(source="unavailable", source_error="credential file not found")
    for window in payload["codex"]["windows"]:
        window.update(percent=None, resets_at=None)

    codex = _blocks(cli.render(payload, now=NOW, colour=False))[1]

    assert codex.splitlines()[0] == (
        "Codex  plus · unavailable: credential file not found · active 2h 5m ago"
    )
    assert all(line.rstrip().endswith("—") for line in codex.splitlines()[1:])
    assert cli.exit_status(payload) == 2


def test_a_disabled_provider_is_one_line() -> None:
    payload = live_payload()
    payload["codex"].update(enabled=False, source="unavailable", source_error="x")

    out = cli.render(payload, now=NOW, colour=False)

    assert _blocks(out)[1] == "Codex  disabled"
    # A provider the operator turned off is not a reason to report failure.
    assert cli.exit_status(payload) == 0


def test_a_missing_section_is_unavailable() -> None:
    payload = live_payload()
    del payload["codex"]

    codex = _blocks(cli.render(payload, now=NOW, colour=False))[1]

    assert codex == "Codex  — · unavailable · no activity seen"
    assert cli.exit_status(payload) == 2


# ---------------------------------------------------------------------------------- wording


@pytest.mark.parametrize(
    ("value", "want"),
    [(7, "7.0%"), (7.0, "7.0%"), (12.25, "12.3%"), (0, "0.0%"), (100, "100.0%"),
     (99.95, "100.0%"), (33.333, "33.3%")],
)
def test_percent_matches_the_dashboard(value, want) -> None:
    # 12.25 is exact in binary, so it is a true tie: toFixed(1) rounds it up, where Python's
    # own format() would round it to even and show 12.2.
    assert cli.format_percent(value) == want


@pytest.mark.parametrize(
    "value", [None, True, False, "7", [7], float("nan"), float("inf"), -0.1, 100.1]
)
def test_a_percent_outside_the_schema_shows_nothing(value) -> None:
    assert cli.format_percent(value) is None


@pytest.mark.parametrize(
    ("delta", "want"),
    [
        (timedelta(days=4, hours=8, minutes=59), "in 4d 8h"),
        (timedelta(hours=3, minutes=5), "in 3h 5m"),
        (timedelta(minutes=2, seconds=7), "in 2m 7s"),
        (timedelta(seconds=9), "in 9s"),
        (timedelta(0), "now"),
    ],
)
def test_relative_matches_the_dashboard(delta, want) -> None:
    assert cli.format_relative(_at(delta), NOW) == want


@pytest.mark.parametrize(
    ("delta", "want"),
    [
        (-timedelta(days=1, hours=2), "1d 2h ago"),
        (-timedelta(hours=2, minutes=5), "2h 5m ago"),
        (-timedelta(minutes=3, seconds=12), "3m 12s ago"),
        (-timedelta(seconds=4), "4s ago"),
        (timedelta(seconds=10), "0s ago"),
    ],
)
def test_ago_matches_the_dashboard(delta, want) -> None:
    assert cli.format_ago(_at(delta), NOW) == want


@pytest.mark.parametrize("value", [None, "", "not a date", 42, "2026-13-40T00:00:00+00:00"])
def test_a_time_that_does_not_parse_shows_a_dash(value) -> None:
    assert cli.format_relative(value, NOW) == "—"
    assert cli.format_ago(value, NOW) == "—"


@pytest.mark.parametrize("value", ["2026-12-20T12:00:09", "2026-12-20T12:00:09Z"])
def test_a_naive_or_zulu_time_is_utc(value) -> None:
    assert cli.format_relative(value, NOW) == "in 9s"


def test_a_reset_in_the_past_reads_now() -> None:
    payload = live_payload()
    payload["codex"]["windows"][0]["resets_at"] = _at(-timedelta(minutes=5))

    codex = _blocks(cli.render(payload, now=NOW, colour=False))[1]

    assert codex.splitlines()[1].rstrip().endswith("resets now")


# ---------------------------------------------------------------------------------- colour


def test_colour_is_the_dashboards_ramp() -> None:
    # colorFor(0) is hsl(90, 70%, 55%) and colorFor(100) hsl(5, 85%, 50%), by hand.
    assert cli.ansi_colour(0) == "\x1b[38;2;140;221;60m"
    assert cli.ansi_colour(100) == "\x1b[38;2;236;37;19m"


def test_colour_wraps_only_the_percentage() -> None:
    coloured = cli.render(live_payload(), now=NOW, colour=True)
    plain = cli.render(live_payload(), now=NOW, colour=False)

    assert cli.ansi_colour(7.0) + "7.0%" + "\x1b[0m" in coloured
    assert "\x1b" not in plain
    # Nothing but the percentages changed.
    stripped = coloured.replace("\x1b[0m", "")
    for p in (7.0, 2.0, 0.0):
        stripped = stripped.replace(cli.ansi_colour(p), "")
    assert stripped == plain


# ---------------------------------------------------------------------------------- hostile


HOSTILE = (
    "a\x1b[31mred\x1b]0;title\x07b\x9bc\x7fd\re\nf\u202eg\u200bh" + "z" * 500
)


def test_hostile_strings_never_reach_the_terminal() -> None:
    payload = live_payload()
    for section in (payload["claude"], payload["codex"]):
        section.update(subscription_type=HOSTILE, source="unavailable", source_error=HOSTILE)
        for window in section["windows"]:
            window.update(label=HOSTILE)
    payload["codex"]["windows"][0].update(label=None, name=HOSTILE)

    out = cli.render(payload, now=NOW, colour=False)

    assert all(ch == "\n" or ch.isprintable() for ch in out)
    # A header carries two payload strings (the plan and the error) and about 50 fixed characters.
    assert max(len(line) for line in out.splitlines()) <= 2 * cli.TEXT_LIMIT + 64
    # What is left of each string is its printable characters, cut at TEXT_LIMIT.
    assert "a[31mred]0;titlebcdefgh" in out
    assert "z" * (cli.TEXT_LIMIT + 1) not in out


@pytest.mark.parametrize(
    "section",
    [None, [], "x", 7, {"windows": "x"}, {"windows": [None, 3, "w", {"percent": True}]},
     {"windows": [{"percent": "7"}, {"percent": [7]}, {"percent": float("inf")}]},
     {"enabled": "no", "source": ["live"], "subscription_type": 3, "last_activity": 1.5}],
)
def test_hostile_shapes_never_raise(section) -> None:
    payload = live_payload()
    payload["codex"] = section

    out = cli.render(payload, now=NOW, colour=True)

    assert out.split("\n\n")[1].startswith("Codex  ")
    assert cli.exit_status(payload) == 2


# ---------------------------------------------------------------------------------- fetching


class Stub:
    """What the loopback stub answers with, and the `Host` of every request it saw."""

    def __init__(self) -> None:
        self.status = 200
        self.body = json.dumps(live_payload()).encode()
        self.trickle = False
        self.hosts: list[str | None] = []
        self.url = ""


@pytest.fixture
def stub() -> Stub:
    state = Stub()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - the stdlib's name
            state.hosts.append(self.headers.get("Host"))
            try:
                if state.trickle:
                    self.send_response(200)
                    self.send_header("Content-Length", "1000")
                    self.end_headers()
                    for _ in range(20):
                        self.wfile.write(b" ")
                        self.wfile.flush()
                        time.sleep(0.2)
                    return
                self.send_response(state.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(state.body)))
                self.end_headers()
                self.wfile.write(state.body)
            except OSError:
                pass  # the client gave up first, which is what some tests are for

        def log_message(self, *args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    ).start()
    state.url = f"http://127.0.0.1:{server.server_address[1]}/api/usage"
    yield state
    server.shutdown()
    server.server_close()


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _fetch_error(**kwargs) -> cli.FetchError:
    with pytest.raises(cli.FetchError) as caught:
        cli.fetch_usage(**kwargs)
    return caught.value


def test_fetch_returns_the_payload(stub) -> None:
    assert cli.fetch_usage(stub.url, host="127.0.0.1") == live_payload()
    assert stub.hosts == ["127.0.0.1"]


def test_fetch_never_uses_a_proxy(stub, monkeypatch) -> None:
    # The container's own environment names the egress proxy for every request; a loopback
    # request sent there is refused (405 for plain http). NO_PROXY covers loopback today, but
    # the CLI must not lean on it.
    dead = f"http://127.0.0.1:{_closed_port()}"
    for name in ("HTTP_PROXY", "http_proxy"):
        monkeypatch.setenv(name, dead)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)

    assert cli.fetch_usage(stub.url, host="127.0.0.1") == live_payload()
    assert stub.hosts == ["127.0.0.1"]


def test_a_non_200_is_a_status_failure(stub) -> None:
    stub.status = 403
    stub.body = b'{"detail": "host not allowed"}'

    error = _fetch_error(url=stub.url, host="127.0.0.1")

    assert (error.kind, error.status) == ("status", 403)
    assert "403" in error.message


def test_a_closed_port_is_unreachable() -> None:
    error = _fetch_error(url=f"http://127.0.0.1:{_closed_port()}/api/usage", host="127.0.0.1")

    assert error.kind == "unreachable"


def _json_of_length(n: int) -> bytes:
    body = b'{"a": "' + b"x" * (n - 9) + b'"}'
    assert len(body) == n
    return body


def test_an_oversize_body_is_refused(stub) -> None:
    stub.body = _json_of_length(1025)
    assert _fetch_error(url=stub.url, host="127.0.0.1", max_bytes=1024).kind == "too-large"

    stub.body = _json_of_length(1024)
    assert cli.fetch_usage(stub.url, host="127.0.0.1", max_bytes=1024) == {"a": "x" * 1015}


def test_a_trickling_body_hits_the_deadline(stub) -> None:
    stub.trickle = True
    started = time.monotonic()

    error = _fetch_error(url=stub.url, host="127.0.0.1", deadline_seconds=1.0)

    assert error.kind == "deadline"
    assert time.monotonic() - started < 3.0


@pytest.mark.parametrize("body", [b"not json", b"[1, 2]", b'{"a": NaN}', b"\xff\xfe"])
def test_a_body_that_is_not_a_payload_is_invalid(stub, body) -> None:
    stub.body = body

    assert _fetch_error(url=stub.url, host="127.0.0.1").kind == "invalid"


@pytest.mark.parametrize(
    "setting",
    [None, "", "localhost,127.0.0.1,::1", "localhost,127.0.0.1,::1,192.168.1.10", "dash.lan",
     "DASH.LAN.", "dash.lan:8765", "*", "[::1]", "::1, dash.lan", "*.example.com dash.lan"],
)
def test_the_host_sent_is_one_the_server_accepts(setting) -> None:
    # An operator who widened DASHBOARD_ALLOWED_HOSTS, or dropped the loopback names from it,
    # still gets a view rather than the server's 403.
    assert main.host_allowed(cli.choose_host(setting), main.parse_allowed_hosts(setting))


def test_the_host_is_loopback_unless_the_setting_rules_it_out() -> None:
    assert cli.choose_host(None) == "127.0.0.1"
    assert cli.choose_host("localhost,127.0.0.1,::1,dash.lan") == "127.0.0.1"
    assert cli.choose_host("dash.lan") == "dash.lan"
    assert cli.choose_host("::1") == "[::1]"


def test_the_url_names_the_port_the_image_serves_on() -> None:
    # If the image's CMD ever serves elsewhere, the CLI would only ever say "unreachable".
    cmd = next(
        line for line in (REPO / "Dockerfile").read_text(encoding="utf-8").splitlines()
        if line.startswith("CMD ")
    )
    argv = json.loads(cmd.removeprefix("CMD "))
    url = urllib.parse.urlsplit(cli.USAGE_URL)

    assert (url.hostname, url.port, url.path) == (
        "127.0.0.1", int(argv[argv.index("--port") + 1]), "/api/usage"
    )
