"""Members-only (subscription) access: the Ghost launch and webhook, plus admin settings and stats.

    POST /subscriptions/ghost/launch          form: token, book   (from the Ghost snippet)
    POST /subscriptions/ghost/webhook         Ghost member.edited / member.deleted
    GET  /admin/settings/ghost
    PUT  /admin/settings/ghost                {site_url, allowed_tier_ids, enabled}
    POST /admin/settings/ghost/webhook-secret rotate
    GET  /admin/stats/subscriptions           ?from=YYYY-MM-DD&to=YYYY-MM-DD
    GET  /admin/stats/subscriptions/books     ?from&to&page&page_size&sort=opens|patrons|last_read
    GET  /admin/subscriptions                 active member passes, ?page&page_size
    DELETE /admin/subscriptions/{id}          end one pass now
"""
import datetime
import logging
from typing import Optional

from fastapi import APIRouter, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlalchemy import func, select

from lenny import configs
from lenny.core import auth, ghost, ol_bootstrap
from lenny.core.api import LennyAPI
from lenny.core.briet import parse_olid
from lenny.core.db import run_blocking, session as db
from lenny.core.models import Item, Subscription, SubscriptionRead
from lenny.core.utils import hash_email
from lenny.routes.api import _require_admin

logger = logging.getLogger(__name__)
router = APIRouter()

_LAUNCH_PROBLEMS = {
    "not_paid": "Your membership doesn't include books yet. Check your plan on the publisher's site.",
    "tier_not_allowed": "Your membership plan doesn't include books. Check your plan on the publisher's site.",
    "token_reused": "That link was already used. Go back and press Read again.",
    "membership_changed": "Your membership just changed. Go back and press Read again.",
    "not_found": "We couldn't find that book.",
    "not_configured": "This library isn't connected to a publisher yet.",
    "ghost_disabled": "This library has paused members-only reading. Please try again later.",
}


def _problem(detail: str, code: str, status: int = 422) -> JSONResponse:
    return JSONResponse(status_code=status, content={"detail": detail, "code": code},
                        headers={"Cache-Control": "no-store"})


def _launch_failed(request: Request, code: str, status: int = 403):
    from urllib.parse import urlsplit
    from lenny.routes.api import notice
    site = ghost.site_url() or None
    host = urlsplit(site).hostname if site else None
    return notice(request, status, "We couldn't open this book",
                  _LAUNCH_PROBLEMS.get(code, "Go back to the publisher's site and press Read again."),
                  badge="Members only", primary_href=site,
                  primary_text=f"Back to {host}" if host else None, code=code)


@router.post("/subscriptions/ghost/launch")
async def ghost_launch(request: Request, token: str = Form(""), book: str = Form("")):
    """A signed-in Ghost member pressed Read: check Ghost's entitlement token, lease, open the reader.

    The token comes in a form POST so it never lands in a URL or an access log.
    """
    olid = parse_olid(book)
    item = await run_blocking(Item.exists, olid) if olid is not None else None
    if item is None or not item.subscription:  # a pass opens members-only books, nothing else
        return _launch_failed(request, "not_found", 404)
    if not ghost.enabled():
        return _launch_failed(request, "ghost_disabled")
    try:
        claims = await run_blocking(ghost.verify_entitlement, token)
    except ghost.GhostError as e:
        logger.info("Ghost launch refused: %s", e.code)
        return _launch_failed(request, e.code)

    patron = hash_email(claims["sub"])
    if await run_blocking(ghost.revoked_after_issue, [patron, claims.get("member_uuid")], claims.get("iat")):
        # A webhook ended this membership after Ghost minted the token.
        return _launch_failed(request, "membership_changed")
    await run_blocking(
        Subscription.grant, ghost.PROVIDER, patron, claims.get("member_uuid"),
        claims.get("active_tier_ids") or [], ghost.LEASE_SECONDS)
    # A webhook that landed between the check above and the grant marks the revocation
    # before it deletes passes, so looking again here catches it.
    if await run_blocking(ghost.revoked_after_issue, [patron, claims.get("member_uuid")], claims.get("iat")):
        await run_blocking(Subscription.revoke, ghost.PROVIDER, claims.get("member_uuid"), [patron])
        return _launch_failed(request, "membership_changed")
    await run_blocking(ghost.mark_launch)

    client_ip = request.client.host if request.client else None
    # Straight to the reader: the pass was just granted, and nginx checks it again there.
    resp = RedirectResponse(url=LennyAPI.make_reader_url(olid), status_code=303)
    # Not `session`: that is the library's own patron login, which can borrow.
    # SameSite=None: the reader renders pages in a blob: iframe, and WebKit (every iPhone browser)
    # leaves a Lax cookie off that frame's stylesheet and image requests (#297). Safe here: this cookie
    # only reads, and members-only responses carry no CORS headers, so no other origin can read them.
    resp.set_cookie(key=auth.MEMBER_COOKIE, value=auth.create_member_cookie(patron, client_ip),
                    max_age=auth.COOKIE_TTL, httponly=True, secure=True, samesite="none", path="/")
    return resp


@router.post("/subscriptions/ghost/webhook")
async def ghost_webhook(request: Request):
    """Ghost member.edited / member.deleted: drop access when a member stops paying.

    Never answers 410: Ghost deletes a webhook that does.
    """
    secret = ghost.webhook_secret()
    if not secret or not ghost.site_url():
        return _problem("Ghost is not connected", "not_configured", 404)
    raw = await request.body()
    if not ghost.verify_webhook_signature(raw, request.headers.get("x-ghost-signature", ""), secret):
        return _problem("Bad or missing signature", "bad_signature", 401)
    try:
        import json
        payload = json.loads(raw)
    except ValueError:
        return _problem("Body is not JSON", "bad_payload", 400)
    member = payload.get("member") if isinstance(payload, dict) else None
    if not isinstance(member, dict) or not all(isinstance(member.get(k) or {}, dict) for k in ("current", "previous")):
        return _problem("Body is not a Ghost member event", "bad_payload", 400)

    change = ghost.member_change(payload)
    revoked = 0
    if change:
        member_uuid, emails = change
        hashes = [hash_email(e) for e in emails]
        # Mark first: a launch granting at this moment checks the mark after its grant.
        await run_blocking(ghost.mark_revoked, [member_uuid, *hashes])
        revoked = await run_blocking(Subscription.revoke, ghost.PROVIDER, member_uuid, hashes)
    await run_blocking(ghost.mark_webhook)
    return {"ok": True, "revoked": revoked}


# ── admin ───────────────────────────────────────────────────────────────────

def _settings() -> dict:
    site = ghost.site_url() or None
    names = ghost.tier_names(site) if site else {}
    launch = LennyAPI.make_url(ghost.LAUNCH_PATH)
    check = ghost.snippet_check(site, launch) if site else {"installed": None, "stale": None}
    return {
        "site_url": site,
        "allowed_tier_ids": ghost.allowed_tiers(),
        "tier_names": names,
        "seen_tiers": [{**t, "name": names.get(t["id"])} for t in Subscription.seen_tiers(ghost.PROVIDER)],
        "enabled": ghost.enabled(),
        "lease_hours": ghost.LEASE_SECONDS // 3600,
        "snippet": ghost.snippet(launch, site) if site else None,
        "snippet_installed": check["installed"],
        "snippet_stale": check["stale"],
        "last_launch_at": ghost.last_launch_at(),
        "webhook_url": LennyAPI.make_url("/v1/api/subscriptions/ghost/webhook"),
        "webhook_secret": ghost.webhook_secret() or None,
        "last_webhook_at": ghost.last_webhook_at(),
    }


def _settings_response() -> JSONResponse:
    return JSONResponse(_settings(), headers={"Cache-Control": "no-store"})  # carries the webhook secret


@router.get("/admin/settings/ghost")
async def get_ghost_settings(request: Request):
    _require_admin(request)
    return await run_blocking(_settings_response)


@router.put("/admin/settings/ghost")
async def put_ghost_settings(request: Request):
    """Save the Ghost site and tiers, and/or switch members-only reading on or off.

    A new site URL is checked by fetching its JWKS, so a typo fails here and not
    at the first reader. An empty site_url disconnects.
    """
    _require_admin(request)
    try:
        body = await request.json()
        assert isinstance(body, dict)
    except Exception:
        return _problem("Body must be a JSON object", "bad_request")

    auth_updates = {}
    if "site_url" in body:
        raw = body["site_url"] or ""
        if not isinstance(raw, str):
            return _problem("'site_url' must be a string", "invalid_site_url")
        if raw.strip():
            try:
                site = ghost.normalize_site_url(raw)
                await run_blocking(ghost.fetch_jwks, site)
            except ghost.GhostError as e:
                messages = {
                    "invalid_site_url": "Use the site's https:// address, like https://example.com",
                    "ghost_unreachable": "Couldn't reach that site. Check the address.",
                    "ghost_no_jwks": "That site doesn't look like a Ghost site with members turned on.",
                }
                return _problem(messages.get(e.code, str(e)), e.code)
            auth_updates[ghost.URL_KEY] = site
            if not ghost.webhook_secret() or site != ghost.site_url():  # the old site must not sign for the new
                auth_updates[ghost.SECRET_KEY] = ghost.new_secret()
        else:
            auth_updates[ghost.URL_KEY] = ""
    if "allowed_tier_ids" in body:
        tiers = body["allowed_tier_ids"]
        if not isinstance(tiers, list) or not all(isinstance(t, str) and t.strip() and "," not in t for t in tiers):
            return _problem("'allowed_tier_ids' must be a list of tier ids", "invalid_tiers")
        auth_updates[ghost.TIERS_KEY] = ",".join(t.strip() for t in tiers)
    if "enabled" in body:
        if not isinstance(body["enabled"], bool):
            return _problem("'enabled' must be true or false", "invalid_enabled")
        auth_updates[ghost.ENABLED_KEY] = "true" if body["enabled"] else "false"
    if not auth_updates:
        return _problem("Nothing to change", "bad_request")

    site_changed = ghost.URL_KEY in auth_updates and auth_updates[ghost.URL_KEY] != ghost.site_url()
    # The old site's members proved nothing to the new one. Drop their passes before the new site
    # is saved: if this fails nothing changes, and a failed save only means members click Read again.
    if site_changed:
        await run_blocking(Subscription.revoke_all, ghost.PROVIDER)
        await run_blocking(ghost.forget_setup_proof)
    try:
        ol_bootstrap.update_env_file(configs.AUTH_ENV_PATH, auth_updates)
    except OSError:
        logger.exception("Failed to save Ghost settings")
        return _problem("Could not save the settings", "env_write_failed", 500)
    return await run_blocking(_settings_response)


@router.post("/admin/settings/ghost/webhook-secret")
async def rotate_ghost_webhook_secret(request: Request):
    _require_admin(request)
    secret = ghost.new_secret()
    try:
        ol_bootstrap.update_env_file(configs.AUTH_ENV_PATH, {ghost.SECRET_KEY: secret})
    except OSError:
        logger.exception("Failed to rotate the Ghost webhook secret")
        return _problem("Could not save the secret", "env_write_failed", 500)
    return JSONResponse({"webhook_secret": secret}, headers={"Cache-Control": "no-store"})


# ── stats ───────────────────────────────────────────────────────────────────

def _range(start: Optional[str], end: Optional[str]):
    today = datetime.datetime.now(datetime.timezone.utc).date()
    try:
        to = datetime.date.fromisoformat(end) if end else today
        frm = datetime.date.fromisoformat(start) if start else to - datetime.timedelta(days=29)
    except ValueError:
        return None
    if frm > to or (to - frm).days > 366:
        return None
    return frm, to


def _totals(frm, to) -> dict:
    R = SubscriptionRead
    books, patrons, opens = db.query(
        func.count(func.distinct(R.item_id)), func.count(func.distinct(R.patron_email_hash)),
        func.coalesce(func.sum(R.opens), 0)).filter(R.day >= frm, R.day <= to).one()
    return {"books_read": books, "patrons": patrons, "opens": int(opens)}


def _stats(frm, to) -> dict:
    R = SubscriptionRead
    in_range = (R.day >= frm, R.day <= to)
    totals = _totals(frm, to)
    days = (to - frm).days + 1
    previous = _totals(frm - datetime.timedelta(days=days), frm - datetime.timedelta(days=1))
    # Returning readers read at least once before the range; everyone else in it is new.
    in_range_patrons = select(R.patron_email_hash).where(*in_range)
    returning = db.query(func.count(func.distinct(R.patron_email_hash))).filter(
        R.patron_email_hash.in_(in_range_patrons), R.day < frm).scalar()
    since = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=15)
    # `day` bounds the scan to the day index; last_seen has none. Days are UTC, like `since`.
    active = db.query(func.count(func.distinct(R.patron_email_hash))).filter(
        R.day >= since.date(), R.last_seen >= since).scalar()
    by_day = db.query(R.day, func.count(func.distinct(R.item_id)), func.count(func.distinct(R.patron_email_hash)),
                      func.sum(R.opens)).filter(*in_range).group_by(R.day).order_by(R.day).all()
    devices = db.query(R.device_class, func.count(func.distinct(R.patron_email_hash)),
                       func.sum(R.opens)).filter(*in_range).group_by(R.device_class).all()
    return {
        "from": frm.isoformat(), "to": to.isoformat(),
        "totals": {**totals, "active_now": active},
        "previous": previous,
        "readers": {"new": totals["patrons"] - returning, "returning": returning},
        "by_day": [{"date": d.isoformat(), "books_read": b, "patrons": p, "opens": int(o)} for d, b, p, o in by_day],
        "devices": [{"device_class": c, "patrons": p, "opens": int(o)} for c, p, o in devices],
    }


@router.get("/admin/stats/subscriptions")
async def subscription_stats(request: Request):
    _require_admin(request)
    rng = _range(request.query_params.get("from"), request.query_params.get("to"))
    if rng is None:
        return _problem("Use from/to as YYYY-MM-DD, at most a year apart", "invalid_range")
    return await run_blocking(_stats, *rng)


_SORTS = {"opens": "opens", "patrons": "patrons", "last_read": "last_read"}


def _book_stats(frm, to, page, page_size, sort) -> dict:
    R = SubscriptionRead
    patrons = func.count(func.distinct(R.patron_email_hash)).label("patrons")
    opens = func.sum(R.opens).label("opens")
    last = func.max(R.last_seen).label("last_read")
    q = (db.query(Item.openlibrary_edition, patrons, opens, last).join(Item, Item.id == R.item_id)
         .filter(R.day >= frm, R.day <= to).group_by(Item.openlibrary_edition))
    total = q.count()
    order = {"opens": opens, "patrons": patrons, "last_read": last}[sort]
    rows = q.order_by(order.desc(), Item.openlibrary_edition).offset((page - 1) * page_size).limit(page_size).all()
    titles = {}
    try:  # titles are a nicety; Open Library being down must not break the stats page
        titles = {olid: (rec.get("title") if isinstance(rec, dict) else getattr(rec, "title", None)) for olid, rec in
                  LennyAPI._enrich_items(  # one query for the page's books, not one per row
                      db.query(Item).filter(Item.openlibrary_edition.in_([r[0] for r in rows])).all(),
                      fields=["title", "edition_key"]).items()} if rows else {}
    except Exception:
        logger.warning("Open Library unreachable; subscription stats without titles")
    # Reads of a deleted book stay counted; `archived` lets the page say it is gone.
    live = {o for (o,) in db.query(Item.openlibrary_edition).filter(
        Item.openlibrary_edition.in_([r[0] for r in rows]), Item.archived_at.is_(None))} if rows else set()
    return {"items": [{"olid": f"OL{o}M", "title": titles.get(o), "patrons": p, "opens": int(n),
                       "last_read": l.isoformat() if l else None, "archived": o not in live}
                      for o, p, n, l in rows],
            "total": total}


@router.get("/admin/stats/subscriptions/books")
async def subscription_book_stats(request: Request, page: int = 1, page_size: int = 25, sort: str = "opens"):
    _require_admin(request)
    rng = _range(request.query_params.get("from"), request.query_params.get("to"))
    if rng is None:
        return _problem("Use from/to as YYYY-MM-DD, at most a year apart", "invalid_range")
    if sort not in _SORTS:
        return _problem("'sort' must be opens, patrons or last_read", "invalid_sort")
    page, page_size = max(1, page), max(1, min(page_size, 100))
    return await run_blocking(_book_stats, *rng, page, page_size, sort)


# ── member passes ───────────────────────────────────────────────────────────

def _passes(page, page_size) -> dict:
    S = Subscription
    q = db.query(S).filter(S.expires_at > S._now())
    total = q.count()
    rows = q.order_by(S.updated_at.desc(), S.id.desc()).offset((page - 1) * page_size).limit(page_size).all()
    names = ghost.tier_names(ghost.site_url()) if rows and ghost.site_url() else {}
    return {"items": [{
        "id": r.id,
        "member": r.patron_email_hash[:8],  # a display handle only; never the email or the full hash
        "provider": r.provider,
        "tier_ids": [t for t in (r.tier_ids or "").split(",") if t],
        "tiers": [{"id": t, "name": names.get(t)} for t in (r.tier_ids or "").split(",") if t],
        "expires_at": r.expires_at.isoformat(),
        "renewed_at": r.updated_at.isoformat() if r.updated_at else None,
    } for r in rows], "total": total}


@router.get("/admin/subscriptions")
async def list_passes(request: Request, page: int = 1, page_size: int = 20):
    _require_admin(request)
    page, page_size = max(1, page), max(1, min(page_size, 100))
    return await run_blocking(_passes, page, page_size)


def _end_pass(pass_id) -> bool:
    try:
        n = db.query(Subscription).filter(Subscription.id == pass_id).delete(synchronize_session=False)
        db.commit()
        return n > 0
    except Exception:
        db.rollback()
        raise


@router.delete("/admin/subscriptions/{pass_id}", status_code=204)
async def end_pass(request: Request, pass_id: int):
    """End a pass now. A member who is still paid can open the book again from Ghost."""
    _require_admin(request)
    if not await run_blocking(_end_pass, pass_id):
        return _problem("No such pass", "not_found", 404)
    return Response(status_code=204)
