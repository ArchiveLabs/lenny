"""Many patrons asking for the same Open Library answer at once must cost one upstream call."""
import os
os.environ.setdefault("TESTING", "true")
import threading
import time

import pytest
import requests

from lenny.core.upstream import Guard, UpstreamUnavailable


class Upstream:
    """A slow Open Library: counts calls and the most it served at once."""
    def __init__(self, delay=0.2, fail=False):
        self.delay, self.fail = delay, fail
        self.calls = self.live = self.peak = 0
        self.lock = threading.Lock()

    def __call__(self, value="v"):
        with self.lock:
            self.calls += 1
            self.live += 1
            self.peak = max(self.peak, self.live)
        try:
            time.sleep(self.delay)
            if self.fail:
                raise requests.exceptions.Timeout("slow")
            return f"{value}{self.calls}"
        finally:
            with self.lock:
                self.live -= 1


def crowd(n, fn):
    """Run fn from n threads released together; return (results, errors)."""
    go, out, errs = threading.Barrier(n), [], []
    def one():
        go.wait()
        try:
            out.append(fn())
        except Exception as e:
            errs.append(e)
    ts = [threading.Thread(target=one) for _ in range(n)]
    for t in ts: t.start()
    for t in ts: t.join()
    return out, errs


def test_cold_stampede_is_one_upstream_call():
    up, g = Upstream(), Guard()
    out, errs = crowd(100, lambda: g.cached("page1", up))
    assert up.calls == 1 and not errs and set(out) == {"v1"}


def test_stale_copy_is_served_at_once_while_one_refresh_runs():
    up, g = Upstream(delay=0.3), Guard(fresh_ttl=0.05)
    assert g.cached("page1", up) == "v1"
    time.sleep(0.1)  # now stale, still within stale_ttl
    t = time.perf_counter()
    out, errs = crowd(100, lambda: g.cached("page1", up))
    assert time.perf_counter() - t < 0.2, "nobody waited for Open Library"
    assert set(out) == {"v1"} and not errs
    time.sleep(0.4)  # the single background refresh lands
    assert up.calls == 2 and g.cached("page1", up) == "v2"


def test_leader_failure_is_shared_not_retried_by_every_waiter():
    up, g = Upstream(fail=True), Guard(threshold=100)
    out, errs = crowd(50, lambda: g.cached("page1", up))
    assert up.calls == 1 and not out and len(errs) == 50
    assert all(isinstance(e, requests.exceptions.Timeout) for e in errs)


def test_upstream_calls_per_worker_are_capped():
    up, g = Upstream(), Guard(concurrency=2)
    keys = iter(range(10))
    lock = threading.Lock()
    def distinct():
        with lock:
            k = next(keys)
        return g.cached(k, up)
    out, errs = crowd(10, distinct)
    assert up.peak <= 2 and up.calls == 10 and not errs


def test_saturated_upstream_keeps_serving_stale_without_new_threads():
    up, g = Upstream(delay=0.3), Guard(fresh_ttl=0.01, concurrency=1)
    g.cached("a", up)
    g.cached("b", up)
    time.sleep(0.05)
    blocker = threading.Thread(target=lambda: Guard.cached(g, "c", up)); blocker.start()  # holds the only slot
    time.sleep(0.05)
    before = threading.active_count()
    assert g.cached("a", up) == "v1"  # stale, refresh skipped: no slot free
    assert threading.active_count() == before
    blocker.join()


def test_expiry_is_spread_and_never_outlives_stale_ttl():
    g = Guard(fresh_ttl=600, stale_ttl=3600)
    spans = {g._fresh_for(("q", i)) for i in range(500)}
    assert min(spans) >= 540 and max(spans) <= 660 and len(spans) > 50
    assert Guard(fresh_ttl=600, stale_ttl=60)._fresh_for("k") == 60


def test_breaker_open_with_nothing_cached_raises_without_calling():
    up, g = Upstream(fail=True), Guard(threshold=1)
    with pytest.raises(requests.exceptions.Timeout):
        g.cached("x", up)
    with pytest.raises(UpstreamUnavailable):
        g.cached("y", up)
    assert up.calls == 1
