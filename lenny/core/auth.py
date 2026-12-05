import hashlib
import hmac
import logging
import httpx
from datetime import datetime, timedelta
from typing import Optional
from itsdangerous import URLSafeTimedSerializer, BadSignature
from lenny.configs import SEED, OTP_SERVER, ADMIN_INTERNAL_SECRET, ADMIN_SALT, LOG_LEVEL
from lenny.core.openlibrary import ol_auth_headers, _REDACT_HOOKS
from lenny.core.exceptions import LendingNotConfiguredError, OTPGenerationError
from lenny.core.cache import Cache
from lenny.core.exceptions import RateLimitError
from lenny.core.utils import hash_email

logging.basicConfig(
    level=LOG_LEVEL.upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("hpack").setLevel(logging.WARNING)
logging.getLogger("multipart").setLevel(logging.WARNING)
# boto3/botocore DEBUG logs full request/response detail (object keys, sizes,
# access key ID, signing internals) — noisy and exposes storage layout even
# when it doesn't leak the actual secret key. Keep quiet regardless of LOG_LEVEL.
logging.getLogger("boto3").setLevel(logging.WARNING)
logging.getLogger("botocore").setLevel(logging.WARNING)
logging.getLogger("s3transfer").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.WARNING)

ADMIN_TOKEN_TTL = 86400  # 24 hours
ADMIN_SERIALIZER = None  # Initialized lazily

def _get_admin_serializer():
    global ADMIN_SERIALIZER
    if ADMIN_SERIALIZER is None:
        ADMIN_SERIALIZER = URLSafeTimedSerializer(SEED, salt=ADMIN_SALT)
    return ADMIN_SERIALIZER

def verify_admin_internal_secret(secret: str) -> bool:
    """Constant-time comparison to validate the internal shared secret."""
    if not ADMIN_INTERNAL_SECRET or not secret:
        return False
    return hmac.compare_digest(ADMIN_INTERNAL_SECRET, secret)

def issue_admin_token(librarian_id: Optional[int] = None) -> str:
    """Mint a signed admin token valid for ADMIN_TOKEN_TTL.

    With a `librarian_id` the token names a person: it stops working the moment
    that librarian is disabled, and the account routes can tell who is asking.
    Without one it is the process's own token (`internal_admin_headers`), which
    only code holding this container's secrets can mint.

    Minting is NOT authorization: every caller must have established identity
    first, by password (`authenticate_admin`) or by already holding the
    process's own secrets.
    """
    claim = {"internal": True}
    if librarian_id:
        from lenny.core import librarians
        # Bound to the current password, so changing it ends every older session.
        claim = {"lid": librarian_id, "pw": librarians.get(librarian_id).session_fingerprint()}
    return _get_admin_serializer().dumps({"admin": True, **claim})

def internal_admin_headers() -> dict:
    """Admin credentials for a server-side call this process makes to its own
    admin-gated HTTP routes (`LennyClient.upload` -> POST /v1/api/upload).

    Both halves come from secrets only this container holds: the shared secret
    out of auth.env, and a token signed with LENNY_SEED. They are read from the
    same module globals `verify_admin_internal_secret`/`verify_admin_token`
    check against, so the two ends cannot drift apart.

    Deliberately not a "skip the check when the call is local" shortcut: the
    request is authenticated like any other, so the route keeps exactly one
    authorization path to reason about.
    """
    if not ADMIN_INTERNAL_SECRET:
        logger.error(
            "ADMIN_INTERNAL_SECRET is unset, so internal uploads will be "
            "rejected with 403. Run docker/configure.sh to populate auth.env."
        )
    return {
        "X-Admin-Internal-Secret": ADMIN_INTERNAL_SECRET or "",
        "Authorization": f"Bearer {issue_admin_token()}",
    }

def authenticate_admin(username: str, password: str) -> Optional[str]:
    """Validates a librarian's username + password and returns a signed token on success."""
    from lenny.core import librarians
    row = librarians.authenticate(username, password)
    return issue_admin_token(row.id) if row else None

def _admin_claims(token: str) -> Optional[dict]:
    try:
        if not token:
            return None
        data = _get_admin_serializer().loads(token, max_age=ADMIN_TOKEN_TTL)
    except BadSignature:
        return None
    return data if isinstance(data, dict) and data.get("admin") is True else None

def admin_librarian(token: str):
    """The enabled librarian a token names, or None (invalid, internal, or disabled since)."""
    from lenny.core import librarians
    claims = _admin_claims(token)
    lid = claims.get("lid") if claims else None
    row = librarians.get_active(lid) if isinstance(lid, int) else None
    return row if row and claims.get("pw") == row.session_fingerprint() else None

def verify_admin_token(token: str) -> bool:
    """True for a valid, unexpired admin token. A librarian's token also needs the account to
    still be enabled; a token with neither a librarian nor the internal claim (issued before
    accounts were named) is refused, so everyone signs in again once."""
    claims = _admin_claims(token)
    if not claims:
        return False
    return bool(claims.get("internal")) or admin_librarian(token) is not None

# Open Library's OTP endpoints answer HTTP 200 with a JSON `{"error": ...}` body
# on every failure, so the error string is the only signal there is. Map the ones
# it can return (openlibrary/plugins/upstream/account.py: otp_service_issue,
# otp_service_redeem, _require_s3_auth) onto something a patron can act on, while
# the operator gets the raw code in the log.
OL_ERROR_FALLBACK = "Open Library could not send a one-time password right now."
OL_ERROR_MESSAGES = {
    # Our own credentials are the problem, not anything the patron did.
    "missing_or_invalid_authorization": (
        "This library's Open Library credentials are missing or malformed. "
        "An administrator needs to run `make ol-login`."
    ),
    "unauthorized": (
        "This library's Open Library credentials were rejected. "
        "An administrator needs to run `make ol-login`."
    ),
    "auth_service_unavailable": (
        "Open Library's login service is temporarily unavailable. Please try again shortly."
    ),
    "ratelimit": "Too many requests. Please wait a minute and try again.",
    "missing_keys": "Lenny sent an incomplete request to Open Library.",
    "challenge_failed": "Open Library could not verify this library's identity.",
    "otp_mismatch": "That one-time password is not valid.",
}

ATTEMPT_LIMIT = 5
ATTEMPT_WINDOW_SECONDS = 60
SERIALIZER = None  # Will be initialized lazily
COOKIE_TTL = 604800

# Send-OTP limiter: 5 per 5 minutes
EMAIL_REQUEST_LIMIT = 5          
EMAIL_WINDOW_SECONDS = 300   
# `read` covers Open Library's whole handler, which now validates our IA S3 keys
# against xauthn on every OTP request — a second network hop we do not control.
# At the previous 5s this timed out under ordinary xauthn latency and the failure
# was swallowed, so the patron saw a generic "please try again" forever.
TIMEOUT = httpx.Timeout(connect=20.0, read=20.0, write=5.0, pool=5.0)

def _get_serializer():
    """Get or initialize the SERIALIZER lazily."""
    global SERIALIZER
    if SERIALIZER is None:
        SERIALIZER = URLSafeTimedSerializer(SEED, salt="auth-cookie")
    return SERIALIZER

def create_session_cookie(email: str, ip: str = None) -> str:
    """Returns a signed session cookie. Always uses dict format.

    Signed, not encrypted: `URLSafeTimedSerializer` authenticates the payload
    but does not hide it, so anyone holding the cookie can read the email and
    IP inside it. That is fine for what it carries and wrong to describe as
    encryption.
    """
    serializer = _get_serializer()
    data = {"email": email}
    if ip:
        data["ip"] = ip
    return serializer.dumps(data)

HASHED_COOKIE_KEY_VERSION = 1

def create_hashed_session_cookie(patron_email_hash: str, ip: str = None) -> str:
    """Returns a signed session cookie that carries a patron HASH, not an address.

    Used only by the OAuth2 session handoff (`/oauth2/session`, ArchiveLabs/lenny#254):
    a grant proves a patron but never exposes their address, so the session it
    establishes cannot carry one. The hash lives under its own `patron_email_hash`
    key — an EXPLICIT discriminator, never a hash smuggled into `email` — so a
    consumer that only understands the plaintext form reads no `email` and fails
    closed rather than treating the hash as an address. `get_authenticated_identity`
    is the one reader that understands this form and flags the identity hashed, so
    the loan lookup is never asked to re-hash a hash.

    Same serializer and salt as `create_session_cookie`, so `verify_session_cookie`
    authenticates and IP-binds it identically.

    `k` marks the hash as keyed (from LENNY_SEED). Cookies minted before the
    hash was keyed lack it and carry a hash no loan matches any more, so
    `get_authenticated_identity` treats them as signed out.
    """
    serializer = _get_serializer()
    data = {"patron_email_hash": patron_email_hash, "k": HASHED_COOKIE_KEY_VERSION}
    if ip:
        data["ip"] = ip
    return serializer.dumps(data)

MEMBER_COOKIE = "lenny_member"


def _member_serializer():
    # Its own salt: a member cookie must never verify as a `session`, or a
    # members-only pass would become a Lenny login that can borrow.
    return URLSafeTimedSerializer(SEED, salt="ghost-member")


def create_member_cookie(patron_email_hash: str, ip: str = None) -> str:
    """Signed proof of a Ghost launch. Read only for members-only books, never for loans."""
    data = {"patron_email_hash": patron_email_hash}
    if ip:
        data["ip"] = ip
    return _member_serializer().dumps(data)


def verify_member_cookie(token: Optional[str], client_ip: str = None) -> Optional[str]:
    """The patron hash a member cookie carries, or None."""
    if not token:
        return None
    try:
        data = _member_serializer().loads(token, max_age=COOKIE_TTL)
    except BadSignature:
        return None
    if not isinstance(data, dict) or (client_ip and data.get("ip") and data["ip"] != client_ip):
        return None
    return data.get("patron_email_hash")


REVOKED_SESSION_SCOPE = "revoked_session"

def _session_key(session: str) -> str:
    return hashlib.sha256(session.encode()).hexdigest()

def revoke_session_cookie(session: Optional[str]) -> bool:
    """End a session for good: a signed token is stateless, so logging out must remember it.

    Only a validly signed, unexpired token is stored (anyone can call /logout, so junk must not
    fill the table). The row lives as long as the token could, then the cache purge drops it.
    """
    if not session or verify_session_cookie(session) is None:
        return False
    Cache._record(REVOKED_SESSION_SCOPE, _session_key(session), COOKIE_TTL)
    return True

def is_session_revoked(session: str) -> bool:
    # Fails closed: a logged-out session must not read again because the lookup failed.
    return Cache._count(REVOKED_SESSION_SCOPE, _session_key(session), on_error=1) > 0

def get_authenticated_email(session) -> Optional[str]:
    """Retrieves and verifies email from signed cookie. Rejects old-format (non-dict) cookies."""
    try:
        serializer = _get_serializer()
        data = serializer.loads(session, max_age=COOKIE_TTL)
        if isinstance(data, dict) and not is_session_revoked(session):
            return data.get("email")
        return None  # old-format plain-email cookies rejected
    except BadSignature:
        return None

def verify_session_cookie(session, client_ip: str = None):
    """Retrieves and verifies data from signed cookie, optionally checking IP."""
    try:
        if not session:
            return None
        serializer = _get_serializer()
        data = serializer.loads(session, max_age=COOKIE_TTL)
        if isinstance(data, dict):
            if is_session_revoked(session):
                return None
            stored_ip = data.get("ip")
            if client_ip and stored_ip and client_ip != stored_ip:
                return None  # IP mismatch
            return data
        # Old-format cookies (plain email string) lack IP binding — reject them
        # so stolen cookies from before IP binding cannot be replayed.
        return None
    except BadSignature:
        return None
        
class OTP:

    @classmethod
    def verify(cls, email: str, ip_address: str, otp: str) -> bool:
        """Verifies OTP for email and IP address, with rate limiting."""
        if cls.is_rate_limited(email):
            raise RateLimitError("Too many attempts. Please try again later.")
        otp_redemption = cls.redeem(email, ip_address, otp)
        if otp_redemption:
            return True
        return False 
    
    @classmethod
    def is_send_rate_limited(cls, email: str) -> bool:
        """Limit OTP sends: EMAIL_REQUEST_LIMIT per EMAIL_WINDOW_SECONDS, per
        *normalized* recipient.

        Keyed on `hash_email(email)` — the same `.strip().lower()` identity the
        loan and the grant are recorded under — not the raw string. Keying on
        the raw address let `Victim@x.com` and `victim@x.com` draw separate
        budgets while mail delivers both to one inbox, so the cap has to fold
        case the way delivery does. (Plus-addressing and provider-specific
        dot-folding are deliberately not canonicalized here — there is no
        portable rule for them — so the bound is per-normalized-address, not
        strictly per-physical-mailbox.)
        """
        return Cache.is_throttled(
            "otp:send", hash_email(email), EMAIL_REQUEST_LIMIT, EMAIL_WINDOW_SECONDS,
            fail_closed=True,
        )

    @classmethod
    def _check_lending_enabled(cls) -> None:
        from lenny import configs
        # File-fresh read so the OTP borrow gate agrees across workers right
        # after an admin mode change (per-worker globals can be stale).
        if configs.read_lending_mode() != 'ol':
            raise LendingNotConfiguredError(
                "OL lending is not the active lending mode. "
                "Set LENNY_LENDING_MODE=ol via the admin panel."
            )
        if not (configs.OL_S3_ACCESS_KEY and configs.OL_S3_SECRET_KEY):
            raise LendingNotConfiguredError(
                "OL lending is active but credentials are missing. Run 'make ol-login'."
            )

    @staticmethod
    def _mask_email(email: str) -> str:
        """`alice@example.org` -> `al***@example.org`, so a log line is useful
        for support without writing a patron's full address to disk."""
        local, _, domain = (email or "").partition("@")
        return f"{local[:2]}***@{domain}" if domain else "***"

    @classmethod
    def _read_response(cls, response: httpx.Response, operation: str, email: str) -> dict:
        """Turn an Open Library OTP response into a dict, or raise.

        Open Library answers **HTTP 200 with a JSON error body** on every failure
        path — `delegate.RawText` never raises, so there is no non-2xx and nothing
        for Sentry to catch. Callers used to discard this response entirely, which
        made a failed OTP invisible on both sides: Lenny would tell the patron
        "we sent you a password" while Open Library had refused the request.
        Parse the body, log the reason, and raise so a caller cannot ignore it.
        """
        masked = cls._mask_email(email)
        try:
            payload = response.json()
        except ValueError:
            # Not JSON at all — a WAF block page, an HTML error, a redirect body.
            logger.error(
                "OTP %s: non-JSON response from %s (HTTP %s, %d bytes) for %s",
                operation, OTP_SERVER, response.status_code, len(response.content), masked,
            )
            raise OTPGenerationError("Open Library returned an unexpected response.")

        if not isinstance(payload, dict):
            logger.error("OTP %s: unexpected payload type %s for %s",
                         operation, type(payload).__name__, masked)
            raise OTPGenerationError("Open Library returned an unexpected response.")

        if error := payload.get("error"):
            # The whole point of this method: say out loud which one it was.
            logger.error(
                "OTP %s refused by %s for %s: error=%s detail=%s (HTTP %s)",
                operation, OTP_SERVER, masked, error,
                {k: v for k, v in payload.items() if k != "error"} or "-",
                response.status_code,
            )
            raise OTPGenerationError(OL_ERROR_MESSAGES.get(error, OL_ERROR_FALLBACK), code=error)

        return payload

    @classmethod
    def _post(cls, path: str, params: dict, operation: str, email: str) -> dict:
        cls._check_lending_enabled()
        try:
            with httpx.Client(http2=True, verify=False, timeout=TIMEOUT,
                              event_hooks=_REDACT_HOOKS) as client:
                response = client.post(
                    f"{OTP_SERVER}{path}",
                    params=params,
                    headers=ol_auth_headers(),
                    follow_redirects=False,
                )
        except httpx.TimeoutException as e:
            # Open Library validates our S3 keys against xauthn on every OTP
            # request, so this call is not purely local to OL and can be slow.
            logger.error("OTP %s timed out talking to %s for %s: %s",
                         operation, OTP_SERVER, cls._mask_email(email), e)
            raise OTPGenerationError("Open Library did not respond in time.", code="timeout")
        except httpx.HTTPError as e:
            logger.error("OTP %s transport error talking to %s for %s: %s",
                         operation, OTP_SERVER, cls._mask_email(email), e)
            raise OTPGenerationError("Could not reach Open Library.", code="transport")

        return cls._read_response(response, operation, email)

    @classmethod
    def issue(cls, email: str, ip_address: str) -> dict:
        """Ask Open Library to email `email` a one-time password.

        Returns Open Library's success payload. Raises `OTPGenerationError` (with
        a `.code` carrying Open Library's own error string) if it refused —
        never returns quietly on failure. Raises `RateLimitError` when this
        address has already been mailed `EMAIL_REQUEST_LIMIT` times inside
        `EMAIL_WINDOW_SECONDS`.

        The cap lives here rather than at a call site so that every way of
        asking for a code — the email form, the resend button, and the
        send-on-arrival path behind a signed `login_hint` — is bounded by the
        same budget, and a future caller cannot reach the mailer without one.
        `is_send_rate_limited` had no callers at all between f3be570 and this
        commit, which left nginx's per-IP POST zone as the only send-side
        control; that zone is keyed on the source address, so it bounds one
        caller rather than one mailbox.

        Keyed on the recipient's *normalized* address (see
        `is_send_rate_limited`), which is what bounds how many codes one mailbox
        can be made to receive — case-folded, so merely changing case cannot buy
        a fresh budget. It does NOT bound plus-addressed or dot-folded aliases of
        the same mailbox (no portable rule canonicalizes those), nor a caller
        spread across genuinely different addresses; those remain the domain of
        nginx's per-IP zone.
        """
        if cls.is_send_rate_limited(email):
            logger.warning("OTP issue refused: send limit reached for %s",
                           cls._mask_email(email))
            raise RateLimitError(
                "Too many codes have been requested for this address. "
                "Please wait a few minutes and try again.")
        return cls._post(
            "/account/otp/issue",
            {"email": email, "ip": ip_address},
            "issue",
            email,
        )

    @classmethod
    def redeem(cls, email: str, ip_address: str, otp: str) -> bool:
        """True if Open Library accepted this OTP, False if it was simply wrong.

        Anything that is *not* a wrong password — bad credentials, rate limiting,
        a timeout — raises instead of returning False. Collapsing those into
        False told the patron "Invalid OTP" when the real problem was that
        Lenny's own Open Library credentials had gone stale, which is a bug
        report nobody can act on.
        """
        try:
            payload = cls._post(
                "/account/otp/redeem",
                {"email": email, "ip": ip_address, "otp": otp},
                "redeem",
                email,
            )
        except OTPGenerationError as e:
            if e.code == "otp_mismatch":
                return False
            raise
        return "success" in payload

    @classmethod
    def is_rate_limited(cls, email: str) -> bool:
        """Returns True if the user is making too many OTP verification attempts."""
        return Cache.is_throttled(
            "otp:verify", hash_email(email), ATTEMPT_LIMIT, ATTEMPT_WINDOW_SECONDS,
            fail_closed=True,
        )

    @classmethod
    def authenticate(cls, email: str, otp: str, ip: str = None) -> Optional[str]:
        """
        Validates OTP for a window of past `OTP_VALID_MINUTES` and IP address.
        Returns a signed session cookie if authentication is successful.
        """
        if cls.verify(email, ip, otp):
            return create_session_cookie(email, ip)
        return None
