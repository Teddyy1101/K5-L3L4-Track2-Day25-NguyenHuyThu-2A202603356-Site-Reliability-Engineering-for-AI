"""Gateway reliability policy — THIS is the file you edit (Parts B and C).

The frozen gateway (vlab/gateway.py) imports this module and calls the hooks
below on every request. Every decision here reacts only to the signals the
gateway passes in (status code, retry-after, in-flight count, recent p95 TTFT,
success/failure of each provider call); nothing looks at which lab scenario runs.

Rules: standard library only; do not import from vlab/; keep hook signatures.
"""
from __future__ import annotations

import random
import threading
import time

# --------------------------------------------------------------------------
# Tunables. The lab reads these; each value is justified in REPORT.md.
# --------------------------------------------------------------------------
CONFIG = {
    "primary_model": "main-large",
    "fallback_model": "fallback-small",  # 12 slots, ~2x faster: degrade instead of failing
    "max_attempts": 3,               # total tries per model (1 try + 2 retries)
    "request_timeout_s": 2.0,        # a call queued > 2 s already blew the 800 ms TTFT target
    "max_inflight": 12,              # gateway concurrency cap (C)
    "tenant_rate_per_s": 10.0,       # token-bucket refill per tenant, requests/s (C)
    "tenant_burst": 12,              # token-bucket capacity per tenant (C)
    "breaker_failure_threshold": 5,  # consecutive failures that open the breaker (B)
    "breaker_reset_s": 2.0,          # how long the breaker stays open (B)
    # extra knobs used only inside this file
    "backoff_base_s": 0.05,          # first retry waits U(0, 50 ms)
    "backoff_cap_s": 0.4,            # never sleep more than this on exponential backoff
    "retry_after_cap_s": 2.0,        # longest retry-after we are willing to honour
    "retry_429": True,               # retry 429 after retry-after (B3 trade-off)
    "shed_p95_ms": 600.0,            # shed early when recent p95 TTFT approaches the SLO
    "heavy_window_s": 2.0,           # tenant rate-limited within 2 s = heavy hitter, shed first
    "heavy_max_inflight": 6,         # heavy tenant may fill the 6 decode slots, never queue
}

# Transient, server-side statuses: the same request may succeed a moment later.
RETRYABLE = {429, 500, 502, 503}


# --------------------------------------------------------------------------
# B1 · Retry with backoff
# --------------------------------------------------------------------------
def backoff_delay(attempt: int, retry_after_s: float | None, rng: random.Random) -> float:
    """Seconds to wait before retry number `attempt` (1 = first retry).

    * retry-after present (429): the provider told us when tokens come back;
      retrying earlier is a guaranteed 429 that only burns a call. Honour it,
      plus a little jitter so retries from many requests do not land together,
      but never wait longer than `retry_after_cap_s`.
    * otherwise: exponential backoff with full jitter,
      sleep = U(0, min(cap, base * 2^(attempt-1))).
    """
    if retry_after_s is not None and retry_after_s > 0:
        return min(float(CONFIG["retry_after_cap_s"]), retry_after_s + rng.uniform(0, 0.1))
    ceiling = min(float(CONFIG["backoff_cap_s"]), float(CONFIG["backoff_base_s"]) * (2 ** (attempt - 1)))
    return rng.uniform(0, ceiling)


def is_retryable(status: int) -> bool:
    """Retry only transient server-side failures.

    503/502/500: provider overloaded or flaky -> another try often succeeds.
    429: rate limited -> retry, but only after retry-after (see backoff_delay).
    504 (our own timeout) is NOT retried on the same model: the call already
    spent request_timeout_s, a second wait would double TTFT; the gateway
    moves on to the fallback model instead.
    Other 4xx (400, 401, 403, 404, 413...) are deterministic client errors:
    retrying returns the same answer and only multiplies load.
    """
    if status == 429:
        return bool(CONFIG["retry_429"])
    return status in RETRYABLE


# --------------------------------------------------------------------------
# B2 · Circuit breaker (one instance per model)
# --------------------------------------------------------------------------
class CircuitBreaker:
    """closed -> open after N consecutive failures -> half-open after `reset_s`
    (exactly one probe request goes through) -> closed on success / open on
    failure. Thread-safe: the gateway calls it from many threads."""

    def __init__(self, failure_threshold: int, reset_s: float):
        self.failure_threshold = max(1, int(failure_threshold))
        self.reset_s = float(reset_s)
        self.state = "closed"
        self.failures = 0
        self.opened_at = 0.0
        self.probe_out = False
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            if self.state == "closed":
                return True
            if self.state == "open":
                if now() - self.opened_at < self.reset_s:
                    return False
                self.state = "half_open"
                self.probe_out = False
            # half-open: let a single probe through, reject the rest
            if not self.probe_out:
                self.probe_out = True
                return True
            return False

    def record(self, success: bool) -> None:
        with self.lock:
            if success:
                self.failures = 0
                if self.state != "closed":
                    self.state = "closed"
                    self.probe_out = False
                return
            self.failures += 1
            if self.state == "half_open" or (self.state == "closed" and self.failures >= self.failure_threshold):
                self.state = "open"
                self.opened_at = now()
                self.probe_out = False
            elif self.state == "open":
                self.opened_at = now()  # straggler failure: keep the model resting


# --------------------------------------------------------------------------
# C1 · Per-tenant token bucket
# --------------------------------------------------------------------------
class TokenBucket:
    """Refill `rate_per_s` tokens per second up to `burst`; one token per
    request. Thread-safe.

    The gateway calls `bucket.allow()` and then `should_shed()` on the same
    request thread, so an admitted bucket leaves a note in a thread-local:
    `should_shed` can then tell a tenant that has hit its own limit in the
    last `heavy_window_s` seconds (a heavy hitter) from one that stays under
    its rate, and shed the heavy one first.
    """

    def __init__(self, rate_per_s: float, burst: int):
        self.rate_per_s = float(rate_per_s)
        self.burst = float(burst)
        self.tokens = float(burst)
        self.ts = now()
        self.last_reject = float("-inf")
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            t = now()
            self.tokens = min(self.burst, self.tokens + (t - self.ts) * self.rate_per_s)
            self.ts = t
            ok = self.tokens >= 1.0
            if ok:
                self.tokens -= 1.0
            else:
                self.last_reject = t
            _admitted.heavy = ok and (t - self.last_reject) < float(CONFIG["heavy_window_s"])
            return ok


_admitted = threading.local()  # was this thread's request admitted for a heavy tenant?


# --------------------------------------------------------------------------
# C2 · Admission control / load shedding
# --------------------------------------------------------------------------
def should_shed(inflight: int, recent_p95_ttft_ms: float | None) -> bool:
    """Answer 503 now instead of queueing a request that will miss the SLO.

    * Heavy tenants (rate-limited by their own bucket in the last
      `heavy_window_s`) may hold at most `heavy_max_inflight` = the primary's
      6 decode slots: they can fill the model but never build a queue in
      front of it, so a light tenant such as `shop` never waits behind them.
    * Everybody: hard cap `max_inflight`. Above it a queue forms in front of
      the decode slots, and each queued request adds about one service time /
      slots to everybody's TTFT. When recent p95 TTFT is already near the SLO
      (`shed_p95_ms`) the cap drops to 3/4 to drain the queue sooner.
    Shedding is gated on inflight, so it can never latch on a stale p95: as
    soon as inflight falls we admit again and the p95 signal refreshes.
    """
    heavy = bool(getattr(_admitted, "heavy", False))
    _admitted.heavy = False
    cap = int(CONFIG["max_inflight"])
    if recent_p95_ttft_ms is not None and recent_p95_ttft_ms > float(CONFIG["shed_p95_ms"]):
        cap = (3 * cap) // 4
    if inflight >= cap:
        return True
    return heavy and inflight >= int(CONFIG["heavy_max_inflight"])


def now() -> float:
    return time.monotonic()

# --- variant b1-retry: CONFIG overrides on top of submission/policy.py
CONFIG['fallback_model'] = None
CONFIG['breaker_failure_threshold'] = 1000000000
