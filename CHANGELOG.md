# Changelog

All notable changes to the LearnUpon MCP Server are documented here.

---

## [2.9.1] — 2026-12-10

### Fixed

- **Enrollment in `lu_provision_users` always failed for registered users** with
  `400 failed to find the enrollment specified`. The request named the learner by
  `user_id`, but LearnUpon's enrollment API identifies the learner by `email` or `username`.
  The request now sends the user's email. This affected API key and OAuth equally; it was not
  caused by the 2.9.0 auth change.

### Added

- **`test_provision.py`** — offline tests that check the provisioning request payloads,
  including that enrollment sends `email` and never `user_id`.

### Verified

- Write access on the `fivetranpartneracademy` portal on 2026-12-10, with two test users, one
  per auth path. OAuth and the API key gave identical results: creating a group, sending group
  invites, creating an enrollment (with this fix) and deleting an enrollment all returned 200.
  With the old `user_id` payload, enrollment returned 400 on both paths. The test enrollments
  were deleted afterwards.

---

## [2.9.0] — 2026-12-09

### Added

- **OAuth 2.0 client-credentials authentication.** Set `LU_OAUTH_CLIENT_ID` and
  `LU_OAUTH_CLIENT_SECRET` (from an OAuth app created in LearnUpon admin → Settings →
  Integrations → OAuth) and the server fetches a bearer token from
  `https://{subdomain}.learnupon.com/oauth/token`, sending the client id and secret as HTTP
  Basic auth. API calls then send `Authorization: Bearer <token>`. No browser sign-in; the
  app's redirect URL is never used. An OAuth app can be rotated or revoked without touching
  the portal's single API key pair, which other integrations may depend on.

- **Automatic token renewal.** The 1-hour token is kept in memory only (nothing written to
  disk) and renewed before expiry, with a margin of 60 seconds or half the token lifetime,
  whichever is smaller, so an app configured with a very short expiry does not fetch a new
  token on every call. On a 401 from the API the server refreshes the
  token and retries the request once.

- **`auth_mode` in `lu_lms_status`** — `"oauth"` or `"api_key"`, so it is clear which
  credentials are in use.

- **`test_oauth.py`** — offline unit tests for the OAuth flow:
  `uv run --no-project --with 'mcp[cli]>=2,<3' --with requests --with python-dotenv --with pytest python -m pytest -p no:cacheprovider test_oauth.py -q`.
  `test_client.py` remains the live integration script.

### Changed

- **Credential selection in `get_conn()`.** If either OAuth variable is set, OAuth is used
  and both must be set; a half-configured pair is an error naming the missing variable, with
  no silent fallback. If both OAuth and API key credentials are present, OAuth wins. With no
  OAuth variables set, the server uses API key + secret over HTTP Basic auth. API-key auth
  is unchanged apart from trimming whitespace around the values; a half-configured API-key
  pair still produces an error naming the missing variable, as before.
  `.env.example` and the README now present OAuth as the recommended option.

### Verified

- Against the `fivetranpartneracademy` portal on 2026-12-09: the `client_credentials` grant
  returns a 1-hour bearer token, and `/api/v1` accepts it via the `Authorization: Bearer`
  header.
- Also confirmed read-only on 2026-12-09 against the live portal:
  - LearnUpon does not cancel an older token when it issues a new one to the same app: two
    tokens issued back to back, plus the server's earlier one, all returned 200. Several
    processes can therefore share one OAuth app.
  - Recovery from a rejected token works end to end: with the cached token replaced by an
    invalid one, the next call succeeded after one automatic token fetch.
  - The full `test_client.py` run passed under OAuth (23 checks).
- **Write access (partly verified):** a deliberately invalid `POST /api/v1/group_invites`
  (group ID 0, no email address) under OAuth returned `400 Email addresses can not be empty`
  rather than 401/403, so the request passed authentication and reached validation. No invite
  was created. A real invite via `lu_provision_users` has not yet been sent under OAuth.

---

## [2.8.0] — 2026-09-25

### Added

- **`lu_search_users_by_domain`** — find every user whose email is on a given domain
  (e.g. `qrious.co.nz`), regardless of which group they're in or whether they're in a
  group at all. Neither `lu_search_users` (exact email or name-substring only) nor
  `lu_list_groups` could answer "is anyone from this partner already in the LMS" when
  no group exists yet for them — this closes that gap. Reuses the same full-directory
  pagination as `lu_search_users`'s name-search path and the shared `_user_summary`
  projection. Verified live: found 3 real, active `@qrious.co.nz` users (none in any
  group) that a name search for "qrious" had missed entirely — the case that motivated
  this tool.

## [2.7.0] — 2026-09-25

### Added

- **`lu_search_users`** — search by exact email or partial name. Previously `lu_lookup_user`
  was the only way to find a user, and it required an exact email; there was no way to look
  someone up by name.
- **`lu_add_group_membership`** — add an existing (already-registered, non-pending) user
  directly into a group, with no new invite email. `lu_provision_users` always sends a group
  invite email; this covers the case of a user already in the portal (via one group) who
  needs adding to a second group without a duplicate invite.

Both new tools reuse existing helpers (`_find_user_by_email`, `_resolve_group`,
`_user_summary`) and follow v2.6.0's dict-return / directory-cache conventions. Verified
live: name and email search both resolve correctly against a real user, and
`lu_add_group_membership` was exercised in `dry_run` mode against a live portal.

## [2.6.1] — 2026-09-25

### Fixed

- **`_find_user_by_email` was hitting the wrong endpoint.** It called `GET /api/v1/users`
  with an `email` filter param — that endpoint is the plain, unfiltered user list and
  silently ignores `email`. Every call to `lu_lookup_user`, `lu_enrollment_status`, and any
  `lu_provision_users` per-email fallback lookup returned "not found" for real, active,
  non-pending users. Corrected to `GET /api/v1/users/search`, LearnUpon's actual
  single-user search endpoint. Verified against a live portal: a known active user with
  real enrollments, previously reported "not found", is now returned correctly. This bug
  predates and was untouched by the v2.6.0 performance refactor.

- Bumped `.claude-plugin/plugin.json` version, which had drifted to `1.2.0` despite the
  CHANGELOG being at 2.6.0.

## [2.6.0] — 2026-09-13

### Changed

- **mcp SDK 2.x is now the primary target.** `run_server.py` pins `mcp[cli]>=2,<3`. The 1.x
  line is in maintenance mode (security fixes only), and the API subset this server uses is
  identical in both majors, so the import still falls back to 1.x `FastMCP` for a manual
  `pip install` of the older SDK. Verified over stdio with the 2.x `Client` driving
  `uv run run_server.py` the way Claude Desktop does.

- **Tools return dicts instead of JSON strings.** Every tool is annotated `-> dict[str, Any]`,
  so the SDK now advertises an `outputSchema` for all 8 tools and sends `structuredContent`
  alongside the text block. The text content is the same pretty-printed JSON as before, so
  existing prompts and the skill are unaffected. Error responses keep the same
  `{"error": ..., "suggestion": ...}` shape. `test_client.py` reads the dicts directly.

### Performance

- **One pooled HTTP session.** All LearnUpon calls go through a module-level
  `requests.Session`, so each request reuses the open TCP/TLS connection instead of paying a
  fresh handshake. Measured against the live LMS, a full group-directory fetch went from
  ~500 ms to ~190 ms and a course-directory fetch from ~350 ms to ~190 ms.

- **Short-lived directory cache.** The group and course listings are cached for 60 seconds per
  process (keyed by subdomain and API key). They are small, change rarely, and were re-fetched
  by nearly every tool call for name resolution and `available_*` hints. `lu_lms_status` always
  bypasses the cache, since its job is to prove connectivity, and `lu_provision_users`
  invalidates the group cache after creating a group so a follow-up call sees it. Net effect:
  a group-scoped `lu_course_progress` call went from ~1.7 s to ~0.86 s cold and ~0.4 s warm.

---

## [2.5.1] — 2026-09-13

### Fixed

- **Server failed to start on a fresh install.** `run_server.py` declared `mcp[cli]>=1.0`, which
  now resolves to the mcp Python SDK 2.x. That release removed `mcp.server.fastmcp.FastMCP`
  (renamed to `mcp.server.mcpserver.MCPServer`), so `uv run run_server.py` exited at the import
  guard with `Missing dependency: pip install 'mcp[cli]'`. The inline dependency is now pinned to
  `mcp[cli]>=1.0,<2`, and the import falls back to the 2.x `MCPServer` name so a manual
  `pip install` of either major version works. See the SDK migration note:
  https://py.sdk.modelcontextprotocol.io/v2/migration/#fastmcp-renamed-to-mcpserver

---

## [2.5.0] — 2026-08-19

### Fixed

- **`lu_course_progress` now actually filters by group.** The tool passed `group_id` to
  `/api/v1/enrollments/search` and trusted the API to scope the result. That endpoint accepts
  `group_id` and **silently ignores it** — a deliberately bogus group id returns the same
  full result set — so every group-scoped call returned the entire platform-wide enrollment
  list relabelled as `group_enrollments`, with `group_members_enrolled` equal to
  `total_enrolled`. Filtering is now done client-side by intersecting the course's enrollments
  against the group's real member roster on `user_id`.

- **Group membership now resolved from `/api/v1/group_memberships`**, the only endpoint that
  honours `group_id` (`/api/v1/users?group_id=` ignores it too). Group *invites* are not a
  membership roster: members added directly never appear in the invite log, so for
  "Hackathon FY26" the invite list holds 417 records (65 accepted) while actual membership is
  439. Deriving group scope from invites undercounts badly.

- **Withdrawn enrollments are excluded.** Records with `unenrolled: true` were previously
  counted, which is the source of the reported "off-by-one" discrepancies against
  `num_enrolled` (e.g. Transformations 414 vs 415, Onboarding Specialist 32 vs 33).

### Added

- **`group_scoped_stats`** — status breakdown recomputed from the filtered list, so
  group-scoped and platform-wide counts can no longer be confused. Top-level fields remain
  platform-wide and are now labelled as such via `scope_note`.
- **`group_total_members`** and **`group_enrollment_records`** alongside
  `group_members_enrolled`, which now counts *distinct members* rather than rows.
- **`members_with_multiple_enrollments`** — surfaces learners holding more than one enrollment
  record on a course. These are genuine re-enrollment/recertification records with distinct
  enrollment ids, not pagination artifacts, so they are reported rather than silently merged.
- **`group_id` parameter on `lu_course_progress`**, matching `lu_get_group_invites`.
- **Group-scoping regression tests** in `test_client.py`, asserting
  `group_members_enrolled <= group_total_members`, that a group smaller than the course roster
  reports strictly fewer enrollments than the platform total, that every returned learner is a
  roster member, and that the `group_id` and `group_name` paths agree. The suite now exits
  non-zero when a check fails.

### Notes

- Pagination was investigated and found **correct**: across all nine spot-checked courses every
  fetched enrollment id was unique with no page-boundary loss or overlap. The count mismatches
  in the original report trace to withdrawn enrollments and to LearnUpon's own cached
  `num_enrolled` counter lagging the underlying records — not to the fetch layer.

---

## [2.4.0] — 2026-07-02

### Changed

- **SKILL.md v2.4.0** — updated the skill to use the server's richer v2.2.0 responses:
  - Provisioning workflow now documents the `ambiguous_courses` block (course-name version
    collisions) and instructs surfacing which version learners were enrolled into.
  - Step 5 now leads with the full `summary` roll-up and lists all counters, calling out
    `enrolled` vs `already_enrolled` as separate.
  - Added Key behaviors for automatic 429 retry (an `error` status is now a real failure) and
    reusing `lu_list_courses` / `lu_list_groups` results within a task.
  - Fixed stale example accept-URL domain (`fivetranpartner` → `fivetranpartneracademy`).

---

## [2.2.0] — 2026-07-02

### Fixed

- **POST operations now retry on HTTP 429** — `api_post` gained the same
  `Retry-After`/exponential-backoff retry loop as `api_get`. Previously a transient
  rate-limit during bulk provisioning was recorded as a permanent `error`, so
  `lu_provision_users` could report false failures mid-batch and a naïve re-run would
  re-invite users who had already succeeded. Genuine 4xx errors (e.g. duplicate-invite
  422s) still return immediately so callers can classify them.

- **`_paginate` empty-page guard** — pagination now stops when a page yields zero items,
  regardless of the `LU-Has-Next-Page` header. Prevents an unbounded loop if the header
  is ever stuck `"true"`.

- **Course-name version collisions** — `lu_provision_users` grouped courses by name and
  let an arbitrary duplicate win when multiple versions shared a name. It now prefers the
  highest version (falling back to highest id) and surfaces an `ambiguous_courses` block
  in the result so the operator can see which version learners were enrolled into.

- **Duplicate detection widened to HTTP 409** — both the invite and enrollment paths now
  treat `409 Conflict` (and, for invites, an "already a member" message) as an existing
  record rather than a hard error.

- **`test_client.py` KeyError** — `test_lms_status` referenced `total_enrolled`; the tool
  returns `total_enrolled_learners`, so the test crashed on a successful connection.

### Changed

- **`_build_user_cache` scales strategy by batch size** — batches of ≤25 emails now use
  targeted per-email lookups instead of paginating the entire user directory; larger
  batches keep the single paginated pass.

- **Separate `already_enrolled` summary counter** — `lu_provision_users` no longer folds
  already-enrolled users into the `enrolled` count; they are reported distinctly.

---

## [2.1.0] — 2026-06-09

### Added

- **`suggestion` key in `lu_course_progress`** — non-group calls now include a suggestion to
  pass `group_name` for per-user detail, consistent with other tools.

### Fixed

- **`_paginate` infinite loop on sustained 429** — added `max_429_retries` (default 5) per
  page fetch. Previously the retry loop had no upper bound; a sustained rate limit would loop
  forever. Now raises after the retry budget is exhausted.

- **`lu_get_group_invites` null name handling** — LearnUpon returns `null` for `first_name`
  and `last_name` on pending invites. The `name` field in results now falls back to the email
  address instead of returning an empty string.

- **`lu_get_group_invites` pending count** — `pending` now counts only `invite_status=="sent"`
  records. Previously used `!= "accepted"` which would have miscounted any other status values
  (expired, etc.) as pending.

- **`lu_enrollment_status` missing `suggestion` key** — the exception handler now returns a
  suggestion consistent with all other tools.

- **`_build_user_cache` bare `except Exception`** — changed to `except requests.HTTPError`
  so only HTTP errors trigger the per-email fallback. Non-HTTP errors (network, auth) now
  propagate to the caller instead of being silently swallowed.

- **`_split_full_name` docstring** — added explicit documentation of all three cases
  (1-word, 2-word, 3+-word) and the rationale for the 3+-word first-two-words rule.

### Changed

- **SKILL.md v2.3.0** — corrected name splitting docs (2-word names split normally, not
  combined into first_name), added Step 6 to provisioning workflow (proactively offer
  lu_get_group_invites when pending_invite count > 0), updated tools table to show group_id
  alternative in lu_get_group_invites entry.

---

## [2.0.1] — 2026-06-09

### Fixed

- **`lu_get_group_invites` API response parsing** — the LearnUpon API returns group invites
  under the key `"group_invite"` (singular), not any of the pluralized variants that were being
  tried. The tool now uses `_paginate` with the correct key and correctly maps the response
  fields `invite_email_address` → `email`, `invite_status` → `status`. The `accept_url` is
  now also expanded from a relative path (`/accept_invitation/...`) to a full URL
  (`https://fivetranpartner.learnupon.com/accept_invitation/...`) before being returned.
  Removed the debug-only fallback code that raw-fetched and inspected response keys.

---

## [2.0.0] — 2026-06-09

### Added

- **`lu_get_group_invites` tool** — retrieves all pending invites for a group, including the
  per-user `accept_url`. Accepts `group_name` (resolved automatically) or `group_id`. Returns
  name, email, status, accept_url, created_at, and accepted_at per invitee. Designed for
  partners with email delivery issues (e.g. TCS) — share accept_urls directly instead of
  relying on invitation email delivery. Returns `pending`/`accepted` counts and a suggestion
  when pending invites exist.

- **`lu_lms_status` tool** — health-check tool that verifies credentials and returns a
  high-level snapshot: total groups, total courses, total enrolled learners, and overall pass
  rate. Use to confirm connectivity before running provisioning or cert checks.

- **`status_filter` parameter on `lu_enrollment_status`** — filter enrollments by status
  without post-processing. Accepts `'passed'`, `'failed'`, `'in_progress'`, `'not_started'`,
  `'completed'`. Example: "Show me all of Arun's in-progress courses."

- **`_build_user_cache` helper** — pre-fetches all user records in a single paginated pass
  before the enrollment loop. Eliminates the N×M lookup pattern (previously: one API call per
  user per course). Falls back to per-email lookups if the bulk fetch fails.

- **`_raise_for_response` helper** — centralized response validation that includes the full
  response body in error messages. Used by `api_get` and optionally by `api_post`.

- **Rate-limit retry logic in `api_get`** — automatically retries up to 3 times on HTTP 429,
  honoring the `Retry-After` header and falling back to exponential backoff.

- **`suggestion` keys in error responses** — actionable next-step hints added throughout:
  `lu_lms_status`, `lu_list_groups`, `lu_list_courses`, `lu_lookup_user`, `lu_enrollment_status`,
  `lu_course_progress`, and `lu_provision_users`.

- **`lu_provision_users` suggestion on pending invites** — when the provisioning run produces
  pending_invite results, the response now includes a `suggestion` key pointing to
  `lu_get_group_invites` as the next step.

### Changed

- **`lu_provision_users` now accepts native lists** — `users` parameter is now `list[dict]`
  (was `users_json: str`) and `courses` is now `list[str]` (was `course_names_json: str`).
  Claude no longer needs to JSON-encode these arguments; pass them directly as lists.

- **`api_post` gains a `check` parameter** — `api_post(..., check=True)` raises `HTTPError`
  immediately on non-2xx with full response body in message. Used for group creation in
  `lu_provision_users`. Default (`check=False`) preserves per-status-code handling for
  group invites and enrollments.

- **`lu_course_progress` group-not-found uses `group_error` key** — renamed from
  `group_warning` to match severity and tooling conventions. Also adds `available_groups`
  list and `suggestion` key.

- **`lu_lookup_user` not-found suggestion** — now points to `lu_get_group_invites` as the
  recommended next step when a user isn't found.

### Fixed

- **N×M API call pattern in `lu_provision_users`** — user lookups were called inside the
  per-course enrollment loop (O(users × courses) calls). Now pre-fetched once via
  `_build_user_cache` before the loop (O(1) bulk fetch).

- **Silent exception swallowing in `_find_user_by_email`** — the bare `except Exception`
  could hide auth errors and 5xx failures as "user not found." Fixed to only suppress
  genuine 404s; all other errors propagate.

- **Rate limits in `_paginate`** — pagination loop now retries on 429 instead of raising.

---

## [1.1.0] — 2026-03-26

### Added

- **`lu_lms_status` tool** — new health-check tool that verifies credentials and returns a
  high-level snapshot: total groups, total courses, total enrolled learners, and overall pass
  rate. Use this to confirm connectivity before running provisioning or cert checks.

- **`status_filter` parameter on `lu_enrollment_status`** — filter enrollments by status
  without post-processing. Accepts `'passed'`, `'failed'`, `'in_progress'`, `'not_started'`,
  `'completed'`. Example: "Show me all of Arun's in-progress courses."

- **`test_client.py`** — integration test script that exercises `get_conn`, `_get_all_groups`,
  `_get_all_courses`, `_find_user_by_email`, and all discovery tools directly against the live
  API. Run with `python3 servers/test_client.py [--email someone@example.com]`.

- **`available_groups` in group-not-found responses** — `lu_course_progress` now includes a
  list of all available group names when the requested group isn't found, matching the existing
  behavior for course-not-found responses.

- **`suggestion` keys in error responses** — actionable next-step hints added throughout:
  `lu_lms_status`, `lu_list_groups`, `lu_list_courses`, `lu_lookup_user`, `lu_enrollment_status`,
  `lu_course_progress`, and `lu_provision_users`.

- **`_build_user_cache` helper** — pre-fetches all user records for a provisioning batch in a
  single pass before the enrollment loop. Eliminates the N×M lookup pattern (previously: one
  API call per user per course).

- **`_raise_for_response` helper** — centralized response validation that includes the full
  response body in error messages. Used internally by `api_get` and optionally by `api_post`.

- **Rate-limit retry logic in `api_get`** — automatically retries up to 3 times on HTTP 429,
  honoring the `Retry-After` header and falling back to exponential backoff.

### Changed

- **`lu_provision_users` now accepts native lists** — `users` parameter is now `list[dict]`
  (was `users_json: str`) and `courses` is now `list[str]` (was `course_names_json: str`).
  Claude no longer needs to JSON-encode these arguments; pass them directly as lists.

- **`api_post` gains a `check` parameter** — `api_post(..., check=True)` raises `HTTPError`
  immediately on non-2xx. Used for group creation in `lu_provision_users` where a failure must
  halt the workflow. Default (`check=False`) preserves the existing per-status-code handling
  for group invites and enrollments.

- **`_find_user_by_email` now re-raises unexpected errors** — previously swallowed all
  exceptions silently. Now catches only `HTTPError` with status 404 (genuine not-found);
  all other errors (auth failures, network errors, 5xx) propagate to the caller.

- **Error messages from `get_conn` include remediation guidance** — missing env var errors
  now tell you to check your `.env` file placement and contents.

- **`lu_course_progress` group-not-found uses `group_error` key** — was `group_warning`
  (ambiguous); renamed to `group_error` to match severity and tooling conventions.

### Fixed

- **N×M API call pattern in `lu_provision_users`** — user lookups were previously called
  inside the per-course enrollment loop (O(users × courses) calls). Now called once per user
  before the loop (O(users) calls), with results cached in `user_cache`.

- **Silent exception swallowing in `_find_user_by_email`** — the bare `except Exception: pass`
  could hide auth errors, network failures, and server errors as a "user not found" result.
  Fixed to only suppress genuine 404s.

- **Unchecked `api_post` for group creation** — group creation used `resp.raise_for_status()`
  inline; standardized to `api_post(..., check=True)` which provides full response body in
  error messages.

---

## [1.0.0] — Initial release

- `lu_list_groups`, `lu_list_courses`, `lu_lookup_user`, `lu_enrollment_status`,
  `lu_course_progress`, `lu_provision_users`
- Basic auth via `LU_API_KEY` / `LU_API_SECRET` / `LU_SUBDOMAIN` environment variables
- Group auto-creation, dry-run mode, invite-then-enroll flow
- `run_server.py` entry point with explicit `.env` loading
