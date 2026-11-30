"""Access control: authentication, CSRF protection and rate limiting.

Authentication has to work for two different clients. An API consumer sends a
key in a header; a browser cannot, and ``/api/file/<id>`` is reached by plain
navigation, so the browser exchanges the same key once for a signed cookie.
Both paths are therefore equivalent, and neither requires the frontend to
attach headers to a link.

Everything is off by default so the localhost quick start keeps working; set
``RECLIP_API_KEY`` to turn it on.
"""

from __future__ import annotations

import hashlib
import hmac
import threading
import time
from collections import deque
from urllib.parse import urlparse

from itsdangerous import BadSignature, URLSafeTimedSerializer

from .errors import ReclipError

COOKIE_NAME = "reclip_session"
KEY_HEADER = "X-API-Key"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class Unauthorized(ReclipError):
    status = 401
    code = "unauthorized"


class RateLimited(ReclipError):
    status = 429
    code = "rate_limited"

    def __init__(self, message, retry_after):
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


def client_ip(request, trust_proxy):
    """Return the caller's address, honouring a forwarded header only on trust.

    ``X-Forwarded-For`` is caller-controlled, so using it without a proxy in
    front would let anyone bypass the rate limiter by inventing addresses.

    With a proxy, read the *rightmost* entry: that is the address the proxy
    appended, so it is the peer it actually saw. Everything to its left was
    written by the caller and can be re-invented on every request, which would
    hand out a fresh rate-limit bucket each time if it were trusted.
    """
    if trust_proxy:
        forwarded = request.headers.get("X-Forwarded-For", "")
        last = forwarded.rsplit(",", 1)[-1].strip()
        if last:
            return last
    return request.remote_addr or "unknown"


def same_origin(request):
    """True when the request looks like it came from this site.

    A malicious page can make a browser POST to ``http://localhost:8899``; it
    cannot forge ``Origin``. Non-browser clients send no Origin/Referer at all
    and are allowed through, because they are not the CSRF threat.
    """
    source = request.headers.get("Origin") or request.headers.get("Referer")
    if not source:
        return True
    try:
        parsed = urlparse(source)
    except ValueError:
        return False
    return bool(parsed.netloc) and parsed.netloc == request.host


class Auth:
    """API-key authentication with a signed session cookie for browsers."""

    def __init__(self, api_key, *, max_age=604800, secure=False):
        self.api_key = api_key or None
        self.max_age = max_age
        self.secure = secure
        self._serializer = None
        if self.api_key:
            secret = hashlib.sha256(self.api_key.encode("utf-8")).hexdigest()
            self._serializer = URLSafeTimedSerializer(secret, salt="reclip-session")

    @property
    def enabled(self):
        return self.api_key is not None

    def _key_matches(self, supplied):
        if not self.api_key or not isinstance(supplied, str) or not supplied:
            return False
        return hmac.compare_digest(supplied, self.api_key)

    def header_key(self, request):
        supplied = request.headers.get(KEY_HEADER, "")
        if not supplied:
            authorization = request.headers.get("Authorization", "")
            if authorization.lower().startswith("bearer "):
                supplied = authorization[7:].strip()
        return supplied

    def cookie_is_valid(self, request):
        if self._serializer is None:
            return False
        token = request.cookies.get(COOKIE_NAME)
        if not token:
            return False
        try:
            self._serializer.loads(token, max_age=self.max_age)
        except BadSignature:
            return False
        return True

    def is_authenticated(self, request):
        if not self.enabled:
            return True
        if self._key_matches(self.header_key(request)):
            return True
        return self.cookie_is_valid(request)

    def issue_cookie(self, response, key):
        """Validate *key* and, when it is right, set the session cookie."""
        if not self._key_matches(key):
            return False
        token = self._serializer.dumps("session")
        response.set_cookie(
            COOKIE_NAME,
            token,
            max_age=self.max_age,
            httponly=True,
            samesite="Lax",
            secure=self.secure,
            path="/",
        )
        return True

    @staticmethod
    def clear_cookie(response):
        response.delete_cookie(COOKIE_NAME, path="/")
        return response


class RateLimiter:
    """Sliding-window limiter with bounded memory.

    Buckets are pruned on every check, so an attacker rotating addresses cannot
    grow the table without bound.
    """

    def __init__(self, limit, window, *, clock=time.monotonic, max_buckets=10000):
        self.limit = limit
        self.window = window
        self.clock = clock
        self.max_buckets = max_buckets
        self._lock = threading.Lock()
        self._buckets: dict[tuple[str, str], deque] = {}
        self._last_prune = clock()

    def check(self, key):
        """Record a hit; raise :class:`RateLimited` when over the limit."""
        if self.limit <= 0:
            return
        now = self.clock()
        with self._lock:
            self._prune(now)
            bucket = self._buckets.setdefault(key, deque())
            while bucket and now - bucket[0] >= self.window:
                bucket.popleft()
            if len(bucket) >= self.limit:
                retry_after = self.window - (now - bucket[0]) if bucket else self.window
                raise RateLimited("Too many requests; slow down", retry_after)
            bucket.append(now)

    def _prune(self, now):
        if now - self._last_prune < self.window and len(self._buckets) < self.max_buckets:
            return
        self._last_prune = now
        stale = [
            key for key, bucket in self._buckets.items()
            if not bucket or now - bucket[-1] >= self.window
        ]
        for key in stale:
            del self._buckets[key]
        if len(self._buckets) > self.max_buckets:
            # Shed the oldest half rather than growing without bound.
            ordered = sorted(self._buckets, key=lambda item: self._buckets[item][-1])
            for key in ordered[: len(ordered) // 2]:
                del self._buckets[key]

    def reset(self):
        with self._lock:
            self._buckets.clear()


def constant_time_equals(left, right):
    if not isinstance(left, str) or not isinstance(right, str):
        return False
    return hmac.compare_digest(left, right)
