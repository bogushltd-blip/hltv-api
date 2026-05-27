"""FlareSolverr session pool — round-robin per-proxy sessions.

Why this exists
───────────────
Upstream `app/services/base.py._make_request_flaresolverr` sends the
request to FlareSolverr without any proxy field. FlareSolverr therefore
talks to HLTV from the container's exit IP (= the host server). All of
our calls share that single IP, so Cloudflare rate-limits / challenges
hit hard once we exceed ~80-100 req/h.

FlareSolverr v3+ supports per-session proxy via the `sessions.create`
command. We create N sessions at startup (one per residential proxy
from a `host:port:user:pass` file), and `_make_request_flaresolverr`
picks the next session round-robin. The Cloudflare challenge state
lives inside each session, so the FS-managed Chrome context for proxy
X keeps its cookies — second request via session X usually skips the
challenge entirely (clearance cookie already issued for that IP).

Authentication caveat
─────────────────────
FlareSolverr supports proxy auth (`username` / `password`) ONLY at
`sessions.create`. The per-request `request.get` does NOT accept them.
That's why we pre-create sessions instead of inlining proxies in each
request.

Failure model
─────────────
If a session returns 403 / "challenge" repeatedly (3 in a row), the
proxy's exit IP is probably banned. We destroy that session and
recreate it with the SAME proxy after a cooldown — when the residential
pool rotates the underlying IP (usually every few minutes), the new IP
is fresh.

Concurrency
───────────
Sessions are reusable but not concurrent-safe — a single FS Chrome
context cannot handle two parallel `request.get` calls. We enforce
single-flight per session via a per-session `threading.Lock` (upstream
base.py is synchronous and runs in FastAPI's threadpool, so a sync lock
is the natural fit). Round-robin distributes load; with N sessions and
M ≤ N concurrent requests, no contention.

Backwards compatibility
───────────────────────
If `HLTV_SIDECAR_PROXIES_FILE` is unset or the file is empty/missing,
`create_session_pool()` becomes a no-op. `acquire_session()` returns
None, and base.py falls back to the legacy proxy-less call. Existing
deployments without this feature keep working unchanged.

Env vars
────────
- HLTV_SIDECAR_PROXIES_FILE — path inside the container (e.g.
  /proxies/proxies.txt). One `host:port:user:pass` per line. Lines
  starting with `#` ignored.
- HLTV_SIDECAR_MAX_SESSIONS — cap on pool size (default 31). If the
  file has more entries, only the first N are used. Useful to keep
  FlareSolverr memory bounded during canary deploy.
- HLTV_SIDECAR_SESSION_PREFIX — prefix for session IDs (default
  `proxy-pool`). Lets us run two patched sidecars side-by-side without
  session ID collisions in a shared FlareSolverr.

Metrics
───────
`hltv_sidecar_proxy_used{proxy_ip,status}` Counter is incremented on
each lifecycle event when `prometheus_client` is installed. The pool
works without metrics (no-op counter fallback).
"""

from __future__ import annotations

import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import requests

logger = logging.getLogger(__name__)


# ─── Config ──────────────────────────────────────────────────────────────────

_PROXIES_FILE_ENV = "HLTV_SIDECAR_PROXIES_FILE"
_MAX_SESSIONS_ENV = "HLTV_SIDECAR_MAX_SESSIONS"
_SESSION_PREFIX_ENV = "HLTV_SIDECAR_SESSION_PREFIX"
_CREATE_CONCURRENCY_ENV = "HLTV_SIDECAR_CREATE_CONCURRENCY"
_WARMUP_URL_ENV = "HLTV_SIDECAR_WARMUP_URL"
_WARMUP_ENABLED_ENV = "HLTV_SIDECAR_WARMUP"
_FLARESOLVERR_URL_ENV = "FLARESOLVERR_URL"

_DEFAULT_MAX_SESSIONS = 31
_DEFAULT_SESSION_PREFIX = "proxy-pool"
_DEFAULT_CREATE_CONCURRENCY = 5  # how many sessions.create in flight at once
_DEFAULT_WARMUP_URL = "https://www.hltv.org/"
_SESSION_CREATE_TIMEOUT_SEC = 90  # FS sessions.create spins up a Chrome context
_SESSION_WARMUP_TIMEOUT_SEC = 75  # warmup = one CF challenge solve
_FAILURES_BEFORE_RECREATE = 3


# ─── Data ────────────────────────────────────────────────────────────────────


@dataclass
class _ProxyEntry:
    """Parsed proxy line. `label` is host:port only (safe to log)."""

    host: str
    port: int
    user: str
    password: str

    @property
    def url(self) -> str:
        # FlareSolverr accepts the bare URL (no creds) plus separate
        # username/password fields, so we never bake credentials into
        # the URL string — keeps them out of any accidental logs.
        return f"http://{self.host}:{self.port}"

    @property
    def label(self) -> str:
        return f"{self.host}:{self.port}"


@dataclass
class _SessionEntry:
    """A live FlareSolverr session bound to one proxy."""

    session_id: str
    proxy: _ProxyEntry
    lock: threading.Lock = field(default_factory=threading.Lock)
    # Consecutive failures since the last success. Once we hit
    # `_FAILURES_BEFORE_RECREATE`, the caller is expected to call
    # `recreate_session(entry)` to swap CF cookies / try the next
    # rotating IP from the residential pool.
    consecutive_failures: int = 0


# ─── Module state ────────────────────────────────────────────────────────────

_session_pool: list[_SessionEntry] = []
_cursor: int = 0
# Separate cursor for direct-path acquire — they don't share a Chrome
# context, so single-flight-per-proxy isn't required; round-robin alone
# is enough to spread load. Keeping a distinct cursor prevents the
# direct path from competing with FS-path acquire for the same starting
# index every tick (which would bias both toward session-000).
_direct_cursor: int = 0
_state_lock = threading.Lock()  # protects _session_pool, _cursor, _direct_cursor


# ─── Optional metrics ────────────────────────────────────────────────────────
#
# prometheus_client is not a hard dependency — the pool degrades to a
# no-op counter when it's missing (keeps unit tests lean).

try:
    from prometheus_client import Counter  # type: ignore[import-not-found]

    HLTV_SIDECAR_PROXY_USED = Counter(
        "hltv_sidecar_proxy_used",
        "HLTV sidecar requests by proxy and result",
        ["proxy_ip", "status"],
    )
except Exception:  # pragma: no cover — only triggers on missing dep

    class _NoopCounter:
        def labels(self, **_: str) -> _NoopCounter:
            return self

        def inc(self, _: float = 1.0) -> None:
            return None

    HLTV_SIDECAR_PROXY_USED = _NoopCounter()  # type: ignore[assignment]


# ─── Loading ─────────────────────────────────────────────────────────────────


def _load_proxies(path: str | os.PathLike[str]) -> list[_ProxyEntry]:
    """Parse a `host:port:user:pass` file. Returns empty list on errors.

    Blank lines and `#` comments are skipped. Malformed lines log a
    warning and are skipped — partial pools are better than no pool.
    """
    p = Path(path)
    if not p.is_file():
        logger.warning("flaresolverr_sessions: proxies file not found: %s", p)
        return []

    out: list[_ProxyEntry] = []
    skipped = 0
    for lineno, raw in enumerate(p.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(":")
        if len(parts) != 4:
            logger.warning(
                "flaresolverr_sessions: bad line %d (got %d parts, expected 4)",
                lineno,
                len(parts),
            )
            skipped += 1
            continue
        host, port_raw, user, pw = parts
        try:
            port = int(port_raw)
        except ValueError:
            logger.warning("flaresolverr_sessions: bad port on line %d", lineno)
            skipped += 1
            continue
        out.append(_ProxyEntry(host=host, port=port, user=user, password=pw))

    logger.info(
        "flaresolverr_sessions: loaded %d proxies from %s (skipped %d)",
        len(out),
        p,
        skipped,
    )
    return out


def _get_flaresolverr_url() -> str:
    """Resolve FS URL from env. Falls back to in-container DNS default."""
    raw = os.environ.get(_FLARESOLVERR_URL_ENV, "").strip()
    if raw:
        return raw
    # Compose default from FLARESOLVERR_HOST/PORT (upstream env split)
    host = os.environ.get("FLARESOLVERR_HOST", "flaresolverr").strip() or "flaresolverr"
    port = os.environ.get("FLARESOLVERR_PORT", "8191").strip() or "8191"
    return f"http://{host}:{port}/v1"


# ─── Pool lifecycle ──────────────────────────────────────────────────────────


def _fs_post(payload: dict[str, object], timeout: float) -> dict[str, object]:
    """Thin wrapper around the FS POST so tests can monkeypatch one place."""
    url = _get_flaresolverr_url()
    response = requests.post(url, json=payload, timeout=timeout)
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        raise RuntimeError(f"flaresolverr returned non-dict: {data!r}")
    return data


def _create_session_remote(session_id: str, proxy: _ProxyEntry) -> bool:
    """POST sessions.create on FlareSolverr. Returns True on success."""
    try:
        data = _fs_post(
            {
                "cmd": "sessions.create",
                "session": session_id,
                "proxy": {
                    "url": proxy.url,
                    "username": proxy.user,
                    "password": proxy.password,
                },
            },
            timeout=_SESSION_CREATE_TIMEOUT_SEC,
        )
    except Exception as exc:
        logger.warning(
            "flaresolverr_sessions: sessions.create failed for %s (%s): %s",
            session_id,
            proxy.label,
            str(exc)[:200],
        )
        HLTV_SIDECAR_PROXY_USED.labels(proxy_ip=proxy.label, status="create_failed").inc()
        return False

    if data.get("status") != "ok":
        logger.warning(
            "flaresolverr_sessions: sessions.create non-ok for %s (%s): %s",
            session_id,
            proxy.label,
            str(data.get("message"))[:200],
        )
        HLTV_SIDECAR_PROXY_USED.labels(proxy_ip=proxy.label, status="create_failed").inc()
        return False

    logger.info(
        "flaresolverr_sessions: session %s created (proxy %s)", session_id, proxy.label
    )
    HLTV_SIDECAR_PROXY_USED.labels(proxy_ip=proxy.label, status="created").inc()
    return True


def _destroy_session_remote(session_id: str) -> None:
    """POST sessions.destroy. Errors are swallowed — we're about to drop
    the entry anyway."""
    try:
        _fs_post({"cmd": "sessions.destroy", "session": session_id}, timeout=15)
    except Exception as exc:
        logger.info(
            "flaresolverr_sessions: sessions.destroy failed for %s (ignored): %s",
            session_id,
            str(exc)[:200],
        )


def _warmup_session_remote(session_id: str, url: str, proxy_label: str) -> bool:
    """Solve one CF challenge on this session so `cf_clearance` lives in
    its Chrome cookie jar before real traffic starts.

    Without warmup, the first real request hitting a Cloudflare-protected
    page (e.g. /players/X/stats) sees a fresh session with no clearance →
    FS does an in-band challenge solve (~5-15s extra) → under burst load
    the first 7/8 calls time out / 5xx waiting their turn.

    Returns True on success. False is non-fatal — the caller just logs;
    the next real request through this session will eat the challenge.
    """
    try:
        data = _fs_post(
            {
                "cmd": "request.get",
                "url": url,
                "session": session_id,
                "maxTimeout": _SESSION_WARMUP_TIMEOUT_SEC * 1000,
            },
            timeout=_SESSION_WARMUP_TIMEOUT_SEC + 5,
        )
    except Exception as exc:
        logger.info(
            "flaresolverr_sessions: warmup failed for %s (%s): %s",
            session_id,
            proxy_label,
            str(exc)[:200],
        )
        HLTV_SIDECAR_PROXY_USED.labels(proxy_ip=proxy_label, status="warmup_error").inc()
        return False

    if data.get("status") != "ok":
        logger.info(
            "flaresolverr_sessions: warmup non-ok for %s (%s): %s",
            session_id,
            proxy_label,
            str(data.get("message"))[:200],
        )
        HLTV_SIDECAR_PROXY_USED.labels(proxy_ip=proxy_label, status="warmup_failed").inc()
        return False

    # Solution may still be a 403/503 if the proxy itself is banned —
    # treat that as a soft failure (counter only, no eviction yet).
    solution = data.get("solution") or {}
    status_code = solution.get("status", 0)
    if status_code >= 400:
        logger.info(
            "flaresolverr_sessions: warmup got HTTP %s for %s (%s)",
            status_code,
            session_id,
            proxy_label,
        )
        HLTV_SIDECAR_PROXY_USED.labels(
            proxy_ip=proxy_label, status=f"warmup_http_{status_code}"
        ).inc()
        return False

    HLTV_SIDECAR_PROXY_USED.labels(proxy_ip=proxy_label, status="warmup_ok").inc()
    return True


def create_session_pool() -> int:
    """Initialise the pool from `HLTV_SIDECAR_PROXIES_FILE`.

    Returns the number of sessions actually created. No-op (returns 0)
    when the env var is unset or the file is empty/missing — the rest
    of the app degrades gracefully to the legacy proxy-less behaviour.

    Safe to call once at FastAPI startup. Calling again is supported
    (used in tests) — the existing pool is torn down first.
    """
    global _session_pool, _cursor, _direct_cursor

    path = os.environ.get(_PROXIES_FILE_ENV, "").strip()
    if not path:
        logger.info(
            "flaresolverr_sessions: %s not set — pool disabled (legacy mode)",
            _PROXIES_FILE_ENV,
        )
        return 0

    try:
        max_sessions = int(os.environ.get(_MAX_SESSIONS_ENV, str(_DEFAULT_MAX_SESSIONS)))
    except ValueError:
        max_sessions = _DEFAULT_MAX_SESSIONS
    if max_sessions <= 0:
        max_sessions = _DEFAULT_MAX_SESSIONS

    prefix = os.environ.get(_SESSION_PREFIX_ENV, _DEFAULT_SESSION_PREFIX).strip()
    prefix = prefix or _DEFAULT_SESSION_PREFIX

    # Tear down any prior pool (idempotent for tests / hot-reload).
    with _state_lock:
        old = list(_session_pool)
        _session_pool = []
        _cursor = 0
    for entry in old:
        _destroy_session_remote(entry.session_id)

    proxies = _load_proxies(path)[:max_sessions]
    if not proxies:
        logger.warning(
            "flaresolverr_sessions: no usable proxies in %s — pool disabled", path
        )
        return 0

    try:
        create_concurrency = int(
            os.environ.get(_CREATE_CONCURRENCY_ENV, str(_DEFAULT_CREATE_CONCURRENCY))
        )
    except ValueError:
        create_concurrency = _DEFAULT_CREATE_CONCURRENCY
    create_concurrency = max(1, min(create_concurrency, len(proxies)))

    # Parallel sessions.create — each call spins up a Chrome context in
    # FS (~3-10s real-time). Sequentially N=31 takes 100-300s; in a
    # 5-wide thread pool the wall clock drops to ~30-60s. Order of
    # returned entries is preserved so session IDs map 1:1 to the file.
    sid_for_idx: dict[int, str] = {
        idx: f"{prefix}-{idx:03d}" for idx in range(len(proxies))
    }
    created_by_idx: dict[int, _SessionEntry] = {}

    def _worker(idx_and_proxy: tuple[int, _ProxyEntry]) -> None:
        idx, proxy = idx_and_proxy
        sid = sid_for_idx[idx]
        if _create_session_remote(sid, proxy):
            created_by_idx[idx] = _SessionEntry(session_id=sid, proxy=proxy)

    with ThreadPoolExecutor(max_workers=create_concurrency) as executor:
        list(executor.map(_worker, enumerate(proxies)))

    created_entries = [created_by_idx[i] for i in sorted(created_by_idx)]

    with _state_lock:
        _session_pool = created_entries
        _cursor = 0
        _direct_cursor = 0

    # Phase 6 v2 (warmup): each freshly-created session has an empty
    # cookie jar; the first real CF-protected request triggers an
    # in-band challenge solve (~5-15s) AND blocks the proxy semaphore
    # for that long. Under burst load right after rebuild the first
    # ~7/8 calls used to time out / 5xx. Warming each session with one
    # dummy request to hltv.org pre-loads `cf_clearance`, so real
    # traffic sees a warm Chrome context.
    #
    # Opt-out: HLTV_SIDECAR_WARMUP=0. Override target: HLTV_SIDECAR_WARMUP_URL.
    warmup_enabled = os.environ.get(_WARMUP_ENABLED_ENV, "1").strip() != "0"
    if warmup_enabled and created_entries:
        warmup_url = os.environ.get(_WARMUP_URL_ENV, _DEFAULT_WARMUP_URL).strip()
        warmup_url = warmup_url or _DEFAULT_WARMUP_URL

        def _warmup_worker(entry: _SessionEntry) -> bool:
            return _warmup_session_remote(entry.session_id, warmup_url, entry.proxy.label)

        with ThreadPoolExecutor(max_workers=create_concurrency) as executor:
            warmup_results = list(executor.map(_warmup_worker, created_entries))
        warmup_ok = sum(1 for r in warmup_results if r)
        logger.info(
            "flaresolverr_sessions: warmup done — %d/%d sessions primed (target=%s)",
            warmup_ok,
            len(created_entries),
            warmup_url,
        )

    logger.info(
        "flaresolverr_sessions: pool ready — %d/%d sessions live (concurrency=%d, warmup=%s)",
        len(created_entries),
        len(proxies),
        create_concurrency,
        "on" if warmup_enabled else "off",
    )
    return len(created_entries)


def destroy_session_pool() -> None:
    """Tear down all live sessions. Called from FastAPI shutdown."""
    global _session_pool, _cursor
    with _state_lock:
        old = list(_session_pool)
        _session_pool = []
        _cursor = 0
    for entry in old:
        _destroy_session_remote(entry.session_id)


# ─── Acquire / release / recover ─────────────────────────────────────────────


def acquire_session(timeout_sec: float = 30.0) -> _SessionEntry | None:
    """Round-robin pick the next session and acquire its lock.

    Returns None when the pool is empty (legacy mode) — the caller
    then falls back to the proxy-less FlareSolverr call.

    The caller MUST `release_session(entry)` when done, even on
    exceptions. Pattern (synchronous):

        entry = acquire_session()
        if entry is None:
            ...legacy call...
        else:
            try:
                ...use entry.session_id...
            finally:
                release_session(entry)

    `timeout_sec` is the upper bound on how long we'll wait for ANY
    session to become free. With N=31 sessions and concurrency ≤ N,
    this should never actually be reached.
    """
    global _cursor

    # Snapshot pool + cursor under the lock; the actual lock-acquire
    # happens outside `_state_lock` so we don't serialise all callers.
    with _state_lock:
        if not _session_pool:
            return None
        pool = list(_session_pool)
        start = _cursor
        _cursor = (_cursor + 1) % len(_session_pool)

    n = len(pool)

    # Fast pass: try non-blocking acquire on each entry in round-robin
    # order. Most of the time the (start)-th entry is free.
    for offset in range(n):
        idx = (start + offset) % n
        entry = pool[idx]
        if entry.lock.acquire(blocking=False):
            return entry

    # All busy — block on the head with a deadline. Single-flight per
    # session means a workload spike just queues briefly.
    head = pool[start % n]
    if head.lock.acquire(timeout=timeout_sec):
        return head

    logger.warning(
        "flaresolverr_sessions: acquire timeout after %.1fs (pool busy)", timeout_sec
    )
    return None


# ─── Direct-path helpers (Phase 6 v2) ───────────────────────────────────────
#
# Direct-path requests (services with use_flaresolverr=False — the bulk
# of upstream endpoints: profile / trophies / team / match stats / ranking)
# don't go through FlareSolverr at all; they hit HLTV via curl_cffi
# directly. Without proxy rotation those calls all share the container's
# exit IP — the very problem Phase 6 was meant to fix. These helpers reuse
# the FS-pool's proxy list (single source of truth for residential IPs)
# but skip the FS session/lock plumbing because direct curl_cffi calls
# can run in parallel against the same proxy entry without contention.


def acquire_proxy_only() -> _ProxyEntry | None:
    """Round-robin pick a proxy entry for the direct path.

    Returns None when the pool is empty — caller should fall back to the
    legacy proxy-less call (curl_cffi straight from the container's IP).

    No locking on the entry: direct curl_cffi calls don't need
    single-flight semantics. The state lock only guards the cursor
    advance + pool snapshot.
    """
    global _direct_cursor
    with _state_lock:
        if not _session_pool:
            return None
        idx = _direct_cursor % len(_session_pool)
        _direct_cursor = (_direct_cursor + 1) % len(_session_pool)
        # Snapshot the entry while still under the lock — the proxy field
        # itself is immutable so a post-lock reference is fine.
        return _session_pool[idx].proxy


def mark_proxy_used(proxy: _ProxyEntry, status: str) -> None:
    """Increment the per-IP counter without touching session/lock state.

    Use from the direct-path handler with status ∈
    {direct_ok, direct_challenge, direct_error, direct_http_<code>}.
    Separate `direct_*` namespace from FS-path's {ok, challenge, fs_error,
    network_error} so Grafana / alerts can split the two flows.
    """
    HLTV_SIDECAR_PROXY_USED.labels(proxy_ip=proxy.label, status=status).inc()


def proxy_url(proxy: _ProxyEntry) -> str:
    """Build the proxy URL with URL-encoded credentials.

    Returned string is what curl_cffi / requests want in the
    `proxies={'http': ..., 'https': ...}` dict. Credentials are baked
    in here (not in `_ProxyEntry.url` which keeps them out of any
    accidental logs of the entry itself).
    """
    from urllib.parse import quote

    return (
        f"http://{quote(proxy.user, safe='')}:{quote(proxy.password, safe='')}"
        f"@{proxy.host}:{proxy.port}"
    )


def release_session(entry: _SessionEntry) -> None:
    """Release the per-session lock. Idempotent: logs once and returns
    rather than raising on a double-release — the request path is the
    wrong place to crash on a lock-state bug.
    """
    try:
        entry.lock.release()
    except RuntimeError as exc:
        logger.info(
            "flaresolverr_sessions: release on unlocked %s (ignored): %s",
            entry.session_id,
            exc,
        )


def mark_success(entry: _SessionEntry) -> None:
    """Reset the per-session failure counter."""
    entry.consecutive_failures = 0
    HLTV_SIDECAR_PROXY_USED.labels(proxy_ip=entry.proxy.label, status="ok").inc()


def mark_failure(entry: _SessionEntry, reason: str = "challenge") -> bool:
    """Increment failure counter. Returns True if the caller should
    destroy + recreate this session (3 consecutive failures).
    """
    entry.consecutive_failures += 1
    HLTV_SIDECAR_PROXY_USED.labels(proxy_ip=entry.proxy.label, status=reason).inc()
    return entry.consecutive_failures >= _FAILURES_BEFORE_RECREATE


def recreate_session(entry: _SessionEntry) -> bool:
    """Destroy + re-create the FS session for `entry` keeping the same
    session_id and proxy. Useful after a sequence of CF challenges —
    the residential proxy has probably rotated to a fresh IP by then.

    Returns True if recreation succeeded. On failure the entry is
    removed from the pool to avoid handing out a dead session ID.
    """
    global _session_pool

    _destroy_session_remote(entry.session_id)
    if _create_session_remote(entry.session_id, entry.proxy):
        entry.consecutive_failures = 0
        return True

    # Recreation failed — evict to keep the pool healthy. The pool can
    # shrink to 0 entries; acquire_session() then returns None and the
    # caller falls back to the legacy path. Better than handing out a
    # dead session ID and 500-ing every subsequent request.
    with _state_lock:
        if entry in _session_pool:
            _session_pool.remove(entry)
        size_after = len(_session_pool)
    logger.warning(
        "flaresolverr_sessions: evicted dead session %s (pool size now %d)",
        entry.session_id,
        size_after,
    )
    return False


# ─── Introspection (for /healthz, tests) ─────────────────────────────────────


def pool_stats() -> dict[str, object]:
    """Snapshot suitable for a health endpoint. Safe to expose — only
    contains host:port labels, no credentials."""
    with _state_lock:
        snapshot = list(_session_pool)
    return {
        "size": len(snapshot),
        "sessions": [
            {
                "session_id": e.session_id,
                "proxy": e.proxy.label,
                "consecutive_failures": e.consecutive_failures,
                "locked": e.lock.locked(),
            }
            for e in snapshot
        ],
    }


# ─── Test-only helpers ───────────────────────────────────────────────────────
#
# Exposed so unit tests can inject a fake pool without going through
# the real `create_session_pool()` (which would POST to FS).


def _reset_pool_for_tests() -> None:
    """Wipe the module state. Call from test setup / teardown."""
    global _session_pool, _cursor, _direct_cursor
    with _state_lock:
        _session_pool = []
        _cursor = 0
        _direct_cursor = 0


def _install_pool_for_tests(entries: list[_SessionEntry]) -> None:
    """Force a known pool — used by unit tests to assert round-robin."""
    global _session_pool, _cursor, _direct_cursor
    with _state_lock:
        _session_pool = list(entries)
        _cursor = 0
        _direct_cursor = 0
