#!/usr/bin/env python

"""
    API routes for Lenny,
    including the root endpoint and upload endpoint.

    :copyright: (c) 2015 by AUTHORS
    :license: see LICENSE for more details
"""

import json
import logging
import os
import re
import httpx
import requests
from functools import wraps
from typing import Optional, Generator, List
from urllib.parse import urlencode, urlsplit

logger = logging.getLogger(__name__)

_MAX_LIMIT  = 1000
_MAX_OFFSET = 100_000

# Standard Ebooks batch import. ~10s per book, so 100 is already a ~15 minute run;
# the cap exists so one click can't tie up a worker for hours.
_SE_DEFAULT_LIMIT = 25
_SE_MAX_LIMIT     = 100
_SE_RUN_TTL       = 3600  # how long one run blocks another
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Request,
    UploadFile,
    File,
    Form,
    HTTPException,
    status,
    Body,
    Cookie,
    Query,
)
from starlette.concurrency import run_in_threadpool
import anyio
from functools import partial
from fastapi.responses import (
    HTMLResponse,
    RedirectResponse,
    Response,
    JSONResponse,
    StreamingResponse,
)
from starlette.background import BackgroundTask
from lenny.core import auth, librarians
from lenny.core.db import run_blocking, ol_threads
from lenny.core.api import LennyAPI, auth_document
from lenny.core import ol_bootstrap
from lenny.core.cache import Cache
from lenny.core.briet import BRIET, import_briet_books, parse_olid
from lenny.core.imports import ImportJob, PENDING as IMPORT_PENDING
from lenny.core.standardebooks import import_standardebooks
from lenny.core.openlibrary import ol_auth_status
from lenny import configs
from pyopds2_lenny import LennyDataProvider, build_post_borrow_publication, LennyDataRecord
from lenny.core.patron_auth import AuthModeManager as _AuthModeManager
from lenny.core.exceptions import (
    INVALID_ITEM,
    InvalidFileError,
    ItemExistsError,
    ItemNotFoundError,
    LoanNotRequiredError,
    DatabaseInsertError,
    DatabaseDeleteError,
    DatabaseUpdateError,
    FileTooLargeError,
    S3UploadError,
    BookUnavailableError,
    PatronLoanLimitError,
    EmailNotFoundError,
    LendingNotConfiguredError,
    LoanNotFoundError,
    OTPGenerationError,
    RateLimitError,
)
from lenny.schemas.ol import OLLoginRequest
from lenny.core import readium
from lenny.core.readium import ReadiumAPI
from lenny.core.oauth2 import AccessToken
from lenny.core.models import Item, Loan, SubscriptionRead, ACCESS_MODES
from lenny.core import ghost
from lenny.core.utils import encode_book_path, hash_email, parse_modified_since, to_iso_utc
from lenny.core.db import session as db
from urllib.parse import quote

# Uploads write to S3 and Postgres synchronously. They run on their own small
# pool, not the shared one every other sync endpoint uses, so a burst of
# uploads cannot take the threads patrons need to read or borrow.
_UPLOAD_LIMITER = anyio.CapacityLimiter(LennyAPI.UPLOAD_CONCURRENCY)


def _run_upload(fn, *args, **kwargs):
    """Call `fn` on an upload thread, then drop that thread's database session.

    The app's per-request cleanup only removes the session of the thread that
    handled the request; a worker thread's session would otherwise live as long
    as the thread does, holding objects (and possibly a connection) with it.
    """
    try:
        return fn(*args, **kwargs)
    finally:
        db.remove()
# Item titles, covers and authors come from Open Library. When it cannot be reached the listing says so
# (503, which the UI can show) instead of crashing with a 500 or pretending the library is empty.
_OL_DOWN = (httpx.HTTPError, requests.RequestException)


def _post_borrow_without_metadata(book_id, auth_mode_direct: bool) -> dict:
    """The post-borrow publication when Open Library cannot supply the title: same read and return links."""
    from urllib.parse import quote
    api = f"{LennyAPI.make_url('').rstrip('/')}/v1/api/"
    manifest = quote(f"{api}items/{book_id}/readium/manifest.json", safe="")
    return_href, return_type = f"{api}items/{book_id}/return", "application/opds-publication+json"
    if auth_mode_direct:
        return_href, return_type = return_href + "?beta=true", "text/html"
    return {
        "metadata": {"title": "Unknown Title"},
        "links": [
            {"rel": "self", "href": f"{api}opds/{book_id}", "type": "application/opds-publication+json"},
            {"rel": "http://opds-spec.org/acquisition", "href": f"{api[:-len('v1/api/')]}read/manifest/{manifest}", "type": "text/html", "title": "Read"},
            {"rel": "http://opds-spec.org/acquisition/return", "href": return_href, "type": return_type, "title": "Return"},
            {"rel": "profile", "href": f"{api}profile", "type": "application/opds-profile+json", "title": "User Profile"},
        ],
    }


def _ol_unavailable() -> HTTPException:
    return HTTPException(status_code=503, detail="Open Library is unreachable, so book details cannot be loaded right now. Try again shortly.")


COOKIES_MAX_AGE = 604800  # 1 week

def extract_session(request: Request, session: Optional[str] = None) -> Optional[str]:
    """Extract session from cookie or Bearer token."""
    if session:
        return session
    auth_header = request.headers.get("Authorization")
    if not auth_header:
        return None
    parts = auth_header.strip().split(None, 1)
    if len(parts) != 2:
        return None
    scheme, token = parts[0], parts[1].strip()
    if scheme.lower() != "bearer" or not token:
        return None
    return token


def get_authenticated_email(
    request: Optional[Request] = None,
    session: Optional[str] = None
) -> Optional[str]:
    """Verify session (optionally IP-bound) and extract email. Returns None if unauthenticated."""
    if request is not None and not session:
        session = extract_session(request, session)
    if not session:
        return None
    client_ip: Optional[str] = None
    if request is not None and getattr(request, "client", None) is not None:
        client_ip = request.client.host if request.client else "unknown"
    email_data = auth.verify_session_cookie(session, client_ip=client_ip)
    if not email_data:
        return None
    return email_data.get("email") if isinstance(email_data, dict) else email_data


def item_identity(request: Request, session: Optional[str], item, scope: str = "loans:read"):
    """`get_authenticated_identity`, plus the Ghost member cookie for members-only books only."""
    if item.subscription:
        ip = request.client.host if request.client else None
        if patron := auth.verify_member_cookie(request.cookies.get(auth.MEMBER_COOKIE), client_ip=ip):
            return patron, True
    return get_authenticated_identity(request, session, scope=scope)


def get_authenticated_identity(
    request: Optional[Request] = None,
    session: Optional[str] = None,
    scope: str = "loans:read",
) -> tuple[Optional[str], bool]:
    """Like `get_authenticated_email`, but also recognizes an OAuth2 bearer
    token — the credential an `ol`-mode consumer (e.g. Open Library) presents
    on every call after the initial browser login (see oauth2.py's
    `_authenticated_patron` docstring). `verify_session_cookie` only knows the
    direct-login cookie format, so a consumer's bearer token always looked
    unauthenticated to it, and personalized borrow state (the read/return
    links) silently never appeared for `ol`-mode patrons.

    Returns `(identity, is_hashed)`. `is_hashed` is True when `identity` is
    already a `patron_email_hash` (from the token) rather than a plaintext
    email (from the cookie) — callers that check loan ownership need to know
    which one they got, since `Loan.exists(..., hashed=...)` compares them
    differently.

    `scope` is what the token must have been granted: `loans:read` to look,
    `borrow` to act. A cookie login is not scoped.

    Precedence is deliberate and pinned by tests: a plaintext cookie login wins,
    and the bearer lookup is skipped when one is present. So the plaintext case
    goes through `get_authenticated_email` first — it is the shared resolver the
    catalog's personalisation also uses, and the seam those precedence tests
    patch; resolving plaintext anywhere else would silently repeal that contract.

    Only when there is no plaintext email do we look further: a cookie minted by
    the OAuth2 session handoff (`/oauth2/session`, ArchiveLabs/lenny#254) carries
    the patron's `patron_email_hash` instead of an address (the grant never
    exposed one), and a bearer token carries it too. Both are flagged hashed so
    the loan lookup is never asked to re-hash a hash. This re-verifies the cookie
    once on the hash path — accepted: it is a new, infrequent path, the common
    plaintext path still verifies exactly once, and the only alternative
    (resolving plaintext here instead of in `get_authenticated_email`) breaks the
    precedence contract above.
    """
    email = get_authenticated_email(request, session)
    if email:
        return email, False
    if request is not None and not session:
        session = extract_session(request, session)
    if session:
        client_ip = request.client.host if (request is not None and request.client) else None
        data = auth.verify_session_cookie(session, client_ip=client_ip)
        if isinstance(data, dict) and data.get("patron_email_hash"):
            # A hash cookie from before the hash was keyed would strand loans under a dead identity.
            if data.get("k") != auth.HASHED_COOKIE_KEY_VERSION:
                return None, False
            return data["patron_email_hash"], True
        tok = AccessToken.authenticate(session)
        if tok and tok.has_scope(scope):
            return tok.patron_email_hash, True
    return None, False


def is_direct_auth_mode(auth_mode: Optional[str] = None, beta: bool = False) -> bool:
    """Determine if direct auth mode (OTP) is enabled vs OAuth."""
    return (auth_mode == "direct") or beta or configs.AUTH_MODE_DIRECT


def _wants_html(request: Request) -> bool:
    """True when the caller PREFERS an HTML page over the OPDS document.

    Used to decide between OPDS JSON responses (auth doc, publication) and
    user-friendly redirects (auth flow, reader). A plain ``"text/html" in
    accept`` substring test is wrong: a native OPDS client that merely tolerates
    html — e.g. ``application/opds+json, text/html;q=0`` — would be routed to the
    browser redirect and denied the authentication document it asked for,
    breaking the "OPDS clients get the document unchanged" contract. So parse
    q-values and take the browser branch only when html is strictly preferred
    over any ``application/opds*`` type the caller listed.

    ``*/*`` and a missing Accept are deliberately NOT html: a browser ``fetch()``
    sends ``*/*`` and should receive JSON, not a redirect.
    """
    accept = (request.headers.get("accept") or "").lower()
    html_q = opds_q = 0.0
    for part in accept.split(","):
        media, _, params = part.strip().partition(";")
        media = media.strip()
        if not media:
            continue
        q = 1.0
        for param in params.split(";"):
            param = param.strip()
            if param.startswith("q="):
                try:
                    q = float(param[2:])
                except ValueError:
                    q = 0.0
        if media in ("text/html", "application/xhtml+xml"):
            html_q = max(html_q, q)
        elif media.startswith("application/opds"):
            opds_q = max(opds_q, q)
    return html_q > 0 and html_q > opds_q


def _external_auth_ready() -> bool:
    """True only when external OIDC is enabled AND fully configured (client_id + discovery_url + redirect_uri set).

    Used to route patrons to OIDC vs OTP. A flag-only check (EXTERNAL_AUTH_ENABLED)
    is insufficient — a half-configured provider sends the user to a broken auth page.
    """
    return _AuthModeManager().is_external_ready()


# All IP-based rate limiting is handled by nginx (limit_req zones).
# OTP email-based rate limiting remains in auth.py via Cache.is_throttled.
router = APIRouter()

def _auth_redirect(request: Request, result: dict) -> RedirectResponse:
    """Send a browser into the right flow for a read-gate auth failure.

    `unauthorized` (signed in, no active loan) → the borrow endpoint
    `auth_check` already names, which borrows (the cookie is present) and then
    lands the patron on the reader. `unauthenticated` → the sign-in flow,
    carrying the originally requested path as the post-login target so the
    patron returns to the reader after signing in.

    The sign-in target is NOT the `/v1/api/authenticate?redir=...` URL that
    `auth_check` historically returned — that route does not exist (it 404s),
    and it never mattered while this decorator only ever emitted the OPDS
    document. It is `/v1/api/oauth/authorize` (or `/oauth/external/start` when
    external OIDC is fully configured), which is exactly what the node's own
    OPDS authentication document advertises as `rel="authenticate"` — so a
    browser is sent where a native OPDS client would send itself. Mirrors
    `borrow_item`'s browser handling; `_safe_opds_redirect` permits the relative
    `/v1/api/...` post-login target.
    """
    if result.get("error") == "unauthorized":
        return RedirectResponse(url=result["url"], status_code=303)
    target = request.url.path
    if _external_auth_ready():
        return RedirectResponse(
            url=f"/v1/api/oauth/external/start?opds_redirect_uri={quote(target, safe='')}",
            status_code=303,
        )
    return RedirectResponse(
        url=f"/v1/api/oauth/authorize?redirect_uri={quote(target, safe='')}",
        status_code=303,
    )


def _authorize_item(request: Request, session: Optional[str], book_id: str, scope: str, detach: bool):
    """Item, identity and loan or lease, in one call: `(item, email, email_hashed, result)`.

    `result` is None when there is no such book, or nothing to return. With `detach`
    the item leaves this thread's session as soon as it is loaded, so the caller can
    read its columns after the thread's session is closed.
    """
    item = Item.exists(book_id)
    if item is None or (scope == "borrow" and not item.is_lendable):
        return item, None, False, None
    if detach:
        db.expunge(item)
    email, email_hashed = None, False
    if item.is_login_required:  # an open book needs no identity, so skip the session lookup
        # Identity resolution (cookie OR bearer token) lives here in the
        # routes layer; auth_check only authorizes the resolved identity.
        email, email_hashed = item_identity(request, session, item, scope=scope)
    return item, email, email_hashed, LennyAPI.auth_check(item, email=email, email_hashed=email_hashed)


def requires_item_auth(scope: str = "loans:read"):
    """Gate the item-reading routes on an authenticated, borrowing patron.

    Resolves the caller's identity from EITHER a session cookie or an OAuth2
    bearer token (`get_authenticated_identity`), confirms an active loan
    (`auth_check`), and passes the resolved `email`/`email_hashed` to the wrapped
    route. Before this, the four routes behind the decorator took a session
    cookie only — a token-bearing caller looked anonymous — while their siblings
    (`/opds/{id}`, `/borrow`, `/profile`, `/shelf`) already accepted both.

    `scope` is the token scope the route requires: `loans:read` to read,
    `borrow` to return (returning reuses the borrow scope — see
    `oauth2.SCOPES`). Pass the narrowest scope a route needs.

    On failure it answers in the caller's own language: a browser (`_wants_html`)
    is sent (303) into the sign-in flow — or, when already signed in without a
    loan, into the borrow flow — landing back on the originally requested path;
    a native OPDS client still receives the OPDS authentication document
    byte-for-byte unchanged.
    """
    def decorator(func):
        @wraps(func)
        async def wrapper(
                request: Request, book_id: str, format: str = "epub",
                session: Optional[str] = Cookie(None),
                email=None, item=None, *args, **kwargs):
            session = extract_session(request, session)

            # `format` is spliced into the storage key readium is asked for, so it
            # is a closed set: anything else (`23.epub`, `../x`) reads another book.
            if format not in ("epub", ".epub"):
                return JSONResponse(status_code=400, content={"detail": "Unsupported format"})
            if scope == "borrow":
                # Returning writes through `item`, so it stays in this thread's session.
                item, email, email_hashed, result = _authorize_item(request, session, book_id, scope, False)
            else:
                # Reading runs ~9 times per book open: keep its SQL off the event loop.
                item, email, email_hashed, result = await run_blocking(
                    _authorize_item, request, session, book_id, scope, True)
            if item:
                if item.subscription:
                    request.scope["lenny.members_only"] = True  # app.py strips CORS from the answer
                if result is None:
                    return _nothing_to_return(request, item)
                if result.get('error') == 'subscription_required':
                    patron = (email if email_hashed else hash_email(email)) if email else None
                    return _members_only(request, patron)
                if 'error' in result:
                    if _wants_html(request):
                        return _auth_redirect(request, result)
                    return JSONResponse(
                        status_code=401,
                        content=auth_document(),
                        media_type="application/opds-authentication+json"
                    )

                # return_item needs to know the identity is a hash so it does not
                # re-hash it in unborrow(); readers ignore it. Passed out-of-band
                # on request.state to avoid exposing it as a bindable query param.
                request.state.email_hashed = result["email_hashed"]
                response = await func(
                    request=request, book_id=book_id, format=format, session=session,
                    email=result.get("email") or "", item=item, *args, **kwargs
                )
                if item.subscription:
                    # Members-only pages must not outlive the lease in a shared cache.
                    if not isinstance(response, Response):
                        response = JSONResponse(response)
                    response.headers["Cache-Control"] = "private, no-store"
                return response
            return JSONResponse(status_code=404, content={"detail": "Item not found"})
        return wrapper
    return decorator

def notice(request: Request, status_code: int, heading: str, explanation: str, *,
           badge: str = None, primary_href: str = None, primary_text: str = None, code: str = None):
    """The plain "you can't read this here, and here's where to go" page."""
    return request.app.templates.TemplateResponse(request, "notice.html", {
        "request": request, "heading": heading, "explanation": explanation, "badge": badge,
        "primary_href": primary_href, "primary_text": primary_text, "code": code,
    }, status_code=status_code, headers={"Cache-Control": "no-store"})


def _members_only(request: Request, patron: Optional[str] = None):
    """A subscription book without a live pass: say why, and point back to the publisher."""
    from lenny.core.models import Subscription
    site = ghost.site_url() or None
    host = urlsplit(site).hostname if site else None
    if not site:
        reason, heading = "not_configured", "This book is for members"
        explanation = "This library hasn't connected its publisher's site yet, so members-only books can't be opened."
    elif not ghost.enabled():
        reason, heading = "disabled", "Members-only reading is paused"
        explanation = f"This library has paused reading for {host} members. Please try again later."
    elif patron and Subscription.had_pass(patron):
        reason, heading = "pass_ended", "Your reading pass has ended"
        explanation = (f"Passes last {ghost.LEASE_SECONDS // 3600} hours. Press Read on {host} again to keep "
                       "reading. If you're still signed in there, it opens straight away.")
    else:
        reason, heading = "no_pass", "This book is for members"
        explanation = f"Open it with the Read button on {host}. If you're a member, sign in there first."
    if not _wants_html(request):
        return JSONResponse(status_code=403, headers={"Cache-Control": "no-store"}, content={
            "detail": explanation, "code": "subscription_required", "reason": reason, "url": site})
    return notice(request, 403, heading, explanation, badge="Members only",
                  primary_href=site, primary_text=f"Go to {host}" if host else None)


def _nothing_to_return(request: Request, item):
    """Open and members-only books are never lent, so a return has nothing to do."""
    if item.subscription:
        code, message = "members_only", "Members-only books aren't lent, so there's nothing to return."
    else:
        code, message = "open_access", "This book is open access and doesn't require return"
    if not _wants_html(request):
        return JSONResponse(content={"error": code, "message": message})
    return notice(request, 200, "Nothing to return", message,
                  primary_href=f"/v1/api/items/{item.openlibrary_edition}/read", primary_text="Read this book")


@router.get('/', status_code=status.HTTP_200_OK)
async def home(request: Request):
    kwargs = {"request": request}
    return request.app.templates.TemplateResponse(request, "index.html", kwargs)

@router.get('/health', status_code=status.HTTP_200_OK)
async def health():
    return {"status": "ok"}

@router.get("/items")
async def get_items(fields: Optional[str]=None, offset: Optional[int]=None, limit: Optional[int]=None, encrypted: Optional[bool]=None, modified_since: Optional[str]=None):
    fields = fields.split(",") if fields else None
    if limit  is not None: limit  = max(0, min(limit,  _MAX_LIMIT))
    if offset is not None: offset = max(0, min(offset, _MAX_OFFSET))
    try:
        modified_since_dt = parse_modified_since(modified_since)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail="Invalid `modified_since`: expected an ISO 8601 date or timestamp",
        )
    try:
        return LennyAPI.get_enriched_items(
            fields=fields, offset=offset, limit=limit, encrypted=encrypted,
            modified_since=modified_since_dt,
            subscription=False,  # members-only books are opened from the publisher's site, never listed
        )
    except _OL_DOWN:
        raise _ol_unavailable()

@router.get("/opds")
async def get_opds_catalog(request: Request, offset: Optional[int]=None, limit: Optional[int]=None, beta: bool = False, auth_mode: Optional[str] = None, modified_since: Optional[str] = None, session: Optional[str] = Cookie(None)):
    session = extract_session(request, session)
    email = get_authenticated_email(request, session)
    if limit  is not None: limit  = max(0, min(limit,  _MAX_LIMIT))
    if offset is not None: offset = max(0, min(offset, _MAX_OFFSET))

    # Parse before the try/except below, so a malformed filter is a 400 the
    # caller can fix rather than a 503 that looks like Lenny is down — and so it
    # never degrades into silently serving the entire catalogue unfiltered.
    try:
        modified_since_dt = parse_modified_since(modified_since)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail=(
                "Invalid `modified_since`: expected an ISO 8601 date or timestamp, "
                "e.g. 2026-08-01 or 2026-08-01T12:30:00Z"
            ),
        )

    try:
        feed = await run_blocking(
            LennyAPI.opds_feed, offset=offset, limit=limit, auth_mode_direct=is_direct_auth_mode(auth_mode, beta),
            email=email, modified_since=modified_since_dt, limiter=ol_threads())
    except _OL_DOWN:
        raise _ol_unavailable()
    except Exception as e:
        logger.exception("OPDS feed error")
        raise HTTPException(status_code=503, detail="Service temporarily unavailable")

    return Response(
        content=json.dumps(feed),
        media_type="application/opds+json"
    )

@router.get("/opds/search")
async def opds_search(request: Request, query: Optional[str] = "", limit: Optional[int] = None, auth_mode: Optional[str] = None, beta: bool = False):
    """
    OPDS 2.0 search endpoint. Public — no authentication required.
    """
    if limit is not None:
        limit = max(0, min(limit, _MAX_LIMIT))
    sf_kwargs = {"query": query, "auth_mode_direct": is_direct_auth_mode(auth_mode, beta)}
    if limit is not None:
        sf_kwargs["limit"] = limit
    return Response(
        content=json.dumps(await run_blocking(LennyAPI.search_feed, **sf_kwargs, limiter=ol_threads())),
        media_type="application/opds+json"
    )

@router.api_route("/opds/{book_id}",  methods=["GET", "POST"])
async def get_opds_item(request: Request, book_id: int, session: Optional[str] = Cookie(None), beta: bool = False, auth_mode: Optional[str] = None):
    """
    Returns OPDS publication info. If authenticated, also processes borrow
    link generation (showing read/return options).
    """
    session = extract_session(request, session)
    email, email_hashed = get_authenticated_identity(request, session)

    item = Item.exists(book_id)
    if not item or item.subscription:
        raise HTTPException(status_code=404, detail="Item not found")

    try:
        publication = await run_blocking(
            LennyAPI.opds_feed,
            olid=book_id, auth_mode_direct=is_direct_auth_mode(auth_mode, beta),
            email=email, email_hashed=email_hashed, limiter=ol_threads(),
        )
    except _OL_DOWN:
        raise _ol_unavailable()

    return Response(
        content=json.dumps(publication),
        media_type="application/opds-publication+json"
    )


@router.get("/items/{book_id}/access")
async def item_access(request: Request, book_id: str, session: Optional[str] = Cookie(None), files: bool = False):
    """nginx asks this before serving the reader page: 204 may read, 403 may not.

    Without it a patron with no loan or pass gets Thorium's "unable to load this
    publication"; with it, nginx sends them to /items/{id}/read, which explains.
    An unknown book is let through so the reader shows its own not-found.

    nginx also asks it before serving a book's files from its cache (lenny.conf), and
    a 204 carries what that needs: readium's key for the book, the item's version
    (so a re-upload misses the cache) and whether the book is members-only. It asks
    with `files=1`, so an unknown book is refused there rather than let through.
    """
    item, _, _, result = await run_blocking(
        _authorize_item, request, extract_session(request, session), book_id, "loans:read", True)
    if item is None:
        return Response(status_code=403 if files else 204, headers={"Cache-Control": "no-store"})
    if item.subscription:  # whether a visitor holds a pass is nobody else's business
        request.scope["lenny.members_only"] = True
    if "error" in result:
        return Response(status_code=403, headers={"Cache-Control": "no-store"})
    return Response(status_code=204, headers={
        "Cache-Control": "no-store",
        "X-Readium-Key": encode_book_path(book_id, ".epub"),
        "X-Item-Version": str(int(item.updated_at.timestamp())) if item.updated_at else "0",
        "X-Lenny-Members": "1" if item.subscription else "0",
    })


@router.get("/items/{book_id}/read")
@requires_item_auth()
async def redirect_reader(request: Request, book_id: str, format: str = "epub", session: Optional[str] = Cookie(None), item=None, email: str=''):
    return RedirectResponse(url=LennyAPI.make_reader_url(book_id), status_code=307)

@router.get("/items/{book_id}/readium/manifest.json")
@requires_item_auth()
async def get_manifest(request: Request, book_id: str, format: str=".epub", session: Optional[str] = Cookie(None), item=None, email: str=''):
    if item.subscription and email:
        patron = email if request.state.email_hashed else hash_email(email)
        await run_blocking(SubscriptionRead.record, item.id, patron, request.headers.get("user-agent"))
    return await run_blocking(ReadiumAPI.get_manifest, book_id, format)

@router.get("/items/{book_id}/readium/{readium_path:path}")
@requires_item_auth()
async def proxy_readium(request: Request, book_id: str, readium_path: str, format: str=".epub", session: Optional[str] = Cookie(None), item=None, email: str=''):
    # The path is appended to a URL under this book's own storage key; dot
    # segments (or ? # backslash) would let it leave that book for any other in the bucket.
    if any(seg in (".", "..") for seg in readium_path.split("/")) or any(c in readium_path for c in "?#\\"):
        raise HTTPException(status_code=400, detail="Bad path")
    readium_url = ReadiumAPI.make_url(book_id, format, readium_path)
    client = readium.async_client()
    # Plain bytes from readium: nginx compresses for clients that accept it.
    r = await client.send(client.build_request("GET", readium_url, params=request.query_params,
                                               headers={"Accept-Encoding": "identity"}), stream=True)
    if readium_url.endswith('.json'):
        await r.aread()
        await r.aclose()
        return r.json()
    headers = {k: r.headers[k] for k in ("content-length", "content-encoding", "etag", "last-modified")
               if k in r.headers}
    if r.status_code == 200:
        headers["Cache-Control"] = "private, max-age=86400"  # a book reopened today costs no request
    return StreamingResponse(r.aiter_raw(), status_code=r.status_code, headers=headers,
                             media_type=r.headers.get("content-type", "application/octet-stream"),
                             background=BackgroundTask(r.aclose))


@router.api_route('/items/{book_id}/borrow', methods=["GET", "POST"])
async def borrow_item(request: Request, response: Response, book_id: int, format: str=".epub", session: Optional[str] = Cookie(None), beta: bool = False, auth_mode: Optional[str] = None):
    """
    Unified Borrow Endpoint.

    Decides between standard OPDS 401 response (OAuth mode) or interactive
    OTP flow (Direct mode) based on configuration and authentication state.

    Lending credentials (OL S3 keys) are NOT required at this gate — they are
    only needed for the OTP direct-mode path (which calls the OL API to issue
    codes) and will surface naturally from item.borrow() for encrypted items.
    External OAuth users can reach this endpoint without lending being enabled.
    """
    is_direct_mode = is_direct_auth_mode(auth_mode, beta)

    if not (item := Item.exists(book_id)):
         raise HTTPException(status_code=404, detail="Item not found")

    session = extract_session(request, session)
    # Cookie login, or an OAuth2 bearer token that was granted the `borrow` scope.
    email, email_hashed = get_authenticated_identity(request, session, scope="borrow")

    if email:
        try:
            loan = item.borrow(email, hashed=email_hashed)
        except LoanNotRequiredError:
            pass
        except ItemNotFoundError:  # deleted while the request was on its way
            raise HTTPException(status_code=404, detail="Item not found")
        except BookUnavailableError:
            raise HTTPException(status_code=409, detail="No copies available for borrowing")
        except PatronLoanLimitError as e:
            raise HTTPException(status_code=403, detail=str(e))
        except Exception:
            logger.exception("Unexpected error in borrow_item book_id=%s", book_id)
            raise HTTPException(status_code=500, detail="Internal server error")

        if is_direct_mode:
            return RedirectResponse(
                url=f"/v1/api/items/{book_id}/read",
                status_code=303
            )

        # OPDS OAuth mode + browser → send the user to the reader instead of
        # returning the publication JSON (which a browser can't act on).
        # Native OPDS clients (Accept: application/opds+json) still get JSON.
        if _wants_html(request):
            return RedirectResponse(
                url=f"/v1/api/items/{book_id}/read",
                status_code=303,
            )

        try:
            publication = build_post_borrow_publication(book_id, auth_mode_direct=is_direct_mode)
        except _OL_DOWN as e:
            # The loan already exists; only the title and cover come from Open Library. Answer with the links
            # that matter rather than a 500 that makes a successful borrow look like a failure.
            logger.warning("Open Library unreachable after borrow, book_id=%s: %s", book_id, e)
            publication = _post_borrow_without_metadata(book_id, is_direct_mode)
        return Response(
            content=json.dumps(publication),
            media_type="application/opds-publication+json"
        )

    if not is_direct_mode:
        # Browser callers can't usefully consume a JSON 401 + auth doc — send
        # them through the right auth flow with the borrow URL as the post-login
        # target so the borrow can complete and they land on the reader.
        if _wants_html(request):
            borrow_url = f"/v1/api/items/{book_id}/borrow"
            if beta:
                borrow_url += "?beta=true"
            if _external_auth_ready():
                # External OIDC fully configured — go directly, skip the OTP hop.
                return RedirectResponse(
                    url=f"/v1/api/oauth/external/start?opds_redirect_uri={quote(borrow_url, safe='')}",
                    status_code=303,
                )
            # Fall back to OTP flow (or prompt if lending not configured).
            return RedirectResponse(
                url=f"/v1/api/oauth/authorize?redirect_uri={quote(borrow_url, safe='')}",
                status_code=303,
            )
        return JSONResponse(
            status_code=401,
            content=auth_document(),
            media_type="application/opds-authentication+json"
        )

    # Direct mode (OTP form) — this path calls the OL API to issue/verify codes,
    # so OL credentials are genuinely required here.
    _require_lending()

    client_ip = request.client.host if request.client else "unknown"
    body = await LennyAPI.parse_request_body(request)
    req_params = dict(request.query_params)

    post_email = body.get("email")
    post_otp = body.get("otp")
    post_url = f"/v1/api/items/{book_id}/borrow"
    if beta:
        post_url += "?beta=true"

    context = {
        "request": request,
        "redirect_uri": post_url,
        "state": "direct",
        "client_id": "direct",
        "post_url": post_url,
        "next": post_url,
        "book_id": book_id,
        "action": "borrow",
        "auth_mode": "direct"
    }

    if request.method == "POST":
        if post_email and post_otp:
            try:
                session_cookie = await run_blocking(auth.OTP.authenticate, post_email, post_otp, client_ip)
            except LendingNotConfiguredError as e:
                context["error"] = str(e)
                return request.app.templates.TemplateResponse(request, "otp_issue.html", context)
            except RateLimitError as e:
                context["error"] = str(e)
                context["email"] = post_email
                return request.app.templates.TemplateResponse(request, "otp_redeem.html", context)
            except OTPGenerationError as e:
                # Open Library refused for a reason that is not "wrong password"
                # — stale credentials, rate limiting, an outage. Say which,
                # instead of blaming the patron's typing.
                context["error"] = str(e)
                context["email"] = post_email
                return request.app.templates.TemplateResponse(request, "otp_redeem.html", context)
            if not session_cookie:
                context["error"] = "Authentication failed. Invalid OTP."
                context["email"] = post_email
                return request.app.templates.TemplateResponse(request, "otp_redeem.html", context)

            response = RedirectResponse(url=post_url, status_code=302)
            response.set_cookie(
                key="session", value=session_cookie, max_age=auth.COOKIE_TTL,
                httponly=True, secure=True, samesite="Lax", path="/"
            )
            return response

        if post_email:
            # Only advance to the "enter your code" screen if Open Library
            # actually said it issued one. It answers HTTP 200 with a JSON error
            # body on every failure path, so this used to promise the patron an
            # email that was never sent, with nothing logged on either side.
            try:
                await run_blocking(auth.OTP.issue, post_email, client_ip)
            except LendingNotConfiguredError as e:
                context["error"] = str(e)
                return request.app.templates.TemplateResponse(request, "otp_issue.html", context)
            except OTPGenerationError as e:
                context["error"] = str(e)
                context["email"] = post_email
                return request.app.templates.TemplateResponse(request, "otp_issue.html", context)
            except Exception:
                logger.exception("Unexpected error issuing OTP")
                context["error"] = "Failed to issue OTP. Please try again."
                return request.app.templates.TemplateResponse(request, "otp_issue.html", context)
            context["email"] = post_email
            return request.app.templates.TemplateResponse(request, "otp_redeem.html", context)

    return request.app.templates.TemplateResponse(request, "otp_issue.html", context)

@router.api_route('/items/{book_id}/return', methods=['GET', 'POST'], status_code=status.HTTP_200_OK)
@requires_item_auth(scope="borrow")
async def return_item(request: Request, book_id: int, format: str=".epub", session: Optional[str] = Cookie(None), item=None, email: str='', beta: bool = False, auth_mode: Optional[str] = None):
    """
    Return a borrowed book.

    After successful return, returns OPDS publication with borrow link
    (book is now available to borrow again).

    Returning is an action, so the decorator requires the `borrow` scope (a
    `loans:read` token may look but not return). `email` may be a plaintext
    address (cookie) or a `patron_email_hash` (bearer token); the decorator
    records which on `request.state.email_hashed`, and it is forwarded to
    `unborrow(hashed=)` so a token's hash is not hashed a second time and misses
    the loan.
    """
    is_direct_mode = is_direct_auth_mode(auth_mode, beta)

    try:
        loan = item.unborrow(email, hashed=getattr(request.state, "email_hashed", False))
        
        if is_direct_mode:
             redirect_url = f"/v1/api/opds/{book_id}"
             if beta or auth_mode == "direct":
                 redirect_url += "?auth_mode=direct"
             return RedirectResponse(url=redirect_url, status_code=303)

        try:
            publication = LennyAPI.opds_feed(olid=book_id, auth_mode_direct=is_direct_mode)
        except _OL_DOWN:
            # The loan is already returned; an error here would make that look like a failure.
            publication = LennyDataProvider.empty_catalog(auth_mode_direct=is_direct_mode)
        return Response(
            content=json.dumps(publication),
            media_type="application/opds-publication+json"
        )
    except LoanNotRequiredError:
        return Response(
            content=json.dumps({"error": "open_access", "message": "This book is open access and doesn't require return"}),
            media_type="application/json"
        )
    except LoanNotFoundError:
        if _wants_html(request):
            return notice(request, 404, "You don't have this book on loan",
                          "There's nothing to return. It may have been returned already, or the loan ran out.")
        raise HTTPException(status_code=404, detail="No active loan found for this item")
    except Exception:
        logger.exception("Unexpected error in return_item book_id=%s", book_id)
        raise HTTPException(status_code=500, detail="Internal server error")


# Admin-gated, though the path predates the /admin/ namespace. Authorization
# used to be `request.client.host`: loopback, any private address (the docker
# gateway and the whole LAN in a default compose install), or a reverse-DNS
# name ending in "localhost"/"openlibrary.press" — suffix-matched, so a
# lookalike domain whose owner controls both its PTR and its A record passed
# the forward-confirmation in front of it. And because uvicorn runs with
# --proxy-headers, the "observed" address could itself come from a header the
# caller wrote. Network position is not identity; the whole check is gone.
#
# The admin UI already sends the pair below on this call (lenny-app
# app/api/admin/upload/route.ts); the API simply never looked. The in-container
# importers (Standard Ebooks, BRIET) send it too, via LennyClient.upload —
# credentialed like everyone else rather than exempted for being local.
@router.post('/upload', status_code=status.HTTP_200_OK)
async def upload(
    request: Request,
    openlibrary_edition: int = Form(
        ..., gt=0, description="OpenLibrary Edition ID (must be a positive integer)"),
    encrypted: Optional[bool] = Form(
        None, description="Deprecated: use access_mode. true = borrowable"),
    access_mode: Optional[str] = Form(
        None, description="open, borrowable or subscription (default: the node's default)"),
    file: UploadFile = File(
        ..., description="The EPUB file to upload (max 100MB)")
):
    """Create a new item from an uploaded file.

    Admin only: requires the `X-Admin-Internal-Secret` shared secret and an
    admin Bearer token, the same pair as every /admin/ route.
    """
    _require_admin(request)
    encrypt, subscription = _access_flags(access_mode, encrypted)

    try:
        item = await anyio.to_thread.run_sync(
            partial(
                _run_upload,
                LennyAPI.add,
                openlibrary_edition=openlibrary_edition,
                files=[file],  # TODO expand to allow multiple
                encrypt=encrypt,
                subscription=subscription,
            ),
            limiter=_UPLOAD_LIMITER,
        )
        return HTMLResponse(
            status_code=status.HTTP_200_OK,
            content="File uploaded successfully."
        )
    except ItemExistsError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except InvalidFileError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except DatabaseInsertError as e:
        logger.exception("Upload DB insert error")
        raise HTTPException(status_code=500, detail="Internal server error")
    except FileTooLargeError as e:
        raise HTTPException(status_code=413, detail=str(e))
    except S3UploadError as e:
        logger.exception("Upload S3 error")
        raise HTTPException(status_code=500, detail="Internal server error")
    except Exception as e:
        logger.exception("Unexpected upload error")
        raise HTTPException(status_code=500, detail="Internal server error")


def _access_flags(access_mode: Optional[str], encrypted: Optional[bool]) -> tuple:
    """(encrypted, subscription) for a new item: access_mode wins, then the legacy flag, then open."""
    if access_mode is None and encrypted is not None:
        return bool(encrypted), False
    mode = access_mode if access_mode is not None else "open"
    if mode not in ACCESS_MODES:
        raise HTTPException(status_code=422, detail="'access_mode' must be open, borrowable or subscription")
    return ACCESS_MODES[mode]


def _check_access_mode(access_mode: Optional[str]) -> None:
    if access_mode is not None and access_mode not in ACCESS_MODES:
        raise HTTPException(status_code=422, detail="'access_mode' must be open, borrowable or subscription")


@router.get("/admin/items")
async def admin_get_items(
    request: Request,
    fields: Optional[str] = None,
    offset: Optional[int] = None,
    limit: Optional[int] = None,
    encrypted: Optional[bool] = None,
    access_mode: Optional[str] = None,
    archived: bool = False,
):
    """
    Admin-scoped catalog listing used by the lenny-app admin UI.
    `archived=true` lists the archived books instead of the library.
    Same payload as the public /items endpoint, but gated behind admin auth
    so the UI can present management actions (delete, edit) without exposing
    a separate data shape. Kept as a thin wrapper so the underlying enrichment
    logic stays in one place.
    """
    _require_admin(request)
    _check_access_mode(access_mode)
    fields = fields.split(",") if fields else None
    if limit is not None:
        limit = max(0, min(limit, _MAX_LIMIT))
    if offset is not None:
        offset = max(0, min(offset, _MAX_OFFSET))
    # get_enriched_items makes a synchronous (blocking) OL search call — on a
    # cache miss this can run 5-10s+. This route is `async def`, so calling
    # it inline blocks this worker's entire event loop for that whole time,
    # stalling every other concurrent request on the worker, not just this
    # one — measured as the intermittent multi-second spikes on unrelated
    # admin routes. run_in_threadpool moves the blocking work off the loop.
    try:
        enriched = await run_in_threadpool(
            LennyAPI.get_enriched_items,
            fields=fields, offset=offset, limit=limit, encrypted=encrypted, access_mode=access_mode,
            archived=archived,
        )
    except _OL_DOWN:
        raise _ol_unavailable()
    # Each record also says how many copies are free, so the admin list can show it.
    return await run_in_threadpool(LennyAPI.with_availability, enriched)


# Live-only admin search — no local title/author storage, no cache. See
# LennyAPI.admin_search_items for why (reuses search_feed's batched
# 'q AND edition_key:(...)' pattern instead of denormalizing onto Item).
@router.get("/admin/items/search", status_code=status.HTTP_200_OK)
async def admin_search_items(
    request: Request,
    q: str,
    encrypted: Optional[bool] = None,
    limit: Optional[int] = None,
    access_mode: Optional[str] = None,
    archived: bool = False,
):
    _require_admin(request)
    _check_access_mode(access_mode)
    if not q or not q.strip():
        raise HTTPException(status_code=400, detail="'q' is required")
    eff_limit = max(1, min(int(limit or 50), 200))
    items, ol_unavailable = await run_in_threadpool(
        LennyAPI.admin_search_items, q=q.strip(), encrypted=encrypted, limit=eff_limit,
        access_mode=access_mode, archived=archived,
    )
    return JSONResponse({
        "items": items, "total": len(items), "limit": eff_limit,
        "ol_unavailable": ol_unavailable,
    })


@router.delete("/admin/items/{book_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_item(request: Request, book_id: str):
    """
    Delete an item, live or archived, for good (S3 files + DB record; its
    loans and members-only reads go with it). Requires admin authentication. `book_id` accepts either a bare OLID
    (51008637) or an OpenLibrary edition key (OL51008637M).
    """
    _require_admin(request)
    olid = parse_olid(book_id)
    if olid is None:
        raise HTTPException(status_code=400, detail="Invalid OLID or edition key")
    try:
        LennyAPI.delete(olid)
    except ItemNotFoundError:
        raise HTTPException(status_code=404, detail="Item not found")
    except DatabaseDeleteError as e:
        logger.exception("Delete DB error")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/admin/items/delete", status_code=status.HTTP_200_OK)
async def delete_items_bulk(request: Request, body: dict = Body(...)):
    """
    Delete multiple items in one call. Body: {"book_ids": [...]} — each entry
    a bare OLID or an OpenLibrary edition key (OL51008637M), mixed is fine.

    Partial-failure tolerant: one bad/missing ID never blocks the rest.
    Response reports each outcome separately so the caller can render an
    accurate per-item summary rather than a single pass/fail for the batch.
    """
    _require_admin(request)
    return _bulk(body)


@router.post("/admin/items/archive", status_code=status.HTTP_200_OK)
async def archive_items_bulk(request: Request, body: dict = Body(...)):
    """
    Archive items: patrons can no longer find, read or borrow them and their
    active loans are returned, but their files, loans and reads are kept, so
    /admin/items/restore brings them back. Same body and response shape as
    /admin/items/delete, with "archived" in place of "deleted".
    """
    _require_admin(request)
    return _bulk(body, LennyAPI.archive, "archived")


@router.post("/admin/items/restore", status_code=status.HTTP_200_OK)
async def restore_items_bulk(request: Request, body: dict = Body(...)):
    """Put archived items back in the library. Response has "restored"."""
    _require_admin(request)
    return _bulk(body, LennyAPI.restore, "restored")


def _bulk(body: dict, action=None, key: str = "deleted") -> dict:
    raw_ids = body.get("book_ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        raise HTTPException(status_code=400, detail="'book_ids' (non-empty list) is required")
    if len(raw_ids) > LennyAPI.MAX_BULK_DELETE:
        raise HTTPException(
            status_code=400,
            detail=f"Too many items: max {LennyAPI.MAX_BULK_DELETE} per request",
        )

    olids = []
    invalid = []
    for raw in raw_ids:
        olid = parse_olid(raw)
        if olid is None:
            invalid.append(raw)
        else:
            olids.append(olid)

    result = LennyAPI.delete_many(olids, action, key)
    result["invalid"] = invalid
    return result


@router.patch("/admin/items/{book_id}")
async def update_item(request: Request, book_id: str, body: dict = Body(...)):
    """
    Update an item: encrypted/DRM flag, per-item loan duration, and/or its
    OpenLibrary edition key (fixes a wrong-edition import).

    `book_id` accepts either a bare OLID (51008637) or an OpenLibrary edition
    key (OL51008637M), same as DELETE.

    All fields optional, at least one required. `loan_duration_days: null`
    clears a per-item override back to the global setting; omitting a key
    entirely leaves it untouched. No file changes needed for `encrypted` to
    take effect: the read path always serves the same underlying file
    regardless of this flag — it's the entire access-control decision, not a
    storage format. `openlibrary_edition` is different: it's baked into the
    S3 object key names, so that one does move files (see LennyAPI.rename_item).
    """
    _require_admin(request)

    book_id = parse_olid(book_id)
    if book_id is None:
        raise HTTPException(status_code=400, detail="Invalid OLID or edition key")

    # Validate the WHOLE payload before any of it takes effect. rename_item
    # below moves S3 files and commits the DB change — it cannot be undone
    # by a later validation failure, so nothing here may run until every
    # field in the request has already passed its checks.
    new_olid = None
    if "openlibrary_edition" in body:
        new_olid = body["openlibrary_edition"]
        if not isinstance(new_olid, int) or new_olid <= 0:
            raise HTTPException(status_code=400, detail="'openlibrary_edition' must be a positive integer")

    kwargs = {}
    if "access_mode" in body:
        if body["access_mode"] not in ACCESS_MODES:
            raise HTTPException(status_code=422, detail="'access_mode' must be open, borrowable or subscription")
        if "encrypted" in body:
            raise HTTPException(status_code=400, detail="Send 'access_mode' or 'encrypted', not both")
        kwargs["encrypted"], kwargs["subscription"] = ACCESS_MODES[body["access_mode"]]
    if "encrypted" in body:
        encrypted = body["encrypted"]
        if not isinstance(encrypted, bool):
            raise HTTPException(status_code=400, detail="'encrypted' must be a boolean")
        kwargs["encrypted"] = encrypted
    if "loan_duration_days" in body:
        duration = body["loan_duration_days"]
        if duration is not None and not isinstance(duration, int):
            raise HTTPException(status_code=400, detail="'loan_duration_days' must be an integer or null")
        if duration is not None and duration < 0:
            raise HTTPException(status_code=400, detail="'loan_duration_days' must be >= 0 (0 = never expire)")
        # Matches /admin/settings/loan-limits' own semantics: 0 means "never
        # expire" at both the global and per-item level, so 0 always passes
        # regardless of the cap — it isn't a value the cap constrains, it's
        # the same "unlimited" escape hatch the global setting already has.
        # Only a POSITIVE override above the global max is what the frontend
        # blocks, so only that case is rejected here.
        max_duration = configs.get_loan_duration_days()
        if duration is not None and duration > 0 and max_duration > 0 and duration > max_duration:
            raise HTTPException(
                status_code=400,
                detail=f"'loan_duration_days' cannot exceed the global max of {max_duration} days",
            )
        kwargs["loan_duration_days"] = duration
    if not kwargs and new_olid is None:
        raise HTTPException(
            status_code=400,
            detail="At least one of 'access_mode', 'encrypted', 'loan_duration_days', 'openlibrary_edition' is required",
        )

    # Everything validated — now perform the actual mutations.
    current_id = book_id
    if new_olid is not None:
        try:
            LennyAPI.rename_item(book_id, new_olid)
        except ItemNotFoundError:
            raise HTTPException(status_code=404, detail="Item not found")
        except ItemExistsError as e:
            raise HTTPException(status_code=409, detail=str(e))
        except (S3UploadError, DatabaseUpdateError):
            logger.exception("Item rename error")
            raise HTTPException(status_code=500, detail="Internal server error")
        current_id = new_olid

    item = None
    if kwargs:
        try:
            item = LennyAPI.update_item(current_id, **kwargs)
        except ItemNotFoundError:
            raise HTTPException(status_code=404, detail="Item not found")
        except DatabaseUpdateError:
            logger.exception("Item update DB error")
            raise HTTPException(status_code=500, detail="Internal server error")
    else:
        item = Item.exists(current_id)

    return {
        "openlibrary_edition": item.openlibrary_edition,
        "encrypted": item.encrypted,
        "access_mode": item.access_mode,
        "loan_duration_days": item.loan_duration_days,
        "loans_returned": getattr(item, "loans_returned", 0),
    }


@router.post("/admin/items/{book_id}/reupload", status_code=status.HTTP_200_OK)
async def reupload_item(
    request: Request,
    book_id: str,
    encrypted: Optional[bool] = Form(None, description="Deprecated: use access_mode. true = borrowable"),
    access_mode: Optional[str] = Form(None, description="open, borrowable or subscription (default: unchanged)"),
    file: UploadFile = File(..., description="The EPUB file to upload (max 100MB)"),
):
    """
    Replace an existing item's file (fixes a wrong-file import). Item id and
    loan history are kept — only the S3 object(s) and the encrypted/formats
    flags change, and active loans are returned if the book stops being borrowable. Same admin gate as /upload (which is for
    creating new items rather than replacing one).

    `book_id` accepts either a bare OLID or an OpenLibrary edition key, same
    as PATCH/DELETE.
    """
    _require_admin(request)
    book_id = parse_olid(book_id)
    if book_id is None:
        raise HTTPException(status_code=400, detail="Invalid OLID or edition key")
    if access_mode is not None and encrypted is not None:
        raise HTTPException(status_code=400, detail="Send 'access_mode' or 'encrypted', not both")
    _check_access_mode(access_mode)
    # Neither field: the book keeps its access mode.
    encrypt, subscription = ACCESS_MODES[access_mode] if access_mode else (encrypted, None)
    try:
        await anyio.to_thread.run_sync(
            partial(_run_upload, LennyAPI.reupload, book_id, files=[file],
                    encrypt=encrypt, subscription=subscription),
            limiter=_UPLOAD_LIMITER,
        )
        return HTMLResponse(status_code=status.HTTP_200_OK, content="File replaced successfully.")
    except ItemNotFoundError:
        raise HTTPException(status_code=404, detail="Item not found")
    except InvalidFileError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except FileTooLargeError as e:
        raise HTTPException(status_code=413, detail=str(e))
    except (S3UploadError, DatabaseUpdateError):
        logger.exception("Reupload error")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/admin/imports")
async def admin_get_imports(request: Request):
    """
    Books currently being ingested, plus recent failures.

    Source-agnostic on purpose: this is the single place the admin UI polls to
    see anything in flight, regardless of which importer produced it. Items
    here are NOT yet in /admin/items — they land there once ingestion commits.
    """
    _require_admin(request)
    return {"imports": ImportJob.list()}


@router.post("/admin/imports/standardebooks")
async def admin_import_standardebooks(request: Request, background_tasks: BackgroundTasks, body: dict = Body(None)):
    """
    Import a batch of Standard Ebooks (~800 available, all open access).

    `limit` is how many books to add that aren't already in the library — the
    importer skips what it already has, so this can be called repeatedly to pull
    the catalog down in batches rather than paging by offset.

    Runs in the background; progress shows up in /admin/imports.
    """
    _require_admin(request)

    limit = (body or {}).get("limit", _SE_DEFAULT_LIMIT)
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="limit must be a number")
    if limit < 1:
        raise HTTPException(status_code=400, detail="limit must be at least 1")
    limit = min(limit, _SE_MAX_LIMIT)

    # One import run at a time. A second click would otherwise race the first,
    # downloading the same books twice (both runs see the same "existing" set).
    if Cache.is_throttled("import_run", "standardebooks", limit=1, ttl=_SE_RUN_TTL):
        raise HTTPException(status_code=409, detail="A Standard Ebooks import is already running")

    background_tasks.add_task(import_standardebooks, limit)
    return {"source": "standardebooks", "limit": limit, "status": "started"}


@router.post("/admin/briet/redeem")
def admin_briet_redeem(request: Request, background_tasks: BackgroundTasks, body: dict = Body(...)):
    """
    Redeem a BRIET bundle code and queue its books for import.

    The redemption itself is synchronous so the admin immediately learns
    whether the code was valid and what it contained; the (slow) downloads run
    in the background and are tracked via /admin/imports.

    Defined as `def` rather than `async def` so FastAPI runs it in a
    threadpool — BRIET.fetch sleeps between retries and would otherwise block
    the event loop.
    """
    _require_admin(request)

    code = (body.get("code") or "").strip()
    if not code:
        raise HTTPException(status_code=400, detail="A redeem code is required")

    # Codes are single-use and admin-supplied, but this is still user input hitting
    # a third party — same throttle primitive OTP uses.
    if Cache.is_throttled("briet_redeem", code, limit=5, ttl=3600):
        raise HTTPException(status_code=429, detail="Too many attempts for this code")

    try:
        books = BRIET.redeem(code)
    except httpx.HTTPStatusError as e:
        upstream = e.response.status_code
        if 400 <= upstream < 500 and upstream != 429:
            raise HTTPException(status_code=400, detail="Invalid or already redeemed code")
        logger.exception("BRIET redeem upstream error")
        raise HTTPException(status_code=502, detail="BRIET is unavailable, try again shortly")
    except (httpx.HTTPError, ValueError) as e:
        logger.exception("BRIET redeem failed")
        raise HTTPException(status_code=502, detail="Could not reach BRIET")

    if not books:
        raise HTTPException(status_code=404, detail="No books found for this code")

    for book in books:
        ImportJob.record(BRIET.SOURCE, book["olid"], IMPORT_PENDING, title=book.get("title"))

    background_tasks.add_task(import_briet_books, books)

    return {"code": code, "count": len(books), "books": books}


@router.get("/profile")
async def profile(request: Request, session: Optional[str] = Cookie(None)):
    """
    Returns the OPDS 2.0 User Profile.
    """
    session = extract_session(request, session)
    # Cookie login (implicit) or an OAuth2 bearer token with loans:read (PKCE).
    email, email_hashed = get_authenticated_identity(request, session)
    
    if not email:
        return JSONResponse(
            status_code=401,
            content=auth_document(),
            media_type="application/opds-authentication+json"
        )
    
    name = None if email_hashed else email.split("@")[0]
    profile_data = LennyAPI.get_user_profile(email, name, hashed=email_hashed)

    return JSONResponse(
        profile_data, 
        media_type="application/json" if "text/html" in request.headers.get("accept", "") else "application/opds-profile+json"
    )


@router.get("/shelf")
async def get_shelf(request: Request, session: Optional[str] = Cookie(None), auth_mode: Optional[str] = None):
    """
    Returns the user's bookshelf as an OPDS 2.0 Feed.
    Contains all currently borrowed items with return/read links.
    """
    session = extract_session(request, session)
    # A session cookie, or the OAuth2 bearer token (scope loans:read) that a
    # reading app gets from the PKCE flow. The token carries a hashed identity.
    email, email_hashed = get_authenticated_identity(request, session)
    
    if not email:
        return JSONResponse(
            status_code=401,
            content=auth_document(),
            media_type="application/opds-authentication+json"
        )
    
    shelf_feed = LennyAPI.get_shelf_feed(email, auth_mode_direct=is_direct_auth_mode(auth_mode), hashed=email_hashed)
    
    return Response(
        content=json.dumps(shelf_feed),
        media_type="application/opds+json"
    )


@router.api_route("/logout", methods=["GET", "POST"])
async def logout(request: Request, response: Response, session: str = Cookie(None)):
    # The cookie or the bearer token the client holds: either is the same signed session.
    await run_blocking(auth.revoke_session_cookie, extract_session(request, session))
    response.delete_cookie(
        key="session",
        path="/",
        secure=True,
        samesite="Lax"
    )
    return {"success": True, "message": "Logged out successfully"}

# oauth_implicit and oauth_authorize have moved to lenny/routes/oauth.py

@router.post("/admin/auth", status_code=status.HTTP_200_OK)
async def admin_auth(request: Request, body: dict = Body(...)):
    """
    Validates the admin key and internal secret, returns a signed token.
    Called server-side from lenny-app; never exposed through nginx.
    """
    internal_secret = request.headers.get("X-Admin-Internal-Secret", "")
    if not auth.verify_admin_internal_secret(internal_secret):
        raise HTTPException(status_code=403, detail="Forbidden")

    # The "username" field takes the username or the email address.
    username = body.get("username", "")
    password = body.get("password", "")
    try:
        row = librarians.authenticate(username, password)
    except librarians.TooManyAttempts as exc:
        raise HTTPException(status_code=429, detail=str(exc))
    if not row:
        raise HTTPException(status_code=401, detail="Invalid email, username or password.")

    return JSONResponse({"token": auth.issue_admin_token(row.id), "username": row.username,
                         "name": row.name, "display_name": row.name or row.username,
                         "is_super": bool(row.is_super)})


@router.get("/admin/verify", status_code=status.HTTP_200_OK)
async def admin_verify(request: Request):
    """
    Verifies a signed admin token passed as a Bearer token.
    Called server-side from lenny-app middleware; never exposed through nginx.
    """
    internal_secret = request.headers.get("X-Admin-Internal-Secret", "")
    if not auth.verify_admin_internal_secret(internal_secret):
        raise HTTPException(status_code=403, detail="Forbidden")

    authorization = request.headers.get("Authorization", "")
    token = authorization.removeprefix("Bearer ").strip()
    if not auth.verify_admin_token(token):
        raise HTTPException(status_code=401, detail="Invalid or expired token")

    return JSONResponse({"valid": True})


# ─── Librarians (admin accounts) ──────────────────────────────────────────
# Same gate as every /admin/ route, plus who is asking: the token names the
# librarian. Everyone signed in sees and edits their own account; managing
# anyone else's is for the super user.

def _librarian_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except librarians.LibrarianError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


def _current_librarian(request: Request) -> "librarians.Librarian":
    """The signed-in librarian. The process's own token names no one, so it is refused here."""
    _require_admin(request)
    token = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    row = auth.admin_librarian(token)
    if not row:
        raise HTTPException(status_code=403, detail="This needs a librarian account.")
    return row


def _confirm_password(me: "librarians.Librarian", body: dict) -> None:
    """Step-up check for changes that hand out or take away power: the signed-in
    librarian proves they hold the password, not just a live session."""
    try:
        ok = librarians.authenticate(me.username, body.get("current_password"))
    except librarians.TooManyAttempts as exc:
        raise HTTPException(status_code=429, detail=str(exc))
    if not ok:
        raise HTTPException(status_code=400, detail="The current password is wrong.")


def _flag(body: dict, key: str, default=None):
    """A JSON boolean, or 400: bool("false") is True, so a string must never stand in for one."""
    value = body.get(key, default)
    if value is not None and not isinstance(value, bool):
        raise HTTPException(status_code=400, detail=f"{key} must be true or false.")
    return value


def _super_librarian(request: Request) -> "librarians.Librarian":
    row = _current_librarian(request)
    if not row.is_super:
        raise HTTPException(status_code=403, detail="Only the super user can do this.")
    return row


@router.post("/admin/logout")
async def admin_logout(request: Request):
    """Ends the caller's sessions on every device: their tokens stop working at once."""
    librarians.end_sessions(_current_librarian(request).id)
    return JSONResponse({"ok": True})


@router.get("/admin/me")
async def admin_me(request: Request):
    return JSONResponse(_current_librarian(request).to_dict())


@router.get("/admin/librarians")
async def list_librarians(request: Request):
    _super_librarian(request)
    return JSONResponse({"librarians": [l.to_dict() for l in librarians.list_all()]})


@router.post("/admin/librarians", status_code=status.HTTP_201_CREATED)
async def create_librarian(request: Request, body: dict = Body(...)):
    me = _super_librarian(request)
    make_super = _flag(body, "is_super", False) is True
    if make_super:
        _confirm_password(me, body)
    row = _librarian_call(librarians.create, body.get("name"), body.get("email"),
                          body.get("password"), is_super=make_super, username=body.get("username"))
    return JSONResponse(row.to_dict(), status_code=status.HTTP_201_CREATED)


@router.put("/admin/librarians/{librarian_id}")
async def update_librarian(request: Request, librarian_id: int, body: dict = Body(...)):
    """Change a librarian's name, email, password and (super user only) `is_super`.

    Anyone may change their own email, and their own password by also sending
    `current_password`. The super user may change anyone's, a password reset
    needing no current one. They may hand the super role to another librarian by
    sending `is_super: true` with their OWN `current_password`; the response then
    has `transferred: true` and the caller is a normal member from the next request.
    There is always exactly one super user. This is where the migrated super user gets its first email.
    """
    me = _current_librarian(request)
    own = me.id == librarian_id
    if not own and not me.is_super:
        raise HTTPException(status_code=403, detail="Only the super user can edit another account.")
    if "is_super" in body and not me.is_super:
        raise HTTPException(status_code=403, detail="Only the super user can change who is super.")
    if "is_super" in body and own:
        raise HTTPException(status_code=400, detail="You cannot change your own super status.")
    if (own and body.get("password") is not None) or "is_super" in body:
        _confirm_password(me, body)
    row = _librarian_call(librarians.update, librarian_id, body.get("email"), body.get("password"),
                          _flag(body, "is_super"), body.get("name"))
    out = row.to_dict()
    if _flag(body, "is_super") is True:
        out["transferred"] = True
    if own and body.get("password") is not None:
        out["token"] = auth.issue_admin_token(row.id)  # the old one died with the old password
    return JSONResponse(out)


@router.post("/admin/librarians/{librarian_id}/disable")
async def set_librarian_disabled(request: Request, librarian_id: int, body: dict = Body(...)):
    """Body: ``{"disabled": true|false}``. Super user only; takes effect on the next request."""
    me = _super_librarian(request)
    disabled = _flag(body, "disabled", True)
    if disabled and me.id == librarian_id:
        raise HTTPException(status_code=400, detail="You cannot disable your own account.")
    row = _librarian_call(librarians.set_disabled, librarian_id, disabled)
    return JSONResponse(row.to_dict())


@router.post("/admin/librarians/{librarian_id}/delete")
async def delete_librarian(request: Request, librarian_id: int, body: dict = Body(...)):
    """Delete an account for good. Super user only, with their OWN `current_password`; never yourself."""
    me = _super_librarian(request)
    if me.id == librarian_id:
        raise HTTPException(status_code=400, detail="You cannot delete your own account.")
    _confirm_password(me, body)
    _librarian_call(librarians.delete, librarian_id)
    return JSONResponse({"deleted": True})


# ─── Open Library / Internet Archive auth bootstrap ──────────────────────
# These routes let the admin UI log Lenny into archive.org and persist the
# returned IA S3 keys to ol.env. They mirror `docker/utils/ol_configure.sh` so
# an operator can log in either from the UI or from a shell.
#
# Every /admin/ol/* route requires BOTH X-Admin-Internal-Secret (server-side
# shared secret — proxied by lenny-app, never reachable through nginx) AND a
# valid admin Bearer token (proof the admin user is signed in). This matches
# the /admin/auth + /admin/verify pair already exposed on this router.

LENNY_ENV_PATH = "/app/.env"
OL_ENV_PATH = "/app/ol.env"
AUTH_ENV_PATH = "/app/auth.env"
LOAN_ENV_PATH = "/app/loan.env"
OL_LOGIN_RATE_LIMIT = 5
OL_LOGIN_RATE_WINDOW = 300

# Coarse lock serializing every write that touches the lending invariant
# (LENNY_LENDING_MODE in ol.env + LENNY_EXTERNAL_AUTH_ENABLED in auth.env) or OL
# credentials. Held across the *whole* multi-file mutation so concurrent workers
# can never interleave the two writes and break
# EXTERNAL_AUTH_ENABLED == (mode == "external"). Reentrant (see env_lock), so
# nested reconcilers sharing it don't self-deadlock.
_LENDING_STATE_LOCK = os.path.join(os.path.dirname(OL_ENV_PATH) or ".", ".lending_state.lock")

_VALID_LENDING_MODES = {"none", "ol", "external"}


def _require_lending() -> None:
    """Raise 503/501 if the active lending mode cannot serve a borrow request."""
    _AuthModeManager().require_patron_login_available()


def _require_admin(request: Request) -> None:
    """Enforce the internal-secret + admin-token pair used by every /admin/ol/* route."""
    internal_secret = request.headers.get("X-Admin-Internal-Secret", "")
    if not auth.verify_admin_internal_secret(internal_secret):
        raise HTTPException(status_code=403, detail="Forbidden")

    authorization = request.headers.get("Authorization", "")
    token = authorization.removeprefix("Bearer ").strip()
    if not auth.verify_admin_token(token):
        raise HTTPException(status_code=401, detail="Invalid or expired token")


def _apply_ol_env_in_process(
    access: Optional[str],
    secret: Optional[str],
    username: Optional[str],
    lending_mode: Optional[str] = None,
) -> None:
    """Update lenny.configs so the running worker uses new credentials
    without a container restart. `ol_auth_headers()` reads these at call-time."""
    configs.OL_S3_ACCESS_KEY = access or None
    configs.OL_S3_SECRET_KEY = secret or None
    configs.OL_USERNAME = username or None
    if lending_mode is not None:
        configs.LENDING_MODE = lending_mode
        configs.LENDING_ENABLED = lending_mode != "none"


def _external_configured() -> bool:
    """True when external OIDC has the minimum fields set (regardless of the
    enabled flag). Read from auth.env so all workers agree."""
    from lenny.core.external_auth import OAuthConfig
    return OAuthConfig.from_auth_env(AUTH_ENV_PATH).is_configured()


def _apply_lending_state(mode: str) -> None:
    """Single source of truth for switching the active lending mode.

    Enforces the invariant ``EXTERNAL_AUTH_ENABLED == (mode == "external")`` by
    persisting BOTH ``LENNY_LENDING_MODE`` (ol.env) and
    ``LENNY_EXTERNAL_AUTH_ENABLED`` (auth.env) atomically, then mirroring the
    change into this worker's in-process config so it takes effect immediately.

    Readiness is enforced here so an unusable mode can never become active:
      - ``ol``       requires OL S3 credentials,
      - ``external`` requires a fully-configured OIDC provider.

    Raises HTTPException(422) when the requested mode is not ready, or
    HTTPException(500) when an env file cannot be written.
    """
    if mode == "ol" and not (configs.OL_S3_ACCESS_KEY and configs.OL_S3_SECRET_KEY):
        raise HTTPException(
            status_code=422,
            detail="Cannot enable OL lending: credentials not configured. Run 'make ol-login' first.",
        )
    if mode == "external" and not _external_configured():
        raise HTTPException(
            status_code=422,
            detail="Cannot enable external lending: OAuth provider not fully configured "
                   "(client_id, discovery_url, and redirect_uri are required).",
        )

    external_enabled = mode == "external"
    # Two separate files must move together to keep the invariant
    # EXTERNAL_AUTH_ENABLED == (mode == "external"). Snapshot the old mode so a
    # failure on the second write can roll back the first — otherwise a partial
    # write leaves the instance half-switched (e.g. mode=ol on disk but the
    # external-auth flag still true), which silently misroutes /oauth/authorize.
    # The whole read-decide-write runs under the coarse lock so concurrent
    # workers can't interleave the two writes (or race the snapshot).
    with ol_bootstrap.env_lock(_LENDING_STATE_LOCK):
        prev_mode = configs.read_lending_mode()
        try:
            ol_bootstrap.update_env_file(OL_ENV_PATH, {"LENNY_LENDING_MODE": mode})
        except OSError:
            # Log the detail (which includes a filesystem path) server-side;
            # don't return it to the caller.
            logger.exception("Failed to persist lending mode to env file")
            raise HTTPException(
                status_code=500,
                detail="Could not persist lending mode",
            )
        try:
            ol_bootstrap.update_env_file(
                AUTH_ENV_PATH,
                {"LENNY_EXTERNAL_AUTH_ENABLED": str(external_enabled).lower()},
            )
        except OSError:
            # Best-effort rollback of the first write so disk never holds a
            # half-switch. Plain env files can't do true 2-phase commit, so if
            # the rollback itself fails we log loudly rather than silently.
            try:
                ol_bootstrap.update_env_file(OL_ENV_PATH, {"LENNY_LENDING_MODE": prev_mode})
            except OSError:
                logger.error(
                    "Rollback of LENNY_LENDING_MODE failed: ol.env=%r but auth.env "
                    "write failed — instance may be in an inconsistent lending state.",
                    mode,
                )
            logger.exception("Failed to persist external-auth flag to env file")
            raise HTTPException(
                status_code=500,
                detail="Could not persist external-auth flag",
            )

        configs.LENDING_MODE = mode
        configs.LENDING_ENABLED = mode != "none"
        configs.EXTERNAL_AUTH_ENABLED = external_enabled


def _apply_external_enabled(enabled: bool) -> None:
    """Toggle external auth and keep the lending mode in lockstep.

    Enabling (requires the provider to be configured) promotes the active mode
    to ``external``; disabling demotes ``external`` back to ``none`` while
    leaving an ``ol`` mode untouched. Delegates to :func:`_apply_lending_state`
    so the same invariant and persistence path are used everywhere.
    """
    # Coarse lock makes the read-decide-write atomic vs. other workers; it is
    # reentrant, so the nested _apply_lending_state calls re-acquire it safely.
    with ol_bootstrap.env_lock(_LENDING_STATE_LOCK):
        if enabled:
            if not _external_configured():
                raise HTTPException(
                    status_code=422,
                    detail="Cannot enable external auth: OAuth provider not fully configured "
                           "(client_id, discovery_url, and redirect_uri are required).",
                )
            _apply_lending_state("external")
            return

        # Disabling: drop out of external mode if that's where we are; otherwise
        # the only effect is clearing the flag (an ``ol`` or ``none`` mode is
        # preserved).
        if configs.read_lending_mode() == "external":
            _apply_lending_state("none")
        else:
            try:
                ol_bootstrap.update_env_file(
                    AUTH_ENV_PATH, {"LENNY_EXTERNAL_AUTH_ENABLED": "false"}
                )
            except OSError:
                # Log the detail (which includes a filesystem path)
                # server-side; don't return it to the caller.
                logger.exception("Failed to persist auth.env")
                raise HTTPException(
                    status_code=500,
                    detail="Could not persist auth.env",
                )
            configs.EXTERNAL_AUTH_ENABLED = False


@router.get("/admin/ol/status", status_code=status.HTTP_200_OK)
async def admin_ol_status(request: Request):
    """Current Lenny ↔ OL auth state. Used by the admin UI to render the
    "Logged in as …" banner and decide whether to show the login form."""
    _require_admin(request)
    return JSONResponse(ol_auth_status())


@router.post("/admin/ol/login", status_code=status.HTTP_200_OK)
async def admin_ol_login(request: Request, body: OLLoginRequest = Body(...)):
    """Exchange IA email/password for S3 keys and persist them to ol.env.

    Stores credentials and activates OL lending mode. Rate-limited by
    (client IP, email) to 5 attempts / 5 minutes. Refuses to overwrite an
    existing login unless `replace=true` is sent.
    """
    _require_admin(request)

    client_ip = request.client.host if request.client else "unknown"
    throttle_key = f"{client_ip}:{body.email.lower()}"
    if Cache.is_throttled(
        "ol:login", throttle_key, OL_LOGIN_RATE_LIMIT, OL_LOGIN_RATE_WINDOW
    ):
        return JSONResponse(
            status_code=429,
            content={
                "error": "rate_limited",
                "message": "Too many attempts. Try again in a few minutes.",
            },
        )

    if configs.OL_S3_ACCESS_KEY and configs.OL_USERNAME and not body.replace:
        return JSONResponse(
            status_code=409,
            content={
                "error": "already_logged_in",
                "message": (
                    f"Already logged in as {configs.OL_USERNAME}. "
                    "Send replace=true to overwrite these credentials."
                ),
                "username": configs.OL_USERNAME,
            },
        )

    try:
        access, secret, screenname = ol_bootstrap.acquire_keys(body.email, body.password)
    except ol_bootstrap.OLBootstrapError as err:
        mapping = {
            "INVALID_CREDENTIALS": (401, "invalid_credentials", "Email or password is incorrect."),
            "BAD_EMAIL":           (400, "bad_email",            "Email must be a valid address."),
            "BAD_PASSWORD":        (400, "bad_password",         "Password must not be empty."),
            "IA_UNREACHABLE":      (502, "ia_unreachable",       "Could not reach archive.org. Check network."),
            "NO_KEYS":             (500, "no_keys",              "archive.org did not return S3 keys for this account."),
            "MISSING_DEP":         (500, "missing_dep",          "Server is missing the 'internetarchive' package. Run 'make redeploy'."),
        }
        status_code, code, message = mapping.get(
            err.code, (500, "unknown", "Login failed. Please try again.")
        )
        return JSONResponse(status_code=status_code, content={"error": code, "message": message})

    # Hold the coarse lock across the write + in-process apply so this can't
    # interleave with a concurrent lending-mode switch on another worker.
    try:
        with ol_bootstrap.env_lock(_LENDING_STATE_LOCK):
            ol_bootstrap.update_env_file(
                OL_ENV_PATH,
                {
                    "OL_S3_ACCESS_KEY": access,
                    "OL_S3_SECRET_KEY": secret,
                    "OL_USERNAME": body.email,
                    "LENNY_LENDING_MODE": "ol",
                },
            )
            _apply_ol_env_in_process(access, secret, body.email, lending_mode="ol")
    except OSError:
        # Log the detail (which includes a filesystem path) server-side; don't
        # return it to the caller. Keep the `error` code — callers depend on it.
        logger.exception("Failed to persist OL credentials to env file")
        return JSONResponse(
            status_code=500,
            content={
                "error": "env_write_failed",
                "message": "Authenticated but could not persist credentials",
            },
        )

    return JSONResponse(
        {
            "logged_in": True,
            "username": body.email,
            "screenname": screenname,
            "lending_mode": "ol",
            "message": f"Logged in as {screenname or body.email}.",
        }
    )


@router.post("/admin/ol/logout", status_code=status.HTTP_200_OK)
async def admin_ol_logout(request: Request):
    """Clear the IA S3 keys from ol.env and set lending mode to none."""
    _require_admin(request)

    previous_user = configs.OL_USERNAME

    # Coarse lock so the clear + in-process apply can't interleave with a
    # concurrent lending-mode switch on another worker.
    try:
        with ol_bootstrap.env_lock(_LENDING_STATE_LOCK):
            ol_bootstrap.update_env_file(
                OL_ENV_PATH,
                {
                    "OL_S3_ACCESS_KEY": "",
                    "OL_S3_SECRET_KEY": "",
                    "OL_USERNAME": "",
                    "LENNY_LENDING_MODE": "none",
                },
            )
            _apply_ol_env_in_process(None, None, None, lending_mode="none")
    except OSError:
        # Log the detail (which includes a filesystem path) server-side; don't
        # return it to the caller. Keep the `error` code — callers depend on it.
        logger.exception("Failed to clear OL credentials from env file")
        return JSONResponse(
            status_code=500,
            content={
                "error": "env_write_failed",
                "message": "Could not clear credentials from ol.env",
            },
        )

    return JSONResponse(
        {
            "logged_in": False,
            "previous_username": previous_user,
            "message": (
                f"Logged out of {previous_user}." if previous_user
                else "No credentials were configured."
            ),
        }
    )


# ─── Lending mode admin endpoints ────────────────────────────────────────────
# Explicit 3-state control: none | ol | external
# Separate from OL credential management (/admin/ol/*) and patron auth (/admin/auth/*).

@router.get("/admin/lending/mode", status_code=status.HTTP_200_OK)
async def get_lending_mode(request: Request):
    """Return the active lending mode and readiness of each provider.

    Reads the mode fresh from ol.env and the external flag fresh from auth.env so
    the value is consistent across all workers right after an admin change
    (per-worker in-process globals can otherwise be stale)."""
    _require_admin(request)
    from lenny.core.external_auth import OAuthConfig
    cfg = OAuthConfig.from_auth_env(AUTH_ENV_PATH)
    ol_ready = bool(configs.OL_S3_ACCESS_KEY and configs.OL_S3_SECRET_KEY)
    return JSONResponse({
        "mode": configs.read_lending_mode(),
        "ol_ready": ol_ready,
        "external_auth_enabled": cfg.enabled,
        "external_auth_ready": cfg.enabled and cfg.is_configured(),
        "ia_auth_enabled": configs.read_ia_auth_enabled(),
    })


@router.put("/admin/lending/mode", status_code=status.HTTP_200_OK)
async def set_lending_mode(request: Request, body: dict = Body(...)):
    """Switch the active lending mode.

    - ``ol``: lend via Open Library (requires OL credentials to be stored first)
    - ``external``: lend via external OAuth provider (not yet implemented)
    - ``none``: lending disabled

    Only one mode can be active at a time. Setting a mode implicitly deactivates
    the previous one. OL credentials stored via /admin/ol/login are not cleared
    when switching away from ``ol`` mode.

    The mode and the external-auth flag are persisted together (ol.env +
    auth.env) and mirrored into this worker's in-process config so the change is
    visible immediately. Other workers read both files fresh on the next request,
    so no restart is required even with LENNY_WORKERS > 1.

    Switching to ``external`` requires a fully-configured OIDC provider; setting
    any non-external mode disables external auth (the invariant
    ``EXTERNAL_AUTH_ENABLED == (mode == "external")`` is always maintained).
    """
    _require_admin(request)

    if "mode" not in body:
        raise HTTPException(status_code=400, detail="Request body must include 'mode'.")

    mode = str(body.get("mode", "")).lower()
    if mode not in _VALID_LENDING_MODES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid mode '{mode}'. Must be one of: {', '.join(sorted(_VALID_LENDING_MODES))}.",
        )

    _apply_lending_state(mode)

    return JSONResponse({"mode": mode})


# ─── Auth-mode alias endpoints ───────────────────────────────────────────────
# The lenny-app admin UI calls /admin/settings/auth-mode (GET + POST) with a
# `lending_mode` field. Backend canonical path is /admin/lending/mode (GET+PUT)
# with a `mode` field. These aliases bridge the naming gap without breaking
# legacy callers of the canonical path. Same auth gate, same persistence path.

@router.get("/admin/settings/auth-mode", status_code=status.HTTP_200_OK)
async def get_auth_mode_settings(request: Request):
    """Alias of GET /admin/lending/mode with lenny-app's expected field names.

    Reads the mode and external flag fresh (ol.env + auth.env) for cross-worker
    consistency."""
    _require_admin(request)
    from lenny.core.external_auth import OAuthConfig
    cfg = OAuthConfig.from_auth_env(AUTH_ENV_PATH)
    ol_ready = bool(configs.OL_S3_ACCESS_KEY and configs.OL_S3_SECRET_KEY)
    return JSONResponse({
        "lending_mode": configs.read_lending_mode(),
        "ol_ready": ol_ready,
        "external_auth_ready": cfg.enabled and cfg.is_configured(),
        "external_auth_enabled": cfg.enabled,
        "ia_auth_enabled": configs.read_ia_auth_enabled(),
    })


@router.post("/admin/settings/auth-mode", status_code=status.HTTP_200_OK)
async def post_auth_mode_settings(request: Request, body: dict = Body(...)):
    """Alias of PUT /admin/lending/mode accepting body {"lending_mode": ...}.

    Delegates to the same reconciler as the canonical endpoint so both paths
    behave identically (no 501-vs-200 divergence for ``external``) and keep the
    external-auth flag in lockstep with the mode."""
    _require_admin(request)

    if "lending_mode" not in body:
        raise HTTPException(status_code=400, detail="Request body must include 'lending_mode'.")

    mode = str(body.get("lending_mode", "")).lower()
    if mode not in _VALID_LENDING_MODES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid lending_mode '{mode}'. Must be one of: {', '.join(sorted(_VALID_LENDING_MODES))}.",
        )

    _apply_lending_state(mode)

    return JSONResponse({"lending_mode": mode})


@router.post("/admin/ia-auth/toggle", status_code=status.HTTP_200_OK)
async def toggle_ia_auth(request: Request, body: dict = Body(...)):
    """Enable or disable IA S3 patron authentication.

    Persists ``IA_AUTH_ENABLED`` to auth.env and updates the in-process flag.
    Independent of lending_mode — patrons can authenticate via IA S3 credentials
    regardless of the active lending mode.

    Body: ``{"enabled": true|false}``
    """
    _require_admin(request)

    if "enabled" not in body:
        raise HTTPException(status_code=400, detail="Request body must include 'enabled'.")

    enabled: bool = bool(body["enabled"])

    try:
        with ol_bootstrap.env_lock(_LENDING_STATE_LOCK):
            ol_bootstrap.update_env_file(
                AUTH_ENV_PATH, {"IA_AUTH_ENABLED": "true" if enabled else "false"}
            )
            configs.IA_AUTH_ENABLED = enabled
    except OSError:
        # Log the detail (which includes a filesystem path) server-side;
        # don't return it to the caller.
        logger.exception("Failed to persist IA_AUTH_ENABLED to env file")
        raise HTTPException(
            status_code=500,
            detail="Could not persist IA_AUTH_ENABLED to auth.env",
        )

    return JSONResponse({"ia_auth_enabled": enabled})


# ─── Loan settings endpoints ─────────────────────────────────────────────────

@router.get("/admin/loan/settings", status_code=status.HTTP_200_OK)
async def get_loan_settings(request: Request):
    """Return current loan settings (read fresh from loan.env, not per-worker cache)."""
    _require_admin(request)
    return JSONResponse({
        "loan_limit": configs.get_loan_limit(),
        "loan_duration_days": configs.get_loan_duration_days(),
    })


@router.put("/admin/loan/settings", status_code=status.HTTP_200_OK)
async def put_loan_settings(request: Request):
    """Update loan_limit and/or loan_duration_days.

    Writes to loan.env immediately. loan.env is the cross-worker source of
    truth: reads go through configs.get_loan_*(), which read the file fresh, so
    every worker reflects the change at once. The in-process globals are also
    refreshed as a fallback for the rare case the file is unreadable.
    """
    _require_admin(request)
    body = await request.json()

    updates: dict = {}

    if "loan_limit" in body:
        try:
            val = int(body["loan_limit"])
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="loan_limit must be an integer")
        if val < 1:
            raise HTTPException(status_code=400, detail="loan_limit must be >= 1")
        updates["LENNY_LOAN_LIMIT"] = str(val)

    if "loan_duration_days" in body:
        try:
            val = int(body["loan_duration_days"])
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="loan_duration_days must be an integer")
        if val < 0:
            raise HTTPException(status_code=400, detail="loan_duration_days must be >= 0 (0 = never expire)")
        updates["LENNY_LOAN_DURATION_DAYS"] = str(val)

    if not updates:
        raise HTTPException(status_code=400, detail="Provide loan_limit and/or loan_duration_days")

    # Write env file before mutating in-process state — if the write fails,
    # configs.* is unchanged and the response returns the error.
    try:
        ol_bootstrap.update_env_file(LOAN_ENV_PATH, updates)
    except OSError:
        # Log the detail (which includes a filesystem path) server-side; don't
        # return it to the caller. Keep the `error` code — callers depend on it.
        logger.exception("Failed to update loan env file")
        return JSONResponse(
            status_code=500,
            content={"error": "env_write_failed", "message": "Could not update loan.env"},
        )

    if "LENNY_LOAN_LIMIT" in updates:
        configs.LOAN_LIMIT = int(updates["LENNY_LOAN_LIMIT"])
    if "LENNY_LOAN_DURATION_DAYS" in updates:
        configs.LOAN_DURATION_DAYS = int(updates["LENNY_LOAN_DURATION_DAYS"])

    return JSONResponse({
        "loan_limit": configs.get_loan_limit(),
        "loan_duration_days": configs.get_loan_duration_days(),
    })


# ─── Loan listing + alias endpoints used by lenny-app admin UI ───────────────
# The admin UI calls /admin/loans (list) and /admin/settings/loan-limits
# (GET + POST). These bridge to the existing loan model and to /admin/loan/settings.

@router.get("/admin/loans", status_code=status.HTTP_200_OK)
async def admin_list_loans(
    request: Request,
    limit: Optional[int] = 500,
    offset: Optional[int] = None,
    loan_status: Optional[str] = Query(None, alias="status"),
    user: Optional[str] = None,
    item: Optional[str] = None,
    sort: Optional[str] = None,
    order: Optional[str] = None,
):
    """Filtered, paginated loans for the admin UI. Logic in core/admin_loans.py.

    Always returns a wrapped object so the response shape is stable regardless
    of which params are supplied::

        {"items": [...], "total": <int>, "limit": <int>, "offset": <int>}

    ``total`` is the count matching the filters (before limit/offset).

    Filters: ``status`` ∈ {all,active,returned,overdue}; ``user`` = hex prefix
    of the patron hash; ``item`` = OLID or OL…M edition key; ``sort`` ∈ {borrowed_at,due_at,returned_at};
    ``order`` ∈ {asc,desc}. All optional; sensible defaults applied.
    """
    _require_admin(request)
    from lenny.core.admin_loans import (
        query_loans_for_admin,
        VALID_STATUSES,
        VALID_SORTS,
    )

    st = (loan_status or "all").lower()
    if st not in VALID_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid status '{st}'. Must be one of: {', '.join(VALID_STATUSES)}.",
        )
    srt = (sort or "borrowed_at").lower()
    if srt not in VALID_SORTS:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid sort '{srt}'. Must be one of: {', '.join(VALID_SORTS)}.",
        )
    ordr = (order or "desc").lower()
    if ordr not in ("asc", "desc"):
        raise HTTPException(status_code=400, detail="Invalid order. Must be 'asc' or 'desc'.")

    usr: Optional[str] = None
    if user is not None:
        usr = user.strip().lower()
        # Hex-only prefix of the SHA-256 hash — also prevents LIKE-wildcard injection.
        if not re.fullmatch(r"[0-9a-f]{1,64}", usr):
            raise HTTPException(
                status_code=400,
                detail="'user' must be a hex prefix of the patron hash (1-64 hex chars).",
            )

    off = offset or 0
    if off < 0:
        raise HTTPException(status_code=400, detail="'offset' must be >= 0.")
    edition = None
    if item is not None and (edition := parse_olid(item)) is None:
        raise HTTPException(status_code=400, detail="'item' must be an OLID or edition key.")

    # query_loans_for_admin resolves any never-before-cached edition's title
    # via a synchronous OL call (admin_loans.py's _TITLE_CACHE only helps once
    # an edition has been seen once by this worker). This route is `async
    # def`, so that blocking call, when it happens, freezes this worker's
    # entire event loop — every other concurrent request on it stalls too,
    # not just this one. Same root cause and same fix as admin_get_items.
    items, total = await run_in_threadpool(
        query_loans_for_admin,
        status=st, user=usr, edition=edition, limit=limit, offset=off, sort=srt, order=ordr,
    )
    eff_limit = max(1, min(int(limit or 500), 5000))
    return JSONResponse({"items": items, "total": total, "limit": eff_limit, "offset": off})


@router.post("/admin/loans", status_code=status.HTTP_201_CREATED)
async def admin_create_loan(request: Request, body: dict = Body(...)):
    """
    Manually grant a loan for a book to a patron's email.

    Reuses `Item.borrow()` as-is — same row-level lock, same idempotency
    (existing active loan for this email just comes back unchanged), same
    per-item copy-availability check. Only open-access items are rejected
    (LoanNotRequiredError): they don't need a loan record at all. Deliberately
    does NOT bypass the per-patron loan limit — an admin wanting to override
    that is a distinct, not-yet-requested feature, not a side effect of this one.
    """
    _require_admin(request)

    olid = body.get("openlibrary_edition")
    email = body.get("email")
    if not isinstance(olid, int):
        raise HTTPException(status_code=400, detail="'openlibrary_edition' (int) is required")
    if not email or not isinstance(email, str) or "@" not in email:
        raise HTTPException(status_code=400, detail="A valid 'email' is required")

    item = Item.exists(olid)
    if not item:
        raise HTTPException(status_code=404, detail="Item not found")

    try:
        loan = item.borrow(email)
    except ItemNotFoundError:
        raise HTTPException(status_code=404, detail="Item not found")
    except LoanNotRequiredError:
        raise HTTPException(status_code=400, detail="Item is open-access, no loan needed")
    except EmailNotFoundError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except BookUnavailableError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except PatronLoanLimitError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except Exception:
        logger.exception("Admin create-loan error item=%s", olid)
        raise HTTPException(status_code=500, detail="Internal server error")

    return {
        "id": loan.id,
        "item_id": loan.item_id,
        "openlibrary_edition": olid,
        "due_date": to_iso_utc(loan.due_date) if loan.due_date else None,
    }


@router.post("/admin/loans/{loan_id}/return", status_code=status.HTTP_200_OK)
async def admin_return_loan(request: Request, loan_id: int):
    """
    Force-return a loan by id, bypassing the patron-email lookup the
    self-service `unborrow` path needs (the admin only has the loan record,
    identified by `patron_email_hash`, not the patron's actual email).
    """
    _require_admin(request)

    loan = db.query(Loan).filter(Loan.id == loan_id).first()
    if not loan:
        raise HTTPException(status_code=404, detail="Loan not found")
    if loan.returned_at is not None:
        raise HTTPException(status_code=409, detail="Loan is already returned")

    try:
        loan.finalize()
    except DatabaseInsertError:
        logger.exception("Admin return DB error")
        raise HTTPException(status_code=500, detail="Internal server error")

    return {"id": loan.id, "item_id": loan.item_id, "returned_at": to_iso_utc(loan.returned_at)}


@router.get("/admin/settings/loan-limits", status_code=status.HTTP_200_OK)
async def get_loan_limits_settings(request: Request):
    """Alias of GET /admin/loan/settings using lenny-app's field names.

    `max_renewals` and `renewal_duration_days` are not yet implemented in the
    backend — returned as 0 so the UI renders the inputs without errors.
    """
    _require_admin(request)
    return JSONResponse({
        "max_concurrent_loans": configs.get_loan_limit(),
        "max_loan_duration_days": configs.get_loan_duration_days(),
        "max_renewals": 0,
        "renewal_duration_days": 0,
    })


@router.post("/admin/settings/loan-limits", status_code=status.HTTP_200_OK)
async def post_loan_limits_settings(request: Request):
    """Alias of PUT /admin/loan/settings using lenny-app's field names.

    Accepts any subset of {max_concurrent_loans, max_loan_duration_days}.
    Renewal fields are accepted-but-ignored until backend support lands.
    """
    _require_admin(request)
    body = await request.json()

    updates: dict = {}

    if "max_concurrent_loans" in body:
        try:
            val = int(body["max_concurrent_loans"])
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="max_concurrent_loans must be an integer")
        if val < 1:
            raise HTTPException(status_code=400, detail="max_concurrent_loans must be >= 1")
        updates["LENNY_LOAN_LIMIT"] = str(val)

    if "max_loan_duration_days" in body:
        try:
            val = int(body["max_loan_duration_days"])
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="max_loan_duration_days must be an integer")
        if val < 0:
            raise HTTPException(status_code=400, detail="max_loan_duration_days must be >= 0 (0 = never expire)")
        updates["LENNY_LOAN_DURATION_DAYS"] = str(val)

    if not updates:
        raise HTTPException(
            status_code=400,
            detail="Provide max_concurrent_loans and/or max_loan_duration_days",
        )

    try:
        ol_bootstrap.update_env_file(LOAN_ENV_PATH, updates)
    except OSError:
        # Log the detail (which includes a filesystem path) server-side; don't
        # return it to the caller. Keep the `error` code — callers depend on it.
        logger.exception("Failed to update loan env file")
        return JSONResponse(
            status_code=500,
            content={"error": "env_write_failed", "message": "Could not update loan.env"},
        )

    if "LENNY_LOAN_LIMIT" in updates:
        configs.LOAN_LIMIT = int(updates["LENNY_LOAN_LIMIT"])
    if "LENNY_LOAN_DURATION_DAYS" in updates:
        configs.LOAN_DURATION_DAYS = int(updates["LENNY_LOAN_DURATION_DAYS"])

    return JSONResponse({
        "max_concurrent_loans": configs.get_loan_limit(),
        "max_loan_duration_days": configs.get_loan_duration_days(),
        "max_renewals": 0,
        "renewal_duration_days": 0,
    })


# ─── External OAuth / OIDC admin endpoints ───────────────────────────────────
# These let the lenny-app admin UI read and write the external auth config.
# All three require the same internal-secret + bearer-token pair as /admin/ol/*.

_VALID_FLOWS = {"pkce"}


@router.get("/admin/auth/config", status_code=status.HTTP_200_OK)
async def get_auth_config(request: Request):
    """Return the current external OAuth configuration.

    The ``client_secret`` is never returned — the response includes only a
    boolean indicating whether one is set.
    """
    _require_admin(request)
    from lenny.core.external_auth import OAuthConfig
    # Read from auth.env so the value is consistent across workers — see
    # OAuthConfig.from_auth_env. (POST applies in-process to one worker only.)
    cfg = OAuthConfig.from_auth_env(AUTH_ENV_PATH)
    return JSONResponse({
        "enabled":           cfg.enabled,
        "is_configured":     cfg.is_configured(),
        "is_ready":          cfg.enabled and cfg.is_configured(),
        "client_id":         cfg.client_id,
        "client_secret_set": bool(cfg.client_secret),
        "discovery_url":     cfg.discovery_url,
        "redirect_uri":      cfg.redirect_uri,
        "scopes":            cfg.scopes,
        "flow":              cfg.flow,
    })


@router.post("/admin/auth/config", status_code=status.HTTP_200_OK)
async def update_auth_config(request: Request, body: dict = Body(...)):
    """Validate and persist external OAuth configuration to auth.env.

    All fields are optional; only supplied keys are updated.
    The running worker's in-process config is also updated so changes take
    effect immediately without a container restart.
    """
    _require_admin(request)

    from lenny.core.external_auth import ExternalAuthService

    # Validate the enabled flag up front (before any write) so a bad type never
    # leaves a half-applied config. 'enabled' is applied last, via
    # _apply_external_enabled, because it also drives the lending-mode sync.
    has_enabled = "enabled" in body
    if has_enabled and not isinstance(body["enabled"], bool):
        raise HTTPException(status_code=400, detail="'enabled' must be a JSON boolean, not a string.")

    updates: dict[str, str] = {}

    if "client_id" in body:
        updates["OAUTH_CLIENT_ID"] = str(body["client_id"])
    if "client_secret" in body:
        updates["OAUTH_CLIENT_SECRET"] = str(body["client_secret"])
    if "discovery_url" in body:
        updates["OAUTH_DISCOVERY_URL"] = str(body["discovery_url"])
    if "redirect_uri" in body:
        updates["OAUTH_REDIRECT_URI"] = str(body["redirect_uri"])
    if "scopes" in body:
        scopes = body["scopes"]
        if isinstance(scopes, list):
            scopes = " ".join(str(s) for s in scopes)
        updates["OAUTH_SCOPES"] = str(scopes)
    if "flow" in body:
        flow = str(body["flow"])
        if flow not in _VALID_FLOWS:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid flow '{flow}'. Must be one of: {', '.join(sorted(_VALID_FLOWS))}",
            )
        updates["OAUTH_FLOW"] = flow

    if not updates and not has_enabled:
        raise HTTPException(status_code=400, detail="No recognised fields in request body.")

    # Persist credential fields first so readiness is evaluated against the new
    # values when 'enabled' is reconciled below. The credential write and the
    # enabled/mode reconcile run under one coarse lock (reentrant with the
    # nested _apply_external_enabled) so the two phases can't interleave with a
    # concurrent mode switch on another worker.
    fields = list(updates.keys())
    with ol_bootstrap.env_lock(_LENDING_STATE_LOCK):
        if updates:
            try:
                ExternalAuthService.save_config(updates, AUTH_ENV_PATH)
                ExternalAuthService.apply_in_process(updates)
            except OSError:
                # Log the detail (which includes a filesystem path) server-side;
                # don't return it. Keep the `error` code — callers depend on it.
                logger.exception("Failed to persist external-auth config to env file")
                return JSONResponse(
                    status_code=500,
                    content={"error": "env_write_failed", "message": "Could not persist config"},
                )

        if has_enabled:
            # Reconciles the flag AND the lending mode (enable→external when
            # ready, disable→none when currently external). May raise 422 if
            # enabling an unconfigured provider.
            _apply_external_enabled(body["enabled"])
            fields.append("LENNY_EXTERNAL_AUTH_ENABLED")

    return JSONResponse({"updated": True, "fields": fields})


# ─── OAuth2 clients (connected apps) ─────────────────────────────────────────
# What `make oauth2-register` does, for the admin page. Same admin gate as every
# /admin route; the client secret is returned once, at registration, and never
# again (only its hash is stored).

@router.get("/admin/oauth2/clients", status_code=status.HTTP_200_OK)
async def admin_list_oauth2_clients(request: Request):
    _require_admin(request)
    from lenny.core.oauth2 import OAuthClient, SCOPES
    from lenny.routes.oauth2 import issuer_url
    # What the developer of an app needs in order to connect to THIS node. The
    # same values the public metadata document publishes, built the same way.
    issuer = issuer_url(request)
    base = f"{issuer}/v1/api"
    return JSONResponse({
        "clients": [c.public_view() for c in OAuthClient.all()],
        "available_scopes": [{"name": k, "description": v} for k, v in SCOPES.items()],
        "connection": {
            "issuer": issuer,
            "discovery_url": f"{issuer}/.well-known/oauth-authorization-server",
            "authorization_endpoint": f"{base}/oauth2/authorize",
            "token_endpoint": f"{base}/oauth2/token",
            "revocation_endpoint": f"{base}/oauth2/revoke",
            "grant_types": ["authorization_code", "refresh_token"],
            "pkce_method": "S256",
        },
    })


@router.post("/admin/oauth2/clients", status_code=status.HTTP_201_CREATED)
async def admin_register_oauth2_client(request: Request, body: dict = Body(...)):
    _require_admin(request)
    from lenny.core.oauth2 import OAuthClient, SCOPES

    name = str(body.get("name", "")).strip()
    if not name:
        raise HTTPException(status_code=400, detail="'name' is required.")
    uris = body.get("redirect_uris")
    if isinstance(uris, str):
        uris = [u for u in uris.replace(",", "\n").split() if u]
    if not isinstance(uris, list) or not uris or not all(isinstance(u, str) for u in uris):
        raise HTTPException(status_code=400, detail="'redirect_uris' must list at least one URL.")
    scopes = body.get("scopes") or sorted(SCOPES)
    if not isinstance(scopes, list) or (unknown := set(scopes) - set(SCOPES)):
        raise HTTPException(
            status_code=400,
            detail=f"Unknown scope(s). Available: {', '.join(sorted(SCOPES))}.")
    public = body.get("public", True)
    if not isinstance(public, bool):
        raise HTTPException(status_code=400, detail="'public' must be a JSON boolean.")
    client_id = (str(body["client_id"]).strip() or None) if body.get("client_id") else None

    try:
        client, secret = OAuthClient.register(
            name=name, redirect_uris=[u.strip() for u in uris], scopes=scopes,
            is_confidential=not public, client_id=client_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return JSONResponse(status_code=201, content={**client.public_view(), "client_secret": secret})


@router.patch("/admin/oauth2/clients/{client_id}", status_code=status.HTTP_200_OK)
async def admin_update_oauth2_client(request: Request, client_id: str, body: dict = Body(...)):
    """Fix a mistake in an app's name, redirect URLs or permissions. The id and
    the app type are not editable. Removing a permission revokes the app's live
    tokens (reported in `revoked_tokens`) so the change is true immediately."""
    _require_admin(request)
    from lenny.core.oauth2 import OAuthClient

    fields = {k: body[k] for k in ("name", "redirect_uris", "scopes") if k in body}
    if not fields:
        raise HTTPException(status_code=400, detail="Send at least one of: name, redirect_uris, scopes.")
    uris = fields.get("redirect_uris")
    if isinstance(uris, str):
        uris = [u for u in uris.replace(",", "\n").split() if u]
    if "redirect_uris" in fields:
        if not isinstance(uris, list) or not all(isinstance(u, str) for u in uris):
            raise HTTPException(status_code=400, detail="'redirect_uris' must list at least one URL.")
        fields["redirect_uris"] = [u.strip() for u in uris]
    if "scopes" in fields and (not isinstance(fields["scopes"], list) or not all(isinstance(s, str) for s in fields["scopes"])):
        raise HTTPException(status_code=400, detail="'scopes' must be a list.")
    if "name" in fields and not isinstance(fields["name"], str):
        raise HTTPException(status_code=400, detail="'name' must be a string.")
    try:
        client, revoked = OAuthClient.update(client_id, **fields)
    except LookupError:
        raise HTTPException(status_code=404, detail="No such client.")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return JSONResponse({**client.public_view(), "revoked_tokens": revoked})


@router.post("/admin/oauth2/clients/{client_id}/rotate-secret", status_code=status.HTTP_200_OK)
async def admin_rotate_oauth2_client_secret(request: Request, client_id: str):
    """New secret for a server app, returned once. The old one stops working now."""
    _require_admin(request)
    from lenny.core.oauth2 import OAuthClient
    try:
        secret = OAuthClient.rotate_secret(client_id)
    except LookupError:
        raise HTTPException(status_code=404, detail="No such client.")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return JSONResponse({"client_id": client_id, "client_secret": secret})


@router.delete("/admin/oauth2/clients/{client_id}", status_code=status.HTTP_200_OK)
async def admin_delete_oauth2_client(request: Request, client_id: str):
    """Remove an app that is already turned off, with the tokens and codes it
    held. Built-in apps and apps that are still on are refused (409)."""
    _require_admin(request)
    from lenny.core.oauth2 import OAuthClient
    try:
        OAuthClient.delete(client_id)
    except LookupError:
        raise HTTPException(status_code=404, detail="No such client.")
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return JSONResponse({"client_id": client_id, "deleted": True})


@router.post("/admin/oauth2/clients/{client_id}/disable", status_code=status.HTTP_200_OK)
async def admin_disable_oauth2_client(request: Request, client_id: str):
    _require_admin(request)
    from lenny.core.oauth2 import OAuthClient
    if OAuthClient.find(client_id) is None:
        raise HTTPException(status_code=404, detail="No such client.")
    return JSONResponse({"client_id": client_id, "revoked_tokens": OAuthClient.disable(client_id)})


@router.post("/admin/oauth2/clients/{client_id}/enable", status_code=status.HTTP_200_OK)
async def admin_enable_oauth2_client(request: Request, client_id: str):
    _require_admin(request)
    from lenny.core.oauth2 import OAuthClient
    if not OAuthClient.enable(client_id):
        raise HTTPException(status_code=404, detail="No such client.")
    return JSONResponse({"client_id": client_id, "status": "active"})


@router.post("/admin/auth/mode", status_code=status.HTTP_200_OK)
async def toggle_auth_mode(request: Request, body: dict = Body(...)):
    """One-field shorthand to enable or disable external auth.

    Equivalent to calling ``POST /admin/auth/config`` with ``{"enabled": …}``.
    Intended for the admin UI toggle switch.
    """
    _require_admin(request)

    if "enabled" not in body:
        raise HTTPException(status_code=400, detail="Request body must include 'enabled' (bool).")

    enabled_raw = body["enabled"]
    if not isinstance(enabled_raw, bool):
        raise HTTPException(status_code=400, detail="'enabled' must be a JSON boolean, not a string.")

    # Reconciles the flag AND the lending mode so the two pages never drift:
    # enabling promotes the mode to external (requires a configured provider, else
    # 422); disabling demotes external back to none.
    _apply_external_enabled(enabled_raw)

    return JSONResponse({"enabled": enabled_raw})