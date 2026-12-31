"""Asynchronous HTTP client for ESPN public APIs.

Includes connection pooling, retries, and path sanitization.
"""

import asyncio
import contextvars
import ipaddress
import json
import random
import re
import socket
import ssl
import time
import urllib.parse
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlparse

import httpcore
import httpx

from espn_mcp import __version__
from espn_mcp.config import settings
from espn_mcp.errors import (
    MASK,
    ESPNConnectionError,
    ESPNNotFoundError,
    ESPNRateLimitError,
    ESPNValidationError,
    redact_message,
    redact_secrets,
)

# Common sport/league aliases for seamless LLM agent invocation
SPORT_LEAGUE_MAP: dict[str, tuple[str, str]] = {
    "mlb": ("baseball", "mlb"),
    "baseball": ("baseball", "mlb"),
    "nba": ("basketball", "nba"),
    "wnba": ("basketball", "wnba"),
    "ncaab": ("basketball", "mens-college-basketball"),
    "cbb": ("basketball", "mens-college-basketball"),
    "mens-college-basketball": ("basketball", "mens-college-basketball"),
    "womens-college-basketball": ("basketball", "womens-college-basketball"),
    "wncaab": ("basketball", "womens-college-basketball"),
    "nfl": ("football", "nfl"),
    "ncaaf": ("football", "college-football"),
    "cfb": ("football", "college-football"),
    "college-football": ("football", "college-football"),
    "nhl": ("hockey", "nhl"),
    "hockey": ("hockey", "nhl"),
    "epl": ("soccer", "eng.1"),
    "premier-league": ("soccer", "eng.1"),
    "eng.1": ("soccer", "eng.1"),
    "mls": ("soccer", "usa.1"),
    "usa.1": ("soccer", "usa.1"),
    "ucl": ("soccer", "uefa.champions"),
    "champions-league": ("soccer", "uefa.champions"),
    "uefa.champions": ("soccer", "uefa.champions"),
    "laliga": ("soccer", "esp.1"),
    "esp.1": ("soccer", "esp.1"),
    "bundesliga": ("soccer", "ger.1"),
    "ger.1": ("soccer", "ger.1"),
    "seriea": ("soccer", "ita.1"),
    "ita.1": ("soccer", "ita.1"),
    "pga": ("golf", "pga"),
    "lpga": ("golf", "lpga"),
    "golf": ("golf", "pga"),
    "ufc": ("mma", "ufc"),
    "mma": ("mma", "ufc"),
}


KNOWN_SPORTS = {
    "baseball",
    "basketball",
    "football",
    "hockey",
    "soccer",
    "golf",
    "mma",
    "racing",
    "tennis",
}


def normalize_sport_league(sport: str, league: str) -> tuple[str, str]:
    """Resolve and validate sport and league parameters, accepting common aliases."""
    s_clean = sport.strip().lower() if sport else ""
    l_clean = league.strip().lower() if league else ""

    # Check league first in alias map
    if l_clean in SPORT_LEAGUE_MAP:
        return SPORT_LEAGUE_MAP[l_clean]
    # If both provided directly and sport is recognized
    if s_clean in KNOWN_SPORTS and l_clean:
        return s_clean, l_clean
    # Check sport in alias map if league is empty or generic
    if s_clean in SPORT_LEAGUE_MAP:
        return SPORT_LEAGUE_MAP[s_clean]

    raise ESPNValidationError(
        f"Unable to resolve sport/league for sport='{sport}', league='{league}'. "
        f"Supported leagues include: {', '.join(sorted(SPORT_LEAGUE_MAP.keys()))}"
    )


def _validate_base_url(
    url: str,
    allowed_hosts_str: str | None = None,
    check_dns: bool = False,
) -> str:
    """Validate target base URL against SSRF, loopback, private IPs, and DNS rebinding."""
    if not url:
        return settings.BASE_URL.rstrip("/")

    parsed = urlparse(url)
    if parsed.scheme.lower() != "https":
        raise ValueError("Only HTTPS is permitted for base URL.")

    hostname = parsed.hostname
    if not hostname:
        raise ValueError("Invalid base URL: missing hostname.")

    if (
        hostname in {"localhost", "127.0.0.1", "::1"}
        or hostname.endswith(".local")
        or hostname.endswith(".internal")
    ):
        raise ValueError(f"Blocked internal/loopback hostname in base URL: {hostname}")

    allowed_raw = allowed_hosts_str if allowed_hosts_str is not None else settings.ALLOWED_HOSTS
    if allowed_raw.strip():
        allowed = {h.strip().lower() for h in allowed_raw.split(",") if h.strip()}
        if hostname.lower() not in allowed:
            raise ValueError(f"Hostname '{hostname}' is not in allowed hosts allowlist.")

    try:
        ip = ipaddress.ip_address(hostname)
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or not ip.is_global
        ):
            raise ValueError(f"Blocked private/reserved IP address in base URL: {hostname}")
        return url.rstrip("/")
    except ValueError as e:
        if "Blocked" in str(e):
            raise

    if check_dns:
        _validate_hostname_dns(hostname)

    return url.rstrip("/")


def _validate_hostname_dns(hostname: str) -> tuple[str, ...]:
    """Validate resolved DNS IP addresses to defend against private IP binding and DNS rebinding.

    Returns the checked addresses in resolver order: the address itself for an IP literal,
    and an empty tuple for ``example.com`` and names under it, which skip DNS so placeholder
    URLs stay usable offline. ``SSRFSafeAsyncTransport`` connects only to these addresses.
    """
    # Allow canonical RFC 2606 reserved example domain for placeholder templates/tests
    if hostname == "example.com" or hostname.endswith(".example.com"):
        return ()

    try:
        ip = ipaddress.ip_address(hostname)
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or not ip.is_global
        ):
            raise ValueError(f"Blocked private/reserved IP address: {hostname}")
        return (str(ip),)
    except ValueError as e:
        if "Blocked" in str(e):
            raise

    try:
        resolved_addrs = socket.getaddrinfo(hostname, None)
    except socket.gaierror as exc:
        raise ValueError(f"Could not resolve hostname in base URL: {hostname}") from exc
    checked: list[str] = []
    for _, _, _, _, sockaddr in resolved_addrs:
        resolved_ip = ipaddress.ip_address(sockaddr[0])
        if (
            resolved_ip.is_private
            or resolved_ip.is_loopback
            or resolved_ip.is_link_local
            or resolved_ip.is_multicast
            or resolved_ip.is_reserved
            or not resolved_ip.is_global
        ):
            msg = f"Blocked hostname '{hostname}' resolving to private/reserved IP: {sockaddr[0]}"
            raise ValueError(msg)
        if str(resolved_ip) not in checked:
            checked.append(str(resolved_ip))
    if not checked:
        raise ValueError(f"Could not resolve hostname in base URL: {hostname}")
    return tuple(checked)


def _extract_id_from_ref(obj: Any) -> str | None:
    """Extract numeric or alphanumeric ID from a dictionary or Core API $ref URI string."""
    if not isinstance(obj, dict):
        return None
    if "id" in obj and obj["id"] is not None:
        return str(obj["id"])
    ref = obj.get("$ref")
    if isinstance(ref, str):
        path_part = ref.split("?")[0].rstrip("/")
        last_seg = path_part.split("/")[-1]
        if last_seg:
            return last_seg
    return None


def _clean_refs(obj: Any) -> Any:
    """Recursively strip $ref and links, converting reference dictionaries to id objects."""
    if isinstance(obj, list):
        return [_clean_refs(x) for x in obj]
    if isinstance(obj, dict):
        keys = set(obj.keys())
        if "$ref" in keys and keys.issubset({"$ref", "links", "id"}):
            ref_id = _extract_id_from_ref(obj)
            return {"id": ref_id} if ref_id else {}
        cleaned = {}
        for k, v in obj.items():
            if k in ("$ref", "links"):
                continue
            cleaned[k] = _clean_refs(v)
        return cleaned
    return obj


def _is_terminal_event(
    state: str | None,
    detail: str | None,
    completed: bool = False,
) -> bool:
    """Determine whether an event is completed, cancelled, postponed, or terminal."""
    if completed:
        return True
    stat = str(state or "").lower()
    det = str(detail or "").lower()
    if stat in ("post", "canceled", "cancelled", "postponed", "suspended"):
        return True
    if any(k in det for k in ("cancel", "postpone")):
        return True
    is_upcoming_or_live = stat in ("pre", "in") or any(
        term in stat for term in ("sched", "live", "progress")
    )
    is_final_detail = (
        det in ("final", "f")
        or det.startswith("final/")
        or det.startswith("final -")
        or det.startswith("final:")
    )
    if is_final_detail and not is_upcoming_or_live:
        return True
    return False


# ESPN's scoreboard date range form, ``dates=YYYYMMDD-YYYYMMDD`` (start and end inclusive).
# Source: https://github.com/pseudo-r/Public-ESPN-API (community reference; ESPN publishes no
# API docs), "Date-range regression, verified 2026-09-30" and issue #23: the Site v2 MLB and NFL
# scoreboards return HTTP 400 for this form, even for a same-day range, and the issue reports the
# same for every team sport tested (college football, NBA, WNBA, NHL, MLS); only golf ranges
# returned 200. The documented workaround is one ``dates=YYYYMMDD`` request per day, merged and
# deduplicated by event id, for inclusive ranges up to 31 days. So every sport fetches a range
# one day at a time, except the sports below, whose range form is documented to work.
_DATE_RANGE_RE = re.compile(r"(\d{8})-(\d{8})")
SCOREBOARD_RANGE_PASSTHROUGH_SPORTS = frozenset({"golf"})
SCOREBOARD_MAX_RANGE_DAYS = 31
_SCOREBOARD_RANGE_CONCURRENCY = 4


def _parse_yyyymmdd(value: str, label: str, raw: str) -> date:
    """Parse one YYYYMMDD end of a date range, naming the bad end on failure."""
    try:
        return datetime.strptime(value, "%Y%m%d").date()
    except ValueError:
        raise ESPNValidationError(
            f"Invalid {label} date {value!r} in dates range {raw!r}: not a real calendar date."
        ) from None


def parse_scoreboard_date_range(dates: str) -> tuple[date, date] | None:
    """Return the inclusive (start, end) of a ``YYYYMMDD-YYYYMMDD`` range, or None.

    A value with no hyphen (``20260919``) or ISO's two hyphens (``2026-09-19``) is a single
    date and returns None, so it keeps its existing handling. A value with exactly one hyphen
    is a range: both ends must be eight-digit real dates and the start must not be after the
    end, otherwise this raises ``ESPNValidationError``.
    """
    if dates.count("-") != 1:
        return None
    match = _DATE_RANGE_RE.fullmatch(dates)
    if match is None:
        raise ESPNValidationError(
            f"Invalid dates range {dates!r}: use YYYYMMDD-YYYYMMDD, e.g. 20260919-20260925, "
            "or a single YYYYMMDD date."
        )
    start = _parse_yyyymmdd(match.group(1), "start", dates)
    end = _parse_yyyymmdd(match.group(2), "end", dates)
    if start > end:
        raise ESPNValidationError(
            f"Invalid dates range {dates!r}: the start date is after the end date."
        )
    return start, end


_SINGLE_DATE_FORMATS = (
    (re.compile(r"\d{8}"), "%Y%m%d"),
    (re.compile(r"\d{4}-\d{2}-\d{2}"), "%Y-%m-%d"),
)


def validate_scoreboard_single_date(dates: str) -> None:
    """Refuse a ``YYYYMMDD`` or ``YYYY-MM-DD`` value that is not a real calendar date.

    Other values with no single hyphen (``2026``, ``today``) are left to ESPN as before.
    """
    for pattern, fmt in _SINGLE_DATE_FORMATS:
        if pattern.fullmatch(dates):
            try:
                datetime.strptime(dates, fmt)
            except ValueError:
                raise ESPNValidationError(
                    f"Invalid date {dates!r}: not a real calendar date. Use YYYYMMDD, "
                    "e.g. 20260919, or a range YYYYMMDD-YYYYMMDD."
                ) from None
            return


def scoreboard_dates_param(dates: str) -> tuple[str, tuple[date, date] | None]:
    """Validate a scoreboard ``dates`` value and return (the value to send, its range or None).

    A range is sent as is (golf) or split into days by the caller; a single date loses its
    hyphens, as ``YYYY-MM-DD`` always has. Bad ranges and impossible dates raise
    ``ESPNValidationError`` before any request.
    """
    date_range = parse_scoreboard_date_range(dates)
    if date_range is not None:
        return dates, date_range
    validate_scoreboard_single_date(dates)
    return dates.replace("-", ""), None


def scoreboard_range_days(start: date, end: date) -> int:
    """Return the number of days in a scoreboard range, refusing one over the day limit.

    Golf ranges are sent to ESPN as is and never reach this check.
    """
    days = (end - start).days + 1
    if days > SCOREBOARD_MAX_RANGE_DAYS:
        raise ESPNValidationError(
            f"Date range {start:%Y%m%d}-{end:%Y%m%d} spans {days} days; scoreboard "
            f"ranges are limited to {SCOREBOARD_MAX_RANGE_DAYS} days (golf excepted)."
        )
    return days


# ---- Connect to the checked IP --------------------------------------------------------
# The transport checks the host once per request and hands httpcore the addresses that
# passed; the network backend dials one of them, so httpcore never resolves the name
# again. The URL keeps the hostname, so the Host header, SNI and certificate
# verification all use the original name, and httpcore pools connections per hostname.

_PINNED_IPS: contextvars.ContextVar[dict[str, tuple[str, ...]] | None] = contextvars.ContextVar(
    "espn_pinned_ips", default=None
)


class _PinnedNetworkBackend(httpcore.AsyncNetworkBackend):
    """Dial only an address that passed ``_validate_hostname_dns`` for the requested host.

    The connect timeout httpcore passes in is one deadline for the whole call, shared by
    every checked address, not a fresh timeout per address: each attempt gets only the
    time left, and no further address is tried once it has run out.
    """

    def __init__(
        self,
        inner: httpcore.AsyncNetworkBackend | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._inner = inner or httpcore.AnyIOBackend()
        self._clock = clock

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        pins = _PINNED_IPS.get() or {}
        ips = pins.get(host.lower())
        if not ips:
            raise ESPNConnectionError(
                f"SSRF validation blocked request to {host}: no checked address"
            )
        deadline = None if timeout is None else self._clock() + timeout
        last: Exception | None = None
        for ip in ips:
            attempt_timeout = timeout
            if deadline is not None:
                remaining = deadline - self._clock()
                if last is not None and remaining <= 0:
                    break
                # The first address is always tried; later ones only while time is left.
                attempt_timeout = max(remaining, 0.0)
            try:
                return await self._inner.connect_tcp(
                    ip,
                    port,
                    timeout=attempt_timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError) as exc:
                last = exc
        assert last is not None
        raise last

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise ESPNConnectionError("SSRF validation blocked request: unix sockets are not allowed")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class SSRFSafeAsyncTransport(httpx.AsyncHTTPTransport):
    """Async transport that connects only to an address checked for the request's host.

    The hostname is resolved once per request, in a worker thread, and every address is
    checked. The connection pool is built with a network backend that dials only those
    addresses, in resolver order, so a second DNS answer cannot send the request
    somewhere unchecked. A host with no checked address (an ``example.com`` placeholder)
    is refused at connect. Unix sockets are refused. httpx ignores env proxies whenever a
    transport is passed (``allow_env_proxies = trust_env and transport is None``), so
    connections always go direct through the pin; egress-proxy deployments need a
    proxy-aware transport, which isn't provided.
    """

    def __init__(
        self,
        verify: ssl.SSLContext | str | bool = True,
        cert: Any = None,
        trust_env: bool = True,
        http1: bool = True,
        http2: bool = False,
        limits: httpx.Limits | None = None,
        retries: int = 0,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> None:
        limits = limits or httpx.Limits(max_connections=100, max_keepalive_connections=20)
        ssl_context = httpx.create_ssl_context(verify=verify, cert=cert, trust_env=trust_env)
        super().__init__(verify=ssl_context, limits=limits)
        # httpcore documents ``network_backend`` as a public AsyncConnectionPool argument
        # (https://www.encode.io/httpcore/network-backends/). httpx.AsyncHTTPTransport does
        # not take one, so the pool it serves requests through is rebuilt here with the
        # same settings plus the pinned backend.
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            keepalive_expiry=limits.keepalive_expiry,
            http1=http1,
            http2=http2,
            retries=retries,
            local_address=local_address,
            socket_options=socket_options,
            network_backend=_PinnedNetworkBackend(),
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Check the destination off the event loop, then connect only to a checked address."""
        # httpcore dials, and TLS checks, the ASCII (IDNA) form of the host, so the check
        # resolves that same name and the pin is keyed by it.
        hostname = request.url.raw_host.decode("ascii")
        if not hostname:
            return await super().handle_async_request(request)
        try:
            ips = await asyncio.to_thread(_validate_hostname_dns, hostname)
        except ValueError as exc:
            raise ESPNConnectionError(
                f"SSRF validation blocked request to {hostname}: {exc}"
            ) from exc
        token = _PINNED_IPS.set({hostname.lower(): ips})
        try:
            return await super().handle_async_request(request)
        finally:
            _PINNED_IPS.reset(token)


_NFL_LEADER_CATEGORY_MAP: dict[str, tuple[str | None, str]] = {
    "passing": ("offense", "passing.passingYards:desc"),
    "passingyards": ("offense", "passing.passingYards:desc"),
    "passingtouchdowns": ("offense", "passing.passingTouchdowns:desc"),
    "rushing": ("offense", "rushing.rushingYards:desc"),
    "rushingyards": ("offense", "rushing.rushingYards:desc"),
    "rushingtouchdowns": ("offense", "rushing.rushingTouchdowns:desc"),
    "receiving": ("offense", "receiving.receivingYards:desc"),
    "receivingyards": ("offense", "receiving.receivingYards:desc"),
    "receivingtouchdowns": ("offense", "receiving.receivingTouchdowns:desc"),
    "defensive": ("defense", "defensive.totalTackles:desc"),
    "tackles": ("defense", "defensive.totalTackles:desc"),
    "sacks": ("defense", "defensive.sacks:desc"),
    "interceptions": ("defense", "interceptions.interceptions:desc"),
    "kicking": ("specialTeams", "kicking.fieldGoalsMade:desc"),
    "punting": ("specialTeams", "punting.punts:desc"),
    "qbr": ("offense", "passing.QBR:desc"),
    "adjqbr": ("offense", "passing.adjQBR:desc"),
    "passerrating": ("offense", "passing.QBRating:desc"),
    "rating": ("offense", "passing.QBRating:desc"),
}

_SPORT_LEADER_CATEGORY_MAPS: dict[tuple[str, str], dict[str, tuple[str | None, str]]] = {
    ("football", "nfl"): _NFL_LEADER_CATEGORY_MAP,
    ("football", "college-football"): _NFL_LEADER_CATEGORY_MAP,
    ("basketball", "nba"): {
        "points": ("offensive", "offensive.avgPoints:desc"),
        "scoring": ("offensive", "offensive.avgPoints:desc"),
        "avgpoints": ("offensive", "offensive.avgPoints:desc"),
        "assists": ("offensive", "offensive.avgAssists:desc"),
        "avgassists": ("offensive", "offensive.avgAssists:desc"),
        "rebounds": ("general", "general.avgRebounds:desc"),
        "avgrebounds": ("general", "general.avgRebounds:desc"),
        "steals": ("defensive", "defensive.avgSteals:desc"),
        "avgsteals": ("defensive", "defensive.avgSteals:desc"),
        "blocks": ("defensive", "defensive.avgBlocks:desc"),
        "avgblocks": ("defensive", "defensive.avgBlocks:desc"),
        "threepointers": ("offensive", "offensive.threePointFieldGoalsMade:desc"),
    },
    ("baseball", "mlb"): {
        "batting": ("batting", "batting.avg:desc"),
        "battingaverage": ("batting", "batting.avg:desc"),
        "avg": ("batting", "batting.avg:desc"),
        "homeruns": ("batting", "batting.homeRuns:desc"),
        "hr": ("batting", "batting.homeRuns:desc"),
        "rbi": ("batting", "batting.runsBattedIn:desc"),
        "runs": ("batting", "batting.runs:desc"),
        "hits": ("batting", "batting.hits:desc"),
        "stolenbases": ("batting", "batting.stolenBases:desc"),
        "pitching": ("pitching", "pitching.ERA:asc"),
        "era": ("pitching", "pitching.ERA:asc"),
        "strikeouts": ("pitching", "pitching.strikeouts:desc"),
        "so": ("pitching", "pitching.strikeouts:desc"),
        "wins": ("pitching", "pitching.wins:desc"),
        "saves": ("pitching", "pitching.saves:desc"),
        "whip": ("pitching", "pitching.WHIP:asc"),
    },
    ("hockey", "nhl"): {
        "points": (None, "offensive.points:desc"),
        "goals": (None, "offensive.goals:desc"),
        "assists": (None, "offensive.assists:desc"),
        "penaltyminutes": (None, "penalties.penaltyMinutes:desc"),
        "plusminus": (None, "general.plusMinus:desc"),
    },
}


def _retry_after_seconds(response: httpx.Response) -> float | None:
    """Return the wait a ``Retry-After`` header asks for, or None if absent or malformed.

    RFC 9110 section 10.2.3 allows delta-seconds or an HTTP-date. A date is taken
    relative to now and a past date counts as zero; a negative number is malformed.
    """
    value = response.headers.get("Retry-After")
    if value is None:
        return None
    value = value.strip()
    if re.fullmatch(r"[0-9]+", value):
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


MAX_RETRY_AFTER_SECONDS = 120
"""Maximum ``Retry-After``, in seconds, that is honored in full.

A value at or under this limit is waited out. A larger value, or a header
that cannot be parsed, is hostile: the call raises ``ESPNRateLimitError``
at once and does not retry, so the client never waits less than the server
asked. This limit is not the request timeout.
"""

# Only these methods are retried on 429, 5xx, or a transport error.
_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# Request headers whose values are not secrets when an upstream error echoes them.
_UNSCRUBBED_REQUEST_HEADERS = frozenset(
    {
        "accept",
        "accept-encoding",
        "user-agent",
        "content-type",
        "content-length",
        "host",
    }
)
# Upstream error text included with 404, 429, other 4xx, and 5xx failures.
# The bound is the maximum length of that text, not of the whole exception.
_UPSTREAM_MESSAGE_MAX_CHARS = 300
_UPSTREAM_ELLIPSIS = "..."
_UPSTREAM_SECRET_MIN_CHARS = 8
_ESPN_COOKIE_ASSIGN = re.compile(
    r"(?i)(\b(?:espn_s2|swid)\b\"?\s*[=:]\s*)"
    r"(?:\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|[^\s;,]+)"
)
_COOKIE_HEADER = re.compile(r"(?i)(\b(?:set-cookie|cookie)\b\s*[:=]\s*)([^\r\n]+)")
_URL_QUERY_OR_USERINFO = re.compile(
    r"(?i)(https?://)"
    # Greedy through the last @ before the path, query, or fragment, so
    # user@corp:secret@host loses every credential and keeps the host.
    r"(?:[^/\s?#<>\"']*@)?"
    r"([^\s?#<>\"']+)"
    # The query runs to whitespace, a fragment, or a bracket. Quotes stay inside
    # it so access_token="value" is removed with the query, not left behind.
    r"(?:\?[^\s#<>]*)?"
)
# ASCII hostname characters only. IGNORECASE without ASCII also matches U+0130
# and U+212A, and lowercasing those can change string length.
_HOST_RUN = re.compile(r"[a-z0-9.-]+", re.IGNORECASE | re.ASCII)
_ESPN_PVT = "espn.pvt"
_HOST_LABEL = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-.")
# A raw JSON escape leaves n, t, or r glued to the next host run.
_JSON_ESCAPE_LETTERS = frozenset("ntr")
_BET_TYPE_ID = re.compile(r"[0-9]+")


def _upstream_error_message(base: str, response: httpx.Response) -> str:
    """Return ``base`` plus a bounded upstream detail when the body has one.

    The detail is whitespace-collapsed and at most ``_UPSTREAM_MESSAGE_MAX_CHARS``
    characters, cut with ``_UPSTREAM_ELLIPSIS`` past that. JSON uses a string
    ``message``, or ``error`` (or ``error.message`` when ``error`` is an object).
    Otherwise the response text is used. An empty or undecodable body leaves
    ``base`` unchanged. Cookie values, authorization values, URL queries, and
    ESPN internal ``*.espn.pvt`` hosts are not included. The full text is
    scrubbed and redacted before it is cut.
    """
    text, walk = _extract_upstream_text(response)
    if text is None:
        return base
    detail = _redact_full_then_bound(text, response, walk=walk)
    if not detail:
        return base
    return f"{base} Upstream: {detail}"


def _redact_full_then_bound(text: str, response: httpx.Response, *, walk: bool) -> str:
    """Scrub and redact ``text`` in full, then cap it.

    ``_scrub_upstream_text`` and ``redact_secrets`` scan linearly. ``redact_message``
    walks JSON and can recurse; if it does, or the parser already did, the linear
    redaction of the whole text is what gets capped. No path cuts first.
    """
    scrubbed = _scrub_upstream_text(text, response, walk=walk)
    redacted = redact_secrets(scrubbed)
    if walk:
        try:
            redacted = redact_message(redacted)
        except RecursionError:
            pass
    return _bound_upstream_text(redacted)


def _extract_upstream_text(response: httpx.Response) -> tuple[str | None, bool]:
    """Return the upstream sentence and whether a JSON walk is safe.

    The sentence is never truncated. ``json.loads`` raises ``RecursionError``
    (not ``JSONDecodeError``) on a nest such as a long run of ``[``, and a plain
    ``ValueError`` when an integer exceeds the int-string digit limit. Either
    text is returned with the walk disabled so the caller redacts it linearly,
    in full, before capping. A ``JSONDecodeError`` still allows the walk.
    """
    text = _decode_upstream_body(response)
    if text is None:
        return None, False
    content_type = response.headers.get("content-type", "")
    stripped = text.lstrip()
    if "json" in content_type.lower() or stripped.startswith(("{", "[")):
        try:
            parsed = json.loads(text)
        except RecursionError:
            return text, False
        except json.JSONDecodeError:
            parsed = None
        except ValueError:
            # An integer past the int-string digit limit. JSONDecodeError is a
            # ValueError subclass and is handled above, so this is the limit.
            return text, False
        if isinstance(parsed, dict):
            picked = _json_error_text(parsed)
            if picked is not None:
                return picked, True
    return text, True


def _decode_upstream_body(response: httpx.Response) -> str | None:
    """Decode the body as its declared charset, or UTF-8. Fail closed on binary."""
    content = response.content
    if not content or not content.strip():
        return None
    encoding = _declared_charset(response) or "utf-8"
    try:
        return content.decode(encoding)
    except (UnicodeDecodeError, LookupError):
        return None


def _declared_charset(response: httpx.Response) -> str | None:
    """Return the Content-Type charset, including names Python does not know."""
    content_type = response.headers.get("content-type", "")
    match = re.search(r"charset=\s*\"?([^\"\s;]+)", content_type, re.IGNORECASE)
    if match is None:
        return None
    return match.group(1)


def _json_error_text(body: dict[str, Any]) -> str | None:
    """Pick ``message``, else string ``error``, else ``error.message``."""
    message = body.get("message")
    if isinstance(message, str):
        return message
    error = body.get("error")
    if isinstance(error, str):
        return error
    if isinstance(error, dict):
        nested = error.get("message")
        if isinstance(nested, str):
            return nested
    return None


def _recorded_secret_pattern(response: httpx.Response) -> re.Pattern[str] | None:
    """One case-insensitive pattern for every recorded exchange value.

    Longer values come first so a shorter value cannot take a prefix of a longer one.
    """
    secrets = sorted(_upstream_secret_values(response), key=len, reverse=True)
    if not secrets:
        return None
    return re.compile("|".join(re.escape(value) for value in secrets), re.IGNORECASE)


def _sub_recorded_secrets(text: str, pattern: re.Pattern[str] | None) -> str:
    """Replace recorded values in ``text``. ``None`` means there are none."""
    if pattern is None:
        return text
    return pattern.sub(MASK, text)


def _scrub_json_strings(value: Any, pattern: re.Pattern[str] | None) -> Any:
    """Scrub every decoded string in a JSON object or array, keys included."""
    if isinstance(value, str):
        return _sub_recorded_secrets(value, pattern)
    if isinstance(value, list):
        return [_scrub_json_strings(item, pattern) for item in value]
    if isinstance(value, dict):
        return {
            _scrub_json_strings(key, pattern): _scrub_json_strings(item, pattern)
            for key, item in value.items()
        }
    return value


def _scrub_recorded_in_body(text: str, response: httpx.Response, *, walk: bool) -> str:
    """Scrub recorded values in ``text``.

    When ``walk`` is set and the body parses as a JSON object or array, each
    decoded string is scrubbed before it is serialized again. A parser or walk
    failure uses the raw text, which is the same linear scrub. ``json.loads``
    raises ``RecursionError`` (not ``ValueError``) on a deeply nested body, and
    that falls back to the linear scrub too.
    """
    pattern = _recorded_secret_pattern(response)
    if not walk:
        return _sub_recorded_secrets(text, pattern)
    parsed: Any = None
    try:
        parsed = json.loads(text)
    except (ValueError, RecursionError):
        parsed = None
    if isinstance(parsed, (dict, list)):
        try:
            return json.dumps(_scrub_json_strings(parsed, pattern))
        except RecursionError:
            return _sub_recorded_secrets(text, pattern)
    return _sub_recorded_secrets(text, pattern)


def _scrub_upstream_text(text: str, response: httpx.Response, *, walk: bool) -> str:
    """Drop echoed cookie, authorization, and query values from upstream text.

    Recorded values match without regard to case, so ``%2F`` and ``%2f`` are the
    same echo, and a JSON ``\\u`` escape is scrubbed after it is decoded. Longer
    values are tried first. The scan stays linear on the raw fallback. After
    queries are stripped, ESPN internal ``*.espn.pvt`` hosts are masked.
    """
    text = _scrub_recorded_in_body(text, response, walk=walk)
    text = _ESPN_COOKIE_ASSIGN.sub(rf"\1{MASK}", text)
    text = _COOKIE_HEADER.sub(rf"\1{MASK}", text)
    text = _URL_QUERY_OR_USERINFO.sub(r"\1\2", text)
    return _mask_espn_pvt_hosts(text)


def _ascii_lower(text: str) -> str:
    """Lowercase ASCII letters only, so the result stays the same length as ``text``."""
    return "".join(chr(ord(ch) + 32) if "A" <= ch <= "Z" else ch for ch in text)


def _mask_espn_pvt_hosts(text: str) -> str:
    """Mask ESPN internal ``*.espn.pvt`` hosts in ``text`` with a linear scan.

    Each maximal ASCII hostname-character run is visited once. Inside a run,
    ``espn.pvt`` is found with string search, including a leading-dot form such
    as ``.espn.pvt``. A host glued to a JSON escape letter (``\\nespn.pvt``) is
    masked while the escape stays in place.
    """

    def repl(match: re.Match[str]) -> str:
        run = match.group(0)
        start = match.start()
        if (
            start > 0
            and match.string[start - 1] == "\\"
            and run[0] in _JSON_ESCAPE_LETTERS
            and len(run) > 1
        ):
            return run[0] + _mask_espn_pvt_run(run[1:])
        return _mask_espn_pvt_run(run)

    return _HOST_RUN.sub(repl, text)


def _mask_espn_pvt_run(run: str) -> str:
    """Mask every ``espn.pvt`` host inside one ASCII hostname-character run."""
    lower = _ascii_lower(run)
    parts: list[str] = []
    cursor = 0
    search_from = 0
    needle_len = len(_ESPN_PVT)
    while True:
        found = lower.find(_ESPN_PVT, search_from)
        if found < 0:
            parts.append(run[cursor:])
            return "".join(parts)
        end = found + needle_len
        at_label_end = end == len(run) or run[end] == "."
        at_label_start = found == 0 or run[found - 1] in ".-"
        if not at_label_end or not at_label_start:
            search_from = found + 1
            continue
        start = found
        while start > cursor and _ascii_lower(run[start - 1]) in _HOST_LABEL:
            start -= 1
        parts.append(run[cursor:start])
        parts.append(MASK)
        cursor = end
        search_from = end


def _upstream_secret_values(response: httpx.Response) -> list[str]:
    """Values from this exchange that must not be repeated in the error string."""
    found: list[str] = []

    def add(value: str, minimum: int = _UPSTREAM_SECRET_MIN_CHARS) -> None:
        if len(value) < minimum or value in found:
            return
        found.append(value)
        encoded = urllib.parse.quote(value, safe="")
        if encoded != value and len(encoded) >= minimum and encoded not in found:
            found.append(encoded)

    request = response.request
    for name, value in request.headers.multi_items():
        if name.lower() in _UNSCRUBBED_REQUEST_HEADERS:
            continue
        add(value)
    cookie_header = request.headers.get("cookie")
    if cookie_header:
        add(cookie_header)
        for part in cookie_header.split(";"):
            if "=" in part:
                add(part.split("=", 1)[1].strip().strip('"'))
    authorization = request.headers.get("authorization")
    if authorization:
        add(authorization)
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() == "bearer" and token:
            add(token.strip())
    for header_value in response.headers.get_list("set-cookie"):
        add(header_value)
        pair = header_value.split(";", 1)[0]
        if "=" in pair:
            add(pair.split("=", 1)[1].strip().strip('"'))
    query = request.url.query.decode("ascii", errors="ignore")
    bare = query[1:] if query.startswith("?") else query
    if bare:
        add(bare, minimum=4)
        add("?" + bare, minimum=4)
    for _key, value in urllib.parse.parse_qsl(bare, keep_blank_values=False):
        add(value)
    return found


def _bound_upstream_text(text: str) -> str:
    """Collapse whitespace and keep at most ``_UPSTREAM_MESSAGE_MAX_CHARS``."""
    collapsed = " ".join(text.split())
    if not collapsed:
        return ""
    if len(collapsed) <= _UPSTREAM_MESSAGE_MAX_CHARS:
        return collapsed
    keep = _UPSTREAM_MESSAGE_MAX_CHARS - len(_UPSTREAM_ELLIPSIS)
    return collapsed[:keep] + _UPSTREAM_ELLIPSIS


class ESPNClient:
    """Hardened async client for querying ESPN public REST endpoints."""

    def __init__(
        self,
        base_url: str | None = None,
        core_base_url: str | None = None,
        timeout: float | None = None,
        max_retries: int | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        raw_url = (base_url or settings.BASE_URL).rstrip("/")
        self.base_url = _validate_base_url(raw_url, check_dns=False)
        raw_core_url = (core_base_url or settings.CORE_BASE_URL).rstrip("/")
        self.core_base_url = _validate_base_url(raw_core_url, check_dns=False)
        self.timeout = timeout if timeout is not None else settings.TIMEOUT_SECONDS
        self.max_retries = max_retries if max_retries is not None else settings.MAX_RETRIES
        self._custom_client = http_client
        self._client: httpx.AsyncClient | None = None

    async def get_client(self) -> httpx.AsyncClient:
        """Retrieve or initialize persistent AsyncClient pool."""
        if self._custom_client is not None:
            return self._custom_client
        if self._client is None or self._client.is_closed:
            headers = {
                "Accept": "application/json",
                "User-Agent": f"mcp-server-espn/{__version__}",
            }
            transport = SSRFSafeAsyncTransport(
                verify=True,
                limits=httpx.Limits(max_keepalive_connections=20, max_connections=50),
            )
            self._client = httpx.AsyncClient(
                base_url=self.base_url,
                headers=headers,
                timeout=httpx.Timeout(self.timeout),
                transport=transport,
            )
        return self._client

    async def close(self) -> None:
        """Close underlying connection pool."""
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    def sanitize_path_param(self, segment: str) -> str:
        """Encode path parameters to prevent directory traversal and injection."""
        return urllib.parse.quote(str(segment), safe="").replace("..", "%2E%2E")

    def _retry_delay(self, attempt: int, response: httpx.Response) -> float:
        """Seconds to wait before retrying a 429 or 5xx response.

        The longer of the jittered exponential backoff and a ``Retry-After`` at
        or under ``MAX_RETRY_AFTER_SECONDS``. A hostile header is rejected by
        the caller before this runs, so the wait is never shorter than the
        server asked.
        """
        backoff = float(2**attempt) + random.uniform(0.1, 0.5)
        retry_after = _retry_after_seconds(response)
        if retry_after is None:
            return backoff
        return max(backoff, retry_after)

    def _reject_hostile_retry_after(self, response: httpx.Response) -> None:
        """Fail at once when a present ``Retry-After`` is over the cap or unreadable."""
        if response.headers.get("Retry-After") is None:
            return
        seconds = _retry_after_seconds(response)
        if seconds is None or seconds > MAX_RETRY_AFTER_SECONDS:
            if response.status_code >= 500:
                raise ESPNConnectionError(
                    _upstream_error_message(
                        f"HTTP {response.status_code}: Upstream server error.",
                        response,
                    )
                )
            raise ESPNRateLimitError(
                _upstream_error_message(
                    f"HTTP {response.status_code}: Retry-After exceeds "
                    f"{MAX_RETRY_AFTER_SECONDS}s or cannot be parsed.",
                    response,
                )
            )

    async def request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json_data: dict[str, Any] | None = None,
        base_url: str | None = None,
    ) -> dict[str, Any]:
        """Execute request with backoff. Only idempotent methods are retried."""
        client = await self.get_client()
        target_base = (base_url or self.base_url).rstrip("/")
        url = f"{target_base}/{path.lstrip('/')}"
        last_exception: Exception | None = None
        idempotent = method.upper() in _IDEMPOTENT_METHODS

        # Filter out None values from params
        clean_params = {k: v for k, v in (params or {}).items() if v is not None}

        for attempt in range(self.max_retries + 1):
            try:
                response = await client.request(
                    method=method,
                    url=url,
                    params=clean_params,
                    json=json_data,
                )

                if response.status_code == 404:
                    raise ESPNNotFoundError(
                        _upstream_error_message(
                            f"HTTP 404: ESPN resource at '{path}' not found.",
                            response,
                        )
                    )

                if response.status_code == 429 or response.status_code >= 500:
                    self._reject_hostile_retry_after(response)

                if response.status_code == 429:
                    if idempotent and attempt < self.max_retries:
                        await asyncio.sleep(self._retry_delay(attempt, response))
                        continue
                    raise ESPNRateLimitError(
                        _upstream_error_message(
                            "HTTP 429: Rate limit exceeded after retries.",
                            response,
                        )
                    )

                if response.status_code >= 500:
                    if idempotent and attempt < self.max_retries:
                        await asyncio.sleep(self._retry_delay(attempt, response))
                        continue
                    raise ESPNConnectionError(
                        _upstream_error_message(
                            f"HTTP {response.status_code}: Upstream server error.",
                            response,
                        )
                    )

                if 400 <= response.status_code < 500:
                    raise ESPNValidationError(
                        _upstream_error_message(
                            f"HTTP {response.status_code}: ESPN rejected the request for '{path}'.",
                            response,
                        )
                    )

                response.raise_for_status()
                if not response.content:
                    return {}
                return response.json()  # type: ignore[no-any-return]

            except httpx.RequestError as exc:
                last_exception = exc
                if idempotent and attempt < self.max_retries:
                    await asyncio.sleep((2**attempt) + random.uniform(0.1, 0.5))
                    continue
                break

        raise ESPNConnectionError(f"Request failed: {redact_secrets(str(last_exception))}")

    # =========================================================================
    # High-level ESPN domain methods
    # =========================================================================

    async def get_scoreboard(
        self,
        sport: str,
        league: str,
        dates: str | None = None,
        week: int | None = None,
        season_type: int | None = None,
        group: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Fetch live scoreboard, game states, broadcasts, and probables.

        ``dates`` is one date (``YYYYMMDD``, or ``YYYY-MM-DD``) or an inclusive range in ESPN's
        ``YYYYMMDD-YYYYMMDD`` form. ESPN rejects that range form on team-sport scoreboards, so
        for every sport except golf a range of up to 31 days is fetched one day at a time and
        the events are merged in date order, without duplicate event IDs. ``limit`` applies to
        each day, and the first failed day cancels the remaining days and fails the call. Golf,
        where ESPN's range form works, receives the validated range as its ``dates`` parameter
        unchanged.
        """
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        date_range: tuple[date, date] | None = None
        params: dict[str, Any] = {"limit": limit}
        if dates:
            params["dates"], date_range = scoreboard_dates_param(dates)
        if week is not None:
            params["week"] = week
        if season_type is not None:
            params["seasontype"] = season_type
        if group:
            params["groups"] = group

        raw = await self._request_scoreboard(s, s_san, lg_san, params, date_range)
        result = self._format_scoreboard(raw, s, lg)
        if date_range is not None:
            result["date_range"] = {
                "start": date_range[0].strftime("%Y%m%d"),
                "end": date_range[1].strftime("%Y%m%d"),
            }
        return result

    async def _request_scoreboard(
        self,
        s: str,
        s_san: str,
        lg_san: str,
        params: dict[str, Any],
        date_range: tuple[date, date] | None,
    ) -> dict[str, Any]:
        """GET the scoreboard once, or day by day for a range outside golf."""
        if date_range is not None and s not in SCOREBOARD_RANGE_PASSTHROUGH_SPORTS:
            return await self._request_scoreboard_days(s_san, lg_san, params, *date_range)
        return await self.request(
            "GET", f"apis/site/v2/sports/{s_san}/{lg_san}/scoreboard", params=params
        )

    async def _request_scoreboard_days(
        self, s_san: str, lg_san: str, params: dict[str, Any], start: date, end: date
    ) -> dict[str, Any]:
        """GET one scoreboard per day from start to end and merge the events by event ID."""
        days = scoreboard_range_days(start, end)
        gate = asyncio.Semaphore(_SCOREBOARD_RANGE_CONCURRENCY)
        # One failed day fails the whole range, so the first error cancels every other day at
        # once, whether it is waiting for a slot or in flight: no request or retry starts after
        # it. Every task is awaited before the call returns or raises, so none outlives it.
        tasks: list[asyncio.Task[dict[str, Any]]] = []
        failures: list[Exception] = []

        async def fetch_day(day: date) -> dict[str, Any]:
            try:
                async with gate:
                    day_params = {**params, "dates": day.strftime("%Y%m%d")}
                    return await self.request(
                        "GET",
                        f"apis/site/v2/sports/{s_san}/{lg_san}/scoreboard",
                        params=day_params,
                    )
            except Exception as exc:
                if not failures:
                    failures.append(exc)
                    current = asyncio.current_task()
                    for task in tasks:
                        if task is not current:
                            task.cancel()
                raise

        tasks.extend(
            asyncio.create_task(fetch_day(start + timedelta(days=offset))) for offset in range(days)
        )
        try:
            results = await asyncio.gather(*tasks, return_exceptions=True)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        if failures:
            raise failures[0]
        pages = [page for page in results if not isinstance(page, BaseException)]
        events: list[Any] = []
        seen: set[str] = set()
        for page in pages:
            page_events = page.get("events")
            for ev in page_events if isinstance(page_events, list) else []:
                if not isinstance(ev, dict):
                    continue
                ev_id = ev.get("id")
                if ev_id is not None:
                    if str(ev_id) in seen:
                        continue
                    seen.add(str(ev_id))
                events.append(ev)
        return {"events": events}

    async def _safe_enrich(self, coro: Awaitable[Any]) -> Any:
        """Execute an optional secondary enrichment coroutine, returning None on failure."""
        try:
            return await asyncio.wait_for(coro, timeout=self.timeout)
        except (asyncio.CancelledError, KeyboardInterrupt):
            raise
        except Exception:
            return None

    async def _request_event_summary(
        self, s_san: str, lg_san: str, event_id: str
    ) -> dict[str, Any]:
        """GET the site summary for one event; a 404 names the event ID and where to find one."""
        try:
            return await self.request(
                "GET", f"apis/site/v2/sports/{s_san}/{lg_san}/summary", params={"event": event_id}
            )
        except ESPNNotFoundError as exc:
            message = (
                f"{exc.message} No event with event_id {event_id!r} was found. Get valid "
                "event IDs from the scoreboard for that date, or the team's schedule "
                "(postseason: season_type=3)."
            )
        raise ESPNNotFoundError(message) from None

    async def get_game_summary(
        self,
        sport: str,
        league: str,
        event_id: str,
    ) -> dict[str, Any]:
        """Fetch full game summary, betting lines (pickcenter), predictor, and series."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        raw = await self._request_event_summary(s_san, lg_san, event_id)
        if not raw.get("predictor") and s in ("football", "basketball"):
            pred_res = await self._safe_enrich(self.get_game_predictor(s, lg, event_id))
            if isinstance(pred_res, dict) and pred_res.get("predictor"):
                p = pred_res["predictor"]
                raw["predictor"] = p.get("predictor", p) if isinstance(p, dict) else p
        ats_raw = raw.get("againstTheSpread")
        if isinstance(ats_raw, list):
            header = raw.get("header")
            header_dict = header if isinstance(header, dict) else {}
            season_info = header_dict.get("season")
            season_dict = season_info if isinstance(season_info, dict) else {}
            raw_yr = season_dict.get("year")
            raw_type = season_dict.get("type")
            season_yr: int | None = None
            season_type: int | None = None
            if raw_yr is not None and raw_type is not None:
                try:
                    season_yr = int(raw_yr)
                    season_type = int(raw_type)
                except (ValueError, TypeError):
                    season_yr = None
                    season_type = None

            if season_yr is not None and season_type is not None:
                targets: list[tuple[dict[str, Any], str]] = []
                for ats_item in ats_raw:
                    if isinstance(ats_item, dict) and not ats_item.get("record"):
                        t_obj = ats_item.get("team")
                        t_id = (
                            str(t_obj.get("id"))
                            if isinstance(t_obj, dict) and t_obj.get("id")
                            else ""
                        )
                        if t_id:
                            targets.append((ats_item, t_id))
                if targets:
                    results = await asyncio.gather(
                        *(
                            self._enrich_ats_record(s_san, lg_san, season_yr, season_type, t_id)
                            for _, t_id in targets
                        ),
                        return_exceptions=True,
                    )
                    for (item, _), rec_res in zip(targets, results, strict=True):
                        if isinstance(rec_res, str) and rec_res:
                            item["record"] = rec_res
        return self._format_game_summary(raw, s, lg, event_id)

    async def _enrich_ats_record(
        self, sport: str, league: str, season: int, season_type: int, team_id: str
    ) -> str | None:
        """Fetch team ATS spread record from core odds-records if available."""
        raw = await self._safe_enrich(
            self.request(
                "GET",
                f"v2/sports/{sport}/leagues/{league}/seasons/{season}/types/{season_type}/teams/{team_id}/odds-records",
                base_url=self.core_base_url,
            )
        )
        if isinstance(raw, dict):
            items = raw.get("items")
            if isinstance(items, list):
                for it in items:
                    if isinstance(it, dict) and it.get("type") in ("spreadOverall", "atsOverall"):
                        stats_raw = it.get("stats")
                        if not isinstance(stats_raw, list):
                            continue
                        stats_dict = {
                            str(s.get("displayName") or s.get("type") or s.get("abbreviation")): (
                                s.get("displayValue") or s.get("value")
                            )
                            for s in stats_raw
                            if isinstance(s, dict)
                        }
                        raw_w = stats_dict.get("Wins") or stats_dict.get("W")
                        raw_l = stats_dict.get("Losses") or stats_dict.get("L")
                        if raw_w is None and raw_l is None:
                            continue
                        w = raw_w if raw_w is not None else "0"
                        l_val = raw_l if raw_l is not None else "0"
                        raw_p = (
                            stats_dict.get("Pushes")
                            or stats_dict.get("Ties")
                            or stats_dict.get("T")
                        )
                        p = raw_p if raw_p is not None else "0"
                        try:
                            w_int = int(float(str(w)))
                            l_int = int(float(str(l_val)))
                            p_int = int(float(str(p)))
                            return f"{w_int}-{l_int}-{p_int}"
                        except (ValueError, TypeError):
                            return f"{w}-{l_val}-{p}"
        return None

    async def get_player_stats(
        self,
        sport: str,
        league: str,
        event_id: str,
    ) -> dict[str, Any]:
        """Extract individual player boxscores and performance metrics for a game."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        raw = await self._request_event_summary(s_san, lg_san, event_id)
        position_map: dict[str, str] = {}
        box_raw = raw.get("boxscore") if isinstance(raw, dict) else {}
        box_dict = box_raw if isinstance(box_raw, dict) else {}
        box_players_raw = box_dict.get("players")
        box_players: list[Any] = box_players_raw if isinstance(box_players_raw, list) else []
        team_ids: list[str] = []
        for group in box_players:
            if not isinstance(group, dict):
                continue
            t_info = group.get("team")
            tid = str(t_info.get("id") or "") if isinstance(t_info, dict) else ""
            if not tid or tid in team_ids:
                continue
            needs_pos = False
            stats_raw = group.get("statistics")
            if isinstance(stats_raw, list):
                for stat_cat in stats_raw:
                    if not isinstance(stat_cat, dict):
                        continue
                    aths_raw = stat_cat.get("athletes")
                    if isinstance(aths_raw, list):
                        for a_entry in aths_raw:
                            if isinstance(a_entry, dict):
                                a_info = a_entry.get("athlete")
                                if isinstance(a_info, dict):
                                    a_pos = a_info.get("position")
                                    has_pos = (
                                        bool(a_pos.get("abbreviation"))
                                        if isinstance(a_pos, dict)
                                        else bool(a_pos)
                                    )
                                    if not has_pos:
                                        needs_pos = True
                                        break
                    if needs_pos:
                        break
            if needs_pos:
                team_ids.append(tid)

        if team_ids:
            roster_coros = [
                self._safe_enrich(
                    self.request(
                        "GET",
                        f"apis/site/v2/sports/{s_san}/{lg_san}/teams/{self.sanitize_path_param(tid)}/roster",
                    )
                )
                for tid in team_ids
            ]
            rosters = await asyncio.gather(*roster_coros)
            for r_data in rosters:
                if isinstance(r_data, dict):
                    ath_groups = r_data.get("athletes")
                    if isinstance(ath_groups, list):
                        for grp in ath_groups:
                            if isinstance(grp, dict):
                                items = grp.get("items")
                                if isinstance(items, list):
                                    for ath in items:
                                        if isinstance(ath, dict):
                                            aid = str(ath.get("id") or "")
                                            p_info = ath.get("position")
                                            if isinstance(p_info, dict):
                                                pos_abbr = (
                                                    str(p_info["abbreviation"])
                                                    if p_info.get("abbreviation")
                                                    else None
                                                )
                                            elif p_info:
                                                pos_abbr = str(p_info)
                                            else:
                                                pos_abbr = None
                                            if aid and pos_abbr:
                                                position_map[aid] = pos_abbr

        return self._format_player_stats(raw, s, lg, event_id, position_map=position_map)

    async def get_standings(
        self,
        sport: str,
        league: str,
        season: int | None = None,
    ) -> dict[str, Any]:
        """Fetch division, conference, and overall standings."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        params: dict[str, Any] = {}
        if season is not None:
            params["season"] = season
        raw = await self.request("GET", f"apis/v2/sports/{s_san}/{lg_san}/standings", params=params)
        return self._format_standings(raw, s, lg, requested_season=season)

    async def get_news(
        self,
        sport: str,
        league: str,
        limit: int = 10,
    ) -> dict[str, Any]:
        """Fetch latest headlines, breaking news, and injuries."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        raw = await self.request(
            "GET", f"apis/site/v2/sports/{s_san}/{lg_san}/news", params={"limit": limit}
        )
        return self._format_news(raw, s, lg)

    async def get_rankings(
        self,
        sport: str,
        league: str,
    ) -> dict[str, Any]:
        """Fetch Top 25 national polls (AP Poll, Coaches Poll, CFP) or World Rankings (Golf)."""
        s, lg = normalize_sport_league(sport, league)
        if s == "golf" and lg == "lpga":
            raise ESPNValidationError(
                "LPGA rankings are not published by ESPN. "
                "World Rankings are only available for men's golf (league='pga' or 'all')."
            )
        s_san = self.sanitize_path_param(s)
        lg_san = "all" if s == "golf" else self.sanitize_path_param(lg)
        raw = await self.request("GET", f"apis/site/v2/sports/{s_san}/{lg_san}/rankings")
        return self._format_rankings(raw, s, lg)

    async def get_team_roster(
        self,
        sport: str,
        league: str,
        team_id: str,
    ) -> dict[str, Any]:
        """Fetch active team roster and injury designations by position."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        t_san = self.sanitize_path_param(team_id)
        raw = await self.request(
            "GET", f"apis/site/v2/sports/{s_san}/{lg_san}/teams/{t_san}/roster"
        )
        return self._format_team_roster(raw, s, lg, team_id)

    async def get_team_depth_chart(
        self,
        sport: str,
        league: str,
        team_id: str,
    ) -> dict[str, Any]:
        """Fetch team depth chart (starters and backup positional hierarchy)."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        t_san = self.sanitize_path_param(team_id)
        raw, roster_data = await asyncio.gather(
            self.request("GET", f"apis/site/v2/sports/{s_san}/{lg_san}/teams/{t_san}/depthcharts"),
            self._safe_enrich(
                self.request("GET", f"apis/site/v2/sports/{s_san}/{lg_san}/teams/{t_san}/roster")
            ),
        )
        jersey_map: dict[str, str] = {}
        if isinstance(roster_data, dict):
            athletes = roster_data.get("athletes")
            if isinstance(athletes, list):
                for group in athletes:
                    if isinstance(group, dict):
                        items = group.get("items")
                        if isinstance(items, list):
                            for ath in items:
                                if isinstance(ath, dict):
                                    aid = str(ath.get("id") or "")
                                    j = ath.get("jersey") or ath.get("displayJersey")
                                    if aid and j is not None:
                                        jersey_map[aid] = str(j)
        return self._format_depth_chart(raw, s, lg, team_id, jersey_map=jersey_map)

    async def get_team_schedule(
        self,
        sport: str,
        league: str,
        team_id: str,
        season: int | None = None,
        season_type: int | None = None,
    ) -> dict[str, Any]:
        """Fetch full team season schedule and past game results.

        Without ``season_type`` ESPN returns the regular season only; ``season_type=3``
        (``seasontype``) returns that season's postseason games instead.
        """
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        t_san = self.sanitize_path_param(team_id)
        params: dict[str, Any] = {}
        if season is not None:
            params["season"] = season
        if season_type is not None:
            params["seasontype"] = season_type
        raw = await self.request(
            "GET", f"apis/site/v2/sports/{s_san}/{lg_san}/teams/{t_san}/schedule", params=params
        )
        return self._format_team_schedule(raw, s, lg, team_id)

    async def get_athlete_overview(
        self,
        sport: str,
        league: str,
        athlete_id: str,
    ) -> dict[str, Any]:
        """Fetch athlete biographical profile, season splits, and game log."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        a_san = self.sanitize_path_param(athlete_id)
        raw = await self.request(
            "GET", f"apis/common/v3/sports/{s_san}/{lg_san}/athletes/{a_san}/overview"
        )
        return self._format_athlete_overview(raw, s, lg, athlete_id)

    async def search(
        self,
        query: str,
        type: str = "player",
        limit: int = 5,
    ) -> dict[str, Any]:
        """Search ESPN's entity index by name for athletes, teams, or leagues."""
        params: dict[str, Any] = {
            "query": query,
            "type": type,
            "limit": limit,
        }
        raw = await self.request("GET", "apis/common/v3/search", params=params)
        return self._format_search(raw, query, type)

    async def list_teams(
        self,
        sport: str,
        league: str,
    ) -> dict[str, Any]:
        """Fetch all teams in a given sport and league."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        raw = await self.request("GET", f"apis/site/v2/sports/{s_san}/{lg_san}/teams")
        return self._format_teams_list(raw, s, lg)

    async def get_team(
        self,
        sport: str,
        league: str,
        team_id: str,
    ) -> dict[str, Any]:
        """Fetch detailed information for a single team."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        t_san = self.sanitize_path_param(team_id)
        raw = await self.request("GET", f"apis/site/v2/sports/{s_san}/{lg_san}/teams/{t_san}")
        formatted = self._format_team_detail(raw, s, lg, team_id)
        t_raw = raw.get("team", raw) if isinstance(raw, dict) else {}
        t_obj = t_raw if isinstance(t_raw, dict) else {}
        raw_venue = t_obj.get("venue") or (raw.get("venue") if isinstance(raw, dict) else None)
        needs_venue = formatted.get("venue") is None or raw_venue is None
        needs_next_event = formatted.get("next_event") is None

        if needs_venue or needs_next_event:
            sched = await self._safe_enrich(self.get_team_schedule(s, lg, team_id))
            if isinstance(sched, dict):
                home_v = sched.get("home_venue")
                if home_v and needs_venue:
                    formatted["venue"] = home_v
                if needs_next_event:
                    for game in sched.get("games", []):
                        g_stat = str(game.get("status") or "").lower()
                        is_upcoming_or_live = g_stat in ("pre", "in") or any(
                            term in g_stat for term in ("sched", "live", "progress")
                        )
                        is_terminal = _is_terminal_event(
                            game.get("status"),
                            game.get("detail"),
                            completed=bool(game.get("completed")),
                        )
                        if not is_terminal and is_upcoming_or_live:
                            formatted["next_event"] = {
                                "id": game.get("event_id"),
                                "name": game.get("matchup"),
                                "date": game.get("date"),
                            }
                            break
        return formatted

    async def get_team_statistics(
        self,
        sport: str,
        league: str,
        team_id: str,
    ) -> dict[str, Any]:
        """Fetch team and opponent season statistics."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        t_san = self.sanitize_path_param(team_id)
        raw = await self.request(
            "GET", f"apis/site/v2/sports/{s_san}/{lg_san}/teams/{t_san}/statistics"
        )
        return self._format_team_statistics(raw, s, lg, team_id)

    async def get_transactions(
        self,
        sport: str,
        league: str,
        limit: int = 25,
    ) -> dict[str, Any]:
        """Fetch recent league player transactions."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        params: dict[str, Any] = {"limit": limit}
        raw = await self.request(
            "GET", f"apis/site/v2/sports/{s_san}/{lg_san}/transactions", params=params
        )
        return self._format_transactions(raw, s, lg)

    async def get_athlete_bio(
        self,
        sport: str,
        league: str,
        athlete_id: str,
    ) -> dict[str, Any]:
        """Fetch athlete biographical data (birthplace, college, draft, metrics)."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        aid_san = self.sanitize_path_param(athlete_id)
        raw = await self.request(
            "GET", f"apis/common/v3/sports/{s_san}/{lg_san}/athletes/{aid_san}/bio"
        )
        return self._format_athlete_bio(raw, s, lg, athlete_id)

    async def get_athlete_stats(
        self,
        sport: str,
        league: str,
        athlete_id: str,
        season: int | None = None,
    ) -> dict[str, Any]:
        """Fetch athlete career and season statistical splits and totals."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        aid_san = self.sanitize_path_param(athlete_id)
        params = {"season": season} if season is not None else None
        raw = await self.request(
            "GET",
            f"apis/common/v3/sports/{s_san}/{lg_san}/athletes/{aid_san}/stats",
            params=params,
        )
        return self._format_athlete_stats(raw, s, lg, athlete_id, season)

    async def get_athlete_gamelog(
        self,
        sport: str,
        league: str,
        athlete_id: str,
        season: int | None = None,
    ) -> dict[str, Any]:
        """Fetch game-by-game performance log for an athlete."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        aid_san = self.sanitize_path_param(athlete_id)
        params = {"season": season} if season is not None else None
        raw = await self.request(
            "GET",
            f"apis/common/v3/sports/{s_san}/{lg_san}/athletes/{aid_san}/gamelog",
            params=params,
        )
        return self._format_athlete_gamelog(raw, s, lg, athlete_id, season)

    async def get_athlete_splits(
        self,
        sport: str,
        league: str,
        athlete_id: str,
        season: int | None = None,
    ) -> dict[str, Any]:
        """Fetch situational split statistics for an athlete."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        aid_san = self.sanitize_path_param(athlete_id)
        params = {"season": season} if season is not None else None
        raw = await self.request(
            "GET",
            f"apis/common/v3/sports/{s_san}/{lg_san}/athletes/{aid_san}/splits",
            params=params,
        )
        return self._format_athlete_splits(raw, s, lg, athlete_id, season)

    async def get_leaders_by_athlete(
        self,
        sport: str,
        league: str,
        limit: int = 10,
        category: str | None = None,
        sort: str | None = None,
    ) -> dict[str, Any]:
        """Fetch statistical leaderboards by athlete across a league."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        params: dict[str, Any] = {"limit": limit}
        if category:
            cat_clean = category.lower().replace("_", "").replace("-", "")
            league_map = _SPORT_LEADER_CATEGORY_MAPS.get((s, lg))
            if league_map and cat_clean in league_map:
                mapped_cat, mapped_sort = league_map[cat_clean]
                if mapped_cat:
                    params["category"] = mapped_cat
                if not sort:
                    params["sort"] = mapped_sort
            else:
                params["category"] = category
        if sort and "sort" not in params:
            params["sort"] = sort
        raw = await self.request(
            "GET",
            f"apis/common/v3/sports/{s_san}/{lg_san}/statistics/byathlete",
            params=params,
        )
        return self._format_leaders_by_athlete(raw, s, lg, limit=limit)

    async def get_leaders_by_team(
        self,
        sport: str,
        league: str,
        limit: int = 10,
        category: str | None = None,
        sort: str | None = None,
    ) -> dict[str, Any]:
        """Fetch statistical leaderboards by team across a league."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        params: dict[str, Any] = {"limit": limit}
        if category:
            cat_clean = category.lower().replace("_", "").replace("-", "")
            league_map = _SPORT_LEADER_CATEGORY_MAPS.get((s, lg))
            if league_map and cat_clean in league_map:
                mapped_cat, mapped_sort = league_map[cat_clean]
                if mapped_cat:
                    params["category"] = mapped_cat
                if not sort:
                    params["sort"] = mapped_sort
            else:
                params["category"] = category
        if sort and "sort" not in params:
            params["sort"] = sort
        raw = await self.request(
            "GET",
            f"apis/common/v3/sports/{s_san}/{lg_san}/statistics/byteam",
            params=params,
        )
        return self._format_leaders_by_team(raw, s, lg, limit=limit)

    async def get_league_groups(
        self,
        sport: str,
        league: str,
    ) -> dict[str, Any]:
        """Fetch league division, conference, and group hierarchy."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        raw = await self.request("GET", f"apis/site/v2/sports/{s_san}/{lg_san}/groups")
        return self._format_league_groups(raw, s, lg)

    async def get_league_events(
        self,
        sport: str,
        league: str,
        dates: str | None = None,
    ) -> dict[str, Any]:
        """Fetch the league's current scheduled events from ESPN's Site v2 ``/events`` route.

        That route ignores ``dates`` (verified live on 2026-10-21) and returns the current events
        whatever date is asked for, and the league scoreboard returns a different event shape.
        So a call with ``dates`` validates it as the scoreboard does, then raises
        ``ESPNValidationError`` without any request, pointing to the scoreboard with the same
        value as ``date``. A call without ``dates`` reads ``/events`` as before.
        """
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        if not dates:
            params = {"dates": dates} if dates is not None else None
            raw = await self.request(
                "GET", f"apis/site/v2/sports/{s_san}/{lg_san}/events", params=params
            )
            return self._format_league_events(raw, s, lg, dates)
        _, date_range = scoreboard_dates_param(dates)
        if date_range is not None and s not in SCOREBOARD_RANGE_PASSTHROUGH_SPORTS:
            scoreboard_range_days(*date_range)
        raise ESPNValidationError(
            "Date filtering is not supported on league events: ESPN's league events route "
            "ignores dates. Get the games for that date or range from the scoreboard instead, "
            f"with sport={s!r}, league={lg!r}, date={dates!r}; it returns the full scoreboard "
            "event shape. Omit dates here for the league's current events."
        )

    async def get_league_draft(
        self,
        sport: str,
        league: str,
        season: int | None = None,
    ) -> dict[str, Any]:
        """Fetch league draft rounds, selections, and picks."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        params = {"season": season} if season is not None else None
        raw = await self.request(
            "GET", f"apis/site/v2/sports/{s_san}/{lg_san}/draft", params=params
        )
        return self._format_league_draft(raw, s, lg, season)

    async def get_scoreboard_header(
        self,
        sport: str = "football",
        league: str = "nfl",
    ) -> dict[str, Any]:
        """Fetch live ticker scoreboard header data."""
        s, lg = normalize_sport_league(sport, league)
        params = {"sport": s, "league": lg}
        raw = await self.request("GET", "apis/v2/scoreboard/header", params=params)
        return self._format_scoreboard_header(raw, s, lg)

    async def get_event_odds(
        self,
        sport: str,
        league: str,
        event_id: str,
        competition_id: str | None = None,
    ) -> dict[str, Any]:
        """Fetch provider sports betting odds, spreads, and moneylines."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        eid_san = self.sanitize_path_param(event_id)
        cid = competition_id or event_id
        cid_san = self.sanitize_path_param(cid)
        raw = await self.request(
            "GET",
            f"v2/sports/{s_san}/leagues/{lg_san}/events/{eid_san}/competitions/{cid_san}/odds",
            base_url=self.core_base_url,
        )
        return self._format_event_odds(raw, s, lg, event_id, cid)

    async def get_play_by_play(
        self,
        sport: str,
        league: str,
        event_id: str,
        competition_id: str | None = None,
        limit: int = 50,
        page: int = 1,
    ) -> dict[str, Any]:
        """Fetch granular game play-by-play sequence with downs, clocks, and yardage."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        eid_san = self.sanitize_path_param(event_id)
        cid = competition_id or event_id
        cid_san = self.sanitize_path_param(cid)
        params = {"limit": limit, "page": page}
        raw = await self.request(
            "GET",
            f"v2/sports/{s_san}/leagues/{lg_san}/events/{eid_san}/competitions/{cid_san}/plays",
            params=params,
            base_url=self.core_base_url,
        )
        return self._format_play_by_play(raw, s, lg, event_id, cid)

    async def get_game_situation(
        self,
        sport: str,
        league: str,
        event_id: str,
        competition_id: str | None = None,
    ) -> dict[str, Any]:
        """Fetch real-time in-game situation (down, distance, yardline, possession, red zone)."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        eid_san = self.sanitize_path_param(event_id)
        cid = competition_id or event_id
        cid_san = self.sanitize_path_param(cid)
        raw = await self.request(
            "GET",
            f"v2/sports/{s_san}/leagues/{lg_san}/events/{eid_san}/competitions/{cid_san}/situation",
            base_url=self.core_base_url,
        )
        return self._format_game_situation(raw, s, lg, event_id, cid)

    async def get_win_probabilities(
        self,
        sport: str,
        league: str,
        event_id: str,
        competition_id: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Fetch high-density win probability timeline curve samples."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        eid_san = self.sanitize_path_param(event_id)
        cid = competition_id or event_id
        cid_san = self.sanitize_path_param(cid)
        params = {"limit": limit}
        raw = await self.request(
            "GET",
            f"v2/sports/{s_san}/leagues/{lg_san}/events/{eid_san}/competitions/{cid_san}/probabilities",
            params=params,
            base_url=self.core_base_url,
        )
        return self._format_win_probabilities(raw, s, lg, event_id, cid)

    async def get_game_predictor(
        self,
        sport: str,
        league: str,
        event_id: str,
        competition_id: str | None = None,
    ) -> dict[str, Any]:
        """Fetch ESPN predictive matchup model win percentages and projected margins."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        eid_san = self.sanitize_path_param(event_id)
        cid = competition_id or event_id
        cid_san = self.sanitize_path_param(cid)
        raw = await self.request(
            "GET",
            f"v2/sports/{s_san}/leagues/{lg_san}/events/{eid_san}/competitions/{cid_san}/predictor",
            base_url=self.core_base_url,
        )
        return self._format_game_predictor(raw, s, lg, event_id, cid)

    async def get_calendar(
        self,
        sport: str,
        league: str,
        dates: str | None = None,
    ) -> dict[str, Any]:
        """Fetch league schedule calendar and active competition dates."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        if dates:
            raw = await self.request(
                "GET",
                f"v2/sports/{s_san}/leagues/{lg_san}/calendar/ondays",
                params={"dates": dates},
                base_url=self.core_base_url,
            )
        else:
            raw = await self.request(
                "GET",
                f"v2/sports/{s_san}/leagues/{lg_san}/calendar",
                base_url=self.core_base_url,
            )
            # If the index returns unresolved core $ref links, resolve calendar/ondays
            if isinstance(raw, dict) and "items" in raw:
                items = raw.get("items", [])
                if isinstance(items, list) and any(
                    isinstance(it, dict) and "$ref" in it for it in items
                ):
                    raw = await self.request(
                        "GET",
                        f"v2/sports/{s_san}/leagues/{lg_san}/calendar/ondays",
                        base_url=self.core_base_url,
                    )
        return self._format_calendar(raw, s, lg, dates)

    async def _current_season(self, s_san: str, lg_san: str) -> int:
        """Return ESPN's current season for a league, from the core league document.

        ESPN's core API has no futures or power index route without a season, and season
        years differ by league (the year an NBA or NHL season ends, the year an NFL or MLB
        season is played, the year a Premier League season starts), so the league document's
        ``season.year`` is the source. If ESPN doesn't answer with one, fall back to the
        calendar year.
        """
        league_doc = await self._safe_enrich(
            self.request("GET", f"v2/sports/{s_san}/leagues/{lg_san}", base_url=self.core_base_url)
        )
        season_raw = league_doc.get("season") if isinstance(league_doc, dict) else None
        year = season_raw.get("year") if isinstance(season_raw, dict) else None
        if isinstance(year, int) and not isinstance(year, bool):
            return year
        return datetime.now(UTC).year

    async def get_futures(
        self,
        sport: str,
        league: str,
        season: int | None = None,
    ) -> dict[str, Any]:
        """Fetch season futures betting markets (championship, conference, win totals)."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        resolved_season = season or await self._current_season(s_san, lg_san)
        raw, teams_res = await asyncio.gather(
            self.request(
                "GET",
                f"v2/sports/{s_san}/leagues/{lg_san}/seasons/{resolved_season}/futures",
                base_url=self.core_base_url,
            ),
            self._safe_enrich(self.list_teams(s, lg)),
        )

        team_map: dict[str, dict[str, Any]] = {}
        if isinstance(teams_res, dict):
            for t in teams_res.get("teams", []):
                if isinstance(t, dict) and t.get("id"):
                    team_map[str(t["id"])] = {
                        "name": t.get("name") or t.get("displayName"),
                        "displayName": t.get("displayName") or t.get("name"),
                        "abbreviation": t.get("abbreviation"),
                    }

        # Collect unique athlete refs in order of appearance (capped at 500)
        athlete_refs: list[str] = []
        seen_refs: set[str] = set()
        raw_items_val = raw.get("items") if isinstance(raw, dict) else None
        raw_items: list[Any] = (
            raw_items_val
            if isinstance(raw_items_val, list)
            else ([raw] if (isinstance(raw, dict) and raw) else [])
        )
        for it in raw_items:
            if not isinstance(it, dict):
                continue
            for prov in it.get("futures", []):
                if not isinstance(prov, dict):
                    continue
                for b in prov.get("books", []):
                    if not isinstance(b, dict):
                        continue
                    ath_raw = b.get("athlete")
                    if isinstance(ath_raw, dict) and "$ref" in ath_raw:
                        ref = ath_raw["$ref"]
                        if isinstance(ref, str) and ref not in seen_refs:
                            seen_refs.add(ref)
                            athlete_refs.append(ref)
                            if len(athlete_refs) >= 500:
                                break
                if len(athlete_refs) >= 500:
                    break
            if len(athlete_refs) >= 500:
                break

        athlete_map: dict[str, dict[str, Any]] = {}
        if athlete_refs:
            sem = asyncio.Semaphore(25)

            async def _fetch_athlete(ref_url: str) -> tuple[str, dict[str, Any]] | None:
                ath_id = _extract_id_from_ref({"$ref": ref_url})
                if not ath_id or not ath_id.isdecimal():
                    return None
                ath_id_san = self.sanitize_path_param(ath_id)
                async with sem:
                    ath_data = await self._safe_enrich(
                        self.request(
                            "GET",
                            f"v2/sports/{s_san}/leagues/{lg_san}/seasons/{resolved_season}/athletes/{ath_id_san}",
                            base_url=self.core_base_url,
                        )
                    )
                if isinstance(ath_data, dict):
                    resolved_id = str(ath_data.get("id")) if ath_data.get("id") else ath_id
                    info = {
                        "id": resolved_id,
                        "name": ath_data.get("displayName") or ath_data.get("fullName"),
                        "displayName": ath_data.get("displayName"),
                        "fullName": ath_data.get("fullName"),
                        "jersey": ath_data.get("jersey"),
                    }
                    return (ref_url, info)
                return None

            athlete_tasks = [asyncio.create_task(_fetch_athlete(ref)) for ref in athlete_refs]
            done, pending = await asyncio.wait(athlete_tasks, timeout=self.timeout)
            for task in pending:
                task.cancel()
            for task in done:
                if not task.cancelled() and not task.exception():
                    res = task.result()
                    if res:
                        ref_url, info = res
                        athlete_map[ref_url] = info
                        if info.get("id"):
                            athlete_map[str(info["id"])] = info

        return self._format_futures(
            raw, s, lg, resolved_season, team_map=team_map, athlete_map=athlete_map
        )

    async def get_power_index(
        self,
        sport: str,
        league: str,
        season: int | None = None,
    ) -> dict[str, Any]:
        """Fetch league-wide team power index (FPI / BPI) ratings and efficiency metrics."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        resolved_season = season or await self._current_season(s_san, lg_san)
        raw, teams_res = await asyncio.gather(
            self.request(
                "GET",
                f"v2/sports/{s_san}/leagues/{lg_san}/seasons/{resolved_season}/powerindex",
                base_url=self.core_base_url,
            ),
            self._safe_enrich(self.list_teams(s, lg)),
        )
        team_map: dict[str, dict[str, Any]] = {}
        if isinstance(teams_res, dict):
            for t in teams_res.get("teams", []):
                if isinstance(t, dict) and t.get("id"):
                    team_map[str(t["id"])] = {
                        "name": t.get("name") or t.get("displayName"),
                        "abbreviation": t.get("abbreviation"),
                    }
        return self._format_power_index(raw, s, lg, resolved_season, team_map=team_map)

    # =========================================================================
    # Data Formatters & Cleaners
    # =========================================================================

    def _format_scoreboard(self, raw: dict[str, Any], sport: str, league: str) -> dict[str, Any]:
        """Format raw scoreboard events, competitions, and tournament groupings."""
        events = []
        for ev in raw.get("events", []):
            ev_id = ev.get("id")
            name = ev.get("name", "")
            date_str = ev.get("date", "")
            status_raw = ev.get("status")
            status_dict = status_raw if isinstance(status_raw, dict) else {}
            type_raw = status_dict.get("type")
            status_obj = type_raw if isinstance(type_raw, dict) else {}
            state = status_obj.get("state", "").lower()
            detail = status_obj.get("shortDetail") or status_obj.get("detail", "")
            clock = status_dict.get("displayClock", "")
            period = status_dict.get("period", 0)

            def format_competitor(c: dict[str, Any] | None) -> dict[str, Any]:
                """Format raw competitor payload into normalized team dictionary."""
                if not c:
                    return {}
                raw_team = c.get("team")
                t: dict[str, Any] = raw_team if isinstance(raw_team, dict) else {}
                raw_athlete = c.get("athlete")
                athlete: dict[str, Any] = raw_athlete if isinstance(raw_athlete, dict) else {}
                raw_roster = c.get("roster")
                roster: dict[str, Any] = raw_roster if isinstance(raw_roster, dict) else {}
                cid = (
                    t.get("id")
                    or (str(athlete.get("id")) if athlete.get("id") is not None else None)
                    or (str(c.get("id")) if c.get("id") is not None else None)
                )
                name = (
                    t.get("displayName") or athlete.get("displayName") or roster.get("displayName")
                )
                abbrev = (
                    t.get("abbreviation")
                    or athlete.get("shortName")
                    or roster.get("shortDisplayName")
                )
                recs = c.get("records")
                rec_entry = recs[0] if isinstance(recs, list) and recs else {}
                rec = rec_entry.get("summary", "") if isinstance(rec_entry, dict) else ""
                probs = c.get("probables")
                prob_entry = probs[0] if isinstance(probs, list) and probs else {}
                athlete_info = prob_entry.get("athlete") if isinstance(prob_entry, dict) else {}
                probables = (
                    athlete_info.get("displayName") if isinstance(athlete_info, dict) else None
                )
                raw_score = c.get("score")
                ls_raw = c.get("linescores")
                ls_list = ls_raw if isinstance(ls_raw, list) else []
                if raw_score is not None:
                    score_val = str(raw_score)
                elif ls_list:
                    sets_won = sum(
                        1 for item in ls_list if isinstance(item, dict) and item.get("winner")
                    )
                    score_val = str(sets_won)
                else:
                    score_val = "0"

                res_comp: dict[str, Any] = {
                    "id": cid,
                    "name": name,
                    "abbreviation": abbrev,
                    "score": score_val,
                    "record": rec,
                    "probable_starter": probables,
                    "winner": c.get("winner", False),
                }
                if c.get("order") is not None:
                    res_comp["order"] = c.get("order")
                if ls_list:
                    res_comp["linescores"] = [
                        item.get("value")
                        for item in ls_list
                        if isinstance(item, dict) and "value" in item
                    ]
                return res_comp

            def format_competition(comp: dict[str, Any]) -> dict[str, Any]:
                """Format raw competition payload including status, broadcasts, and competitors."""
                comp_id = comp.get("id")
                c_date = comp.get("date", "")
                c_status_raw = comp.get("status")
                c_status_dict = c_status_raw if isinstance(c_status_raw, dict) else {}
                c_type_raw = c_status_dict.get("type")
                c_status_obj = c_type_raw if isinstance(c_type_raw, dict) else {}
                c_state = c_status_obj.get("state", "").lower()
                c_detail = c_status_obj.get("shortDetail") or c_status_obj.get("detail", "")
                c_clock = c_status_dict.get("displayClock", "")
                c_period = c_status_dict.get("period", 0)

                b_casts_raw = comp.get("broadcasts")
                b_casts_list = b_casts_raw if isinstance(b_casts_raw, list) else []
                b_casts = [
                    b.get("names", [])
                    for b in b_casts_list
                    if isinstance(b, dict) and isinstance(b.get("names"), list)
                ]
                comp_broadcasts = [item for sub in b_casts for item in sub]

                raw_comps_val = comp.get("competitors")
                raw_competitors = (
                    [c for c in raw_comps_val if isinstance(c, dict)]
                    if isinstance(raw_comps_val, list)
                    else []
                )
                c_home, c_away = None, None
                if len(raw_competitors) <= 2:
                    for c in raw_competitors:
                        if c.get("homeAway") == "home":
                            c_home = c
                        elif c.get("homeAway") == "away":
                            c_away = c

                    if (c_home is None or c_away is None) and raw_competitors:
                        for c in raw_competitors:
                            order = c.get("order")
                            if (
                                c_home is None
                                and c is not c_away
                                and (order == 1 or (order == 2 and c_away is not None))
                            ):
                                c_home = c
                            elif (
                                c_away is None
                                and c is not c_home
                                and (order == 2 or (order == 1 and c_home is not None))
                            ):
                                c_away = c

                f_home = format_competitor(c_home)
                f_away = format_competitor(c_away)

                formatted_competitors = [format_competitor(c) for c in raw_competitors]

                c_type = comp.get("type")
                t_str: str | None = None
                if isinstance(c_type, dict):
                    t_str = c_type.get("abbreviation") or c_type.get("text") or c_type.get("name")

                matchup = comp.get("name") or comp.get("shortName")
                if not matchup and f_home.get("name") and f_away.get("name"):
                    matchup = f"{f_home['name']} vs {f_away['name']}"
                elif not matchup and t_str:
                    matchup = t_str

                out_c: dict[str, Any] = {
                    "id": comp_id,
                    "matchup": matchup,
                    "date": c_date,
                    "state": c_state,
                    "status_detail": c_detail,
                    "period": c_period,
                    "clock": c_clock,
                    "broadcasts": comp_broadcasts,
                    "home_team": f_home,
                    "away_team": f_away,
                    "competitors": formatted_competitors,
                }
                if t_str:
                    out_c["type"] = t_str
                notes_raw = comp.get("notes")
                if isinstance(notes_raw, list):
                    notes_list = [
                        n.get("text") for n in notes_raw if isinstance(n, dict) and n.get("text")
                    ]
                    if notes_list:
                        out_c["notes"] = notes_list
                return out_c

            raw_competitions = ev.get("competitions", [])
            raw_groupings = ev.get("groupings", [])

            formatted_groupings = []
            grouping_competitions = []
            if isinstance(raw_groupings, list) and raw_groupings:
                for g in raw_groupings:
                    if not isinstance(g, dict):
                        continue
                    g_raw = g.get("grouping")
                    g_info: dict[str, Any] = g_raw if isinstance(g_raw, dict) else {}
                    g_name = (
                        g_info.get("displayName")
                        or g_info.get("name")
                        or g.get("displayName")
                        or g.get("name")
                    )
                    g_id = g_info.get("id") or g.get("id")
                    g_comps_raw = g.get("competitions", [])
                    g_comps = [format_competition(c) for c in g_comps_raw if isinstance(c, dict)]
                    formatted_groupings.append(
                        {
                            "id": g_id,
                            "name": g_name,
                            "count": len(g_comps),
                            "competitions": g_comps,
                        }
                    )
                    grouping_competitions.extend(g_comps)

            if raw_competitions and isinstance(raw_competitions, list):
                formatted_competitions = [
                    format_competition(c) for c in raw_competitions if isinstance(c, dict)
                ]
            else:
                formatted_competitions = grouping_competitions

            if len(formatted_competitions) == 1 and not formatted_groupings:
                comp0 = formatted_competitions[0]
                event_home = comp0.get("home_team", {})
                event_away = comp0.get("away_team", {})
                event_broadcasts = comp0.get("broadcasts", [])
            else:
                event_home = {}
                event_away = {}
                event_broadcasts = []

            event_dict: dict[str, Any] = {
                "event_id": ev_id,
                "matchup": name,
                "date": date_str,
                "state": state,
                "status_detail": detail,
                "period": period,
                "clock": clock,
                "broadcasts": event_broadcasts,
                "home_team": event_home,
                "away_team": event_away,
                "competitions": formatted_competitions,
            }
            if formatted_groupings:
                event_dict["groupings"] = formatted_groupings
            events.append(event_dict)

        return {
            "sport": sport,
            "league": league,
            "count": len(events),
            "events": events,
        }

    def _format_game_summary(
        self, raw: dict[str, Any], sport: str, league: str, event_id: str
    ) -> dict[str, Any]:
        """Format detailed game summary including boxscore, predictor, lines, and plays."""
        header_raw = raw.get("header")
        header = header_raw if isinstance(header_raw, dict) else {}
        boxscore_raw = raw.get("boxscore")
        boxscore = boxscore_raw if isinstance(boxscore_raw, dict) else {}
        pickcenter_raw = raw.get("pickcenter")
        pickcenter = pickcenter_raw if isinstance(pickcenter_raw, list) else []
        predictor_raw = raw.get("predictor")
        predictor = predictor_raw if isinstance(predictor_raw, dict) else {}
        winprob_raw = raw.get("winprobability")
        winprob = winprob_raw if isinstance(winprob_raw, list) else []
        if not predictor and winprob and isinstance(winprob, list):
            last_wp = winprob[-1] if isinstance(winprob[-1], dict) else {}
            h_raw = last_wp.get("homeWinPercentage")
            if isinstance(h_raw, (int, float)) and not isinstance(h_raw, bool):
                t_raw = last_wp.get("tiePercentage")
                t_val: float | None = None
                if isinstance(t_raw, (int, float)) and not isinstance(t_raw, bool):
                    t_val = float(t_raw)
                is_fractional = 0.0 <= h_raw <= 1.0 and (t_val is None or 0.0 <= t_val <= 1.0)
                h_pct = round(h_raw * 100.0, 1) if is_fractional else round(float(h_raw), 1)
                t_pct: float | None = None
                if t_val is not None:
                    t_pct = round(t_val * 100.0, 1) if is_fractional else round(t_val, 1)
                away_calc = 100.0 - h_pct - (t_pct or 0.0)
                a_pct = max(0.0, round(away_calc, 1))

                pred_dict: dict[str, Any] = {
                    "source": "winprobability",
                    "homeTeam": {"winPercentage": h_pct},
                    "awayTeam": {"winPercentage": a_pct},
                }
                if t_pct is not None:
                    pred_dict["tiePercentage"] = t_pct
                predictor = pred_dict
        seasonseries = raw.get("seasonseries", [])
        last_five = raw.get("lastFiveGames", [])
        injuries = _clean_refs(raw.get("injuries", []))

        # Clean betting lines
        betting_lines = []
        for pick in pickcenter:
            if not isinstance(pick, dict):
                continue
            p_info = pick.get("provider", {})
            provider_name = p_info.get("name") if isinstance(p_info, dict) else str(p_info)
            away_raw = pick.get("awayTeamOdds")
            away_odds: dict[str, Any] = away_raw if isinstance(away_raw, dict) else {}
            home_raw = pick.get("homeTeamOdds")
            home_odds: dict[str, Any] = home_raw if isinstance(home_raw, dict) else {}
            betting_lines.append(
                {
                    "provider": provider_name,
                    "details": pick.get("details"),
                    "over_under": pick.get("overUnder"),
                    "spread": pick.get("spread"),
                    "away_moneyline": away_odds.get("moneyLine"),
                    "home_moneyline": home_odds.get("moneyLine"),
                }
            )

        # Clean team stats
        team_stats = []
        for t in boxscore.get("teams", []):
            t_team_raw = t.get("team")
            t_team = t_team_raw if isinstance(t_team_raw, dict) else {}
            stats_list = [
                {"name": s.get("name"), "display_value": s.get("displayValue")}
                for s in t.get("statistics", [])
            ]
            team_stats.append(
                {
                    "team_id": t_team.get("id"),
                    "team_name": t_team.get("displayName"),
                    "abbreviation": t_team.get("abbreviation"),
                    "statistics": stats_list,
                }
            )

        # Clean category leaders
        leaders_out = []
        for ldr in raw.get("leaders", []):
            if not isinstance(ldr, dict):
                continue
            # Case A: nested by team: {"team": {...}, "leaders": [category, ...]}
            if "team" in ldr and isinstance(ldr.get("leaders"), list):
                ldr_team_raw = ldr.get("team")
                ldr_team = ldr_team_raw if isinstance(ldr_team_raw, dict) else {}
                team_id = ldr_team.get("id")
                team_name = ldr_team.get("displayName") or ldr_team.get("abbreviation")
                for cat in ldr["leaders"]:
                    if not isinstance(cat, dict):
                        continue
                    cat_name = cat.get("name") or cat.get("displayName")
                    cat_display = cat.get("displayName") or cat_name
                    cat_leaders = []
                    for l_entry in cat.get("leaders", []):
                        if not isinstance(l_entry, dict):
                            continue
                        ath_raw = l_entry.get("athlete")
                        ath: dict[str, Any] = ath_raw if isinstance(ath_raw, dict) else {}
                        cat_leaders.append(
                            {
                                "display_value": l_entry.get("displayValue"),
                                "value": l_entry.get("value"),
                                "athlete_id": ath.get("id"),
                                "name": ath.get("displayName") or ath.get("fullName"),
                                "team_id": team_id,
                                "team_name": team_name,
                            }
                        )
                    leaders_out.append(
                        {
                            "category": cat_name,
                            "display_name": cat_display,
                            "team_id": team_id,
                            "team_name": team_name,
                            "leaders": cat_leaders,
                        }
                    )
            else:
                # Case B: flat category list
                cat_name = ldr.get("name") or ldr.get("displayName")
                cat_display = ldr.get("displayName") or cat_name
                cat_leaders = []
                for l_entry in ldr.get("leaders", []):
                    if not isinstance(l_entry, dict):
                        continue
                    ath_raw = l_entry.get("athlete")
                    ath = ath_raw if isinstance(ath_raw, dict) else {}
                    t_raw = l_entry.get("team")
                    t_info: dict[str, Any] = t_raw if isinstance(t_raw, dict) else {}
                    cat_leaders.append(
                        {
                            "display_value": l_entry.get("displayValue"),
                            "value": l_entry.get("value"),
                            "athlete_id": ath.get("id"),
                            "name": ath.get("displayName") or ath.get("fullName"),
                            "team_id": t_info.get("id"),
                            "team_name": t_info.get("displayName"),
                        }
                    )
                leaders_out.append(
                    {
                        "category": cat_name,
                        "display_name": cat_display,
                        "leaders": cat_leaders,
                    }
                )

        # Scoring plays
        scoring_plays_out = []
        for sp in raw.get("scoringPlays", []):
            period_val = (
                sp.get("period", {}).get("number")
                if isinstance(sp.get("period"), dict)
                else sp.get("period")
            )
            clock_val = (
                sp.get("clock", {}).get("displayValue")
                if isinstance(sp.get("clock"), dict)
                else sp.get("clock")
            )
            type_val = (
                sp.get("type", {}).get("text")
                if isinstance(sp.get("type"), dict)
                else sp.get("type")
            )
            scoring_plays_out.append(
                {
                    "period": period_val,
                    "clock": clock_val,
                    "type": type_val,
                    "text": sp.get("text"),
                    "away_score": sp.get("awayScore"),
                    "home_score": sp.get("homeScore"),
                    "team_id": sp.get("team", {}).get("id")
                    if isinstance(sp.get("team"), dict)
                    else None,
                }
            )

        # Drives summary
        drives_raw = raw.get("drives", {})
        drives_out: dict[str, Any] = {}
        if isinstance(drives_raw, dict):
            current_drive = drives_raw.get("current")
            previous_drives = drives_raw.get("previous", [])
            start_period = (
                current_drive.get("start", {}).get("period", {}).get("number")
                if isinstance(current_drive, dict) and isinstance(current_drive.get("start"), dict)
                else None
            )
            drives_out = {
                "current": (
                    {
                        "description": current_drive.get("description"),
                        "plays": _clean_refs(current_drive.get("plays")),
                        "yards": current_drive.get("yards"),
                        "start_period": start_period,
                    }
                    if isinstance(current_drive, dict)
                    else None
                ),
                "count": len(previous_drives) if isinstance(previous_drives, list) else 0,
            }

        # Against The Spread (ATS)
        ats_raw = raw.get("againstTheSpread", [])
        ats_out = []
        team_pick_map: dict[str, dict[str, Any]] = {}
        for pick in pickcenter:
            if not isinstance(pick, dict):
                continue
            for side in ("awayTeamOdds", "homeTeamOdds"):
                odds = pick.get(side, {})
                if isinstance(odds, dict) and odds.get("teamId"):
                    tid = str(odds["teamId"])
                    if tid not in team_pick_map:
                        team_pick_map[tid] = {
                            "favorite": odds.get("favorite"),
                            "underdog": odds.get("underdog"),
                            "moneyline": odds.get("moneyLine"),
                            "spread": pick.get("spread"),
                            "details": pick.get("details"),
                        }
        team_record_map: dict[str, str] = {}
        for comp in header.get("competitions", []):
            if not isinstance(comp, dict):
                continue
            for competitor in comp.get("competitors", []):
                if not isinstance(competitor, dict):
                    continue
                c_id = str(competitor.get("id") or "")
                c_team = competitor.get("team")
                if isinstance(c_team, dict) and c_team.get("id"):
                    c_id = str(c_team["id"])
                comp_records = competitor.get("record") or competitor.get("records") or []
                if isinstance(comp_records, str) and comp_records and c_id:
                    team_record_map[c_id] = comp_records
                else:
                    if isinstance(comp_records, dict):
                        comp_records = [comp_records]
                    if isinstance(comp_records, list):
                        for r in comp_records:
                            if isinstance(r, dict):
                                rec_summary = r.get("summary") or r.get("displayValue")
                                if rec_summary and c_id:
                                    team_record_map[c_id] = str(rec_summary)
                                    break
                            elif isinstance(r, str) and r and c_id:
                                team_record_map[c_id] = r
                                break
        if isinstance(ats_raw, list):
            for ats_item in ats_raw:
                if isinstance(ats_item, dict):
                    ats_team_raw = ats_item.get("team")
                    ats_team = ats_team_raw if isinstance(ats_team_raw, dict) else {}
                    tid = str(ats_team.get("id")) if ats_team.get("id") else ""
                    # Record resolution
                    raw_rec = ats_item.get("record")
                    record_val: str | None = None
                    if isinstance(raw_rec, list) and raw_rec:
                        r0 = raw_rec[0]
                        if isinstance(r0, dict):
                            rec_s = r0.get("summary") or r0.get("displayValue")
                            record_val = str(rec_s) if rec_s is not None else None
                        elif r0 is not None:
                            record_val = str(r0)
                    elif isinstance(raw_rec, dict):
                        rec_s = raw_rec.get("summary") or raw_rec.get("displayValue")
                        record_val = str(rec_s) if rec_s is not None else None
                    elif raw_rec is not None:
                        record_val = str(raw_rec)

                    if (
                        not record_val
                        and isinstance(ats_item.get("records"), list)
                        and ats_item["records"]
                    ):
                        r0 = ats_item["records"][0]
                        if isinstance(r0, dict):
                            rec_s = r0.get("summary") or r0.get("displayValue")
                            record_val = str(rec_s) if rec_s is not None else None
                        elif r0 is not None:
                            record_val = str(r0)
                    pick_data = team_pick_map.get(tid, {})
                    line_val = (
                        ats_item.get("line")
                        or pick_data.get("details")
                        or (
                            str(pick_data.get("spread"))
                            if pick_data.get("spread") is not None
                            else None
                        )
                    )
                    fav_val = (
                        ats_item.get("favorite")
                        if ats_item.get("favorite") is not None
                        else pick_data.get("favorite")
                    )
                    dog_val = (
                        ats_item.get("underdog")
                        if ats_item.get("underdog") is not None
                        else pick_data.get("underdog")
                    )
                    ats_out.append(
                        {
                            "team_id": ats_team.get("id"),
                            "team_name": ats_team.get("displayName")
                            or ats_team.get("abbreviation"),
                            "favorite": fav_val,
                            "underdog": dog_val,
                            "line": line_val,
                            "record": record_val,
                            "overall_record": team_record_map.get(tid),
                        }
                    )

        return {
            "sport": sport,
            "league": league,
            "event_id": event_id,
            "game_info": _clean_refs(raw.get("gameInfo", {})),
            "header": _clean_refs(
                {
                    "season": header.get("season", {}),
                    "week": header.get("week"),
                    "competitions": header.get("competitions", []),
                }
            ),
            "betting_lines": betting_lines,
            "predictor": _clean_refs(predictor),
            "live_win_probability_samples": _clean_refs(winprob[-5:] if winprob else []),
            "season_series": _clean_refs(seasonseries),
            "last_five_games": _clean_refs(last_five),
            "team_statistics": team_stats,
            "injuries": injuries,
            "leaders": leaders_out,
            "scoring_plays": scoring_plays_out,
            "drives": drives_out,
            "against_the_spread": ats_out,
        }

    def _format_player_stats(
        self,
        raw: dict[str, Any],
        sport: str,
        league: str,
        event_id: str,
        position_map: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        boxscore_raw = raw.get("boxscore") if isinstance(raw, dict) else {}
        boxscore = boxscore_raw if isinstance(boxscore_raw, dict) else {}
        player_groups_raw = boxscore.get("players")
        player_groups: list[Any] = player_groups_raw if isinstance(player_groups_raw, list) else []

        teams_player_stats = []
        for group in player_groups:
            if not isinstance(group, dict):
                continue
            team_info_raw = group.get("team")
            team_info: dict[str, Any] = team_info_raw if isinstance(team_info_raw, dict) else {}
            categories_out = []
            stats_list_raw = group.get("statistics")
            stats_list = stats_list_raw if isinstance(stats_list_raw, list) else []
            for stat_cat in stats_list:
                if not isinstance(stat_cat, dict):
                    continue
                cat_type = stat_cat.get("type") or stat_cat.get("name") or "general"
                labels = stat_cat.get("labels", [])
                athletes_out = []
                ath_list_raw = stat_cat.get("athletes")
                ath_list = ath_list_raw if isinstance(ath_list_raw, list) else []
                for ath in ath_list:
                    if not isinstance(ath, dict):
                        continue
                    ath_info = ath.get("athlete", {})
                    stats_values = ath.get("stats", [])
                    stats_map = (
                        dict(zip(labels, stats_values, strict=False))
                        if isinstance(labels, list)
                        and isinstance(stats_values, list)
                        and len(labels) == len(stats_values)
                        else {}
                    )
                    aid = str(ath_info.get("id") or "") if isinstance(ath_info, dict) else ""
                    pos_val = (
                        ath_info.get("position", {}).get("abbreviation")
                        if isinstance(ath_info, dict) and isinstance(ath_info.get("position"), dict)
                        else (ath_info.get("position") if isinstance(ath_info, dict) else None)
                    )
                    if not pos_val and position_map and aid and aid in position_map:
                        pos_val = position_map[aid]

                    athletes_out.append(
                        {
                            "athlete_id": aid or None,
                            "name": ath_info.get("displayName")
                            if isinstance(ath_info, dict)
                            else None,
                            "jersey": ath_info.get("jersey")
                            if isinstance(ath_info, dict)
                            else None,
                            "position": pos_val,
                            "stats": stats_map or stats_values,
                        }
                    )
                categories_out.append(
                    {
                        "category": cat_type,
                        "labels": labels,
                        "athletes": athletes_out,
                    }
                )
            teams_player_stats.append(
                {
                    "team_id": team_info.get("id"),
                    "team_name": team_info.get("displayName"),
                    "abbreviation": team_info.get("abbreviation"),
                    "categories": categories_out,
                }
            )

        return {
            "sport": sport,
            "league": league,
            "event_id": event_id,
            "player_boxscores": teams_player_stats,
        }

    def _format_standings(
        self,
        raw: dict[str, Any],
        sport: str,
        league: str,
        requested_season: int | None = None,
    ) -> dict[str, Any]:
        # Handle hierarchical groups/divisions/entries
        entries_out = []
        # ESPN labels each standings block with the season it covers (``season`` is the
        # year the season ends, ``seasonDisplayName`` reads e.g. "2015-16"). The first
        # labelled block is echoed so a caller can see which season came back.
        season_label: dict[str, Any] = {}

        def extract_entries(node: Any) -> None:
            if isinstance(node, dict):
                if "standings" in node and isinstance(node["standings"], dict):
                    block = node["standings"]
                    if not season_label and block.get("season") is not None:
                        season_label["season"] = block.get("season")
                        season_label["season_display"] = block.get("seasonDisplayName")
                    extract_entries(block.get("entries", []))
                elif "entries" in node and isinstance(node["entries"], list):
                    for item in node["entries"]:
                        team = item.get("team", {})
                        stats = {
                            s.get("name"): s.get("displayValue", s.get("value"))
                            for s in item.get("stats", [])
                        }
                        entries_out.append(
                            {
                                "team_id": team.get("id"),
                                "name": team.get("displayName"),
                                "abbreviation": team.get("abbreviation"),
                                "stats": stats,
                            }
                        )
                for v in node.values():
                    extract_entries(v)
            elif isinstance(node, list):
                for item in node:
                    extract_entries(item)

        extract_entries(raw)
        return {
            "sport": sport,
            "league": league,
            "count": len(entries_out),
            "standings": entries_out,
            "requested_season": requested_season,
            "season": season_label.get("season"),
            "season_display": season_label.get("season_display"),
        }

    def _format_news(self, raw: dict[str, Any], sport: str, league: str) -> dict[str, Any]:
        articles_out = []
        for art in raw.get("articles", []):
            articles_out.append(
                {
                    "headline": art.get("headline"),
                    "description": art.get("description"),
                    "published": art.get("published"),
                    "type": art.get("type"),
                    "byline": art.get("byline"),
                    "link": (art.get("links", {}).get("web", {})).get("href")
                    if isinstance(art.get("links"), dict)
                    else None,
                }
            )
        return {
            "sport": sport,
            "league": league,
            "count": len(articles_out),
            "articles": articles_out,
        }

    def _format_rankings(self, raw: dict[str, Any], sport: str, league: str) -> dict[str, Any]:
        """Format national rankings and polls for college sports or world golf rankings."""
        polls_out = []
        raw_rankings = raw.get("rankings")
        if isinstance(raw_rankings, list):
            for poll in raw_rankings:
                if not isinstance(poll, dict):
                    continue
                ranks_out = []
                raw_ranks = poll.get("ranks")
                if isinstance(raw_ranks, list):
                    for r in raw_ranks:
                        if not isinstance(r, dict):
                            continue
                        t = r.get("team")
                        ath = r.get("athlete")
                        if isinstance(t, dict) and (
                            t.get("displayName") or t.get("name") or t.get("id")
                        ):
                            team_id = str(t.get("id")) if t.get("id") is not None else None
                            team_name = t.get("displayName") or t.get("name")
                            team_abbrev = t.get("abbreviation")
                        elif isinstance(ath, dict):
                            team_id = str(ath.get("id")) if ath.get("id") is not None else None
                            team_name = (
                                ath.get("displayName")
                                or ath.get("fullName")
                                or ath.get("shortName")
                            )
                            team_abbrev = ath.get("shortName") or ath.get("abbreviation")
                        else:
                            team_id = None
                            team_name = None
                            team_abbrev = None

                        pts = r.get("points")
                        if pts is None:
                            rec_stats = r.get("recordStats")
                            if isinstance(rec_stats, list):
                                for s_entry in rec_stats:
                                    if (
                                        isinstance(s_entry, dict)
                                        and s_entry.get("name") == "totalPoints"
                                    ):
                                        disp = s_entry.get("displayValue")
                                        if disp is not None:
                                            try:
                                                pts = float(disp)
                                            except (ValueError, TypeError):
                                                pts = s_entry.get("value")
                                        else:
                                            pts = s_entry.get("value")
                                        break

                        ranks_out.append(
                            {
                                "current": r.get("current"),
                                "previous": r.get("previous"),
                                "points": pts,
                                "first_place_votes": r.get("firstPlaceVotes", 0),
                                "record": r.get("recordSummary"),
                                "team": {
                                    "id": team_id,
                                    "name": team_name,
                                    "abbreviation": team_abbrev,
                                },
                            }
                        )
                polls_out.append(
                    {
                        "name": poll.get("name"),
                        "type": poll.get("type"),
                        "headline": poll.get("headline"),
                        "ranks": ranks_out,
                    }
                )
        return {
            "sport": sport,
            "league": league,
            "polls": polls_out,
        }

    @staticmethod
    def _normalize_roster_athlete(ath: dict[str, Any], pos_name: str) -> dict[str, Any]:
        injuries = (
            [inj.get("status") for inj in ath.get("injuries", []) if isinstance(inj, dict)]
            if isinstance(ath.get("injuries"), list)
            else []
        )
        return {
            "id": ath.get("id"),
            "name": ath.get("displayName") or ath.get("fullName"),
            "jersey": ath.get("jersey"),
            "position_group": pos_name,
            "position": ath.get("position", {}).get("abbreviation")
            if isinstance(ath.get("position"), dict)
            else ath.get("position"),
            "experience": ath.get("experience", {}).get("years")
            if isinstance(ath.get("experience"), dict)
            else ath.get("experience"),
            "injuries": injuries,
        }

    def _format_team_roster(
        self, raw: dict[str, Any], sport: str, league: str, team_id: str
    ) -> dict[str, Any]:
        athletes_out = []
        raw_athletes = raw.get("athletes", []) if isinstance(raw, dict) else []
        if isinstance(raw_athletes, list):
            for entry in raw_athletes:
                if not isinstance(entry, dict):
                    continue
                if "items" in entry and isinstance(entry["items"], list):
                    pos_name = entry.get("position", "")
                    for ath in entry["items"]:
                        if not isinstance(ath, dict):
                            continue
                        athletes_out.append(self._normalize_roster_athlete(ath, pos_name))
                else:
                    pos_val = entry.get("position")
                    pos_name = (
                        str(pos_val.get("name") or "")
                        if isinstance(pos_val, dict)
                        else (str(pos_val) if pos_val else "")
                    )
                    athletes_out.append(self._normalize_roster_athlete(entry, pos_name))

        coach_raw = raw.get("coach", [])
        coach_out: list[dict[str, Any]] = []
        if isinstance(coach_raw, list):
            for c in coach_raw:
                if isinstance(c, dict):
                    first = c.get("firstName", "")
                    last = c.get("lastName", "")
                    full = f"{first} {last}".strip() or c.get("displayName")
                    coach_out.append(
                        {
                            "id": c.get("id"),
                            "name": full,
                            "experience": c.get("experience"),
                        }
                    )
        elif isinstance(coach_raw, dict):
            first = coach_raw.get("firstName", "")
            last = coach_raw.get("lastName", "")
            full = f"{first} {last}".strip() or coach_raw.get("displayName")
            coach_out.append(
                {
                    "id": coach_raw.get("id"),
                    "name": full,
                    "experience": coach_raw.get("experience"),
                }
            )

        team_raw = raw.get("team")
        team_dict = team_raw if isinstance(team_raw, dict) else {}
        season_raw = raw.get("season")
        season_dict = season_raw if isinstance(season_raw, dict) else {}

        return {
            "sport": sport,
            "league": league,
            "team_id": team_id,
            "team_name": team_dict.get("displayName"),
            "season": season_dict.get("year"),
            "coach": coach_out,
            "count": len(athletes_out),
            "athletes": athletes_out,
        }

    @staticmethod
    def _format_depth_slot(
        idx: int, ath_slot: Any, jersey_map: dict[str, str] | None = None
    ) -> dict[str, Any] | None:
        """Format a single depth chart slot entry with rank, slot, and jersey resolution."""
        if not isinstance(ath_slot, dict):
            return None
        ath_sub = ath_slot.get("athlete") if isinstance(ath_slot.get("athlete"), dict) else {}
        ath_info = ath_sub or ath_slot
        aid = ath_info.get("id") or ath_slot.get("id")
        aid_str = str(aid) if aid is not None else ""
        rank_val = (
            ath_slot.get("rank")
            or (ath_info.get("rank") if isinstance(ath_info, dict) else None)
            or (idx + 1)
        )
        slot_val = (
            ath_slot.get("slot")
            or (ath_info.get("slot") if isinstance(ath_info, dict) else None)
            or str(idx + 1)
        )
        raw_jersey = (
            (jersey_map.get(aid_str) if (jersey_map and aid_str) else None)
            or ath_info.get("displayJersey")
            or ath_info.get("jersey")
            or ath_info.get("jerseyNumber")
            or ath_info.get("number")
            or ath_slot.get("displayJersey")
            or ath_slot.get("jersey")
            or ath_slot.get("jerseyNumber")
            or ath_slot.get("number")
        )
        jersey_val = str(raw_jersey) if raw_jersey is not None else None
        return {
            "slot": str(slot_val),
            "rank": rank_val,
            "athlete_id": aid,
            "name": (
                ath_info.get("displayName")
                or ath_info.get("fullName")
                or ath_slot.get("displayName")
                or ath_slot.get("name")
            ),
            "jersey": jersey_val,
        }

    def _format_depth_chart(
        self,
        raw: dict[str, Any],
        sport: str,
        league: str,
        team_id: str,
        jersey_map: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        depthchart_raw = raw.get("depthchart")
        if depthchart_raw is None:
            depthchart_raw = raw.get("items")
        if depthchart_raw is None:
            depthchart_raw = raw.get("depthCharts")
        if depthchart_raw is None:
            depthchart_raw = raw.get("positions")
        if depthchart_raw is None:
            depthchart_raw = {}
        positions_out = []

        if isinstance(depthchart_raw, list):
            for formation in depthchart_raw:
                formation_name = formation.get("name", "")
                for pos_key, pos_val in formation.get("positions", {}).items():
                    slot_athletes = []
                    if isinstance(pos_val, dict):
                        for idx, ath_slot in enumerate(pos_val.get("athletes", [])):
                            slot_obj = self._format_depth_slot(idx, ath_slot, jersey_map=jersey_map)
                            if slot_obj is not None:
                                slot_athletes.append(slot_obj)
                    positions_out.append(
                        {
                            "formation": formation_name,
                            "position": pos_key.upper(),
                            "depth": slot_athletes,
                        }
                    )
        elif isinstance(depthchart_raw, dict):
            for pos_key, pos_val in depthchart_raw.items():
                slot_athletes = []
                if isinstance(pos_val, dict):
                    for idx, ath_slot in enumerate(pos_val.get("athletes", [])):
                        slot_obj = self._format_depth_slot(idx, ath_slot, jersey_map=jersey_map)
                        if slot_obj is not None:
                            slot_athletes.append(slot_obj)
                positions_out.append({"position": pos_key, "depth": slot_athletes})

        return {
            "sport": sport,
            "league": league,
            "team_id": team_id,
            "positions": positions_out,
        }

    def _format_team_schedule(
        self, raw: dict[str, Any], sport: str, league: str, team_id: str
    ) -> dict[str, Any]:
        """Format team schedule events, matchups, and game completion statuses."""
        events_out = []
        home_venues: list[str] = []
        for ev in raw.get("events") or []:
            if not isinstance(ev, dict):
                continue
            comps = ev.get("competitions")
            if not isinstance(comps, list) or not comps or not isinstance(comps[0], dict):
                continue
            comp = comps[0]
            opponent = None
            is_home = False
            comps_list = comp.get("competitors")
            if isinstance(comps_list, list):
                for c in comps_list:
                    if isinstance(c, dict):
                        if str(c.get("id")) == str(team_id):
                            if c.get("homeAway") == "home":
                                is_home = True
                        else:
                            c_team = c.get("team")
                            if isinstance(c_team, dict):
                                opponent = c_team.get("displayName")
            v_obj = comp.get("venue")
            v_name = (
                (v_obj.get("fullName") or v_obj.get("name"))
                if isinstance(v_obj, dict)
                else (str(v_obj) if isinstance(v_obj, str) else None)
            )
            if is_home and v_name:
                home_venues.append(str(v_name))
            status_val = comp.get("status")
            status = status_val if isinstance(status_val, dict) else {}
            type_val = status.get("type")
            type_dict = type_val if isinstance(type_val, dict) else {}
            events_out.append(
                {
                    "event_id": ev.get("id"),
                    "date": ev.get("date"),
                    "matchup": ev.get("name"),
                    "opponent": opponent,
                    "venue": v_name,
                    "status": type_dict.get("state") or status.get("state"),
                    "detail": type_dict.get("detail") or status.get("detail"),
                    "completed": type_dict.get("completed", status.get("completed", False)),
                }
            )
        team_raw = raw.get("team")
        team_dict: dict[str, Any] = team_raw if isinstance(team_raw, dict) else {}
        # ESPN's top-level ``season`` is the league's current season, whatever was
        # requested; ``requestedSeason`` is the season the events belong to.
        requested_raw = raw.get("requestedSeason")
        season_raw = requested_raw if isinstance(requested_raw, dict) else raw.get("season")
        season_dict: dict[str, Any] = season_raw if isinstance(season_raw, dict) else {}
        home_venue = Counter(home_venues).most_common(1)[0][0] if home_venues else None
        return {
            "sport": sport,
            "league": league,
            "team_id": team_id,
            "team_name": team_dict.get("displayName"),
            "season": season_dict.get("year"),
            "home_venue": home_venue,
            "count": len(events_out),
            "games": events_out,
        }

    def _format_athlete_overview(
        self, raw: dict[str, Any], sport: str, league: str, athlete_id: str
    ) -> dict[str, Any]:
        return {
            "sport": sport,
            "league": league,
            "athlete_id": athlete_id,
            "statistics": raw.get("statistics", {}),
            "next_game": raw.get("nextGame", {}),
            "game_log": raw.get("gameLog", {}),
            "rotowire_notes": raw.get("rotowire", []),
            "awards": raw.get("awards", []),
        }

    def _format_search(self, raw: dict[str, Any], query: str, type_filter: str) -> dict[str, Any]:
        items_out = []
        raw_items = raw.get("items") or raw.get("results") or []
        for item in raw_items:
            if isinstance(item, dict):
                link_obj = item.get("link")
                if isinstance(link_obj, dict):
                    web_link = link_obj.get("web")
                elif isinstance(link_obj, str):
                    web_link = link_obj
                else:
                    web_link = None
                items_out.append(
                    {
                        "id": item.get("id"),
                        "name": item.get("displayName") or item.get("name"),
                        "type": item.get("type"),
                        "description": item.get("description"),
                        "league": item.get("league"),
                        "sport": item.get("sport"),
                        "link": web_link,
                    }
                )
        return {
            "query": query,
            "type": type_filter,
            "count": len(items_out),
            "items": items_out,
        }

    def _format_teams_list(self, raw: dict[str, Any], sport: str, league: str) -> dict[str, Any]:
        teams_raw = raw.get("teams", [])
        if not teams_raw and raw.get("sports"):
            leagues = raw["sports"][0].get("leagues", [])
            if leagues:
                teams_raw = leagues[0].get("teams", [])

        teams_out = []
        for entry in teams_raw:
            t = entry.get("team", entry) if isinstance(entry, dict) else {}
            if isinstance(t, dict) and t.get("id"):
                teams_out.append(
                    {
                        "id": t.get("id"),
                        "name": t.get("displayName") or t.get("name"),
                        "abbreviation": t.get("abbreviation"),
                        "location": t.get("location"),
                        "nickname": t.get("nickname"),
                        "color": t.get("color"),
                    }
                )
        return {
            "sport": sport,
            "league": league,
            "count": len(teams_out),
            "teams": teams_out,
        }

    def _format_team_detail(
        self, raw: dict[str, Any], sport: str, league: str, team_id: str
    ) -> dict[str, Any]:
        """Format team detailed metadata, records, franchise venue, and scheduled events."""
        t_raw = raw.get("team", raw)
        t: dict[str, Any] = t_raw if isinstance(t_raw, dict) else {}
        next_event = t.get("nextEvent")
        events_list = (
            next_event
            if isinstance(next_event, list)
            else ([next_event] if isinstance(next_event, dict) else [])
        )
        first_next: dict[str, Any] = {}
        for ev in events_list:
            if not isinstance(ev, dict) or not ev.get("id"):
                continue
            if not (ev.get("name") and ev.get("date")):
                continue
            comps = ev.get("competitions")
            comp = (
                comps[0] if isinstance(comps, list) and comps and isinstance(comps[0], dict) else {}
            )
            status_val = comp.get("status")
            status_dict = status_val if isinstance(status_val, dict) else {}
            type_val = status_dict.get("type")
            status_info = type_val if isinstance(type_val, dict) else {}

            ev_status = ev.get("status")
            ev_status_dict = ev_status if isinstance(ev_status, dict) else {}
            ev_type_val = ev_status_dict.get("type")
            ev_type_dict = ev_type_val if isinstance(ev_type_val, dict) else {}

            c_stat = status_info.get("state") or status_dict.get("state")
            e_stat = (
                ev_type_dict.get("state")
                or ev_status_dict.get("state")
                or (ev_status if isinstance(ev_status, str) else None)
            )

            c_det = status_info.get("detail") or status_dict.get("detail")
            e_det = ev_type_dict.get("detail") or ev_status_dict.get("detail")

            c_completed = bool(status_info.get("completed") or status_dict.get("completed"))
            e_completed = bool(ev_type_dict.get("completed") or ev_status_dict.get("completed"))

            if _is_terminal_event(c_stat, c_det, completed=c_completed) or _is_terminal_event(
                e_stat, e_det, completed=e_completed
            ):
                continue

            first_next = ev
            break

        record = t.get("record", {})
        record_items = record.get("items", []) if isinstance(record, dict) else []
        overall_record = (
            record_items[0].get("summary")
            if record_items
            else (record.get("overall") if isinstance(record, dict) else None)
        )
        franchise = t.get("franchise")
        franchise_venue = franchise.get("venue") if isinstance(franchise, dict) else None
        venue_obj = t.get("venue") or raw.get("venue") or franchise_venue or {}
        venue_name: str | None = None
        if isinstance(venue_obj, str):
            venue_name = venue_obj
        elif isinstance(venue_obj, dict):
            raw_vname = venue_obj.get("fullName") or venue_obj.get("name")
            venue_name = str(raw_vname) if raw_vname is not None else None

        return {
            "sport": sport,
            "league": league,
            "team_id": team_id,
            "name": t.get("displayName") or t.get("name"),
            "abbreviation": t.get("abbreviation"),
            "standing_summary": t.get("standingSummary"),
            "record": overall_record,
            "venue": venue_name,
            "next_event": (
                {
                    "id": first_next.get("id"),
                    "name": first_next.get("name"),
                    "date": first_next.get("date"),
                }
                if first_next.get("id")
                else None
            ),
        }

    def _format_team_statistics(
        self, raw: dict[str, Any], sport: str, league: str, team_id: str
    ) -> dict[str, Any]:
        """Format offensive and defensive statistical categories for a team."""
        results = raw.get("results", raw) if isinstance(raw, dict) else {}
        if not isinstance(results, dict):
            results = {}
        team_stats_raw: Any = results.get("stats") or results.get("categories")
        if not team_stats_raw:
            splits_raw = results.get("splits")
            if isinstance(splits_raw, list):
                team_stats_raw = [
                    sp
                    for sp in splits_raw
                    if isinstance(sp, dict)
                    and str(sp.get("name", "")).lower() not in ("opponent", "opponents", "opp")
                ]
            elif isinstance(splits_raw, dict):
                team_stats_raw = splits_raw.get("team") or []
            else:
                team_stats_raw = results

        opponent_stats_raw = (
            results.get("opponent")
            or (raw.get("opponent") if isinstance(raw, dict) else {})
            or results.get("opponentStats")
            or (raw.get("opponentStats") if isinstance(raw, dict) else {})
            or {}
        )
        if not opponent_stats_raw and isinstance(results, dict):
            splits = (
                results.get("splits") or (raw.get("splits") if isinstance(raw, dict) else []) or []
            )
            if isinstance(splits, list):
                for sp in splits:
                    if isinstance(sp, dict) and str(sp.get("name", "")).lower() in (
                        "opponent",
                        "opponents",
                        "opp",
                    ):
                        opponent_stats_raw = sp
                        break
            elif isinstance(splits, dict):
                opponent_stats_raw = splits.get("opponent") or splits.get("opponents") or {}

        def _extract_categories(container: Any) -> list[dict[str, Any]]:
            categories_out = []
            if isinstance(container, list):
                cats = container
            elif isinstance(container, dict):
                if (
                    "stats" in container
                    and isinstance(container["stats"], list)
                    and any(
                        isinstance(x, dict) and ("value" in x or "displayValue" in x)
                        for x in container["stats"]
                    )
                ):
                    cats = [container]
                else:
                    cats = (
                        container.get("categories")
                        or container.get("stats")
                        or container.get("statistics")
                        or container.get("splits")
                        or []
                    )
                    if isinstance(cats, dict):
                        cats = [cats]
                    elif not isinstance(cats, list):
                        cats = []
            else:
                cats = []
            for cat in cats:
                if isinstance(cat, dict):
                    s_raw = cat.get("stats") or cat.get("statistics") or cat.get("items") or []
                    if isinstance(s_raw, list) and s_raw:
                        stats_list = [
                            {
                                "name": s.get("name"),
                                "display_value": s.get("displayValue") or s.get("value"),
                            }
                            for s in s_raw
                            if isinstance(s, dict)
                        ]
                    elif "value" in cat or "displayValue" in cat:
                        stats_list = [
                            {
                                "name": cat.get("name"),
                                "display_value": cat.get("displayValue") or cat.get("value"),
                            }
                        ]
                    else:
                        stats_list = []
                    categories_out.append(
                        {
                            "name": cat.get("name"),
                            "display_name": cat.get("displayName") or cat.get("name"),
                            "stats": stats_list,
                        }
                    )
            return categories_out

        return {
            "sport": sport,
            "league": league,
            "team_id": team_id,
            "team_stats": _extract_categories(team_stats_raw),
            "opponent_stats": _extract_categories(opponent_stats_raw),
        }

    def _format_transactions(self, raw: dict[str, Any], sport: str, league: str) -> dict[str, Any]:
        tx_raw = raw.get("transactions") or raw.get("items") or []
        tx_out = []
        for item in tx_raw:
            if isinstance(item, dict):
                team_info = item.get("team", {}) if isinstance(item.get("team"), dict) else {}
                tx_out.append(
                    {
                        "date": item.get("date"),
                        "description": item.get("description"),
                        "team_id": team_info.get("id"),
                        "team_name": team_info.get("displayName") or team_info.get("name"),
                    }
                )
        return {
            "sport": sport,
            "league": league,
            "count": len(tx_out),
            "transactions": tx_out,
        }

    def _format_athlete_bio(
        self, raw: dict[str, Any], sport: str, league: str, athlete_id: str
    ) -> dict[str, Any]:
        """Format athlete biographical background and career profile."""
        return {
            "sport": sport,
            "league": league,
            "athlete_id": athlete_id,
            "bio": raw.get("bio", raw),
        }

    def _format_athlete_stats(
        self, raw: dict[str, Any], sport: str, league: str, athlete_id: str, season: int | None
    ) -> dict[str, Any]:
        """Format seasonal and career statistical categories for an athlete."""
        return {
            "sport": sport,
            "league": league,
            "athlete_id": athlete_id,
            "season": season,
            "statistics": raw.get("statistics") or raw.get("categories") or raw,
        }

    def _format_athlete_gamelog(
        self, raw: dict[str, Any], sport: str, league: str, athlete_id: str, season: int | None
    ) -> dict[str, Any]:
        """Format game-by-game log events and performance metrics for an athlete."""
        games = (
            raw.get("events") or raw.get("gameLog") or raw.get("entries") or raw.get("items") or []
        )
        count_val = 0
        if isinstance(games, list):
            count_val = len(games)
        elif isinstance(games, dict):
            if "events" in games and isinstance(games["events"], (list, dict)):
                count_val = len(games["events"])
            elif "entries" in games and isinstance(games["entries"], (list, dict)):
                count_val = len(games["entries"])
            elif "items" in games and isinstance(games["items"], (list, dict)):
                count_val = len(games["items"])
            else:
                count_val = len(games)
        return {
            "sport": sport,
            "league": league,
            "athlete_id": athlete_id,
            "season": season,
            "count": count_val,
            "games": games,
        }

    @staticmethod
    def _map_labels_unique(labels: list[Any], values: list[Any]) -> dict[str, Any]:
        """Map values to labels while preserving duplicate labels with sequential suffixes."""
        reserved = {str(labels[j] if j < len(labels) else f"stat_{j}") for j in range(len(values))}
        out: dict[str, Any] = {}
        for idx, val in enumerate(values):
            raw_lbl = str(labels[idx] if idx < len(labels) else f"stat_{idx}")
            lbl_key = raw_lbl
            suffix = 1
            while lbl_key in out or (lbl_key in reserved and lbl_key != raw_lbl):
                lbl_key = f"{raw_lbl}_{suffix}"
                suffix += 1
            out[lbl_key] = val
        return out

    def _format_athlete_splits(
        self, raw: dict[str, Any], sport: str, league: str, athlete_id: str, season: int | None
    ) -> dict[str, Any]:
        """Format situational and venue statistical splits for an athlete."""
        split_categories = raw.get("splitCategories") or raw.get("categories") or []
        root_labels = raw.get("labels") if isinstance(raw.get("labels"), list) else []
        root_names = raw.get("names") if isinstance(raw.get("names"), list) else []
        labels = root_labels or root_names
        stat_categories = raw.get("categories")
        has_subcats = (
            isinstance(stat_categories, list)
            and len(stat_categories) > 0
            and all(
                isinstance(c, dict)
                and c.get("count") is not None
                and not isinstance(c.get("count"), bool)
                and str(c.get("count")).isascii()
                and str(c.get("count")).isdigit()
                and int(str(c.get("count"))) >= 0
                for c in stat_categories
            )
            and sum(int(str(c.get("count"))) for c in stat_categories) > 0
        )
        total_cat_count = (
            sum(int(str(c.get("count"))) for c in stat_categories)
            if has_subcats and isinstance(stat_categories, list)
            else 0
        )
        categories_out = []
        if isinstance(split_categories, list):
            for sc_idx, sc in enumerate(split_categories):
                if not isinstance(sc, dict):
                    continue
                sc_name = sc.get("displayName") or sc.get("name")
                sc_labels = sc.get("labels") if isinstance(sc.get("labels"), list) else []
                sc_names = sc.get("names") if isinstance(sc.get("names"), list) else []
                cat_labels = (
                    sc_labels
                    or (
                        root_labels[sc_idx]
                        if root_labels
                        and sc_idx < len(root_labels)
                        and isinstance(root_labels[sc_idx], list)
                        else None
                    )
                    or (root_labels if root_labels and isinstance(root_labels[0], str) else [])
                    or (root_names if root_names and isinstance(root_names[0], str) else [])
                )
                cat_names = (
                    sc_names
                    or (
                        root_names[sc_idx]
                        if root_names
                        and sc_idx < len(root_names)
                        and isinstance(root_names[sc_idx], list)
                        else None
                    )
                    or (root_names if root_names and isinstance(root_names[0], str) else [])
                )
                splits_list = []
                for sp in sc.get("splits", []):
                    if not isinstance(sp, dict):
                        continue
                    stats_raw = sp.get("stats", [])
                    sp_labels = sp.get("labels") if isinstance(sp.get("labels"), list) else []
                    sp_names = sp.get("names") if isinstance(sp.get("names"), list) else []
                    row_labels = sp_labels or cat_labels
                    row_names = sp_names or cat_names
                    stat_map: dict[str, Any] = {}
                    if isinstance(stats_raw, list):
                        if (
                            has_subcats
                            and isinstance(stat_categories, list)
                            and len(stats_raw) == total_cat_count
                            and isinstance(row_labels, list)
                        ):
                            cat_stats: dict[str, dict[str, Any]] = {}
                            curr_offset = 0
                            for cat_spec in stat_categories:
                                c_name = (
                                    cat_spec.get("name") or cat_spec.get("displayName") or "general"
                                )
                                c_count = int(str(cat_spec.get("count", 0)))
                                sub_labels = row_labels[curr_offset : curr_offset + c_count]
                                sub_vals = stats_raw[curr_offset : curr_offset + c_count]
                                cat_stats[str(c_name)] = self._map_labels_unique(
                                    sub_labels, sub_vals
                                )
                                curr_offset += c_count
                            stat_map = cat_stats
                        else:
                            if isinstance(row_names, list) and len(row_names) == len(stats_raw):
                                stat_map = self._map_labels_unique(row_names, stats_raw)
                            elif isinstance(row_labels, list):
                                stat_map = self._map_labels_unique(row_labels, stats_raw)
                    splits_list.append(
                        {
                            "name": sp.get("displayName") or sp.get("name"),
                            "abbreviation": sp.get("abbreviation"),
                            "stats": stat_map if stat_map else stats_raw,
                        }
                    )
                if splits_list:
                    categories_out.append(
                        {
                            "category": sc_name,
                            "splits": splits_list,
                        }
                    )
        return {
            "sport": sport,
            "league": league,
            "athlete_id": athlete_id,
            "season": season,
            "labels": labels,
            "splits": categories_out
            if categories_out
            else (raw.get("splits") or raw.get("categories") or raw),
        }

    def _format_leaders_by_athlete(
        self, raw: dict[str, Any], sport: str, league: str, limit: int = 10
    ) -> dict[str, Any]:
        """Format individual athlete statistical leaderboards across a league."""
        cats_raw = raw.get("categories") or []
        trimmed_cats = []
        if isinstance(cats_raw, list):
            for cat in cats_raw:
                if not isinstance(cat, dict):
                    continue
                raw_leaders = cat.get("leaders", [])
                valid_leaders = (
                    [item for item in raw_leaders if isinstance(item, dict)]
                    if isinstance(raw_leaders, list)
                    else []
                )
                leaders_list = []
                for idx, item in enumerate(valid_leaders[:limit]):
                    ath_ref = item.get("athlete", {})
                    team_ref = item.get("team", {})
                    ath_id = _extract_id_from_ref(ath_ref)
                    team_id = _extract_id_from_ref(team_ref)
                    leaders_list.append(
                        {
                            "rank": idx + 1,
                            "display_value": item.get("displayValue"),
                            "value": item.get("value"),
                            "athlete_id": ath_id,
                            "athlete_name": (
                                ath_ref.get("displayName") or ath_ref.get("fullName")
                                if isinstance(ath_ref, dict)
                                else None
                            ),
                            "team_id": team_id,
                        }
                    )
                if leaders_list:
                    trimmed_cats.append(
                        {
                            "name": cat.get("name"),
                            "display_name": cat.get("displayName"),
                            "abbreviation": cat.get("abbreviation"),
                            "leaders": leaders_list,
                        }
                    )
        fallback = raw.get("athletes") or raw.get("statistics") or raw.get("items") or []
        if not trimmed_cats and isinstance(fallback, list):
            trimmed_athletes = []
            dict_fallback = [ath for ath in fallback if isinstance(ath, dict)]
            for ath_item in dict_fallback[:limit]:
                clean_ath = {k: v for k, v in ath_item.items() if k not in ("links", "logos")}
                ath_info = ath_item.get("athlete")
                if isinstance(ath_info, dict):
                    clean_ath["athlete"] = {
                        "id": _extract_id_from_ref(ath_info),
                        "displayName": ath_info.get("displayName") or ath_info.get("fullName"),
                        "jersey": ath_info.get("jersey"),
                        "position": (
                            ath_info.get("position", {}).get("abbreviation")
                            if isinstance(ath_info.get("position"), dict)
                            else ath_info.get("position")
                        ),
                        "teamId": ath_info.get("teamId")
                        or _extract_id_from_ref(
                            ath_info.get("teams", [{}])[0]
                            if isinstance(ath_info.get("teams"), list) and ath_info.get("teams")
                            else {}
                        ),
                        "teamName": ath_info.get("teamName"),
                    }
                if "categories" in ath_item and isinstance(ath_item["categories"], list):
                    clean_cats = []
                    for c in ath_item["categories"]:
                        if isinstance(c, dict):
                            clean_cats.append(
                                {
                                    "name": c.get("name") or c.get("displayName"),
                                    "displayName": c.get("displayName"),
                                    "values": c.get("values", []),
                                    "ranks": c.get("ranks", []),
                                }
                            )
                    clean_ath["categories"] = clean_cats
                trimmed_athletes.append(clean_ath)
            if trimmed_athletes:
                trimmed_cats = trimmed_athletes

        trimmed_fallback = fallback[:limit] if isinstance(fallback, list) else fallback
        final_cats = trimmed_cats if trimmed_cats else trimmed_fallback
        res_ath: dict[str, Any] = {
            "sport": sport,
            "league": league,
            "count": len(trimmed_cats)
            if trimmed_cats
            else (len(trimmed_fallback) if isinstance(trimmed_fallback, list) else 1),
            "categories": final_cats,
        }
        res_ath["leaders"] = trimmed_cats if trimmed_cats else trimmed_fallback
        return res_ath

    def _format_leaders_by_team(
        self, raw: dict[str, Any], sport: str, league: str, limit: int = 10
    ) -> dict[str, Any]:
        """Format team-level statistical leaderboards across a league."""
        cats_raw = raw.get("categories") or []
        trimmed_cats = []
        if isinstance(cats_raw, list):
            for cat in cats_raw:
                if not isinstance(cat, dict):
                    continue
                leaders_list = []
                raw_leaders = cat.get("leaders", [])
                valid_leaders = (
                    [item for item in raw_leaders if isinstance(item, dict)]
                    if isinstance(raw_leaders, list)
                    else []
                )
                for idx, item in enumerate(valid_leaders[:limit]):
                    team_ref = item.get("team", {})
                    team_id = _extract_id_from_ref(team_ref)
                    leaders_list.append(
                        {
                            "rank": idx + 1,
                            "display_value": item.get("displayValue"),
                            "value": item.get("value"),
                            "team_id": team_id,
                            "team_name": (
                                team_ref.get("displayName") if isinstance(team_ref, dict) else None
                            ),
                        }
                    )
                if leaders_list:
                    trimmed_cats.append(
                        {
                            "name": cat.get("name"),
                            "display_name": cat.get("displayName"),
                            "abbreviation": cat.get("abbreviation"),
                            "leaders": leaders_list,
                        }
                    )
        fallback = raw.get("teams") or raw.get("statistics") or raw.get("items") or []
        if not trimmed_cats and isinstance(fallback, list):
            trimmed_teams = []
            dict_fallback = [team for team in fallback if isinstance(team, dict)]
            for team_item in dict_fallback[:limit]:
                clean_t = {k: v for k, v in team_item.items() if k not in ("links", "logos")}
                team_info = team_item.get("team")
                if isinstance(team_info, dict):
                    clean_t["team"] = {
                        "id": _extract_id_from_ref(team_info),
                        "displayName": team_info.get("displayName") or team_info.get("name"),
                        "abbreviation": team_info.get("abbreviation"),
                    }
                if "categories" in team_item and isinstance(team_item["categories"], list):
                    clean_cats = []
                    for c in team_item["categories"]:
                        if isinstance(c, dict):
                            clean_cats.append(
                                {
                                    "name": c.get("name") or c.get("displayName"),
                                    "displayName": c.get("displayName"),
                                    "values": c.get("values", []),
                                    "ranks": c.get("ranks", []),
                                }
                            )
                    clean_t["categories"] = clean_cats
                trimmed_teams.append(clean_t)
            if trimmed_teams:
                trimmed_cats = trimmed_teams

        trimmed_fallback = fallback[:limit] if isinstance(fallback, list) else fallback
        final_cats = trimmed_cats if trimmed_cats else trimmed_fallback
        res_team: dict[str, Any] = {
            "sport": sport,
            "league": league,
            "count": len(trimmed_cats)
            if trimmed_cats
            else (len(trimmed_fallback) if isinstance(trimmed_fallback, list) else 1),
            "categories": final_cats,
        }
        res_team["leaders"] = trimmed_cats if trimmed_cats else trimmed_fallback
        return res_team

    def _format_league_groups(self, raw: dict[str, Any], sport: str, league: str) -> dict[str, Any]:
        """Format league division, conference, and structural group hierarchies."""
        raw_groups = raw.get("groups") if isinstance(raw, dict) else []
        groups = [] if raw_groups is None else raw_groups
        if not isinstance(groups, list):
            return {
                "sport": sport,
                "league": league,
                "count": 1,
                "groups": groups,
            }

        def _clean_group_node(node: Any) -> Any:
            if not isinstance(node, dict):
                return node
            clean = {k: v for k, v in node.items() if k not in ("logos", "links", "$ref")}
            if "team" in clean and isinstance(clean["team"], dict):
                clean["team"] = {
                    k: v for k, v in clean["team"].items() if k not in ("logos", "links", "$ref")
                }
            if "teams" in node and isinstance(node["teams"], list):
                clean_teams = []
                for tm in node["teams"]:
                    if isinstance(tm, dict):
                        c_tm = {k: v for k, v in tm.items() if k not in ("logos", "links", "$ref")}
                        if "team" in c_tm and isinstance(c_tm["team"], dict):
                            c_tm["team"] = {
                                k: v
                                for k, v in c_tm["team"].items()
                                if k not in ("logos", "links", "$ref")
                            }
                        clean_teams.append(c_tm)
                    else:
                        clean_teams.append(tm)
                clean["teams"] = clean_teams
            if "children" in node and isinstance(node["children"], list):
                clean["children"] = [_clean_group_node(c) for c in node["children"]]
            return clean

        cleaned_groups = [_clean_group_node(g) for g in groups]
        return {
            "sport": sport,
            "league": league,
            "count": len(cleaned_groups),
            "groups": cleaned_groups,
        }

    def _format_league_events(
        self, raw: dict[str, Any], sport: str, league: str, dates: str | None
    ) -> dict[str, Any]:
        """Format scheduled league competition events."""
        events = raw.get("events") or []
        return {
            "sport": sport,
            "league": league,
            "dates": dates,
            "count": len(events) if isinstance(events, list) else 1,
            "events": events,
        }

    def _format_league_draft(
        self, raw: dict[str, Any], sport: str, league: str, season: int | None
    ) -> dict[str, Any]:
        """Format league draft selections, rounds, and player picks."""
        if not isinstance(raw, dict):
            return {
                "sport": sport,
                "league": league,
                "season": season,
                "draft": raw,
            }

        def _clean_picks(picks_list: list[Any]) -> list[Any]:
            clean_picks = []
            for pk in picks_list:
                if not isinstance(pk, dict):
                    continue
                clean_pk = {
                    k: v
                    for k, v in pk.items()
                    if k not in ("broadcasts", "guid", "headshot", "links", "uid", "$ref")
                }
                if "team" in clean_pk and isinstance(clean_pk["team"], dict):
                    clean_pk["team"] = {
                        k: v
                        for k, v in clean_pk["team"].items()
                        if k not in ("logos", "links", "$ref")
                    }
                ath = pk.get("athlete")
                if isinstance(ath, dict):
                    raw_attrs = ath.get("attributes")
                    team_raw = ath.get("team")
                    clean_team = (
                        {k: v for k, v in team_raw.items() if k not in ("logos", "links", "$ref")}
                        if isinstance(team_raw, dict)
                        else team_raw
                    )
                    clean_ath = {
                        "id": ath.get("id"),
                        "displayName": ath.get("displayName"),
                        "position": (
                            ath.get("position", {}).get("name")
                            if isinstance(ath.get("position"), dict)
                            else ath.get("position")
                        ),
                        "team": clean_team,
                        "attributes": [
                            {
                                "name": a.get("name"),
                                "value": (
                                    a.get("displayValue")
                                    if a.get("displayValue") is not None
                                    else a.get("value")
                                ),
                            }
                            for a in (raw_attrs if isinstance(raw_attrs, list) else [])
                            if isinstance(a, dict)
                        ],
                    }
                    clean_pk["athlete"] = clean_ath
                clean_picks.append(clean_pk)
            return clean_picks

        draft_content = raw.get("draft") or raw.get("picks") or raw.get("rounds") or raw
        if isinstance(draft_content, list):
            return {
                "sport": sport,
                "league": league,
                "season": season,
                "draft": _clean_picks(draft_content),
            }
        if not isinstance(draft_content, dict):
            return {
                "sport": sport,
                "league": league,
                "season": season,
                "draft": draft_content,
            }
        clean_draft = {
            k: v for k, v in draft_content.items() if k not in ("broadcasts", "links", "$ref")
        }
        picks = draft_content.get("picks")
        if isinstance(picks, list):
            clean_draft["picks"] = _clean_picks(picks)
        rounds = draft_content.get("rounds")
        if isinstance(rounds, list):
            clean_rounds = []
            for r in rounds:
                if not isinstance(r, dict):
                    clean_rounds.append(r)
                    continue
                clean_r = {k: v for k, v in r.items() if k not in ("links", "$ref")}
                if "picks" in r and isinstance(r["picks"], list):
                    clean_r["picks"] = _clean_picks(r["picks"])
                clean_rounds.append(clean_r)
            clean_draft["rounds"] = clean_rounds
        return {
            "sport": sport,
            "league": league,
            "season": season,
            "draft": clean_draft,
        }

    def _format_scoreboard_header(
        self, raw: dict[str, Any], sport: str, league: str
    ) -> dict[str, Any]:
        """Format live ticker scoreboard header data across games."""
        sports_data = raw.get("sports") if isinstance(raw, dict) else None
        if not isinstance(sports_data, list):
            fallback = raw.get("leagues") or raw if isinstance(raw, dict) else raw
            return {
                "sport": sport,
                "league": league,
                "sports": fallback,
            }
        cleaned_sports = []
        for sp in sports_data:
            if not isinstance(sp, dict):
                continue
            c_sp: dict[str, Any] = {
                "id": sp.get("id"),
                "name": sp.get("name"),
                "slug": sp.get("slug"),
            }
            leagues = sp.get("leagues")
            if isinstance(leagues, list):
                c_leagues = []
                for lg in leagues:
                    if not isinstance(lg, dict):
                        continue
                    c_lg: dict[str, Any] = {
                        "id": lg.get("id"),
                        "name": lg.get("name"),
                        "abbreviation": lg.get("abbreviation"),
                        "slug": lg.get("slug"),
                    }
                    if "events" in lg and isinstance(lg["events"], list):
                        c_events = []
                        for ev in lg["events"]:
                            if not isinstance(ev, dict):
                                continue
                            c_ev: dict[str, Any] = {
                                "id": ev.get("id"),
                                "name": ev.get("name"),
                                "shortName": ev.get("shortName"),
                                "date": ev.get("date"),
                                "summary": ev.get("summary"),
                                "period": ev.get("period"),
                                "clock": ev.get("clock"),
                                "status": ev.get("status"),
                            }
                            comps = ev.get("competitors")
                            if isinstance(comps, list):
                                c_comps = []
                                for c in comps:
                                    if not isinstance(c, dict):
                                        continue
                                    c_entry: dict[str, Any] = {
                                        "id": c.get("id"),
                                        "homeAway": c.get("homeAway"),
                                        "score": c.get("score"),
                                        "winner": c.get("winner"),
                                    }
                                    t = c.get("team")
                                    if isinstance(t, dict):
                                        c_entry["team"] = {
                                            "id": t.get("id"),
                                            "name": t.get("name"),
                                            "displayName": t.get("displayName"),
                                            "abbreviation": t.get("abbreviation"),
                                        }
                                    c_comps.append(c_entry)
                                c_ev["competitors"] = c_comps
                            c_events.append(c_ev)
                        c_lg["events"] = c_events
                    c_leagues.append(c_lg)
                c_sp["leagues"] = c_leagues
            cleaned_sports.append(c_sp)
        return {
            "sport": sport,
            "league": league,
            "sports": cleaned_sports,
        }

    def _format_event_odds(
        self, raw: dict[str, Any], sport: str, league: str, event_id: str, competition_id: str
    ) -> dict[str, Any]:
        """Format event odds and sportsbook betting lines."""
        raw_items = raw.get("items") if isinstance(raw, dict) else None
        odds_list: list[Any] = (
            raw_items
            if isinstance(raw_items, list)
            else ([raw] if isinstance(raw, dict) and raw else [])
        )
        formatted_odds = []
        for it in odds_list:
            if not isinstance(it, dict):
                continue
            clean_odd = {k: v for k, v in it.items() if k not in ("links", "$ref", "propBets")}
            odd_id = _extract_id_from_ref(it)
            if odd_id:
                clean_odd["id"] = odd_id
            prov = it.get("provider")
            if isinstance(prov, dict):
                prov_id = _extract_id_from_ref(prov)
                clean_prov = {k: v for k, v in prov.items() if k not in ("links", "$ref")}
                if prov_id:
                    clean_prov["id"] = prov_id
                clean_odd["provider"] = clean_prov
            for side_key in ("homeTeamOdds", "awayTeamOdds"):
                side = it.get(side_key)
                if isinstance(side, dict):
                    clean_side = {k: v for k, v in side.items() if k not in ("links", "$ref")}
                    team_raw = side.get("team")
                    if isinstance(team_raw, dict):
                        tid = _extract_id_from_ref(team_raw)
                        if tid:
                            clean_side["team_id"] = tid
                            clean_side["team"] = {"id": tid}
                    clean_odd[side_key] = clean_side
            formatted_odds.append(clean_odd)

        if isinstance(raw_items, list):
            out_odds: Any = formatted_odds
        elif formatted_odds:
            out_odds = formatted_odds
        else:
            out_odds = raw
        return {
            "sport": sport,
            "league": league,
            "event_id": event_id,
            "competition_id": competition_id,
            "odds": out_odds,
        }

    def _format_play_by_play(
        self, raw: dict[str, Any], sport: str, league: str, event_id: str, competition_id: str
    ) -> dict[str, Any]:
        """Format chronological play-by-play drive and scoring actions."""
        raw_plays = raw.get("items") if isinstance(raw, dict) else None
        plays: list[Any] = (
            raw_plays
            if isinstance(raw_plays, list)
            else ([raw] if isinstance(raw, dict) and raw else [])
        )
        formatted_plays = []
        for pl in plays:
            if not isinstance(pl, dict):
                continue
            clean_pl = {k: v for k, v in pl.items() if k not in ("links", "$ref")}
            team_raw = pl.get("team")
            if isinstance(team_raw, dict):
                tid = _extract_id_from_ref(team_raw)
                if tid:
                    clean_pl["team_id"] = tid
                    clean_pl["team"] = {"id": tid}
            period_raw = pl.get("period")
            if isinstance(period_raw, dict):
                p_num = period_raw.get("number")
                if p_num is None:
                    extracted = _extract_id_from_ref(period_raw)
                    if extracted is not None:
                        p_num = int(extracted) if extracted.isdigit() else extracted
                elif isinstance(p_num, str) and p_num.isdigit():
                    p_num = int(p_num)
                clean_pl["period"] = {"number": p_num} if p_num is not None else period_raw
            if "participants" in pl and isinstance(pl["participants"], list):
                clean_parts = []
                for part in pl["participants"]:
                    if isinstance(part, dict):
                        c_part = {
                            k: v
                            for k, v in part.items()
                            if k not in ("links", "$ref", "statistics", "playStatistics")
                        }
                        ath_raw = part.get("athlete")
                        if isinstance(ath_raw, dict):
                            aid = _extract_id_from_ref(ath_raw)
                            if aid:
                                c_part["athlete_id"] = aid
                                c_part["athlete"] = {"id": aid}
                        pos_raw = part.get("position")
                        if isinstance(pos_raw, dict):
                            pos_id = _extract_id_from_ref(pos_raw)
                            if pos_id:
                                c_part["position_id"] = pos_id
                        clean_parts.append(c_part)
                clean_pl["participants"] = clean_parts
            if "teamParticipants" in pl and isinstance(pl["teamParticipants"], list):
                clean_tparts = []
                for tp in pl["teamParticipants"]:
                    if isinstance(tp, dict):
                        c_tp = {
                            k: v
                            for k, v in tp.items()
                            if k not in ("links", "$ref", "statistics", "playStatistics")
                        }
                        t_raw = tp.get("team")
                        if isinstance(t_raw, dict):
                            t_id = _extract_id_from_ref(t_raw)
                            if t_id:
                                c_tp["team_id"] = t_id
                                c_tp["team"] = {"id": t_id}
                        clean_tparts.append(c_tp)
                clean_pl["teamParticipants"] = clean_tparts
            formatted_plays.append(_clean_refs(clean_pl))

        if isinstance(raw_plays, list):
            out_plays: Any = formatted_plays
        elif formatted_plays:
            out_plays = formatted_plays
        else:
            out_plays = []

        return {
            "sport": sport,
            "league": league,
            "event_id": event_id,
            "competition_id": competition_id,
            "count": len(out_plays) if isinstance(out_plays, list) else 1,
            "plays": out_plays,
        }

    def _format_game_situation(
        self, raw: dict[str, Any], sport: str, league: str, event_id: str, competition_id: str
    ) -> dict[str, Any]:
        """Format real-time in-game possession, down, distance, and field position."""
        return {
            "sport": sport,
            "league": league,
            "event_id": event_id,
            "competition_id": competition_id,
            "situation": _clean_refs(raw) if isinstance(raw, dict) else raw,
        }

    def _format_win_probabilities(
        self, raw: dict[str, Any], sport: str, league: str, event_id: str, competition_id: str
    ) -> dict[str, Any]:
        """Format live and historical win probability curves across game progression."""
        probs = raw.get("items") or []
        clean_probs = _clean_refs(probs) if isinstance(probs, list) else probs
        return {
            "sport": sport,
            "league": league,
            "event_id": event_id,
            "competition_id": competition_id,
            "count": len(clean_probs) if isinstance(clean_probs, list) else 1,
            "probabilities": clean_probs,
        }

    def _format_game_predictor(
        self, raw: dict[str, Any], sport: str, league: str, event_id: str, competition_id: str
    ) -> dict[str, Any]:
        """Format pre-game and in-game matchup predictor and projected chance of winning."""
        if not isinstance(raw, dict):
            return {
                "sport": sport,
                "league": league,
                "event_id": event_id,
                "competition_id": competition_id,
                "predictor": raw,
            }
        clean_pred = {k: v for k, v in raw.items() if k not in ("links", "$ref")}
        for side_key in ("homeTeam", "awayTeam"):
            side = raw.get(side_key)
            if isinstance(side, dict):
                clean_side = {k: v for k, v in side.items() if k not in ("links", "$ref")}
                team_raw = side.get("team")
                if isinstance(team_raw, dict):
                    tid = _extract_id_from_ref(team_raw)
                    if tid:
                        clean_side["team_id"] = tid
                        clean_side["team"] = {"id": tid}
                clean_pred[side_key] = clean_side
        return {
            "sport": sport,
            "league": league,
            "event_id": event_id,
            "competition_id": competition_id,
            "predictor": clean_pred,
        }

    def _format_calendar(
        self, raw: dict[str, Any] | list[Any], sport: str, league: str, dates: str | None
    ) -> dict[str, Any]:
        """Format league calendar schedule dates and active competition windows."""
        raw_dict = raw if isinstance(raw, dict) else {}
        cal = raw_dict.get("eventDate") or raw_dict.get("sections") or raw
        active_dates = []
        if isinstance(raw_dict.get("eventDate"), dict):
            active_dates = raw_dict["eventDate"].get("dates", [])
        elif isinstance(raw_dict.get("dates"), list):
            active_dates = raw_dict["dates"]
        elif isinstance(raw_dict.get("items"), list) and all(
            isinstance(x, str) for x in raw_dict["items"]
        ):
            active_dates = raw_dict["items"]

        start_date = raw_dict.get("startDate") or (
            raw_dict.get("eventDate", {}).get("startDate")
            if isinstance(raw_dict.get("eventDate"), dict)
            else None
        )
        end_date = raw_dict.get("endDate") or (
            raw_dict.get("eventDate", {}).get("endDate")
            if isinstance(raw_dict.get("eventDate"), dict)
            else None
        )
        sections_raw = raw_dict.get("sections")
        sections: list[Any] = sections_raw if isinstance(sections_raw, list) else []
        formatted_sections = []
        for sec in sections:
            if not isinstance(sec, dict):
                continue
            sec_copy = dict(sec)
            st_raw = sec.get("seasonType")
            if isinstance(st_raw, dict) and "$ref" in st_raw:
                st_id = _extract_id_from_ref(st_raw)
                sec_copy["seasonType"] = {
                    "id": st_id,
                }
            formatted_sections.append(sec_copy)

        def _clean_calendar_item(it: Any) -> Any:
            if isinstance(it, dict) and "$ref" in it:
                ref_url = it["$ref"]
                segment = str(ref_url).split("?")[0].rstrip("/").split("/")[-1]
                return {"type": segment}
            return it

        calendar_out: Any = cal
        if isinstance(cal, dict) and "items" in cal:
            clean_items = [_clean_calendar_item(it) for it in cal.get("items", [])]
            calendar_out = {**cal, "items": clean_items}
        elif isinstance(cal, list):
            calendar_out = [_clean_calendar_item(it) for it in cal]

        return {
            "sport": sport,
            "league": league,
            "dates": dates,
            "start_date": start_date,
            "end_date": end_date,
            "active_dates": active_dates,
            "sections": formatted_sections if formatted_sections else sections,
            "calendar": calendar_out,
        }

    def _format_futures(
        self,
        raw: dict[str, Any],
        sport: str,
        league: str,
        season: int,
        team_map: dict[str, dict[str, Any]] | None = None,
        athlete_map: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Format championship and season outright futures betting markets."""
        raw_items_val = raw.get("items") if isinstance(raw, dict) else None
        raw_items: list[Any] = (
            raw_items_val
            if isinstance(raw_items_val, list)
            else ([raw] if (isinstance(raw, dict) and raw) else [])
        )
        formatted_futures = []
        for it in raw_items:
            if not isinstance(it, dict):
                continue
            it_copy = {k: v for k, v in it.items() if k not in ("$ref", "links")}
            f_list = it.get("futures")
            if isinstance(f_list, list):
                clean_f_list = []
                for prov in f_list:
                    if not isinstance(prov, dict):
                        continue
                    prov_copy = dict(prov)
                    books = prov.get("books")
                    if isinstance(books, list):
                        clean_books = []
                        for b in books:
                            if not isinstance(b, dict):
                                continue
                            b_copy = {k: v for k, v in b.items() if k not in ("$ref", "links")}
                            ath_raw = b.get("athlete")
                            if isinstance(ath_raw, dict):
                                ath_id = ath_raw.get("id") or _extract_id_from_ref(ath_raw)
                                ref_raw = ath_raw.get("$ref")
                                ref_str = str(ref_raw) if isinstance(ref_raw, str) else None
                                ath_meta = (
                                    (
                                        (athlete_map.get(ref_str) if ref_str else None)
                                        or (athlete_map.get(str(ath_id)) if ath_id else None)
                                    )
                                    if athlete_map
                                    else None
                                )
                                ath_info: dict[str, Any] = {
                                    "id": str(ath_id) if ath_id is not None else None,
                                    "name": ath_raw.get("displayName")
                                    or ath_raw.get("fullName")
                                    or ath_raw.get("name")
                                    or (ath_meta.get("name") if ath_meta else None),
                                }
                                if ath_meta and ath_meta.get("displayName"):
                                    ath_info["displayName"] = ath_meta["displayName"]
                                if ath_meta and ath_meta.get("jersey") is not None:
                                    ath_info["jersey"] = ath_meta["jersey"]
                                b_copy["athlete"] = ath_info
                                if ath_id:
                                    b_copy["athlete_id"] = str(ath_id)
                                if ath_info.get("name"):
                                    b_copy["athlete_name"] = ath_info["name"]

                            team_raw = b.get("team")
                            if isinstance(team_raw, dict):
                                team_id = team_raw.get("id") or _extract_id_from_ref(team_raw)
                                ref_raw_t = team_raw.get("$ref")
                                ref_str_t = str(ref_raw_t) if isinstance(ref_raw_t, str) else None
                                t_meta = (
                                    (
                                        (team_map.get(ref_str_t) if ref_str_t else None)
                                        or (team_map.get(str(team_id)) if team_id else None)
                                    )
                                    if team_map
                                    else None
                                )
                                team_info: dict[str, Any] = {
                                    "id": str(team_id) if team_id is not None else None,
                                    "name": team_raw.get("displayName")
                                    or team_raw.get("name")
                                    or (t_meta.get("name") if t_meta else None),
                                }
                                if t_meta and t_meta.get("abbreviation"):
                                    team_info["abbreviation"] = t_meta["abbreviation"]
                                b_copy["team"] = team_info
                                if team_id:
                                    b_copy["team_id"] = str(team_id)
                                if team_info.get("name"):
                                    b_copy["team_name"] = team_info["name"]

                            clean_books.append(b_copy)
                        prov_copy["books"] = clean_books
                    clean_f_list.append(prov_copy)
                it_copy["futures"] = clean_f_list
            formatted_futures.append(it_copy)

        if isinstance(raw_items_val, list):
            f_out: Any = formatted_futures
        elif formatted_futures:
            f_out = formatted_futures
        else:
            f_out = raw

        return {
            "sport": sport,
            "league": league,
            "season": season,
            "futures": f_out,
        }

    def _format_power_index(
        self,
        raw: dict[str, Any],
        sport: str,
        league: str,
        season: int,
        team_map: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Format team power index (FPI / BPI) ratings and efficiency metrics."""
        raw_items_val = raw.get("items") if isinstance(raw, dict) else None
        raw_items: list[Any] = (
            raw_items_val
            if isinstance(raw_items_val, list)
            else ([raw] if (isinstance(raw, dict) and raw) else [])
        )
        formatted_items = []
        for it in raw_items:
            if not isinstance(it, dict):
                continue
            item_copy = {k: v for k, v in it.items() if k not in ("links", "logos", "$ref")}
            team_raw = it.get("team")
            if isinstance(team_raw, dict):
                team_id = _extract_id_from_ref(team_raw)
                team_info = {
                    "id": team_id,
                    "name": team_raw.get("displayName") or team_raw.get("name"),
                    "abbreviation": team_raw.get("abbreviation"),
                }
                if team_map and team_id and team_id in team_map:
                    t_meta = team_map[team_id]
                    team_info["name"] = team_info["name"] or t_meta.get("name")
                    team_info["abbreviation"] = team_info["abbreviation"] or t_meta.get(
                        "abbreviation"
                    )
                item_copy["team"] = team_info

            if "predictives" in it and isinstance(it["predictives"], list):
                pred_map = {}
                for p in it["predictives"]:
                    if isinstance(p, dict) and "name" in p:
                        v = p.get("displayValue")
                        if v is None or v == "":
                            v = p.get("value")
                        pred_map[p["name"]] = v
                    elif isinstance(p, dict):
                        pred_map.update(p)
                item_copy["predictives"] = pred_map

            if "efficiencies" in it and isinstance(it["efficiencies"], list):
                eff_map = {}
                for e in it["efficiencies"]:
                    if isinstance(e, dict) and "name" in e:
                        v = e.get("displayValue")
                        if v is None or v == "":
                            v = e.get("value")
                        eff_map[e["name"]] = v
                    elif isinstance(e, dict):
                        eff_map.update(e)
                item_copy["efficiencies"] = eff_map

            formatted_items.append(_clean_refs(item_copy))
        if isinstance(raw_items_val, list):
            p_out: Any = formatted_items
        elif formatted_items:
            p_out = formatted_items
        else:
            p_out = raw
        return {
            "sport": sport,
            "league": league,
            "season": season,
            "power_index": p_out,
        }

    async def _season_year(self, s_san: str, lg_san: str, season: int | None) -> int:
        """Use an explicit season, or ESPN's current season for the league."""
        if season is not None:
            return season
        return await self._current_season(s_san, lg_san)

    def _page_fields(self, raw: dict[str, Any]) -> dict[str, Any]:
        """Copy the page counters ESPN actually returned."""
        out: dict[str, Any] = {}
        for src, dest in (
            ("count", "count"),
            ("pageIndex", "page_index"),
            ("pageSize", "page_size"),
            ("pageCount", "page_count"),
        ):
            if src in raw and raw[src] is not None:
                out[dest] = raw[src]
        return out

    def _clean_items(self, raw: dict[str, Any], limit: int | None = None) -> list[Any]:
        """Clean one page of inline items, optionally trimming to ``limit``."""
        items = raw.get("items")
        if not isinstance(items, list):
            return []
        if limit is not None:
            items = items[:limit] if limit > 0 else []
        cleaned = _clean_refs(items)
        return cleaned if isinstance(cleaned, list) else []

    def _ref_items(self, raw: dict[str, Any]) -> list[dict[str, str]]:
        """Turn a page of ``$ref`` objects into ``{id, ref}`` entries. No fan-out."""
        items = raw.get("items")
        entries: list[dict[str, str]] = []
        if not isinstance(items, list):
            return entries
        for item in items:
            if not isinstance(item, dict):
                continue
            entry: dict[str, str] = {}
            item_id = _extract_id_from_ref(item)
            if item_id:
                entry["id"] = item_id
            ref = item.get("$ref")
            if isinstance(ref, str):
                entry["ref"] = ref
            if entry:
                entries.append(entry)
        return entries

    def _labeled(
        self, raw: dict[str, Any], sport: str, league: str, items: list[Any]
    ) -> dict[str, Any]:
        out: dict[str, Any] = {"sport": sport, "league": league, "items": items}
        out.update(self._page_fields(raw))
        return out

    def _detail(self, raw: dict[str, Any], sport: str, league: str) -> dict[str, Any]:
        cleaned = _clean_refs(raw)
        body: dict[str, Any] = cleaned if isinstance(cleaned, dict) else {}
        return {"sport": sport, "league": league, **body}

    async def _golf_league(self, league: str) -> str:
        """Resolve a golf league slug. Other sports are not on the golf routes."""
        sport, resolved = normalize_sport_league("golf", league)
        if sport != "golf":
            raise ESPNValidationError(
                "Golf tournaments are golf only "
                f"(league {league!r} resolves to {sport}/{resolved})."
            )
        return self.sanitize_path_param(resolved)

    async def get_league_injuries(
        self,
        sport: str,
        league: str,
        page: int = 1,
        limit: int = 25,
    ) -> dict[str, Any]:
        """Fetch one page of the core v3 league injury report."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        raw = await self.request(
            "GET",
            f"v3/sports/{s_san}/{lg_san}/injuries",
            params={"page": page, "limit": limit},
            base_url=self.core_base_url,
        )
        return self._labeled(raw, s, lg, self._clean_items(raw))

    async def get_drives(
        self,
        sport: str,
        league: str,
        event_id: str,
        competition_id: str | None = None,
        page: int = 1,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Fetch drives for one competition. NFL and college football."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        eid = self.sanitize_path_param(event_id)
        cid = self.sanitize_path_param(competition_id or event_id)
        raw = await self.request(
            "GET",
            f"v3/sports/{s_san}/{lg_san}/events/{eid}/competitions/{cid}/drives",
            params={"page": page, "limit": limit},
            base_url=self.core_base_url,
        )
        result = self._labeled(raw, s, lg, self._clean_items(raw))
        result["event_id"] = event_id
        result["competition_id"] = competition_id or event_id
        return result

    async def get_drive_plays(
        self,
        sport: str,
        league: str,
        event_id: str,
        drive_id: str,
        competition_id: str | None = None,
        page: int = 1,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Fetch the plays inside one drive."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        eid = self.sanitize_path_param(event_id)
        did = self.sanitize_path_param(drive_id)
        cid = self.sanitize_path_param(competition_id or event_id)
        raw = await self.request(
            "GET",
            f"v2/sports/{s_san}/leagues/{lg_san}/events/{eid}/competitions/{cid}/drives/{did}/plays",
            params={"page": page, "limit": limit},
            base_url=self.core_base_url,
        )
        result = self._labeled(raw, s, lg, self._clean_items(raw))
        result["event_id"] = event_id
        result["drive_id"] = drive_id
        result["competition_id"] = competition_id or event_id
        return result

    async def get_qbr(
        self,
        sport: str,
        league: str,
        season: int | None = None,
        season_type: int = 2,
        week: int | None = None,
        split: int = 0,
        page: int = 1,
        limit: int = 25,
    ) -> dict[str, Any]:
        """Fetch QBR: the league list, one season, or one week split."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        params = {"page": page, "limit": limit}
        if week is not None:
            resolved = await self._season_year(s_san, lg_san, season)
            yr = self.sanitize_path_param(str(resolved))
            st = self.sanitize_path_param(str(season_type))
            wk = self.sanitize_path_param(str(week))
            sp = self.sanitize_path_param(str(split))
            raw = await self.request(
                "GET",
                f"v2/sports/{s_san}/leagues/{lg_san}/seasons/{yr}/types/{st}/weeks/{wk}/qbr/{sp}",
                params=params,
                base_url=self.core_base_url,
            )
            scope = "week"
        elif season is not None:
            yr = self.sanitize_path_param(str(season))
            raw = await self.request(
                "GET",
                f"v3/sports/{s_san}/{lg_san}/seasons/{yr}/qbr",
                params=params,
                base_url=self.core_base_url,
            )
            resolved = season
            scope = "season"
        else:
            raw = await self.request(
                "GET",
                f"v3/sports/{s_san}/{lg_san}/qbr",
                params=params,
                base_url=self.core_base_url,
            )
            resolved = None
            scope = "league"
        result = self._labeled(raw, s, lg, self._clean_items(raw))
        result["scope"] = scope
        result["season"] = resolved
        result["week"] = week
        return result

    async def list_golf_tournaments(self, league: str) -> dict[str, Any]:
        """List tournaments for one golf league."""
        lg_san = await self._golf_league(league)
        raw = await self.request(
            "GET",
            f"v3/sports/golf/{lg_san}/tournaments",
            base_url=self.core_base_url,
        )
        return self._labeled(raw, "golf", lg_san, self._clean_items(raw))

    async def get_golf_tournament(self, league: str, tournament_id: str) -> dict[str, Any]:
        """Fetch one golf tournament."""
        lg_san = await self._golf_league(league)
        tid = self.sanitize_path_param(tournament_id)
        raw = await self.request(
            "GET",
            f"v2/sports/golf/leagues/{lg_san}/tournaments/{tid}",
            base_url=self.core_base_url,
        )
        return self._detail(raw, "golf", lg_san)

    async def get_bets(self, kind: str = "trending", limit: int = 25) -> dict[str, Any]:
        """Fetch featured or trending bets, trimmed to ``limit`` items."""
        params = {"limit": limit}
        if kind == "featured":
            raw = await self.request(
                "GET", "v3/bets/featured", params=params, base_url=self.core_base_url
            )
        elif kind == "trending":
            raw = await self.request(
                "GET", "v3/bets/trending", params=params, base_url=self.core_base_url
            )
        else:
            raise ESPNValidationError("kind must be 'featured' or 'trending'.")
        items = self._clean_items(raw, limit)
        result: dict[str, Any] = {"kind": kind, "limit": limit, "items": items}
        result.update(self._page_fields(raw))
        return result

    async def get_bet_type(self, sport: str, league: str, bet_type_id: str) -> dict[str, Any]:
        """Fetch one bet type by numeric ESPN bet type id."""
        if _BET_TYPE_ID.fullmatch(bet_type_id) is None:
            raise ESPNValidationError("bet_type_id must be numeric.")
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        bid = self.sanitize_path_param(bet_type_id)
        raw = await self.request(
            "GET",
            f"v2/sports/{s_san}/leagues/{lg_san}/bet-types/{bid}",
            base_url=self.core_base_url,
        )
        return self._detail(raw, s, lg)

    async def get_awards(
        self,
        sport: str,
        league: str,
        season: int | None = None,
        page: int = 1,
        limit: int = 25,
    ) -> dict[str, Any]:
        """List season awards as ``{id, ref}`` rows."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        resolved = await self._season_year(s_san, lg_san, season)
        yr = self.sanitize_path_param(str(resolved))
        raw = await self.request(
            "GET",
            f"v2/sports/{s_san}/leagues/{lg_san}/seasons/{yr}/awards",
            params={"page": page, "limit": limit},
            base_url=self.core_base_url,
        )
        result = self._labeled(raw, s, lg, self._ref_items(raw))
        result["season"] = resolved
        return result

    async def get_award(
        self, sport: str, league: str, season: int, award_id: str
    ) -> dict[str, Any]:
        """Fetch one season award, including its winners."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        yr = self.sanitize_path_param(str(season))
        aid = self.sanitize_path_param(award_id)
        raw = await self.request(
            "GET",
            f"v2/sports/{s_san}/leagues/{lg_san}/seasons/{yr}/awards/{aid}",
            base_url=self.core_base_url,
        )
        result = self._detail(raw, s, lg)
        result["season"] = season
        return result

    async def list_coaches(
        self, sport: str, league: str, season: int | None = None
    ) -> dict[str, Any]:
        """List coaches, optionally for one season."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        if season is None:
            raw = await self.request(
                "GET",
                f"v3/sports/{s_san}/{lg_san}/coaches",
                base_url=self.core_base_url,
            )
        else:
            yr = self.sanitize_path_param(str(season))
            raw = await self.request(
                "GET",
                f"v3/sports/{s_san}/{lg_san}/seasons/{yr}/coaches",
                base_url=self.core_base_url,
            )
        result = self._labeled(raw, s, lg, self._clean_items(raw))
        result["season"] = season
        return result

    async def get_coach(
        self, sport: str, league: str, coach_id: str, season: int | None = None
    ) -> dict[str, Any]:
        """Fetch one coach for a season."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        resolved = await self._season_year(s_san, lg_san, season)
        yr = self.sanitize_path_param(str(resolved))
        cid = self.sanitize_path_param(coach_id)
        raw = await self.request(
            "GET",
            f"v2/sports/{s_san}/leagues/{lg_san}/seasons/{yr}/coaches/{cid}",
            base_url=self.core_base_url,
        )
        result = self._detail(raw, s, lg)
        result["season"] = resolved
        return result

    async def list_venues(
        self, sport: str, league: str, page: int = 1, limit: int = 25
    ) -> dict[str, Any]:
        """List venue references for a league."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        raw = await self.request(
            "GET",
            f"v2/sports/{s_san}/leagues/{lg_san}/venues",
            params={"page": page, "limit": limit},
            base_url=self.core_base_url,
        )
        return self._labeled(raw, s, lg, self._ref_items(raw))

    async def get_venue(self, sport: str, league: str, venue_id: str) -> dict[str, Any]:
        """Fetch one venue."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        vid = self.sanitize_path_param(venue_id)
        raw = await self.request(
            "GET",
            f"v2/sports/{s_san}/leagues/{lg_san}/venues/{vid}",
            base_url=self.core_base_url,
        )
        return self._detail(raw, s, lg)

    async def list_franchises(
        self, sport: str, league: str, page: int = 1, limit: int = 50
    ) -> dict[str, Any]:
        """List franchise references for a league."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        raw = await self.request(
            "GET",
            f"v2/sports/{s_san}/leagues/{lg_san}/franchises",
            params={"page": page, "limit": limit},
            base_url=self.core_base_url,
        )
        return self._labeled(raw, s, lg, self._ref_items(raw))

    async def get_franchise(self, sport: str, league: str, franchise_id: str) -> dict[str, Any]:
        """Fetch one franchise."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        fid = self.sanitize_path_param(franchise_id)
        raw = await self.request(
            "GET",
            f"v2/sports/{s_san}/leagues/{lg_san}/franchises/{fid}",
            base_url=self.core_base_url,
        )
        return self._detail(raw, s, lg)

    async def get_team_tournament_history(
        self, sport: str, league: str, team_id: str, history_type: str = "1"
    ) -> dict[str, Any]:
        """Fetch a team's tournament history. ESPN rejects non-tournament leagues."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        tid = self.sanitize_path_param(team_id)
        hid = self.sanitize_path_param(history_type)
        raw = await self.request(
            "GET",
            f"v2/sports/{s_san}/leagues/{lg_san}/teams/{tid}/history/{hid}",
            base_url=self.core_base_url,
        )
        result = self._detail(raw, s, lg)
        result["team_id"] = team_id
        result["history_type"] = history_type
        return result

    async def list_recruits(
        self, sport: str, league: str, year: int, page: int = 1, limit: int = 25
    ) -> dict[str, Any]:
        """List recruiting-class athlete references. College leagues."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        yr = self.sanitize_path_param(str(year))
        raw = await self.request(
            "GET",
            f"v2/sports/{s_san}/leagues/{lg_san}/seasons/{yr}/recruits",
            params={"page": page, "limit": limit},
            base_url=self.core_base_url,
        )
        result = self._labeled(raw, s, lg, self._ref_items(raw))
        result["year"] = year
        return result

    async def get_recruiting_rankings(self, sport: str, league: str, year: int) -> dict[str, Any]:
        """List recruiting ranking references for a class year. College leagues."""
        s, lg = normalize_sport_league(sport, league)
        s_san = self.sanitize_path_param(s)
        lg_san = self.sanitize_path_param(lg)
        yr = self.sanitize_path_param(str(year))
        raw = await self.request(
            "GET",
            f"v2/sports/{s_san}/leagues/{lg_san}/recruiting/{yr}/rankings",
            base_url=self.core_base_url,
        )
        result = self._labeled(raw, s, lg, self._ref_items(raw))
        result["year"] = year
        return result


# Backwards compatibility alias
TemplateClient = ESPNClient

# Default shared client instance
default_client = ESPNClient()


def get_client() -> ESPNClient:
    """Return active client, checking server.client for test monkeypatching."""
    try:
        import espn_mcp.server as srv

        if hasattr(srv, "client") and srv.client is not None:
            return srv.client
    except (ImportError, AttributeError):
        pass
    return default_client
