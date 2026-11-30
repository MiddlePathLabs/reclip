"""Authentication, CSRF, rate limiting and the SSRF guard."""

import dataclasses

import pytest

from reclip import netguard
from reclip.security import (
    Auth,
    RateLimiter,
    RateLimited,
    Unauthorized,
    client_ip,
    same_origin,
)

KEY = "s3cret-key"


@pytest.fixture
def secured(settings, store, service):
    from reclip.web import create_app

    config = dataclasses.replace(settings, api_key=KEY, rate_limit=0)
    app = create_app(config, service=service, store=store, start_sweeper=False)
    app.config.update(TESTING=True)
    with app.test_client() as client:
        yield client


# -- authentication -------------------------------------------------------


def test_no_key_configured_means_no_auth(client):
    assert client.post("/api/info", json={"url": "https://example.com/v"}).status_code != 401


def test_api_requests_need_a_key(secured):
    assert secured.get("/api/history").status_code == 401
    assert secured.post("/api/info", json={"url": "https://example.com/v"}).status_code == 401


def test_api_key_header_is_accepted(secured, monkeypatch):
    from reclip import ytdlp
    from reclip.ytdlp import ProbeResult

    monkeypatch.setattr(ytdlp, "fetch_info", lambda s, u: ProbeResult(info={"title": "x",
                                                                           "formats": []},
                                                                      entries=[{"title": "x",
                                                                                "formats": []}]))
    response = secured.post("/api/info", json={"url": "https://example.com/v"},
                            headers={"X-API-Key": KEY})
    assert response.status_code == 200


def test_bearer_token_is_accepted(secured):
    response = secured.get("/api/history", headers={"Authorization": f"Bearer {KEY}"})
    assert response.status_code == 200


def test_wrong_key_is_rejected(secured):
    assert secured.get("/api/history", headers={"X-API-Key": "nope"}).status_code == 401


def test_health_is_public(secured):
    assert secured.get("/healthz").status_code == 200


def test_session_cookie_lets_a_browser_download(secured, monkeypatch):
    """A link click cannot send a header, so the cookie has to work."""
    from reclip import service as service_module
    from reclip.ytdlp import DownloadOutcome, ProbeResult

    info = {"id": "x", "extractor_key": "F",
            "formats": [{"format_id": "18", "height": 360, "vcodec": "avc1",
                         "acodec": "mp4a", "ext": "mp4"}]}
    monkeypatch.setattr(service_module.ytdlp, "fetch_info",
                        lambda s, u: ProbeResult(info=info, entries=[info]))

    def run_download(settings, plan, task_dir, *, on_event, cancel_event=None,
                     playlist_item=None):
        target = task_dir / "media.mp4"
        target.write_bytes(b"\x00" * 8)
        on_event({"kind": "final", "path": str(target)})
        return DownloadOutcome(0, str(target), None)

    monkeypatch.setattr(service_module.ytdlp, "run_download", run_download)

    bad = secured.post("/api/session", json={"key": "wrong"})
    assert bad.status_code == 401

    good = secured.post("/api/session", json={"key": KEY})
    assert good.status_code == 200
    assert "reclip_session" in good.headers.get("Set-Cookie", "")

    # Cookie is now in the client's jar: no header needed from here on.
    job_id = secured.post("/api/download", json={"url": "https://example.com/v"}).get_json()["job_id"]
    import time

    for _ in range(200):
        if secured.get(f"/api/status/{job_id}").get_json()["state"] == "completed":
            break
        time.sleep(0.02)
    assert secured.get(f"/api/file/{job_id}").status_code == 200


def test_session_cookie_is_httponly(secured):
    response = secured.post("/api/session", json={"key": KEY})
    cookie = response.headers["Set-Cookie"]
    assert "HttpOnly" in cookie
    assert "SameSite=Lax" in cookie


def test_a_tampered_cookie_is_rejected(secured):
    secured.set_cookie("reclip_session", "not-a-real-token")
    assert secured.get("/api/history").status_code == 401


def test_logout_clears_the_session(secured):
    secured.post("/api/session", json={"key": KEY})
    assert secured.get("/api/history").status_code == 200
    secured.delete("/api/session")
    assert secured.get("/api/history").status_code == 401


def test_auth_object_compares_keys_in_constant_time():
    auth = Auth("abc")
    assert auth._key_matches("abc") is True
    assert auth._key_matches("abd") is False
    assert auth._key_matches(None) is False
    assert Auth(None).enabled is False


# -- CSRF -----------------------------------------------------------------


def test_cross_site_post_is_blocked(secured):
    response = secured.post("/api/info", json={"url": "https://example.com/v"},
                            headers={"Origin": "https://evil.example"})
    assert response.status_code == 400
    assert response.get_json()["code"] == "cross_site"


def test_same_origin_post_is_allowed(client, monkeypatch):
    from reclip import ytdlp
    from reclip.ytdlp import ProbeResult

    info = {"title": "x", "id": "1", "extractor_key": "F", "formats": []}
    monkeypatch.setattr(ytdlp, "fetch_info",
                        lambda s, u: ProbeResult(info=info, entries=[info]))
    response = client.post("/api/info", json={"url": "https://example.com/v"},
                           headers={"Origin": "http://localhost"})
    assert response.status_code == 200


def test_request_without_origin_is_allowed(client):
    """Non-browser clients are not the CSRF threat."""
    assert client.get("/api/history").status_code == 200


def test_same_origin_helper_handles_garbage():
    class FakeRequest:
        headers = {"Origin": "http://[bad"}
        host = "localhost"

    assert same_origin(FakeRequest()) is False


def test_forwarded_header_cannot_choose_the_rate_limit_bucket():
    """A spoofed X-Forwarded-For must not hand out a fresh bucket per request.

    Only the address the proxy appended (the rightmost entry) identifies the
    caller; the entries to its left are whatever the client wrote.
    """
    class FakeRequest:
        remote_addr = "10.0.0.5"

        def __init__(self, forwarded):
            self.headers = {"X-Forwarded-For": forwarded}

    assert client_ip(FakeRequest("203.0.113.9, 198.51.100.4"), True) == "198.51.100.4"
    assert client_ip(FakeRequest("198.51.100.4"), True) == "198.51.100.4"
    assert client_ip(FakeRequest("203.0.113.9, 198.51.100.4"), False) == "10.0.0.5"


# -- rate limiting --------------------------------------------------------


def test_rate_limiter_enforces_the_window():
    clock = iter([0.0, 0.1, 0.2, 0.3])
    limiter = RateLimiter(2, 60, clock=lambda: next(clock))
    limiter.check(("ip", "GET"))
    limiter.check(("ip", "GET"))
    with pytest.raises(RateLimited) as caught:
        limiter.check(("ip", "GET"))
    assert caught.value.retry_after >= 1


def test_rate_limiter_allows_after_the_window():
    now = [0.0]
    limiter = RateLimiter(2, 10, clock=lambda: now[0])
    limiter.check(("ip", "GET"))
    limiter.check(("ip", "GET"))
    now[0] = 11.0
    limiter.check(("ip", "GET"))


def test_rate_limiter_prunes_stale_buckets():
    now = [0.0]
    limiter = RateLimiter(100, 1, clock=lambda: now[0], max_buckets=3)
    for index in range(10):
        now[0] = index
        limiter.check((f"ip{index}", "GET"))
    assert len(limiter._buckets) <= 3


def test_zero_limit_disables_the_limiter():
    limiter = RateLimiter(0, 60)
    for _ in range(50):
        limiter.check(("ip", "GET"))


def test_http_429_includes_retry_after(settings, store, service):
    """Expensive operations are throttled; the UI's polling is not.

    Counting status polls against the budget used to make two parallel
    downloads throttle the UI's own poller and flip cards into an error state.
    """
    from reclip.web import create_app

    config = dataclasses.replace(settings, rate_limit=2, api_key=None)
    app = create_app(config, service=service, store=store, start_sweeper=False)
    app.config.update(TESTING=True)
    with app.test_client() as client:
        # Reads never consume the budget, however many arrive.
        for _ in range(10):
            assert client.get("/api/history").status_code == 200

        # Mutations do, and answer with a usable Retry-After.
        assert client.post("/api/download", json={}).status_code == 400
        assert client.post("/api/download", json={}).status_code == 400
        response = client.post("/api/download", json={})
        assert response.status_code == 429
        assert int(response.headers["Retry-After"]) >= 1


def test_status_polling_never_throttles_a_download(settings, store, service, monkeypatch):
    """A downloading card polls once a second; that must not trip the limit."""
    from reclip.web import create_app
    from reclip.ytdlp import ProbeResult
    from reclip import service as service_module
    from reclip.ytdlp import DownloadOutcome

    info = {"id": "x", "extractor_key": "F", "title": "T",
            "formats": [{"format_id": "18", "height": 360, "vcodec": "avc1",
                         "acodec": "mp4a", "ext": "mp4"}]}
    monkeypatch.setattr(service_module.ytdlp, "fetch_info",
                        lambda s, u: ProbeResult(info=info, entries=[info]))

    def run_download(settings, plan, task_dir, *, on_event, cancel_event=None,
                     playlist_item=None):
        target = task_dir / "media.mp4"
        target.write_bytes(b"\x00" * 8)
        on_event({"kind": "final", "path": str(target)})
        return DownloadOutcome(0, str(target), None)

    monkeypatch.setattr(service_module.ytdlp, "run_download", run_download)

    config = dataclasses.replace(settings, rate_limit=5, api_key=None)
    app = create_app(config, service=service, store=store, start_sweeper=False)
    app.config.update(TESTING=True)
    with app.test_client() as client:
        job_id = client.post("/api/download", json={"url": "https://example.com/v"}).get_json()["job_id"]
        seen = set()
        for _ in range(20):
            response = client.get(f"/api/status/{job_id}")
            assert response.status_code == 200, "polling was throttled"
            seen.add(response.get_json()["state"])
            if "completed" in seen:
                break


# -- SSRF -----------------------------------------------------------------


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/x",
    "http://127.1.2.3/x",
    "http://169.254.169.254/latest/meta-data/",
    "http://10.0.0.5/x",
    "http://192.168.1.1/x",
    "http://172.16.0.1/x",
    "http://[::1]/x",
    "http://[fe80::1]/x",
    "http://0.0.0.0/x",
])
def test_private_targets_are_refused(real_netguard, url):
    with pytest.raises(netguard.UnsafeTarget):
        netguard.check_target(url)


def test_public_literal_is_allowed(real_netguard):
    assert netguard.check_target("https://1.1.1.1/x") == "https://1.1.1.1/x"


def test_private_targets_allowed_when_configured(real_netguard):
    assert netguard.check_target("http://127.0.0.1/x", allow_private=True)


def test_unresolvable_host_is_refused(real_netguard):
    with pytest.raises(netguard.UnsafeTarget):
        netguard.check_target("https://this-host-does-not-exist.invalid/x")


def test_ssrf_guard_is_applied_before_the_engine_runs(settings, store, service, real_netguard):
    """The endpoint must refuse an internal address even with a valid body."""
    from reclip.web import create_app

    config = dataclasses.replace(settings, api_key=None, allow_private_hosts=False,
                                 rate_limit=0)
    app = create_app(config, service=service, store=store, start_sweeper=False)
    app.config.update(TESTING=True)
    with app.test_client() as client:
        response = client.post("/api/info", json={"url": "http://169.254.169.254/x"})
        assert response.status_code == 400
        assert response.get_json()["code"] == "unsafe_target"
