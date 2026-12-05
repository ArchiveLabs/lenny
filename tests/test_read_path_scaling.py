"""The read path off the event loop: what nginx needs from /access, the streamed
readium proxy, and an Open Library cache that never shows a stale borrow state."""

import base64
import os

import pytest

os.environ.setdefault("TESTING", "true")

from fastapi.testclient import TestClient  # noqa: E402

from tests.test_read_gate import PATRON, borrowed_item  # noqa: E402,F401
from tests.test_security_readium import fetched  # noqa: E402,F401


def _client(signed_in=True):
    from lenny.app import app
    from lenny.core import auth
    c = TestClient(app, follow_redirects=False)
    if signed_in:
        c.cookies.set("session", auth.create_session_cookie(PATRON))
    return c


def test_access_tells_nginx_where_the_book_is_only_after_a_yes(borrowed_item):
    r = _client().get("/v1/api/items/99001/access")
    assert r.status_code == 204
    key = r.headers["X-Readium-Key"]
    assert base64.b64decode(key.replace("_", "/").replace("-", "+") + "==") == b"s3://bookshelf/99001.epub"
    assert r.headers["X-Item-Version"].isdigit() and r.headers["X-Lenny-Members"] == "0"

    r = _client(signed_in=False).get("/v1/api/items/99001/access")
    assert r.status_code == 403 and "X-Readium-Key" not in r.headers


def test_an_unknown_book_is_let_through_to_the_reader_but_never_to_its_files(borrowed_item):
    assert _client().get("/v1/api/items/424242/access").status_code == 204          # reader shows not-found
    r = _client().get("/v1/api/items/424242/access", params={"files": 1})
    assert r.status_code == 403 and "X-Readium-Key" not in r.headers


def test_proxy_streams_the_file_and_lets_the_browser_keep_it(borrowed_item, fetched):
    r = _client().get("/v1/api/items/99001/readium/OEBPS/ch1.xhtml")
    assert r.status_code == 200 and r.content == b"<html/>"
    assert r.headers["cache-control"] == "private, max-age=86400"
    assert r.headers["content-type"].startswith("application/xhtml+xml")


def test_a_readium_error_is_passed_on_and_not_kept(borrowed_item, monkeypatch):
    import httpx
    from lenny.core import readium

    class Missing:
        def build_request(self, method, url, **kw):
            return httpx.Request(method, url)

        async def send(self, request, stream=False):
            return httpx.Response(404, stream=httpx.ByteStream(b"no"), request=request)

    monkeypatch.setattr(readium, "async_client", lambda: Missing())
    r = _client().get("/v1/api/items/99001/readium/OEBPS/missing.xhtml")
    assert r.status_code == 404 and "max-age" not in r.headers.get("cache-control", "")


def test_open_library_cache_keys_on_borrow_state(monkeypatch):
    from lenny.core import api
    calls = []
    monkeypatch.setattr(api.LennyDataProvider, "search", lambda **kw: calls.append(kw) or len(calls))

    page = dict(query="edition_key:(OL1M)", limit=50, offset=0, lenny_ids={1: 1}, encryption_map={1: True})
    assert api._guarded_search(variant=False, borrowable_map={1: True}, **page) == 1
    assert api._guarded_search(variant=False, borrowable_map={1: True}, **page) == 1  # fresh: no call
    assert api._guarded_search(variant=False, borrowable_map={1: False}, **page) == 2  # lent: new answer
    assert api._guarded_search(variant=True, borrowable_map={1: False}, **page) == 3   # other auth mode
    assert len(calls) == 3
