---
name: learnupon
description: >-
  Use this skill when the user wants to do anything in LearnUpon / the Fivetran
  Partner Academy — provisioning users, checking cert or enrollment status,
  managing groups, or reviewing course completion rates. Triggers on: "add these
  users to LearnUpon," "invite these partners to the Partner Academy," "enroll
  this list in the course," "check if someone is certified," "how many people
  passed the course," "what groups exist," "provision these people," "set up a
  new group," or any request involving a list of people and the LMS.
version: 2.9.0
---

# LearnUpon Skill

Use the `learnupon` MCP tools to interact with the Fivetran Partner Academy LMS.
The MCP server handles all API communication — no scripts or config files needed.

If the tools return a connection error, the MCP server may not be configured.
Direct the user to `README.md` in the server files for setup instructions.

## Tools at a Glance

| Tool | When to Use |
|------|-------------|
| `lu_lms_status` | Verify the connection and get a high-level snapshot (group count, course count, enrollments, pass rate) |
| `lu_list_groups` | User asks what groups exist, or to verify a group name before provisioning |
| `lu_list_courses` | User asks what courses are available, or to confirm a course name |
| `lu_lookup_user` | Check whether a specific person is registered and their account status |
| `lu_search_users` | Find a user by partial name, or confirm an email exists |
| `lu_search_users_by_domain` | Find every user on a given email domain — e.g. checking whether anyone from a partner org is already provisioned |
| `lu_enrollment_status` | Check which courses a user is enrolled in and their completion/cert status; filter by status |
| `lu_course_progress` | Get pass/completion stats for a course; per-user detail for a specific group |
| `lu_get_group_invites` | Get invites for a group with per-user `accept_url` — use when users didn't receive their invitation email. Accepts `group_name` or `group_id`. |
| `lu_add_group_membership` | Add an already-registered user straight into a group, no invite email. Accepts `group_name` or `group_id`. |
| `lu_provision_users` | Invite a list of users to a group and enroll in courses |

---

## Workflow: Provision a batch of users

**Step 1 — Gather inputs.** Ask for or confirm:
- User list (pasted names/emails, or uploaded CSV)
- Group name (created automatically if it doesn't exist)
- Course name(s) — if unsure, call `lu_list_courses` first to confirm exact names
- Dry run? (offer this for large batches)

**Step 2 — Resolve course names.** If the user provides an approximate course name,
call `lu_list_courses` to find the exact name before proceeding.

**Step 3 — Format users as a list.** Convert the input into a list of user objects.
Pass directly as a native list — do not JSON-encode:

```python
[
  {"full_name": "Arun Kumar Mehta", "email": "arun.mehta@infosys.com"},
  {"first_name": "Neha", "last_name": "Kale", "email": "neha.kale@infosys.com"},
  {"full_name": "Sathishkrishnaan K", "email": "sathishkrishnaan.k@infosys.com"}
]
```

Name splitting rules:
- 2 words → split normally: `"Ranjeet Mekap"` → first: `"Ranjeet"`, last: `"Mekap"`
- 3+ words → first two = `first_name`, rest = `last_name`: `"Arun Kumar Mehta"` → first: `"Arun Kumar"`, last: `"Mehta"`
- 1 word → first: `"Prashant"`, last: `""`

**Step 4 — Call `lu_provision_users`:**

```
users      = <list of user dicts from Step 3>
group_name = "Infosys Sentara"
courses    = ["Fivetran Technical Foundations Accreditation"]
dry_run    = false  (or true if requested)
```

**Step 5 — Present results.** Lead with a one-line roll-up from the `summary` block, then the
per-user table. The `summary` object has distinct counters — `total`, `invited`,
`already_in_group`, `enrolled`, `already_enrolled`, `pending_invite`, `errors` (note `enrolled`
and `already_enrolled` are separate counts). Example lead-in:

> "12 invited, 3 already in group, 14 enrolled, 1 already enrolled, 2 pending, 0 errors."

| User | Email | Invite | Enrollment |
|------|-------|--------|------------|
| Arun Kumar Mehta | arun@infosys.com | ✅ Invited | ✅ Enrolled |
| Neha Kale | neha@infosys.com | ⚠️ Already in group | ✅ Enrolled |
| Rithik R | r.rithik@infosys.com | ✅ Invited | ⏳ Pending invite |

Map result statuses to display labels:
- `invited` → ✅ Invited to group
- `already_in_group` → ⚠️ Already in group
- `enrolled` → ✅ Enrolled
- `already_enrolled` → ⚠️ Already enrolled
- `pending_invite` → ⏳ Pending — re-run after they accept their invite email
- `error` → ❌ Failed: [message]

If `unresolved_courses` is non-empty, show the user the `available_courses` list
and ask them to confirm the correct name.

If `ambiguous_courses` is present, multiple versions share that course name. The provisioner
enrolls learners into the highest version and reports which one:

```json
"ambiguous_courses": [
  {"name": "Fivetran Technical Foundations Accreditation",
   "versions_found": 2, "enrolling_version": 3, "course_id": 812}
]
```

Tell the user which version learners were enrolled into (`enrolling_version` / `course_id`) and
ask them to confirm it's the intended one — if not, they can pass a more specific name.

**Step 6 — If `pending_invite` count > 0, offer to retrieve accept_urls:**

The response includes a `suggestion` key pointing to `lu_get_group_invites` when pending
invites exist. Proactively offer this next step:

> "X users have pending invites and couldn't be enrolled yet — their invitation emails may not
> have arrived. Want me to pull direct registration links for them?"

If yes, call `lu_get_group_invites(group_name=...)` and present the accept_url table.
See the "Get invite accept URLs" workflow below.

---

## Workflow: Get invite accept URLs (when email delivery fails)

Some partner organizations (e.g. TCS) have email delivery issues with LearnUpon invitation emails.
After provisioning, retrieve per-user accept_urls and share them directly:

**Step 1 — Call `lu_get_group_invites`:**

```
group_name = "TCS"   # or use group_id
```

**Step 2 — Present a table of pending invites:**

| Email | Accept URL |
|-------|------------|
| ranjeet@tcs.com | https://fivetranpartneracademy.learnupon.com/accept_invitation/abc123... |
| nitin@tcs.com | https://fivetranpartneracademy.learnupon.com/accept_invitation/def456... |

Share the table (or a per-person email) so each user can register directly without the invite email.

- `accept_url` is unique per user — it pre-populates their account details from the invite.
  The tool returns full URLs (base domain already included).
- `status` values: `"sent"` = pending (haven't accepted yet), `"accepted"` = registered.
- Users who have already accepted will show `status: "accepted"` and `accepted_at`.
- LearnUpon API quirks to know: response key is `group_invite` (singular); email field is
  `invite_email_address`; status field is `invite_status`. The tool normalizes all of this.

---

## Workflow: Check cert / enrollment status

- **Single user, all courses:** `lu_enrollment_status(email=...)`
- **Single user, specific course:** `lu_enrollment_status(email=..., course_name=...)`
- **Single user, by status:** `lu_enrollment_status(email=..., status_filter="passed")` — accepts `passed`, `failed`, `in_progress`, `not_started`, `completed`
- **Course aggregate stats:** `lu_course_progress(course_name=...)`
- **Course stats for a group:** `lu_course_progress(course_name=..., group_name=...)` (or `group_id=...`)

**Reading group-scoped results correctly.** The top-level fields (`total_enrolled`, `passed`,
`failed`, ...) are always **platform-wide**, even when a group is supplied. Group numbers live
in their own fields — never quote a top-level count as a group figure:

| Field | Meaning |
| --- | --- |
| `total_enrolled` and siblings | Platform-wide, unfiltered |
| `group_total_members` | Size of the group's member roster |
| `group_members_enrolled` | Distinct group members with an active enrollment |
| `group_enrollment_records` | Enrollment rows returned (≥ members if anyone re-enrolled) |
| `group_scoped_stats` | Status breakdown recomputed from the filtered rows |

- `group_members_enrolled` is the number to report for "how many of this group did X."
- `members_with_multiple_enrollments` appears when a learner holds more than one enrollment
  record on the course (re-enrollment or recertification). These are genuine duplicate
  records, not an error — they count once in `group_members_enrolled`.

---

## Workflow: Discovery

- **"What groups do we have?"** → `lu_list_groups()`
- **"What courses are available?"** → `lu_list_courses()`
- **"Is [person] registered?"** → `lu_lookup_user(email=...)`
- **"Is the connection working?"** → `lu_lms_status()`
- **"[Person] never got their invite email"** → `lu_get_group_invites(group_name=...)`

---

## Key behaviors

- **Pending invites:** New users receive an invitation email. Until they accept, they won't
  appear in user lookups and can't be enrolled. The `pending_invite` status is expected for
  new users — re-running provisioning after they accept will complete enrollment automatically.

- **Idempotent re-runs:** Running the provisioner again for already-invited users is safe.
  They'll be marked `already_in_group` / `already_enrolled`, not duplicated.

- **Group auto-creation:** If the specified group doesn't exist, `lu_provision_users` creates
  it automatically and notes `group_created: true` in the result.

- **Exact course names required:** The course name match is case-insensitive but must be
  otherwise exact. Always use `lu_list_courses` to confirm the name if there's any doubt.

- **Rate limits are handled automatically:** the server retries HTTP 429s with backoff on both
  reads and writes. An `error` status in results therefore reflects a real failure, not transient
  throttling — surface it to the user rather than silently retrying.

- **Reuse discovery results:** `lu_list_courses` and `lu_list_groups` return the full catalog in
  one call. Fetch once and reuse within a task rather than re-calling per user.

- **Invites are not the member roster:** `lu_get_group_invites` is an invite log. Members added
  to a group directly never appear in it, so its count can be far smaller than actual membership.
  Never derive "who is in this group" from the invite list — use `group_total_members` /
  `group_members_enrolled` from `lu_course_progress`, or `lu_list_groups` for the roster size.

- **`num_enrolled` can disagree with the record count:** LearnUpon's cached per-course counter
  sometimes differs from the enrollment rows by one or two (it excludes withdrawn enrollments,
  and occasionally lags). Group-scoped numbers are computed from the records themselves and are
  the more reliable figure.
