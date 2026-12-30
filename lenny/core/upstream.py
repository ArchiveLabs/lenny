"""Keep Open Library trouble from taking Lenny down with it.

Every OPDS page asks Open Library for its metadata, and the library Lenny uses
makes that request with no timeout. When openlibrary.org is slow or unreachable
each patron's request then waits (a minute or more), the worker threads fill with
waiting requests, and the whole API stops answering, even for pages that never
touch Open Library.

Small guards, shared by every request in a worker process:

* a deadline on every call (`OL_TIMEOUT`), so a request fails fast;
* a circuit breaker: after `FAILURE_THRESHOLD` failures in a row, calls are not
  attempted for `COOLDOWN` seconds, so a down service costs nothing while it is
  down, and one probe is let through afterwards to find out if it came back;
* the last good answer for the same question, served when a call fails or the
  breaker is open, so a patron sees a slightly old feed instead of an empty one.
* with `cached`, a recent answer (`FRESH_TTL`) served without asking at all, refreshed by one
  background call when it ages, and one call per question when nothing is cached:
  many patrons asking at once cost one Open Library call, not one each.

State is per worker process on purpose: it needs no shared store, and each worker
discovers an outage after a handful of failed calls.
"""

import logging
import os
import threading
import time
from collections import OrderedDict
from types import SimpleNamespace

import requests

logger = logging.getLogger(__name__)

OL_TIMEOUT = float(os.environ.get("LENNY_OL_TIMEOUT", 8))
STALE_TTL = int(os.environ.get("LENNY_OL_STALE_TTL", 3600))
STALE_MAX_ENTRIES = int(os.environ.get("LENNY_OL_MAX_ENTRIES", 20000))
FAILURE_THRESHOLD = 3
COOLDOWN = 30
# An answer this young is served without asking Open Library at all.
FRESH_TTL = float(os.environ.get("LENNY_OL_FRESH_TTL", 600))
# Most Open Library calls one worker makes at once, whatever the traffic: room for
# the catalog routes' 4 threads (db.ol_threads) plus a bulk import's 4 matchers.
OL_CONCURRENCY = int(os.environ.get("LENNY_OL_CONCURRENCY", 8))


class UpstreamUnavailable(requests.exceptions.RequestException):
    """Raised without calling out, because the breaker is open and nothing is cached.

    A RequestException so the existing "Open Library unreachable" handlers
    answer with an empty catalog, exactly as they do for a real failure.
    """


def install_timeout(module) -> None:
    """Give `module.requests.get` a default timeout.

    pyopds2_openlibrary calls `requests.get(...)` bare. Looking `requests.get` up
    at call time keeps `patch("requests.get")` working in tests.
    """
    def get(url, **kwargs):
        kwargs.setdefault("timeout", OL_TIMEOUT)
        return requests.get(url, **kwargs)

    module.requests = SimpleNamespace(
        **{**{k: v for k, v in vars(requests).items() if not k.startswith("__")}, "get": get})


class _Flight:
    """One upstream call in progress for a key; everyone else asking for that key waits on it."""
    def __init__(self):
        self.done = threading.Event()
        self.value = self.error = None


class Guard:
    def __init__(self, threshold=FAILURE_THRESHOLD, cooldown=COOLDOWN,
                 stale_ttl=STALE_TTL, max_entries=STALE_MAX_ENTRIES, clock=time.monotonic,
                 fresh_ttl=FRESH_TTL, concurrency=OL_CONCURRENCY, timeout=OL_TIMEOUT):
        self.threshold, self.cooldown = threshold, cooldown
        self.stale_ttl, self.max_entries, self.clock = stale_ttl, max_entries, clock
        self.fresh_ttl, self.timeout = fresh_ttl, timeout
        self._lock = threading.Lock()
        self._failures = 0
        self._open_until = 0.0
        self._stale = OrderedDict()
        self._flights = {}
        self._slots = threading.BoundedSemaphore(concurrency)

    def _fresh_for(self, key) -> float:
        # +-10% per key, so pages cached in the same minute do not all expire in the same second.
        return min(self.stale_ttl, self.fresh_ttl * (0.9 + (hash(key) % 201) / 1000))

    def _is_open(self) -> bool:
        return self.clock() < self._open_until

    def _remember(self, key, value) -> None:
        with self._lock:
            self._stale[key] = (self.clock(), value)
            self._stale.move_to_end(key)
            while len(self._stale) > self.max_entries:
                self._stale.popitem(last=False)

    def _recall(self, key):
        with self._lock:
            hit = self._stale.get(key)
        if hit and self.clock() - hit[0] <= self.stale_ttl:
            return hit[1]
        return None

    def call(self, key, fn, *args, **kwargs):
        """Run `fn`; on failure return the last good answer for `key` if any.

        For callers with their own cache rules (bulk import, preload): every call asks.
        With nothing cached the failure propagates (or UpstreamUnavailable, if the
        breaker is open), for the caller's existing handler.
        """
        if self._is_open():
            if (stale := self._recall(key)) is not None:
                return stale
            raise UpstreamUnavailable("upstream unavailable; retrying shortly")
        return self._attempt(key, fn, args, kwargs)

    def cached(self, key, fn, *args, **kwargs):
        """The answer for `key`, asking Open Library as rarely as possible.

        * fresh copy (younger than `fresh_ttl`): returned, no upstream call;
        * stale copy (younger than `stale_ttl`): returned at once, and ONE background
          refresh starts for everyone who asks meanwhile;
        * nothing usable: one caller asks upstream, every concurrent caller for the
          same key waits for that answer (or its error) instead of asking again.

        With nothing cached the failure propagates (or UpstreamUnavailable, if the
        breaker is open or upstream is saturated), for the caller's existing handler.
        """
        with self._lock:
            hit = self._stale.get(key)
            age = self.clock() - hit[0] if hit else None
            if hit and age <= self._fresh_for(key):
                return hit[1]
            flight = self._flights.get(key)
            lead = flight is None and not self._is_open()
            if lead:
                flight = self._flights[key] = _Flight()
        if hit and age <= self.stale_ttl:
            if lead:
                if self._slots.acquire(blocking=False):
                    threading.Thread(target=self._fly, args=(key, flight, fn, args, kwargs, True),
                                     daemon=True).start()
                else:  # upstream busy: keep serving the stale copy; a later request refreshes it
                    self._land(key, flight)
            return hit[1]
        if lead:
            self._fly(key, flight, fn, args, kwargs, False)
        elif flight is None:
            raise UpstreamUnavailable("upstream unavailable; retrying shortly")
        elif not flight.done.wait(2 * self.timeout):
            raise UpstreamUnavailable("upstream slow; retrying shortly")
        if flight.error is not None:
            raise flight.error
        return flight.value

    def _fly(self, key, flight, fn, args, kwargs, have_slot):
        try:
            if not have_slot and not self._slots.acquire(timeout=self.timeout):
                raise UpstreamUnavailable("too many Open Library calls in flight")
            try:
                flight.value = self._attempt(key, fn, args, kwargs)
            finally:
                self._slots.release()
        except BaseException as e:  # waiters re-raise the leader's error rather than retrying
            flight.error = e
        finally:
            self._land(key, flight)

    def _land(self, key, flight):
        with self._lock:
            if self._flights.get(key) is flight:
                del self._flights[key]
        flight.done.set()

    def _attempt(self, key, fn, args, kwargs):
        try:
            result = fn(*args, **kwargs)
        except (requests.exceptions.RequestException, OSError) as e:
            with self._lock:
                self._failures += 1
                if self._failures >= self.threshold:
                    # Re-arming on each failed probe keeps a long outage quiet.
                    self._open_until = self.clock() + self.cooldown
            logger.warning("Open Library call failed (%s)", e)
            if (stale := self._recall(key)) is not None:
                return stale
            raise
        with self._lock:
            self._failures = 0
        self._remember(key, result)
        return result


open_library = Guard()
