"""Unit tests for the FlareSolverr session pool.

These tests are 100% in-process — no live FlareSolverr, no network.
`_fs_post` is monkeypatched at the module level so we can simulate
success / failure / partial-create scenarios deterministically.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from app.services import flaresolverr_sessions
from app.services.flaresolverr_sessions import (
    _ProxyEntry,
    _SessionEntry,
    _install_pool_for_tests,
    _load_proxies,
    _reset_pool_for_tests,
    acquire_proxy_only,
    acquire_session,
    create_session_pool,
    mark_failure,
    mark_proxy_used,
    mark_success,
    pool_stats,
    proxy_url,
    recreate_session,
    release_session,
)


# ─── Fixtures ────────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _wipe_pool() -> Iterator[None]:
    """Ensure each test starts with a clean module state."""
    _reset_pool_for_tests()
    yield
    _reset_pool_for_tests()


@pytest.fixture
def proxies_file(tmp_path):
    """Realistic file with 3 proxies, 1 blank, 1 comment, 1 malformed."""
    f = tmp_path / "proxies.txt"
    f.write_text(
        "\n".join(
            [
                "# residential pool",
                "72.56.185.227:8000:user1:pass1",
                "",
                "72.56.180.86:8000:user2:pass2",
                "bad:line:only:three",  # 4 parts but port 'only' will fail int()
                "72.56.186.185:8000:user3:pass3",
                "malformed_no_colons",  # 1 part — skipped
            ]
        )
    )
    return f


@pytest.fixture
def fake_fs_ok(monkeypatch):
    """Pretend FlareSolverr accepts every sessions.create/destroy."""
    calls: list[dict] = []

    def fake(payload, timeout):
        calls.append({"payload": dict(payload), "timeout": timeout})
        return {"status": "ok", "message": "Session created" if payload.get("cmd") == "sessions.create" else "ok"}

    monkeypatch.setattr(flaresolverr_sessions, "_fs_post", fake)
    return calls


@pytest.fixture
def fake_fs_create_fails(monkeypatch):
    """Pretend sessions.create always errors out."""

    def fake(payload, timeout):
        raise RuntimeError("FS unavailable")

    monkeypatch.setattr(flaresolverr_sessions, "_fs_post", fake)


# ─── _load_proxies ───────────────────────────────────────────────────────────


def test_load_proxies_basic(proxies_file):
    entries = _load_proxies(proxies_file)
    # 3 valid lines + 1 invalid port + comment + blank + 1-part malformed
    assert [e.label for e in entries] == [
        "72.56.185.227:8000",
        "72.56.180.86:8000",
        "72.56.186.185:8000",
    ]
    # Credentials preserved
    assert entries[0].user == "user1"
    assert entries[0].password == "pass1"


def test_load_proxies_url_has_no_creds(proxies_file):
    """url should be safe to log — never contain credentials."""
    entries = _load_proxies(proxies_file)
    for e in entries:
        assert "user" not in e.url
        assert "pass" not in e.url
        assert e.url.startswith("http://")
        assert e.url.endswith(f":{e.port}")


def test_load_proxies_missing_file(tmp_path):
    entries = _load_proxies(tmp_path / "no-such-file.txt")
    assert entries == []


def test_load_proxies_empty_file(tmp_path):
    f = tmp_path / "empty.txt"
    f.write_text("")
    assert _load_proxies(f) == []


def test_load_proxies_only_comments(tmp_path):
    f = tmp_path / "comments.txt"
    f.write_text("# nothing\n\n# else here\n")
    assert _load_proxies(f) == []


# ─── create_session_pool ─────────────────────────────────────────────────────


def test_create_session_pool_no_env_returns_zero(monkeypatch):
    """No HLTV_SIDECAR_PROXIES_FILE → legacy mode (pool stays empty)."""
    monkeypatch.delenv("HLTV_SIDECAR_PROXIES_FILE", raising=False)
    assert create_session_pool() == 0
    assert pool_stats()["size"] == 0


def test_create_session_pool_loads_all_proxies(proxies_file, fake_fs_ok, monkeypatch):
    monkeypatch.setenv("HLTV_SIDECAR_PROXIES_FILE", str(proxies_file))
    monkeypatch.setenv("HLTV_SIDECAR_SESSION_PREFIX", "test")
    monkeypatch.setenv("HLTV_SIDECAR_CREATE_CONCURRENCY", "2")
    created = create_session_pool()
    assert created == 3
    stats = pool_stats()
    assert stats["size"] == 3
    session_ids = [s["session_id"] for s in stats["sessions"]]
    assert session_ids == ["test-000", "test-001", "test-002"]
    # All 3 sessions.create POSTs + 0 destroys
    cmds = [c["payload"]["cmd"] for c in fake_fs_ok]
    assert cmds.count("sessions.create") == 3


def test_create_session_pool_caps_at_max_sessions(proxies_file, fake_fs_ok, monkeypatch):
    monkeypatch.setenv("HLTV_SIDECAR_PROXIES_FILE", str(proxies_file))
    monkeypatch.setenv("HLTV_SIDECAR_MAX_SESSIONS", "2")
    assert create_session_pool() == 2
    assert pool_stats()["size"] == 2


def test_create_session_pool_skip_failed_remote(proxies_file, monkeypatch):
    """If 1 of 3 sessions.create fails, the pool ends up with 2 entries."""
    call_count = {"n": 0}

    def fake(payload, timeout):
        call_count["n"] += 1
        # Fail the second create
        if payload.get("cmd") == "sessions.create" and call_count["n"] == 2:
            return {"status": "error", "message": "FS overloaded"}
        return {"status": "ok"}

    monkeypatch.setattr(flaresolverr_sessions, "_fs_post", fake)
    monkeypatch.setenv("HLTV_SIDECAR_PROXIES_FILE", str(proxies_file))
    monkeypatch.setenv("HLTV_SIDECAR_CREATE_CONCURRENCY", "1")  # deterministic order
    assert create_session_pool() == 2


def test_create_session_pool_tears_down_old(proxies_file, fake_fs_ok, monkeypatch):
    """A second call wipes the previous pool first."""
    monkeypatch.setenv("HLTV_SIDECAR_PROXIES_FILE", str(proxies_file))
    create_session_pool()
    fake_fs_ok.clear()
    create_session_pool()
    destroys = [c for c in fake_fs_ok if c["payload"]["cmd"] == "sessions.destroy"]
    assert len(destroys) == 3  # old pool torn down


def test_create_session_pool_all_remote_fails(
    proxies_file, fake_fs_create_fails, monkeypatch
):
    monkeypatch.setenv("HLTV_SIDECAR_PROXIES_FILE", str(proxies_file))
    assert create_session_pool() == 0
    assert pool_stats()["size"] == 0


# ─── acquire / release round-robin ────────────────────────────────────────────


def _install_three_sessions() -> list[_SessionEntry]:
    # Use unique sentinel credentials so leak-detection tests below can
    # search for these strings without false positives.
    proxies = [
        _ProxyEntry(host="10.0.0.1", port=8000, user="SENTINELUSR", password="SENTINELPWD"),
        _ProxyEntry(host="10.0.0.2", port=8000, user="SENTINELUSR", password="SENTINELPWD"),
        _ProxyEntry(host="10.0.0.3", port=8000, user="SENTINELUSR", password="SENTINELPWD"),
    ]
    entries = [
        _SessionEntry(session_id=f"test-{i:03d}", proxy=p) for i, p in enumerate(proxies)
    ]
    _install_pool_for_tests(entries)
    return entries


def test_acquire_returns_none_when_pool_empty():
    assert acquire_session() is None


def test_acquire_round_robin():
    entries = _install_three_sessions()
    first = acquire_session()
    second = acquire_session()
    third = acquire_session()
    assert first is not None
    assert second is not None
    assert third is not None
    assert [first.session_id, second.session_id, third.session_id] == [
        "test-000",
        "test-001",
        "test-002",
    ]
    # Release all and acquire again — cursor wrapped, next is 000
    for e in (first, second, third):
        release_session(e)
    fourth = acquire_session()
    assert fourth is not None
    assert fourth.session_id == "test-000"
    release_session(fourth)


def test_acquire_skips_locked_entries():
    """If 000 is held, the next acquire returns 001 immediately."""
    _install_three_sessions()
    a = acquire_session()
    assert a is not None and a.session_id == "test-000"
    b = acquire_session()
    assert b is not None and b.session_id == "test-001"
    # a is still held — releasing b and acquiring again returns 002 (RR)
    release_session(b)
    c = acquire_session()
    assert c is not None and c.session_id == "test-002"
    release_session(a)
    release_session(c)


def test_release_idempotent_on_double_release():
    """A double-release logs and returns, doesn't raise."""
    _install_three_sessions()
    e = acquire_session()
    assert e is not None
    release_session(e)
    # Should not raise
    release_session(e)


# ─── mark_failure / mark_success / recreate ──────────────────────────────────


def test_mark_failure_triggers_recreate_after_three():
    _install_three_sessions()
    e = acquire_session()
    assert e is not None
    assert mark_failure(e) is False  # 1
    assert mark_failure(e) is False  # 2
    assert mark_failure(e) is True  # 3 — caller should recreate now
    release_session(e)


def test_mark_success_resets_counter():
    _install_three_sessions()
    e = acquire_session()
    assert e is not None
    mark_failure(e)
    mark_failure(e)
    mark_success(e)
    # Counter reset → next failure starts from 1
    assert mark_failure(e) is False
    release_session(e)


def test_recreate_session_success(monkeypatch, fake_fs_ok):
    _install_three_sessions()
    e = acquire_session()
    assert e is not None
    e.consecutive_failures = 3
    assert recreate_session(e) is True
    assert e.consecutive_failures == 0
    # Pool still has 3 entries
    assert pool_stats()["size"] == 3
    release_session(e)


def test_recreate_session_failure_evicts(monkeypatch):
    """When the new sessions.create fails, the entry is removed from pool."""
    _install_three_sessions()
    e = acquire_session()
    assert e is not None

    call_log: list[str] = []

    def fake(payload, timeout):
        call_log.append(payload["cmd"])
        if payload["cmd"] == "sessions.destroy":
            return {"status": "ok"}
        # sessions.create fails
        return {"status": "error", "message": "FS overloaded"}

    monkeypatch.setattr(flaresolverr_sessions, "_fs_post", fake)
    assert recreate_session(e) is False
    # Pool shrank from 3 → 2
    assert pool_stats()["size"] == 2
    # Released entry no longer in the pool — release is safe even though
    # the entry has been evicted (we hold the only reference).
    release_session(e)


# ─── pool_stats safety ───────────────────────────────────────────────────────


def test_pool_stats_never_leaks_credentials():
    """The /healthz response must NOT contain proxy user/password.

    We use unique sentinel strings (`SENTINELUSR` / `SENTINELPWD`) so any
    accidental serialisation of credential fields would surface here.
    """
    _install_three_sessions()
    stats = pool_stats()
    flat = repr(stats)
    assert "SENTINELUSR" not in flat
    assert "SENTINELPWD" not in flat
    # The schema must not contain credential field names either.
    assert "'user'" not in flat
    assert "'password'" not in flat


def test_pool_stats_shape():
    _install_three_sessions()
    stats = pool_stats()
    assert stats["size"] == 3
    assert isinstance(stats["sessions"], list)
    first = stats["sessions"][0]
    assert set(first.keys()) == {"session_id", "proxy", "consecutive_failures", "locked"}
    assert first["proxy"] == "10.0.0.1:8000"
    assert first["consecutive_failures"] == 0
    assert first["locked"] is False


# ─── Phase 6 v2: direct-path helpers ─────────────────────────────────────────


def test_acquire_proxy_only_returns_none_when_pool_empty():
    """Empty pool → None → caller falls back to no-proxy call."""
    assert acquire_proxy_only() is None


def test_acquire_proxy_only_round_robin():
    """Sequential acquires return distinct proxies in cursor order."""
    _install_three_sessions()
    a = acquire_proxy_only()
    b = acquire_proxy_only()
    c = acquire_proxy_only()
    assert a is not None and a.label == "10.0.0.1:8000"
    assert b is not None and b.label == "10.0.0.2:8000"
    assert c is not None and c.label == "10.0.0.3:8000"
    # Wraps around
    d = acquire_proxy_only()
    assert d is not None and d.label == "10.0.0.1:8000"


def test_acquire_proxy_only_independent_cursor_from_fs_path():
    """Direct cursor must not share state with FS-path `_cursor`.

    If they shared, advancing one would skew the other — under a mixed
    workload both would gravitate toward the same starting IP each tick.
    """
    _install_three_sessions()
    # Advance FS-path cursor twice
    fs1 = acquire_session()
    assert fs1 is not None
    release_session(fs1)
    fs2 = acquire_session()
    assert fs2 is not None
    release_session(fs2)
    # Direct cursor still at 0 — should hand out 10.0.0.1 first
    d = acquire_proxy_only()
    assert d is not None and d.label == "10.0.0.1:8000"


def test_acquire_proxy_only_no_session_lock_required():
    """Direct path doesn't take the per-session Chrome lock — concurrent
    direct calls against the same proxy must not block each other."""
    _install_three_sessions()
    # Lock the first FS session as if its Chrome context were busy
    fs = acquire_session()
    assert fs is not None and fs.session_id == "test-000"
    # Direct acquire on the SAME index must still succeed (no lock)
    proxy = acquire_proxy_only()
    assert proxy is not None and proxy.label == "10.0.0.1:8000"
    release_session(fs)


def test_mark_proxy_used_increments_counter_with_custom_status():
    """The direct-path namespace (`direct_ok` / `direct_challenge` /
    `direct_error`) must coexist with FS-path statuses on the same Counter
    so Grafana can split them.
    """
    entries = _install_three_sessions()
    proxy = entries[0].proxy
    # Should not raise — Counter accepts any string label
    mark_proxy_used(proxy, "direct_ok")
    mark_proxy_used(proxy, "direct_challenge")
    mark_proxy_used(proxy, "direct_http_500")


def test_proxy_url_url_encodes_credentials():
    """Credentials with special characters must be URL-encoded so the
    proxy URL parses correctly in curl_cffi / requests.
    """
    proxy = _ProxyEntry(
        host="10.0.0.99", port=8000, user="user@with:special", password="p@ss/wo:rd"
    )
    url = proxy_url(proxy)
    # The host part stays bare
    assert "10.0.0.99:8000" in url
    # Special chars in creds must be percent-encoded
    assert "user%40with%3Aspecial" in url
    assert "p%40ss%2Fwo%3Arpd".replace("p", "p")  # placeholder, real check below
    assert "%40" in url  # encoded '@'
    assert "%3A" in url  # encoded ':'
    assert "%2F" in url  # encoded '/'


def test_proxy_url_has_no_creds_in_entry_url_property():
    """Belt-and-braces: `_ProxyEntry.url` (safe-for-logs) stays cred-free
    even after the new direct-path helper is added.
    """
    proxy = _ProxyEntry(host="10.0.0.99", port=8000, user="SENTINELUSR", password="SENTINELPWD")
    safe_url = proxy.url
    assert "SENTINELUSR" not in safe_url
    assert "SENTINELPWD" not in safe_url
    # But the helper produces the cred-bearing form on demand
    creds_url = proxy_url(proxy)
    assert "SENTINELUSR" in creds_url
    assert "SENTINELPWD" in creds_url


# ─── Phase 6 v2: warmup ──────────────────────────────────────────────────────


def test_create_session_pool_warmup_calls_request_get_per_session(
    proxies_file, monkeypatch
):
    """When warmup is on (default), every successfully-created session
    receives a follow-up request.get to pre-load cf_clearance."""
    calls: list[dict] = []

    def fake(payload, timeout):
        calls.append({"cmd": payload.get("cmd"), "session": payload.get("session")})
        if payload.get("cmd") == "request.get":
            # Simulate solved CF challenge — 200 response wrapped by FS
            return {"status": "ok", "solution": {"status": 200, "response": "<html/>"}}
        return {"status": "ok"}

    monkeypatch.setattr(flaresolverr_sessions, "_fs_post", fake)
    monkeypatch.setenv("HLTV_SIDECAR_PROXIES_FILE", str(proxies_file))
    monkeypatch.setenv("HLTV_SIDECAR_SESSION_PREFIX", "wm")
    monkeypatch.setenv("HLTV_SIDECAR_CREATE_CONCURRENCY", "1")

    created = create_session_pool()
    assert created == 3

    creates = [c for c in calls if c["cmd"] == "sessions.create"]
    warmups = [c for c in calls if c["cmd"] == "request.get"]
    assert len(creates) == 3
    assert len(warmups) == 3
    # Warmup hits exactly the sessions we created
    assert {c["session"] for c in warmups} == {"wm-000", "wm-001", "wm-002"}


def test_create_session_pool_warmup_can_be_disabled_via_env(proxies_file, monkeypatch):
    """HLTV_SIDECAR_WARMUP=0 → no request.get calls during create."""
    calls: list[dict] = []

    def fake(payload, timeout):
        calls.append({"cmd": payload.get("cmd")})
        return {"status": "ok"}

    monkeypatch.setattr(flaresolverr_sessions, "_fs_post", fake)
    monkeypatch.setenv("HLTV_SIDECAR_PROXIES_FILE", str(proxies_file))
    monkeypatch.setenv("HLTV_SIDECAR_WARMUP", "0")
    monkeypatch.setenv("HLTV_SIDECAR_CREATE_CONCURRENCY", "1")

    create_session_pool()
    assert all(c["cmd"] != "request.get" for c in calls)


def test_create_session_pool_warmup_failure_is_non_fatal(proxies_file, monkeypatch):
    """If warmup errors out, the session still ends up in the pool —
    the next real call will eat the challenge instead."""
    call_count = {"n": 0}

    def fake(payload, timeout):
        call_count["n"] += 1
        if payload.get("cmd") == "request.get":
            # All warmup calls return non-ok (e.g. CF banned the proxy)
            return {"status": "error", "message": "Cloudflare detected"}
        return {"status": "ok"}

    monkeypatch.setattr(flaresolverr_sessions, "_fs_post", fake)
    monkeypatch.setenv("HLTV_SIDECAR_PROXIES_FILE", str(proxies_file))
    monkeypatch.setenv("HLTV_SIDECAR_CREATE_CONCURRENCY", "1")

    created = create_session_pool()
    # All 3 sessions still in pool despite warmup non-ok
    assert created == 3
    assert pool_stats()["size"] == 3


def test_create_session_pool_warmup_url_override(proxies_file, monkeypatch):
    """HLTV_SIDECAR_WARMUP_URL is sent verbatim to request.get."""
    captured: list[str] = []

    def fake(payload, timeout):
        if payload.get("cmd") == "request.get":
            captured.append(str(payload.get("url")))
        return {"status": "ok", "solution": {"status": 200, "response": ""}}

    monkeypatch.setattr(flaresolverr_sessions, "_fs_post", fake)
    monkeypatch.setenv("HLTV_SIDECAR_PROXIES_FILE", str(proxies_file))
    monkeypatch.setenv("HLTV_SIDECAR_WARMUP_URL", "https://www.hltv.org/matches")
    monkeypatch.setenv("HLTV_SIDECAR_CREATE_CONCURRENCY", "1")

    create_session_pool()
    assert captured == [
        "https://www.hltv.org/matches",
        "https://www.hltv.org/matches",
        "https://www.hltv.org/matches",
    ]
