#!/usr/bin/env python3
"""
LearnUpon MCP Server

Exposes LearnUpon LMS operations as MCP tools for Claude.

Environment variables:
  LU_SUBDOMAIN            — LearnUpon subdomain (e.g. 'fivetranpartner'). Always required.

  Credentials, option 1 (recommended): OAuth 2.0 client credentials
  LU_OAUTH_CLIENT_ID      — LearnUpon OAuth client id
  LU_OAUTH_CLIENT_SECRET  — LearnUpon OAuth client secret

  Credentials, option 2 (legacy): HTTP Basic auth with an API key
  LU_API_KEY              — LearnUpon API key
  LU_API_SECRET           — LearnUpon API secret

  Precedence: if either LU_OAUTH_* variable is set, OAuth is used and both must
  be set (there is no silent fallback to the API key). Otherwise the server uses
  LU_API_KEY / LU_API_SECRET. Access tokens are cached in memory only, renewed
  shortly before they expire, and re-requested once if LearnUpon rejects one.

Install dependencies:
  uv run run_server.py       # recommended — deps declared inline in run_server.py
  # or: pip install "mcp[cli]>=2,<3" requests python-dotenv
"""

import os
import sys
import threading
import time
from typing import Any

try:
    import requests
    from requests.auth import AuthBase, HTTPBasicAuth
    from requests.cookies import extract_cookies_to_jar
except ImportError:
    print("Missing dependency: pip install requests", file=sys.stderr)
    sys.exit(1)

try:
    # mcp SDK 2.x
    from mcp.server.mcpserver import MCPServer
except ImportError:
    try:
        # mcp SDK 1.x (maintenance line). The subset of the API this server uses
        # (constructor, @tool(), run(transport="stdio")) is identical in both majors.
        # https://py.sdk.modelcontextprotocol.io/v2/migration/#fastmcp-renamed-to-mcpserver
        from mcp.server.fastmcp import FastMCP as MCPServer
    except ImportError:
        print("Missing dependency: pip install 'mcp[cli]>=2,<3'", file=sys.stderr)
        sys.exit(1)


mcp = MCPServer("learnupon")


# ---------------------------------------------------------------------------
# Auth & headers
# ---------------------------------------------------------------------------

GET_HEADERS = {"Accept": "application/json"}
POST_HEADERS = {"Content-Type": "application/json", "Accept": "application/json"}

# One pooled session for the life of the process. Every LearnUpon call reuses the
# same TCP/TLS connection instead of paying a fresh handshake per request.
_session = requests.Session()

_OAUTH_SCOPE = "full offline_access"
_OAUTH_REFRESH_MARGIN = 60  # seconds before expiry at which a new token is requested
_OAUTH_DEFAULT_EXPIRES_IN = 3600  # used when the token response omits expires_in


class LearnUponOAuth(AuthBase):
    """Bearer-token auth for LearnUpon using the OAuth 2.0 client_credentials grant.

    Tokens live in memory only and are never written to disk. The refresh token
    LearnUpon returns is ignored: when the access token is within
    _OAUTH_REFRESH_MARGIN seconds of expiry, a new one is requested with
    client_credentials. If an API call is rejected with 401, the token is
    discarded and the request is resent exactly once with a fresh token.
    """

    def __init__(self, base_url, client_id, client_secret):
        self.base_url = base_url
        # _cached_directory keys its cache on auth.username, so expose the client id here.
        self.username = client_id
        self._client_id = client_id
        self._client_secret = client_secret
        self._token = None
        self._refresh_at = 0.0  # time.monotonic() deadline after which a new token is fetched
        self._lock = threading.Lock()

    def __repr__(self):
        return f"LearnUponOAuth(base_url={self.base_url!r}, client_id={self._client_id!r})"

    def _fetch_token_locked(self):
        """Request a new access token. Caller must hold self._lock."""
        # Explicit Basic auth here, so this request never passes through the bearer auth.
        resp = _session.post(
            f"{self.base_url}/oauth/token",
            auth=HTTPBasicAuth(self._client_id, self._client_secret),
            data={"grant_type": "client_credentials", "scope": _OAUTH_SCOPE},
            headers={"Accept": "application/json"},
            timeout=30,
        )
        _raise_for_response(resp, context="OAuth token request")
        try:
            data = resp.json()
        except ValueError:
            raise RuntimeError(
                f"OAuth token request: {resp.status_code} response was not valid JSON."
            ) from None
        token = data.get("access_token") if isinstance(data, dict) else None
        if not token:
            raise RuntimeError(
                f"OAuth token request: {resp.status_code} response did not include an access_token."
            )
        try:
            expires_in = float(data.get("expires_in"))
        except (TypeError, ValueError):
            expires_in = 0.0
        if not expires_in > 0:  # missing, non-numeric, zero, negative or NaN
            expires_in = float(_OAUTH_DEFAULT_EXPIRES_IN)
        # Renew _OAUTH_REFRESH_MARGIN seconds early, but never more than halfway
        # through the token's life, so short-lived tokens are not stale on arrival.
        margin = min(_OAUTH_REFRESH_MARGIN, expires_in / 2)
        self._token = token
        self._refresh_at = time.monotonic() + expires_in - margin

    def _get_token(self, stale=None):
        """Return a valid access token, fetching one if needed.

        stale: a token that was just rejected. It is dropped only if it is still
        the cached one, so parallel callers that saw the same 401 trigger one fetch.
        """
        with self._lock:
            if stale is not None and self._token == stale:
                self._token = None
            if self._token is None or time.monotonic() >= self._refresh_at:
                self._fetch_token_locked()
            return self._token

    def __call__(self, r):
        r.headers["Authorization"] = f"Bearer {self._get_token()}"
        r.register_hook("response", self._handle_401)
        return r

    def _handle_401(self, resp, **kwargs):
        """On 401, get a fresh token and resend the request once (pattern from HTTPDigestAuth)."""
        if resp.status_code != 401 or getattr(resp.request, "_lu_oauth_retried", False):
            return resp
        sent = resp.request.headers.get("Authorization", "")
        if not sent.startswith("Bearer "):
            return resp
        new_token = self._get_token(stale=sent[len("Bearer "):])

        # Consume content and release the original connection so it can be reused.
        resp.content
        resp.close()
        prep = resp.request.copy()
        extract_cookies_to_jar(prep._cookies, resp.request, resp.raw)
        prep.prepare_cookies(prep._cookies)
        prep.headers["Authorization"] = f"Bearer {new_token}"
        prep._lu_oauth_retried = True  # a second 401 is returned as is
        _r = resp.connection.send(prep, **kwargs)
        _r.history.append(resp)
        _r.request = prep
        return _r


# One LearnUponOAuth per credential set, so the token cache survives across tool calls.
_oauth_instances = {}
_oauth_instances_lock = threading.Lock()


def _auth_mode():
    """Return 'oauth' or 'api_key' based on which credential variables are set, else None."""
    if os.environ.get("LU_OAUTH_CLIENT_ID", "").strip() or os.environ.get("LU_OAUTH_CLIENT_SECRET", "").strip():
        return "oauth"
    if os.environ.get("LU_API_KEY", "").strip() or os.environ.get("LU_API_SECRET", "").strip():
        return "api_key"
    return None


def get_conn():
    """Return (auth, base_url) from environment variables.

    OAuth (LU_OAUTH_CLIENT_ID / LU_OAUTH_CLIENT_SECRET) wins when set; otherwise
    HTTP Basic auth with LU_API_KEY / LU_API_SECRET.
    """
    subdomain = os.environ.get("LU_SUBDOMAIN", "").strip()
    client_id = os.environ.get("LU_OAUTH_CLIENT_ID", "").strip()
    client_secret = os.environ.get("LU_OAUTH_CLIENT_SECRET", "").strip()
    key = os.environ.get("LU_API_KEY", "").strip()
    secret = os.environ.get("LU_API_SECRET", "").strip()

    if not subdomain:
        raise RuntimeError(
            "Missing environment variable: LU_SUBDOMAIN. "
            "Check your .env file in the server directory."
        )
    base = f"https://{subdomain}.learnupon.com"

    if client_id or client_secret:
        missing = [k for k, v in [("LU_OAUTH_CLIENT_ID", client_id), ("LU_OAUTH_CLIENT_SECRET", client_secret)] if not v]
        if missing:
            raise RuntimeError(
                f"Missing environment variable: {', '.join(missing)}. "
                "Set both LU_OAUTH_CLIENT_ID and LU_OAUTH_CLIENT_SECRET to use OAuth "
                "(or remove both to use LU_API_KEY / LU_API_SECRET)."
            )
        cache_key = (base, client_id, client_secret)
        with _oauth_instances_lock:
            auth = _oauth_instances.get(cache_key)
            if auth is None:
                auth = LearnUponOAuth(base, client_id, client_secret)
                _oauth_instances[cache_key] = auth
        return auth, base

    if key or secret:
        missing = [k for k, v in [("LU_API_KEY", key), ("LU_API_SECRET", secret)] if not v]
        if missing:
            raise RuntimeError(
                f"Missing environment variable: {', '.join(missing)}. "
                "Set both LU_API_KEY and LU_API_SECRET to use API key auth "
                "(or set LU_OAUTH_CLIENT_ID and LU_OAUTH_CLIENT_SECRET to use OAuth, recommended)."
            )
        return HTTPBasicAuth(key, secret), base

    raise RuntimeError(
        "Missing LearnUpon credentials. Set LU_OAUTH_CLIENT_ID and LU_OAUTH_CLIENT_SECRET "
        "(recommended) or LU_API_KEY and LU_API_SECRET in your .env file in the server directory."
    )


# ---------------------------------------------------------------------------
# API helpers
# ---------------------------------------------------------------------------

def _raise_for_response(resp, context=""):
    """Raise HTTPError with full response body included in message."""
    if resp.ok:
        return
    try:
        detail = resp.json()
    except Exception:
        detail = resp.text
    prefix = f"{context}: " if context else ""
    raise requests.HTTPError(
        f"{prefix}{resp.status_code} {resp.reason} — {detail}",
        response=resp,
    )


def api_get(url, auth, params=None, retries=3):
    """GET with automatic retry on HTTP 429 (rate limit).

    Makes up to `retries` attempts. On the final attempt a 429 is no longer
    retried and surfaces as an HTTPError via _raise_for_response.
    """
    for attempt in range(retries):
        resp = _session.get(url, auth=auth, headers=GET_HEADERS, params=params, timeout=30)
        if resp.status_code == 429 and attempt < retries - 1:
            wait = int(resp.headers.get("Retry-After", 2 ** attempt))
            time.sleep(wait)
            continue
        _raise_for_response(resp)
        return resp.json()


def api_post(url, auth, payload, check=False, retries=3):
    """POST with automatic retry on HTTP 429 (rate limit).

    Only 429 responses are retried (with Retry-After/exponential backoff);
    genuine 4xx errors like duplicate-invite 422s return immediately so callers
    can classify them. If check=True, raises HTTPError on non-2xx with full body.
    """
    for attempt in range(retries):
        resp = _session.post(url, auth=auth, headers=POST_HEADERS, json=payload, timeout=30)
        if resp.status_code == 429 and attempt < retries - 1:
            wait = int(resp.headers.get("Retry-After", 2 ** attempt))
            time.sleep(wait)
            continue
        break
    if check:
        _raise_for_response(resp)
    return resp


def _paginate(base, auth, endpoint, list_key, params=None, page_size=500, max_429_retries=5):
    """Fetch all pages from a paginated LearnUpon endpoint.

    list_key may be a string or a list of strings to try in order —
    LearnUpon uses both snake_case and PascalCase keys depending on the endpoint.
    max_429_retries caps how many consecutive rate-limit retries are allowed per page
    before raising, preventing an infinite loop on sustained throttling.
    """
    results = []
    page = 1
    base_params = dict(params or {})
    while True:
        paged_params = {**base_params, "page": page, "per_page": page_size}
        retries_left = max_429_retries
        while True:
            resp = _session.get(
                f"{base}{endpoint}", auth=auth, headers=GET_HEADERS, params=paged_params, timeout=30
            )
            if resp.status_code == 429 and retries_left > 0:
                wait = int(resp.headers.get("Retry-After", 2))
                time.sleep(wait)
                retries_left -= 1
                continue
            break
        _raise_for_response(resp)
        data = resp.json()
        if isinstance(data, list):
            items = data
        elif isinstance(list_key, list):
            items = next((data[k] for k in list_key if k in data), [])
        else:
            items = data.get(list_key, [])
        results.extend(items)
        # Defensive floor: stop when a page yields nothing, regardless of the
        # header, to prevent an infinite loop if LU-Has-Next-Page is stuck "true".
        if not items:
            break
        has_next = resp.headers.get("LU-Has-Next-Page", "false").lower() == "true"
        if not has_next:
            break
        page += 1
    return results


# The group and course directories are small, change rarely, and are re-fetched
# by almost every tool call (name resolution, "available_*" hints). Cache them
# briefly so a burst of related calls pays for each directory once.
_DIRECTORY_CACHE_TTL = 60.0  # seconds
_directory_cache = {}
_directory_cache_lock = threading.Lock()


def _cached_directory(base, auth, endpoint, list_key, fresh=False):
    """Return the full listing for a directory endpoint, served from a short TTL cache.

    fresh=True bypasses the cache (used by lu_lms_status, whose job is to prove
    connectivity, and after writes that change the directory).
    """
    key = (base, getattr(auth, "username", ""), endpoint)
    now = time.monotonic()
    if not fresh:
        with _directory_cache_lock:
            hit = _directory_cache.get(key)
        if hit is not None and now - hit[0] < _DIRECTORY_CACHE_TTL:
            return list(hit[1])
    items = _paginate(base, auth, endpoint, list_key)
    with _directory_cache_lock:
        _directory_cache[key] = (time.monotonic(), list(items))
    return list(items)


def _invalidate_directory_cache(endpoint=None):
    """Drop cached directory listings (all of them, or just one endpoint)."""
    with _directory_cache_lock:
        if endpoint is None:
            _directory_cache.clear()
        else:
            for key in [k for k in _directory_cache if k[2] == endpoint]:
                del _directory_cache[key]


def _get_all_groups(base, auth, fresh=False):
    return _cached_directory(base, auth, "/api/v1/groups", "groups", fresh=fresh)


def _get_all_courses(base, auth, fresh=False):
    return _cached_directory(base, auth, "/api/v1/courses", "courses", fresh=fresh)


def _find_group_by_name(groups, name):
    for g in groups:
        if g.get("title", "").lower() == name.lower():
            return g
    return None


def _resolve_group(base, auth, group_name="", group_id=0):
    """Resolve a group by id or name.

    Returns (group_id, resolved_title, error_dict). Exactly one of group_id /
    error_dict is meaningful: on failure group_id is 0 and error_dict describes why.
    """
    if group_id:
        return group_id, (group_name or str(group_id)), None
    if not group_name:
        return 0, "", {"error": "Provide either group_name or group_id."}
    groups = _get_all_groups(base, auth)
    group = _find_group_by_name(groups, group_name)
    if group is None:
        return 0, "", {
            "error": f"Group not found: {group_name!r}",
            "available_groups": sorted(g.get("title", "") for g in groups),
            "suggestion": "Use an exact group name from available_groups.",
        }
    return group["id"], group.get("title", group_name), None


def _get_group_members(base, auth, group_id):
    """Fetch a group's real member roster.

    /api/v1/group_memberships is the only endpoint that actually honours
    group_id. Both /api/v1/enrollments/search and /api/v1/users accept a
    group_id parameter and silently ignore it, returning platform-wide results.
    Group *invites* are a different population: members added directly never
    appear there, so invites cannot be used as the membership roster.
    """
    return _paginate(
        base, auth, "/api/v1/group_memberships", "user", params={"group_id": group_id}
    )


_ENROLLMENT_STATUSES = (
    "not_started",
    "in_progress",
    "completed",
    "passed",
    "failed",
    "pending_review",
)


def _tally_statuses(enrollments):
    """Count enrollment records by status, bucketing anything unexpected."""
    counts = {s: 0 for s in _ENROLLMENT_STATUSES}
    for e in enrollments:
        status = (e.get("status") or "").lower()
        if status in counts:
            counts[status] += 1
        else:
            counts.setdefault("other", 0)
            counts["other"] += 1
    return counts


def _find_course_by_name(courses, name):
    for c in courses:
        if c.get("name", "").lower() == name.lower():
            return c
    return None


def _course_version_key(course):
    """Sortable key for choosing the 'latest' course when names collide.

    LearnUpon 'version' may be numeric, a version string, or absent. Return a
    (numeric_version, id) tuple so higher versions win and, when versions are
    missing/equal, the highest id (most recently created) is preferred.
    """
    raw = course.get("version")
    numeric = 0.0
    if isinstance(raw, (int, float)):
        numeric = float(raw)
    elif isinstance(raw, str):
        cleaned = raw.strip().lstrip("vV")
        try:
            numeric = float(cleaned)
        except ValueError:
            numeric = 0.0
    return (numeric, course.get("id", 0))


def _find_user_by_email(base, auth, email):
    """
    Look up a user by email. Returns the user dict or None if not found.
    Raises requests.HTTPError for unexpected API errors (auth failure, 5xx, etc.).
    """
    try:
        data = api_get(f"{base}/api/v1/users/search", auth, params={"email": email})
        users = data if isinstance(data, list) else data.get("user", [])
        for u in users:
            if u.get("email", "").lower() == email.lower():
                return u
        return None
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            return None
        raise  # Re-raise auth failures, 5xx errors, etc.


def _user_summary(user):
    """Compact user projection shared by lu_search_users and similar tools."""
    return {
        "id": user.get("id"),
        "email": user.get("email"),
        "first_name": user.get("first_name", ""),
        "last_name": user.get("last_name", ""),
        "enabled": user.get("enabled"),
    }


# Above this batch size, one paginated directory pass beats N targeted lookups.
# At or below it, per-email lookups avoid paging the entire (potentially large)
# user directory just to resolve a handful of addresses.
_USER_CACHE_BULK_THRESHOLD = 25


def _build_user_cache(base, auth, emails):
    """
    Build a {email_lower: user_dict} map for the given emails. Users with pending
    invites (not yet accepted) will be absent.

    Strategy scales with batch size: small batches use targeted per-email lookups
    (cheaper than paging the whole directory); large batches do a single paginated
    pass. The bulk path falls back to per-email lookups if it fails, so callers
    still see auth/5xx errors surfaced by the per-email lookups.
    """
    cache = {}
    if len(emails) <= _USER_CACHE_BULK_THRESHOLD:
        for email in emails:
            user = _find_user_by_email(base, auth, email)
            if user:
                cache[email.lower()] = user
        return cache
    try:
        all_users = _paginate(base, auth, "/api/v1/users", "user")
        for u in all_users:
            email_key = u.get("email", "").lower()
            if email_key:
                cache[email_key] = u
    except requests.HTTPError:
        # Bulk fetch failed (likely auth or 5xx) — fall back to per-email lookups.
        # Per-email lookups will surface the same error if it's systemic.
        for email in emails:
            user = _find_user_by_email(base, auth, email)
            if user:
                cache[email.lower()] = user
    return cache


def _split_full_name(full_name):
    """
    Split a full name into (first_name, last_name) for LearnUpon.

    Rules:
    - 1 word  → first=word, last=""
    - 2 words → first=word1, last=word2  (e.g. "Ranjeet Mekap" → "Ranjeet", "Mekap")
    - 3+ words → first=first_two_words, last=remaining
                 (e.g. "Arun Kumar Mehta" → "Arun Kumar", "Mehta")
                 This handles Indian names where a given name + patronymic initial
                 function together as the first name.
    """
    parts = full_name.strip().split()
    if len(parts) >= 3:
        return " ".join(parts[:2]), " ".join(parts[2:])
    elif len(parts) == 2:
        return parts[0], parts[1]
    elif len(parts) == 1:
        return parts[0], ""
    return "", ""


# ---------------------------------------------------------------------------
# MCP Tools — Health Check
# ---------------------------------------------------------------------------

@mcp.tool()
def lu_lms_status() -> dict[str, Any]:
    """
    Verify connectivity to LearnUpon and return a high-level LMS snapshot.
    Reports total groups, total courses, total enrolled learners, and overall pass rate.
    Use this to confirm the MCP server is configured before running other tools.
    """
    try:
        auth, base = get_conn()
        groups = _get_all_groups(base, auth, fresh=True)
        courses = _get_all_courses(base, auth, fresh=True)

        total_enrolled = sum(c.get("num_enrolled", 0) for c in courses)
        total_passed = sum(c.get("num_passed", 0) for c in courses)
        pass_rate = round(total_passed / total_enrolled * 100, 1) if total_enrolled else 0

        return {
            "status": "connected",
            "auth_mode": "oauth" if isinstance(auth, LearnUponOAuth) else "api_key",
            "subdomain": os.environ.get("LU_SUBDOMAIN", ""),
            "total_groups": len(groups),
            "total_courses": len(courses),
            "total_enrolled_learners": total_enrolled,
            "overall_pass_rate_pct": pass_rate,
            "suggestion": "Use lu_list_groups or lu_list_courses to explore details.",
        }
    except RuntimeError as e:
        result = {"status": "misconfigured", "error": str(e)}
        mode = _auth_mode()
        if mode:
            result["auth_mode"] = mode
        result["suggestion"] = (
            "Check that LU_SUBDOMAIN is set in your .env file, plus either "
            "LU_OAUTH_CLIENT_ID and LU_OAUTH_CLIENT_SECRET (recommended) or "
            "LU_API_KEY and LU_API_SECRET."
        )
        return result
    except Exception as e:
        result = {"status": "error", "error": str(e)}
        mode = _auth_mode()
        if mode:
            result["auth_mode"] = mode
        result["suggestion"] = (
            "Verify your credentials (LU_OAUTH_CLIENT_ID / LU_OAUTH_CLIENT_SECRET, or "
            "LU_API_KEY / LU_API_SECRET) and network access to LearnUpon."
        )
        return result


# ---------------------------------------------------------------------------
# MCP Tools — Discovery
# ---------------------------------------------------------------------------

@mcp.tool()
def lu_list_groups() -> dict[str, Any]:
    """
    List all groups in the LearnUpon LMS.
    Returns each group's id, title, and member count.
    """
    try:
        auth, base = get_conn()
        groups = _get_all_groups(base, auth)
        summary = [
            {
                "id": g["id"],
                "title": g.get("title", ""),
                "members": g.get("number_of_members", 0),
            }
            for g in groups
        ]
        return {
            "groups": summary,
            "total": len(summary),
            "suggestion": "Pass a group title to lu_course_progress to see per-user enrollment detail.",
        }
    except Exception as e:
        return {"error": str(e), "suggestion": "Run lu_lms_status to verify connectivity."}


@mcp.tool()
def lu_list_courses() -> dict[str, Any]:
    """
    List all courses in the LearnUpon LMS.
    Returns each course's id, name, version, enrollment count, and pass/completion stats.
    """
    try:
        auth, base = get_conn()
        courses = _get_all_courses(base, auth)
        summary = [
            {
                "id": c["id"],
                "name": c.get("name", ""),
                "version": c.get("version"),
                "enrolled": c.get("num_enrolled", 0),
                "passed": c.get("num_passed", 0),
                "completed": c.get("num_completed", 0),
                "in_progress": c.get("num_in_progress", 0),
                "not_started": c.get("num_not_started", 0),
                "failed": c.get("num_failed", 0),
                "pending_review": c.get("num_pending_review", 0),
            }
            for c in courses
        ]
        return {
            "courses": summary,
            "total": len(summary),
            "suggestion": "Use the exact course name in lu_provision_users or lu_course_progress.",
        }
    except Exception as e:
        return {"error": str(e), "suggestion": "Run lu_lms_status to verify connectivity."}


# ---------------------------------------------------------------------------
# MCP Tools — User Lookup
# ---------------------------------------------------------------------------

@mcp.tool()
def lu_lookup_user(email: str) -> dict[str, Any]:
    """
    Look up a LearnUpon user by email address.
    Returns their profile including id, name, enrollment count, sign-in history, and account status.
    Users with pending (unaccepted) invitations may not appear.

    Args:
        email: The user's email address.
    """
    try:
        auth, base = get_conn()
        user = _find_user_by_email(base, auth, email)
        if user is None:
            return {
                "found": False,
                "email": email,
                "message": "User not found — they may have a pending invitation they haven't accepted yet.",
                "suggestion": "Use lu_get_group_invites to check pending invites and retrieve the accept_url.",
            }
        return {
            "found": True,
            "id": user.get("id"),
            "email": user.get("email"),
            "first_name": user.get("first_name", ""),
            "last_name": user.get("last_name", ""),
            "enabled": user.get("enabled"),
            "user_type": user.get("user_type"),
            "sign_in_count": user.get("sign_in_count", 0),
            "number_of_enrollments": user.get("number_of_enrollments", 0),
            "last_sign_in_at": user.get("last_sign_in_at"),
            "created_at": user.get("created_at"),
        }
    except Exception as e:
        return {"error": str(e), "suggestion": "Run lu_lms_status to verify connectivity."}


@mcp.tool()
def lu_search_users(query: str) -> dict[str, Any]:
    """
    Search LearnUpon users by exact email or partial name (case-insensitive).

    A query containing '@' is treated as an exact email lookup (same as lu_lookup_user).
    Otherwise, all users are paginated once and matched by substring against their full name.
    On a large portal this pages the whole user directory, same cost as lu_provision_users'
    bulk user-cache path for large batches.

    Args:
        query: An email address (exact match) or a name fragment.
    """
    try:
        auth, base = get_conn()
        if "@" in query:
            user = _find_user_by_email(base, auth, query)
            if user is None:
                return {
                    "total": 0,
                    "users": [],
                    "suggestion": "No exact match on that email. Try a name fragment instead.",
                }
            return {"total": 1, "users": [_user_summary(user)]}

        all_users = _paginate(base, auth, "/api/v1/users", "user")
        q = query.lower()
        matches = [
            _user_summary(u)
            for u in all_users
            if q in f"{u.get('first_name', '')} {u.get('last_name', '')}".lower()
        ]
        return {
            "total": len(matches),
            "users": matches,
            "suggestion": (
                "Use the exact email with lu_lookup_user or lu_enrollment_status for full detail."
                if matches else "No name match found — check spelling or try lu_lookup_user with an exact email."
            ),
        }
    except Exception as e:
        return {"error": str(e), "suggestion": "Run lu_lms_status to verify connectivity."}


@mcp.tool()
def lu_search_users_by_domain(domain: str) -> dict[str, Any]:
    """
    Find every LearnUpon user whose email address is on a given domain.

    Useful for checking whether anyone from a partner or customer org (e.g. a company
    you don't yet have a group for) is already provisioned in the LMS, regardless of
    which group they're in or whether they're in a group at all.

    Pages the full user directory once — same cost as lu_search_users' name-search path.
    Matches case-insensitively against the part of the email after '@'; users with
    pending (unaccepted) invitations won't appear (they aren't real LearnUpon users yet —
    check lu_get_group_invites for those).

    Args:
        domain: Email domain to match, e.g. 'qrious.co.nz' (a leading '@' is accepted too).
    """
    try:
        auth, base = get_conn()
        target = domain.strip().lower().lstrip("@")
        if not target:
            return {"error": "domain must not be empty."}

        all_users = _paginate(base, auth, "/api/v1/users", "user")
        matches = [
            _user_summary(u)
            for u in all_users
            if u.get("email", "").lower().rsplit("@", 1)[-1] == target
        ]
        return {
            "domain": target,
            "total": len(matches),
            "users": matches,
            "suggestion": (
                "Use lu_enrollment_status or lu_lookup_user with an exact email for full detail."
                if matches else
                "No users found on this domain. They may not be provisioned yet, or may "
                "only exist as pending invites — check lu_get_group_invites for the relevant group."
            ),
        }
    except Exception as e:
        return {"error": str(e), "suggestion": "Run lu_lms_status to verify connectivity."}


# ---------------------------------------------------------------------------
# MCP Tools — Enrollment & Cert Status
# ---------------------------------------------------------------------------

@mcp.tool()
def lu_enrollment_status(email: str, course_name: str = "", status_filter: str = "") -> dict[str, Any]:
    """
    Check a user's enrollment and completion status across all courses, or a specific course.
    Shows percentage complete, pass/fail status, completion date, and cert expiry.

    Args:
        email: The user's email address.
        course_name: Optional — filter results to a specific course (case-insensitive partial match).
                     Leave empty to return all enrollments.
        status_filter: Optional — filter by enrollment status. Accepts: 'passed', 'failed',
                       'in_progress', 'not_started', 'completed'. Leave empty to return all.
    """
    try:
        auth, base = get_conn()
        user = _find_user_by_email(base, auth, email)
        if user is None:
            return {
                "error": f"User not found: {email}",
                "note": "Users with pending invitations won't appear until they accept.",
                "suggestion": "Use lu_get_group_invites to check pending invites and share accept_url links.",
            }

        user_id = user["id"]

        enrollments = _paginate(
            base, auth,
            "/api/v1/enrollments/search",
            "enrollments",
            params={"user_id": user_id},
        )

        if course_name:
            enrollments = [
                e for e in enrollments
                if course_name.lower() in (e.get("course_name") or "").lower()
            ]

        if status_filter:
            enrollments = [
                e for e in enrollments
                if (e.get("status") or "").lower() == status_filter.lower()
            ]

        result = [
            {
                "course_name": e.get("course_name", ""),
                "status": e.get("status", ""),
                "percentage_complete": e.get("percentage_complete"),
                "score": e.get("percentage"),
                "passed": e.get("status") == "passed",
                "enrolled_at": e.get("date_enrolled"),
                "completed_at": e.get("date_completed"),
                "cert_expires_at": e.get("cert_expires_at"),
            }
            for e in enrollments
        ]

        return {
            "user": f"{user.get('first_name', '')} {user.get('last_name', '')}".strip(),
            "email": email,
            "total_enrollments": len(result),
            "enrollments": result,
        }
    except Exception as e:
        return {"error": str(e), "suggestion": "Run lu_lms_status to verify connectivity."}


@mcp.tool()
def lu_course_progress(course_name: str, group_name: str = "", group_id: int = 0) -> dict[str, Any]:
    """
    Get aggregate completion and pass-rate stats for a course.
    Optionally scope to a specific group to see per-user details for that group's members only.

    Top-level fields (total_enrolled, passed, failed, ...) are always PLATFORM-WIDE.
    When a group is supplied, group-scoped numbers appear separately under
    group_scoped_stats and must never be read as platform totals.

    Args:
        course_name: The course name (case-insensitive, exact match preferred).
        group_name: Optional — scope per-user detail to this group. Provide this OR group_id.
        group_id: Optional — numeric group ID. Provide this OR group_name.
    """
    try:
        auth, base = get_conn()
        courses = _get_all_courses(base, auth)
        course = _find_course_by_name(courses, course_name)
        if course is None:
            available = sorted(c["name"] for c in courses)
            return {
                "error": f"Course not found: {course_name!r}",
                "available_courses": available,
                "suggestion": "Use an exact course name from available_courses.",
            }

        stats = {
            "course_name": course.get("name"),
            "course_id": course.get("id"),
            "version": course.get("version"),
            "scope_note": "Top-level counts are platform-wide, not group-scoped.",
            "total_enrolled": course.get("num_enrolled", 0),
            "not_started": course.get("num_not_started", 0),
            "in_progress": course.get("num_in_progress", 0),
            "completed": course.get("num_completed", 0),
            "passed": course.get("num_passed", 0),
            "failed": course.get("num_failed", 0),
            "pending_review": course.get("num_pending_review", 0),
        }

        if group_name or group_id:
            resolved_id, resolved_name, err = _resolve_group(base, auth, group_name, group_id)
            if err:
                stats["group_error"] = err["error"]
                if "available_groups" in err:
                    stats["available_groups"] = err["available_groups"]
                stats["suggestion"] = err.get("suggestion", "Provide a valid group_name or group_id.")
            else:
                try:
                    stats.update(
                        _group_scoped_progress(base, auth, course["id"], resolved_id, resolved_name)
                    )
                except Exception as ex:
                    stats["group_error"] = f"Could not fetch group-level detail: {ex}"

        if "suggestion" not in stats:
            stats["suggestion"] = "Pass group_name to see per-user enrollment detail within a group."
        return stats
    except Exception as e:
        return {"error": str(e), "suggestion": "Run lu_lms_status to verify connectivity."}


def _group_scoped_progress(base, auth, course_id, group_id, group_name):
    """Build the group-scoped half of lu_course_progress.

    The course enrollment list must be filtered client-side: /api/v1/enrollments/search
    accepts group_id but ignores it, so the API returns every enrollment on the course
    regardless. Membership comes from _get_group_members, and the two are intersected
    on user_id.
    """
    members = _get_group_members(base, auth, group_id)
    member_ids = {u["id"] for u in members if u.get("id") is not None}

    all_enrollments = _paginate(
        base, auth,
        "/api/v1/enrollments/search",
        "enrollments",
        params={"course_id": course_id},
    )

    # Drop withdrawn enrollments and any record repeated across page boundaries.
    seen_ids = set()
    scoped = []
    for e in all_enrollments:
        if e.get("unenrolled"):
            continue
        if e.get("user_id") not in member_ids:
            continue
        enrollment_id = e.get("id")
        if enrollment_id is not None:
            if enrollment_id in seen_ids:
                continue
            seen_ids.add(enrollment_id)
        scoped.append(e)

    enrolled_member_ids = {e.get("user_id") for e in scoped}
    per_user_counts = {}
    for e in scoped:
        per_user_counts[e.get("user_id")] = per_user_counts.get(e.get("user_id"), 0) + 1

    result = {
        "group_name": group_name,
        "group_id": group_id,
        "group_total_members": len(members),
        "group_members_enrolled": len(enrolled_member_ids),
        "group_enrollment_records": len(scoped),
        "group_scoped_stats": _tally_statuses(scoped),
        "group_enrollments": [
            {
                "name": f"{e.get('first_name', '')} {e.get('last_name', '')}".strip(),
                "email": e.get("email", ""),
                "status": e.get("status", ""),
                "percentage_complete": e.get("percentage_complete"),
                "passed": e.get("status") == "passed",
                "completed_at": e.get("date_completed"),
                "cert_expires_at": e.get("cert_expires_at"),
                "enrollment_id": e.get("id"),
                "enrolled_at": e.get("date_enrolled"),
            }
            for e in scoped
        ],
    }

    repeats = sorted(uid for uid, n in per_user_counts.items() if n > 1)
    if repeats:
        emails = {}
        for e in scoped:
            if e.get("user_id") in per_user_counts and per_user_counts[e["user_id"]] > 1:
                emails.setdefault(e["user_id"], e.get("email", ""))
        result["members_with_multiple_enrollments"] = [
            {"user_id": uid, "email": emails.get(uid, ""), "enrollment_records": per_user_counts[uid]}
            for uid in repeats
        ]
        result["duplicate_note"] = (
            "These learners hold more than one enrollment record on this course "
            "(re-enrollment or recertification). They are counted once in "
            "group_members_enrolled and once per record in group_scoped_stats."
        )

    return result


# ---------------------------------------------------------------------------
# MCP Tools — Group Invites
# ---------------------------------------------------------------------------

@mcp.tool()
def lu_get_group_invites(group_name: str = "", group_id: int = 0) -> dict[str, Any]:
    """
    Get pending group invites for a group, including the per-user accept_url.

    Use this when users report not receiving their invitation email — share each user's
    accept_url so they can sign up directly without relying on email delivery.
    Returns one record per invitee with name, email, status, and accept_url.

    This is an invite log, NOT the group's member roster: members added directly
    never appear here, so the invite list can be far smaller than actual membership.
    Use lu_course_progress with a group for membership-scoped numbers.

    Args:
        group_name: Name of the group (case-insensitive). Provide this OR group_id.
        group_id: Numeric group ID. Provide this OR group_name.
    """
    try:
        auth, base = get_conn()

        group_id, resolved_name, err = _resolve_group(base, auth, group_name, group_id)
        if err:
            return err

        # Paginate through all invites for this group
        # API response key is "group_invite" (singular)
        invites = _paginate(
            base, auth,
            "/api/v1/group_invites",
            "group_invite",
            params={"group_id": group_id},
        )

        records = []
        for inv in invites:
            email = inv.get("invite_email_address", "")
            first = inv.get("first_name") or ""
            last = inv.get("last_name") or ""
            name = f"{first} {last}".strip() or email  # fall back to email when LU returns null names
            raw_url = inv.get("accept_url", "")
            full_url = f"{base}{raw_url}" if raw_url.startswith("/") else raw_url
            records.append({
                "name": name,
                "email": email,
                "status": inv.get("invite_status", ""),
                "accept_url": full_url,
                "created_at": inv.get("created_at", ""),
                "accepted_at": inv.get("accepted_at"),
            })

        pending = [r for r in records if r["status"] == "sent"]
        accepted = [r for r in records if r["status"] == "accepted"]

        return {
            "group_name": resolved_name,
            "group_id": group_id,
            "total_invites": len(records),
            "pending": len(pending),
            "accepted": len(accepted),
            "invites": records,
            "suggestion": (
                "Share each user's accept_url so they can register "
                "without relying on invite email delivery."
            ) if pending else "All invites have been accepted.",
        }

    except Exception as e:
        return {"error": str(e), "suggestion": "Run lu_lms_status to verify connectivity."}


# ---------------------------------------------------------------------------
# MCP Tools — Direct Group Membership
# ---------------------------------------------------------------------------

@mcp.tool()
def lu_add_group_membership(email: str, group_name: str = "", group_id: int = 0, dry_run: bool = False) -> dict[str, Any]:
    """
    Add an EXISTING LearnUpon user (already registered, not pending) directly to a group —
    no new invite email is sent. Use lu_provision_users instead for someone who isn't a
    LearnUpon user yet and needs an invite.

    Args:
        email: Existing user's email address.
        group_name: Group to add them to. Provide this OR group_id.
        group_id: Numeric group ID. Provide this OR group_name.
        dry_run: If true, previews without making the change.
    """
    try:
        auth, base = get_conn()
        user = _find_user_by_email(base, auth, email)
        if user is None:
            return {
                "error": f"User not found: {email}",
                "suggestion": "Use lu_provision_users to invite a brand-new user instead.",
            }

        resolved_id, resolved_name, err = _resolve_group(base, auth, group_name, group_id)
        if err:
            return err

        if dry_run:
            return {
                "status": "dry_run",
                "message": f"Would add {email} to group {resolved_name!r}",
            }

        resp = api_post(
            f"{base}/api/v1/group_memberships", auth,
            {"GroupMembership": {"user_id": user["id"], "group_id": resolved_id}},
        )
        if resp.status_code in (200, 201):
            return {
                "status": "added", "email": email, "group": resolved_name, "group_id": resolved_id,
            }
        body = resp.json() if resp.content else {}
        if resp.status_code in (409, 422):
            msg = str(body.get("message") or body.get("error") or body)
            if "already" in msg.lower():
                return {"status": "already_in_group", "email": email, "group": resolved_name}
        return {"status": "error", "message": f"HTTP {resp.status_code}: {body}"}
    except Exception as e:
        return {"error": str(e), "suggestion": "Run lu_lms_status to verify connectivity."}


# ---------------------------------------------------------------------------
# MCP Tools — Provisioning
# ---------------------------------------------------------------------------

@mcp.tool()
def lu_provision_users(
    users: list,
    group_name: str,
    courses: list = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """
    Bulk-provision users: invite them to a group (creating it if needed) and enroll in courses.
    Users with pending invitations are invited and marked for enrollment — re-run after they
    accept to complete enrollment.

    Args:
        users: List of user dicts. Each needs 'email' plus one of:
               - 'first_name' and 'last_name' (preferred)
               - 'full_name' (split: first two words = first name, rest = last name)
               - 'name' (alias for full_name)
               Example: [{"full_name": "Arun Kumar Mehta", "email": "arun@infosys.com"}]

        group_name: Name of the group to add users to. Created automatically if it doesn't exist.

        courses: List of course names to enroll users in.
                 Example: ["Fivetran Technical Foundations Accreditation"]
                 Leave as [] or omit to only invite without enrolling.

        dry_run: If true, validates inputs and previews all actions without making API changes.
    """
    if courses is None:
        courses = []

    try:
        auth, base = get_conn()
    except Exception as e:
        return {"error": str(e)}

    # Normalize user records
    normalized_users = []
    for u in (users or []):
        email = u.get("email", "").strip()
        if not email:
            continue
        if "first_name" in u or "last_name" in u:
            first_name = u.get("first_name", "").strip()
            last_name = u.get("last_name", "").strip()
        elif "full_name" in u:
            first_name, last_name = _split_full_name(u["full_name"])
        elif "name" in u:
            first_name, last_name = _split_full_name(u["name"])
        else:
            first_name = email.split("@")[0]
            last_name = ""
        normalized_users.append({"first_name": first_name, "last_name": last_name, "email": email})

    if not normalized_users:
        return {"error": "No valid users found (check that each entry has an 'email' field)"}

    try:
        # Resolve group
        all_groups = _get_all_groups(base, auth)
        existing_group = _find_group_by_name(all_groups, group_name)
        if existing_group:
            group_id = existing_group["id"]
            group_created = False
        elif dry_run:
            group_id = -1
            group_created = True
        else:
            resp = api_post(
                f"{base}/api/v1/groups", auth,
                {"Group": {"title": group_name}},
                check=True,
            )
            g = resp.json()
            group = g.get("group") or g.get("Group") or g
            group_id = group["id"]
            group_created = True
            _invalidate_directory_cache("/api/v1/groups")

        # Resolve courses. Course names can repeat across versions, so group by
        # name and prefer the highest version rather than letting an arbitrary
        # entry win. Names that appear more than once are surfaced as ambiguous.
        all_courses = _get_all_courses(base, auth)
        course_map = {}
        course_name_counts = {}
        for c in all_courses:
            key = c["name"].lower()
            course_name_counts[key] = course_name_counts.get(key, 0) + 1
            current = course_map.get(key)
            if current is None or _course_version_key(c) > _course_version_key(current):
                course_map[key] = c

        resolved_courses = {}
        unresolved_courses = []
        ambiguous_courses = []
        for name in courses:
            match = course_map.get(name.lower())
            if match:
                resolved_courses[name] = match["id"]
                if course_name_counts.get(name.lower(), 0) > 1:
                    ambiguous_courses.append({
                        "name": name,
                        "versions_found": course_name_counts[name.lower()],
                        "enrolling_version": match.get("version"),
                        "course_id": match["id"],
                    })
            else:
                unresolved_courses.append(name)

        results = {
            "dry_run": dry_run,
            "group": group_name,
            "group_created": group_created,
            "courses": courses,
            "unresolved_courses": unresolved_courses,
            "summary": {
                "total": len(normalized_users),
                "invited": 0,
                "already_in_group": 0,
                "enrolled": 0,
                "already_enrolled": 0,
                "pending_invite": 0,
                "errors": 0,
            },
            "users": [],
        }

        if ambiguous_courses:
            results["ambiguous_courses"] = ambiguous_courses

        if unresolved_courses:
            results["available_courses"] = sorted(c["name"] for c in all_courses)

        # Pre-fetch user cache to avoid per-user API lookups in the enrollment loop
        if not dry_run and resolved_courses:
            emails = [u["email"] for u in normalized_users]
            user_cache = _build_user_cache(base, auth, emails)
        else:
            user_cache = {}

        for i, user in enumerate(normalized_users):
            email = user["email"]
            first_name = user["first_name"]
            last_name = user["last_name"]
            user_result = {
                "name": f"{first_name} {last_name}".strip(),
                "email": email,
                "invite": None,
                "enrollments": [],
            }

            # --- Invite to group ---
            if dry_run:
                invite_result = {"status": "dry_run", "message": "Would invite to group"}
            else:
                payload = {
                    "GroupInvite": {
                        "email_addresses": email,
                        "first_name": first_name,
                        "last_name": last_name,
                        "group_id": group_id,
                        "group_membership_type_id": 1,
                    }
                }
                resp = api_post(f"{base}/api/v1/group_invites", auth, payload)
                if resp.status_code in (200, 201):
                    body = resp.json() if resp.content else {}
                    # Extract accept_url from response — present at creation time only
                    raw = body.get("GroupInvite") or body.get("group_invite") or body
                    accept_url = raw.get("accept_url", "") if isinstance(raw, dict) else ""
                    invite_result = {
                        "status": "invited",
                        "message": "Invited to group",
                        "accept_url": accept_url,
                    }
                elif resp.status_code in (400, 409, 422):
                    body = resp.json() if resp.content else {}
                    msg = str(body.get("message") or body.get("error") or body)
                    lowered = msg.lower()
                    if (
                        resp.status_code == 409
                        or "duplicate invite" in lowered
                        or "already been invited" in lowered
                        or "already a member" in lowered
                    ):
                        invite_result = {"status": "already_in_group", "message": "Already in group"}
                    else:
                        invite_result = {"status": "error", "message": f"HTTP {resp.status_code}: {body}"}
                else:
                    body = resp.json() if resp.content else {}
                    invite_result = {"status": "error", "message": f"HTTP {resp.status_code}: {body}"}

            user_result["invite"] = invite_result
            if invite_result["status"] == "invited":
                results["summary"]["invited"] += 1
            elif invite_result["status"] == "already_in_group":
                results["summary"]["already_in_group"] += 1
            elif invite_result["status"] == "error":
                results["summary"]["errors"] += 1

            # --- Enroll in courses (use pre-fetched cache — no per-user API calls here) ---
            lu_user = user_cache.get(email.lower()) if not dry_run else None
            for course_name_key, course_id in resolved_courses.items():
                if dry_run:
                    enroll_result = {"status": "dry_run", "course": course_name_key, "message": "Would enroll"}
                elif lu_user is None:
                    enroll_result = {
                        "status": "pending_invite",
                        "course": course_name_key,
                        "message": "Re-run after user accepts their invitation",
                    }
                else:
                    # LearnUpon identifies the learner by email or username, not user_id.
                    # Sending user_id is rejected with 400 "failed to find the enrollment
                    # specified", for API key and OAuth alike.
                    enroll_resp = api_post(
                        f"{base}/api/v1/enrollments",
                        auth,
                        {"Enrollment": {"email": lu_user.get("email") or email, "course_id": course_id}},
                    )
                    if enroll_resp.status_code in (200, 201):
                        enroll_result = {"status": "enrolled", "course": course_name_key, "message": "Enrolled"}
                    elif enroll_resp.status_code in (409, 422):
                        body = enroll_resp.json() if enroll_resp.content else {}
                        enroll_result = {
                            "status": "already_enrolled",
                            "course": course_name_key,
                            "message": body.get("message", "Already enrolled"),
                        }
                    else:
                        body = enroll_resp.json() if enroll_resp.content else {}
                        enroll_result = {
                            "status": "error",
                            "course": course_name_key,
                            "message": f"HTTP {enroll_resp.status_code}: {body}",
                        }

                user_result["enrollments"].append(enroll_result)
                status = enroll_result["status"]
                if status == "enrolled":
                    results["summary"]["enrolled"] += 1
                elif status == "already_enrolled":
                    results["summary"]["already_enrolled"] += 1
                elif status == "pending_invite":
                    results["summary"]["pending_invite"] += 1
                elif status == "error":
                    results["summary"]["errors"] += 1

            results["users"].append(user_result)

            if not dry_run and i < len(normalized_users) - 1:
                time.sleep(0.3)

        if results["summary"]["pending_invite"] > 0:
            results["suggestion"] = (
                f"{results['summary']['pending_invite']} user(s) have pending invites. "
                "Use lu_get_group_invites to retrieve their accept_url links, "
                "or re-run lu_provision_users after they accept to complete enrollment."
            )

        return results

    except Exception as e:
        return {"error": str(e)}


# ---------------------------------------------------------------------------

if __name__ == "__main__":
    # When run directly, default to stdio (Claude Desktop standard).
    # Use run_server.py as the entry point — it handles .env loading.
    mcp.run(transport="stdio")
