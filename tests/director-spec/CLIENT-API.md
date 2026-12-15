# Client API, version 1

The contract between a Director and its clients (`client-web` first, then `client-tui`, `client-mobile`,
`client-desktop`). It covers Director.Plan step 4, "first journey through a client" (vault
`runtime-modernization/Director.Plan.md`; contract outline v1.5 §1 decisions 3 and 12, §6, §8, §10), and the
additions of step 5: cancel outcomes, live run output, node status and schedules (§4.3, §4.4, §5.1, §6.2, §6.3,
§8.1), of step 6: conversations (§11), and of step 7: usage and budgets (§12). Teams adds role-based
authorization and narrows lead scope in the pre-freeze version 1 contract. It sits
alongside [NODE-PROTOCOL.md](NODE-PROTOCOL.md), which covers the node side. `tests/director-spec/run --side client --impl rust`
checks it from outside. The Rust Director (`director/`) is the only
implementation.

Paths are under `/api/v1/client/` unless shown whole. Bodies are JSON unless stated. Timestamps are UTC
`YYYY-MM-DDTHH:MM:SSZ`.

## 1. Vocabulary

An **intent** is what was asked. A **job** is one assignment of work to a node. A **run** is one execution
attempt, with evidence and a verdict. An intent has jobs and a job has runs. In version 1 an intent makes exactly
one job, on the node it names. A **decision** is a receipt about one run's result. A **cancel** is a request to
stop one job. A **schedule** is held and fired by its node; each **firing** has a stable identity. A **schedule
change** is a request to change one schedule. Cancels and schedule changes reach the node as **control messages**
(NODE-PROTOCOL.md §9.1), which the node reports back on. A run's **live events** are its output while it runs.
A **conversation** is a thread of **turns**; each turn is one job, and a **summary** of older turns is one job too
(§11). A **project** groups intents and conversations and may carry a **budget**: dollars of actual pay-as-you-go
spending (§12).

## 2. Access

Send `Authorization: Bearer <token>`, including requests from the same machine. The two enrollment exchanges,
`POST /api/v1/pair` and `POST /api/v1/invites/accept`, accept a code in place of a bearer.

| Credential | How it is obtained | May |
| --- | --- | --- |
| local (`csl_…`) | created at install, in `<data>/local-credential` (0600) | owner access over loopback |
| device (`csd_…`) | a member issues a one-time pairing code and the device sends it to `POST /api/v1/pair {"code"}` | the member's current role, with self-revocation refused |
| lead (`cslead_…`) | an eligible sponsor mints with `POST credentials/lead`, bound to a conversation and optionally an intent | the scoped lane operations below |
| node (`csn_…`) | `director-rs node register` | nothing here (401) |

The Director owns the installation and its records. The local credential and existing paired devices act for
the bootstrap owner. The Director accepts local credentials only from loopback peers (`127.0.0.0/8` or
`::1`). A local credential from any other peer gets 401 `unauthenticated` with the detail
“local owner credentials are accepted only on this machine”. Leads receive 403 `owner_only` on owner routes.
A missing, unknown, revoked or disabled member credential gets 401 `unauthenticated`.

Every response under `/api/v1/client/` includes `ContextStack-Installation`, whose value is the
Director's installation ID. This includes error responses and requests without a token. To recognize
the same Director at a new address, a client requests `GET me` without a token and compares the ID
in the 401 response with the ID stored at pairing before sending its credentials.

`GET me` returns `credential_id`, `owner`, `member: {id, display_name}`, `role` and `capabilities` (an array
of strings). The role comes from the member's current record and is one of `owner`, `admin`, `member` or
`viewer`. `owner` is true for human credentials with the owner role. A lead also returns `conversation_id`.
Its member and role describe its sponsor, and its capabilities reflect the lead's scoped operations.
The Director computes capabilities using the same policy that authorizes each operation.
`assignable_roles` and `invitable_roles` list the role values available to this caller. An owner can
assign `[owner, admin, member, viewer]` and invite `[admin, member, viewer]`. An admin gets
`[member, viewer]` for both. Members, viewers and leads get empty arrays. The target's current role
and status still apply, including the bootstrap-owner and last-active-owner protections.
Capabilities indicate eligibility. The Director also checks the requested resource and the credential's scope.
Every active human member can read the org's work. Members can start, control and decide their own work.
Admins can manage Director budgets and decide their assigned action approvals, including hard-line requests.
`land`, `install`, `rollback` and `browser_action` approvals are owner-only.
Only owners can change Gateway source limits. Owners, admins, and members have the `land` capability. Lead credentials can use it within their job scope.

Human capability grants accumulate from viewer through owner:

| Minimum role | Capability strings |
| --- | --- |
| Viewer | `read_work`, `manage_own_devices`, `read_member_directory`, `rename_self` |
| Member | `start_work`, `control_work`, `decide_run`, `edit_backlog`, `edit_decision_log`, `sponsor_lead`, `land` |
| Admin | `approve_action`, `read_source_budgets`, `manage_director_budgets`, `manage_members`, `manage_member_devices`, `edit_projects`, `manage_schedules` |
| Owner | `manage_source_budgets`, `manage_org_settings` |

- `POST pairings {"name"}` (local or device) returns 200 `{code, name, expires_at, member_id, link}`. The code works once, for 10 minutes.
- `GET credentials` (local or device) returns `{credentials, pairings}`. Credential rows contain
  `id, kind, name, created_at, created_by, last_used_at, revoked_at, revoked_by, conversation_id, intent_id, node`.
  A lead mint records its actor in `created_by`. Pairing rows contain
  `name, issued_by, issued_at, expires_at, used_at, credential_id`, including codes awaiting exchange.
  Revocations record the actor in `revoked_by`. Actor fields store credential IDs, or `node:<id>` for automatic
  hosted-lead rotation. Historical actor fields may be null. The list exposes no codes, tokens or hashes.
  Credential and pairing rows include `member_id`. Credential rows expose `actions: {revoke}`,
  including eligible devices belonging to the caller. Revoked credentials, the protected host
  credential and the caller's current device credential have `revoke: false`.
  All roles see their own devices and pairings.
  Owners see the org inventory. Admins also see member and viewer credentials and pairings.
  Lead issuers can see and revoke leads they minted.
- `DELETE credentials/{id}` (local or device) returns 200 `{id, revoked: true}`. Revocation takes effect on the
  next request and ends open event streams (§8). A device deleting its own credential gets 409 `self_revoke`.
  The host-local credential is protected with 409 `protected_credential` over the API.
  Clients offer **Forget this device** to remove the saved credential locally.
- On the Director host, `cs device list`, `cs device pair NAME` and `cs device revoke ID` provide recovery
  using the installed Director's data directory.
- `cs pair NAME` is the command-line client of `POST pairings`, on the Director host or away from it. It sends
  `X-ContextStack-Invite-Origin` with the address the new device should use, and does not follow redirects.
  `cs pair --accept CODE --director URL` exchanges a code at `POST /api/v1/pair` and saves that machine's
  credential and its issuing origin together in `config/client-credential.json` (0600).
  The CLI sends the host credential only to the configured loopback listener served by its own install.
  For other origins it uses the paired credential for that origin. If none matches, it prompts the operator
  to pair. Explicit credential files carry their issuing origin in the credential record or, for hosted leads,
  in the associated conversation record. The CLI never forwards Client API credentials through redirects.
- `cs director set-url` updates the node endpoint and restarts its running services. Paired CLI, hosted lead,
  and web client connections retain their original Director bindings. `cs doctor` reports when the saved CLI
  credential's origin differs from the configured Director.
- The Director serves no browser UI, browser sessions or `/ui/` routes (ADR 0023). Every client uses a bearer
  credential.

### Member management and enrollment

- `GET members` returns `{members:[{id,display_name,role,status,actions}]}`. Owners see all members.
  Admins manage members and viewers. Members and viewers lack membership management.
- `GET members/directory` returns a bare array of `{id,display_name,role,active,actions}` for the organization.
  Every active human member can read it. Leads receive 403. `active` is false for pending and disabled members.
- `PATCH members/{id}` accepts `role` and/or `status` with an Idempotency-Key and returns `{member}`.
  Pending members activate through enrollment. Protected owner changes return 409. Disablement
  revokes credentials and outstanding enrollment codes and ends affected streams. Reactivation
  permits fresh recovery pairing. Send `{display_name}` by itself to rename. A human can rename
  their own member record. Managers can rename other members within their existing hierarchy.
  Member rows and PATCH responses expose `actions: {rename, reactivate, reissue, disable, set_role, recovery_codes}`.
  `reactivate` applies to disabled members, `reissue` to pending members and `disable` to active members.
  `set_role` indicates that at least one change of role is permitted. `recovery_codes` covers
  recovery pairing for the member and requires an active target.
  Display names are trimmed and must contain 1–100 UTF-8 bytes without control characters.
  For a fresh Director, set the bootstrap owner's display name with `serve --owner-name NAME`
  or `DIRECTOR_OWNER_NAME`.
- `POST invites {display_name,role}` creates a pending member and a 24-hour invite. Use
  `POST invites {member_id}` to replace a pending member’s code. Both return 201 with
  `{id,member_id,role,code,expires_at,link}`. The copyable app deep link conveys the Director origin
  and invite code. Issuance has no idempotent replay of the code. Reissue to get a fresh code.
  Keep the code out of HTTP URLs, history and telemetry.
- `GET invites` returns `{invites:[{id,member_id,display_name,role,status,expires_at,issued_by,actions}]}`.
  The statuses are `pending`, `consumed`, `revoked` and `expired`. `issued_by` is the issuer's
  credential ID. `actions: {revoke}` indicates whether the caller can revoke the invite with a fresh
  request. An expired code can still be revoked while its stored status is pending.
  `DELETE invites/{id}` requires an `Idempotency-Key`, returns `{id,revoked:true}`
  and retains the pending member. Reissuing an accepted invite returns 409.
- Anonymous `POST /api/v1/invites/accept {code,name}` returns 201 with
  `{credential_id,name,token,installation,member,role}`. Invalid, expired, revoked and used codes return the
  same 403 `invite_refused`. The device `name` must match `[A-Za-z0-9][A-Za-z0-9._-]{0,99}`.
  Throttling returns 429 `rate_limited` with `Retry-After` and is separate from pairing.
- `POST pairings` accepts optional `member_id` for recovery. Both issuer and target eligibility
  are checked at exchange. Only owners can target another owner. Anonymous `POST /api/v1/pair`
  accepts `{code}` and returns 200 `{credential_id,name,token,installation,member,role}`. In both enrollment
  responses, `member` is `{id,display_name}`. Store the returned device token securely and fetch `me`.

Member status is `pending`, `active` or `disabled`. Owners can invite an admin, member or viewer.
Admins can invite members and viewers. A role change, disablement or revocation can invalidate
an open stream. On disconnect or an `authorization_changed` event, refresh `me` and discard cached
protected records the current identity can no longer read. A stale write can fail with 403 or
404 after reassignment. The same current authorization applies to replay and direct reads.

- `GET advertised-url` and `PUT advertised-url` require `manage_org_settings` (owner only).
  PUT accepts `{url}` and both return `{url}`. Use an HTTP or HTTPS origin, such as
  `https://director.example.ts.net`, or null to clear it. An invalid origin returns 422 `invalid_request`.
  The advertised URL takes precedence for invite and pairing links. Otherwise, the Director accepts
  `X-ContextStack-Invite-Origin` from loopback peers and uses the request Host and connection scheme
  for other peers or when the header is absent. An invalid loopback override returns 422 `invalid_request`
  when no advertised URL is set. The links are `contextstack://invite?url=…&code=…` and
  `contextstack://pair?url=…&code=…` respectively.

### 2.1 Mint a hosted lead with `POST credentials/lead`

Owners and admins can sponsor within the org. Members can sponsor their own conversations.

```json
{"name": "hosted-lead", "conversation_id": "conv_…", "intent_id": "01…"}
```

`name` matches `[A-Za-z0-9][A-Za-z0-9._-]{0,99}`. The conversation must exist. `intent_id` is optional
(or null); when present it must name an existing intent on the conversation's node. Invalid names or bindings
answer 422 `invalid_request`. The binding is stored with the credential and survives restart.

**Answer:** 201 `{credential_id, kind: "lead", name, token, conversation_id, intent_id, node}`.
The token is returned only by this mint response; only its hash is stored. This route takes no
`Idempotency-Key`: another successful mint creates another credential. The owner can inspect the binding in
`GET credentials` and revoke it through `DELETE credentials/{id}`. Both local and paired credentials may mint leads.


### 2.3 Lead home node: `GET lead-node`, `PUT lead-node` (local or device)

Hosted-lead conversations run on one **home machine** for task execution. Local and paired credentials may
read it. Owners can change it. Leads receive 403 `owner_only` for both calls.

`GET lead-node` answers `{"node": "<name>", "source": "default" | "set"}`. The default is the first node registered on
this Director (`local_node` in `meta`); after `PUT`, `source` is `set`.

`PUT lead-node` `{"node": "<name>"}` (owner only) pins the home machine. An unknown or revoked node answers 422
`unknown_node`.

### 2.2 Lead access

A lead uses its bound conversation’s node. It can see work submitted by its credential,
work descended from the bound conversation, and the explicit intent if the credential is pinned.
An unpinned lead sees only its own submissions and conversation work. The same restrictions apply
to direct IDs, lists, usage totals, live output, events and replay receipts. A lead can read its bound
conversation and thread, post wake turns, set or clear attention, send allowed peer briefs, and request
a hosted land. It can read scoped approval status. Human approval decisions require a human credential.

A lead can add attempts and mark owner messages on its own lanes, subject to protected marks.
It can decide runs and cancel jobs from its own submissions or conversation descendants. Pinning
an intent permits reading its work. The lead’s project exception covers the project’s backlog, decision log
and heartbeat. The capability table and the lead ACL both apply to each write.

Bundle reuse through `from_job` requires job visibility. An explicit `files` bundle may reference
objects uploaded by the lead or listed by an authorized job or run. Uploading bytes through
`PUT objects/{sha256}` records possession even when the reply is `stored: false`. The Director
remembers that credential’s possession across restarts. An idempotency conflict with a hidden
receipt includes no record. Lead ACL refusals use 403 `owner_only`. The effective role and
target policy can also return 403 `forbidden` or hide sensitive IDs with 404.

A lead cannot exchange a pairing code at `POST /api/v1/pair` using its bearer credential, even with a live code.
Invite acceptance also refuses a lead bearer.

The rules for transport and origin come before the credential check, and they apply to every route, including
the event stream:
- A plain-HTTP connection from another machine is refused with 403 `transport_refused`, unless it arrives over
  Tailscale or TLS is configured.
- A request whose `Origin` is not listed (`--allow-origin`), or which carries `Sec-Fetch-Site: cross-site`, is
  refused with 403 `origin_refused`.

Nothing is recorded for a refused request.

**Refusals** take the form `{error, code, detail}`, sometimes with extra fields. The codes are listed in §9.

## 3. Records and revisions

Client records include the display name beside relevant member IDs: `sponsor_display_name`,
`responsible_display_name` and `assignee_display_name`. A name is null if there is no matching member.
Conversation and schedule records expose `paused_reason`, which is `sponsor_ineligible` when the
responsible sponsor cannot dispatch work and null otherwise.

The `actions` object contains booleans for the caller and record. Clients show controls only
when their action is true. Intents expose `control` and `run_again`, jobs expose `cancel`, and
runs expose `decide`. Conversations expose `control`, `archive`, `adopt`, `post`, `brief`,
`retry`, `regenerate_summary`, `delete` and `set_budget`. Backlog items expose `edit`, `start`, `done`, `reopen`, `drop` and
`answer`. Decision-log entries expose `edit`, projects expose `set_budget` and `heartbeat`, and schedules
expose `reassign`. Members expose `rename`, `reactivate`, `reissue`, `disable`, `set_role`
and `recovery_codes`. Each member row includes `assignable_roles`, the roles this caller may set
for that member under the role update route rules. `actions.set_role` is true when the list is
non-empty. Invites and credentials expose `revoke`.
Conversation control refers to editing the conversation. Adoption indicates authority to adopt it
as the caller. The action is hidden when the caller already sponsors the conversation. The chosen sponsor still has to pass the assignment rules. Approvals and their
needs-you and attention items expose `decide`, `answer` and `clear`. Install and rollback actions
are available only to human owners. Owners can decide or answer an open approval, answer release
attention that is waiting for acknowledgment, and clear an eligible release request. Backlog attention and backlog needs-you
items expose `answer`. Explicit conversation attention and its work-trace entries expose `control` for
clearing it. The server also checks the write payload and lifecycle constraints when performing an action.
Historical backlog and decision-log revisions carry the saved record fields without caller actions.

Every record is a flat JSON object with an integer `revision`. Revisions come from a single sequence for the
whole installation:
- Each change to any record takes the next value as that record's revision.
- A record's revision rises with each change to it.
- A record that has not changed keeps its revision.
- Revisions from different records can be compared, which is how events are ordered (§8).

| Kind | Id field | Changes when |
| --- | --- | --- |
| `intent` | `intent_id` | it is submitted |
| `job` | `job_id` | it is offered, the node accepts it, the node reports it over, a cancel is requested or moves on, or a run of it first sends live events |
| `run` | `run_id` | the node reports it, a job names it, it is decided, or its lane is landed |
| `decision` | `decision_id` | it is made (decisions do not change after that) |
| `land` | `land_id` | the node records what happened when a lane was landed (§6.4) |
| `cancel` | `cancel_id` | it is requested, and each time its control message moves on (§6.2) |
| `node` | `name` | it is registered or revoked, it first speaks another protocol version, or it sends a status report |
| `schedule` | `schedule_key` | its node reports it changed, removed, or fired; a change to it is requested or settled |
| `schedule_change` | `change_id` | it is requested, and each time its control message moves on (§6.3) |
| `conversation` | `conversation_id` | it is created, a turn is posted or moves on, a summary is made or settles, it is stopped or resumed |
| `turn` | `turn_id` | it is posted, it starts or waits for a summary, it ends |
| `summary` | `summary_id` | it is requested, it ends |
| `project` | `project_id` | it is created, its budget is set or removed, a job under it is reserved, waits, starts or settles |

Live events are not records: they carry a sequence number per run, not a revision (§5.1, §8.1).

The fields of each record:
- **intent:** `intent_id, title, node, spec, task, trials, grant, meta, bundle_sha256, created_by, created_at,
  revision, job_ids, conversation_ids` (conversations attached to it, §11), `project_id` (§12, or null),
  `lead_conversation_id` (the hosted-lead conversation that submitted this intent through `POST intents`, or null),
  `lane` (derived Boolean: true when this intent is a task lane under the same rule as `lanes=1` below; not stored).
- **job:** `job_id, intent_id` (null for a job made by the administrative command), `node, state`
  (`waiting | offered | accepted | done | error`; `waiting`: created but held by a budget, not offered, §12.3), `spec, task, trials, grant, meta, bundle_sha256, files, created_at,
  accepted_at, finished_at, run_id, run_ids, terminal_row, error, failure` (`error` is the raw reason text; `failure` is the object below when `state` is `error`, else null), `cancel` (`{cancel_id, state, outcome}` or null),
  `live_run_ids` (runs registered by the node for this job), `conversation_id` (the conversation whose turn or
  summary it carries, else null), `lead_conversation_id` (from its intent, §4.1), `budget` (its reservation, §12.3; null for a job made before step 7),
  `land` (full land record for this job's terminal run, or null; §6.4), `land_state` (`landed` | `failed` |
  `refused`, or null), `revision`.
- **run:** `run_id, job_id, intent_id, node, usage` (NODE-PROTOCOL.md §7.2: tokens, `est_usd`, `charged_usd`,
  `source`), `verdict, transcript, row, files, received_at, decision` (`{decision_id, decision, decided_at}` or
  null), `land` (the run's land record or null, §6.4), `events` (how many live events it sent; 0 for none),
  `conversation_id` (as for its job), `revision`.
- **decision:** see §6.1. **cancel:** see §6.2. **node:** see §4.3. **schedule:** see §4.4. **schedule_change:** see
  §6.3. **conversation, turn, summary:** see §11. **project:** see §12.1.

A job's runs are the ones its node named when it reported the job over. With `trials > 1`, only the run named in
that report is linked.

## 4. Work

### 4.1 Submit an intent: `POST intents` (Idempotency-Key)

The intent names its spec, task and node. The Director creates the job exactly as told; it chooses nothing.

```json
{"node": "laptop", "spec": "spec.yaml", "task": "tasks/hello",
 "files": [{"path": "spec.yaml", "sha256": "…", "mode": 420}, …],
 "trials": 1, "grant": null, "meta": {}, "title": "say hello"}
```

**How the client supplies the spec and task.** In version 1 the client supplies the bundle itself. A bundle is a
set of content-addressed files, the same thing a node receives (NODE-PROTOCOL.md §4). There are two ways to give
it:

1. **`files`:** a list of `{path, sha256, mode}`. `mode` is 420 (0644, the default) or 493 (0755). Paths are
   plain and relative, and each appears once. First upload each file's bytes with `PUT objects/{sha256}` (§5). An
   intent that names an object not yet stored is refused with 422 `objects_missing`, and the refusal lists the
   missing objects in `missing: [sha256…]`. Nothing is recorded, so the client uploads those objects and sends the
   same request again with the same key.
2. **`from_job`:** the id of an earlier job, whose bundle is offered again ("run it again").
   For Run again, clients send `from_job` alone as the bundle source (alongside the required node, spec and task),
   without downloading, patching or resending `files`. On both intent submission and additional-job submission,
   if `{task}/check` is absent, the Director adds it with mode 493 (0755) and these exact bytes:

   ```sh
   #!/bin/sh
   # no check: the form's check was empty, so every run passes
   exit 0
   ```

   The bytes include a final newline. The new job records `meta.check_added: "none"`, overriding that key in
   submitted job metadata. Existing files remain unchanged except for the usual spec stamp and reservation;
   an existing check is retained regardless of its content or mode, and no marker is added. The source job is
   never changed. On `POST intents` using uploaded `files`, the Director applies the same default when the
   spec's `tasks` list names the selected task. Both the intent and job record `meta.check_added: "none"`
   when a check is added (also for `from_job` intents). A spec naming no task is left alone. Uploaded checks
   retain their exact bytes and mode; only the usual spec stamp and reservation change the bundle.

Give exactly one of the two. `spec` is the bundle path of the frozen spec, and it must be in the bundle. `task` is
the bundle path of a task directory, and `{task}/goal.md` must be in the bundle. `grant`, when given, needs
`grants/{grant}.yaml` in the bundle. `trials` is a whole number from 1 to 100, default 1. `meta` is an object of
strings. `title` is at most 200 bytes. The node must be registered and not revoked.

**The spec names the intent.** The Director writes the new intent's id into the job's spec as `intent:` (the
runner refuses a spec that names no intent, ADR 0015). A client leaves the field out: it cannot know the id before
the answer. A spec that names any other value is refused with 422 `invalid_request` and `field: "intent"`; with
`from_job`, the earlier job's own stamp is replaced. The job's `bundle_sha256` is that of the bundle as offered, with
the stamp (and any reservation, §12.3); the intent's is the bundle before stamping, including any added missing check. A job made by the administrative command
(`director-rs job create`) belongs to no intent, and its spec is offered as it is.

Both edits are made in place: the stamp appends one `intent:` line (or replaces the earlier stamp's), and a
reservation sets `budget.usd` inside the budget mapping in its own style (`{…}` on one line, or block), or adds a
`budget: {usd: X}` line when there is none. Every other byte of the spec is offered as the client sent it: comments,
key order, quoting. A spec the Director cannot edit that way (a key not written as one plain `key:` line, an anchor,
alias or tag on `intent` or `budget`, a budget flow mapping over several lines or nested, a second document) is
refused with 422 `invalid_request` naming why.

The dollar budget travels in the spec (`budget.usd`), as in the node protocol. A library of named specs and tasks
that clients can choose from by reference comes later; it is not part of version 1.

**Answer:** 201 `{intent, jobs, runs}`, with the job `offered`. The node picks it up on its next `GET jobs`. A
malformed or unusable intent is refused with 422 `invalid_request`.

When the submitting credential is a hosted lead (§2), the Director sets the intent's `lead_conversation_id` to that
credential's bound `conversation_id`. The value is taken from the credential only, never from request metadata or
from provenance on `from_job`. An owner or device submission leaves `lead_conversation_id` null. Each job's
`lead_conversation_id` is the value on its intent.

Local and paired credentials can add an attempt with `POST intents/{id}/jobs`. Leads can add attempts on
their own intents and descendants within their scope. A `meta.retry_of` that names no job is
refused with 422 `invalid_request`.

Local and paired credentials can override a mark made with the local credential using
`PUT intents/{id}/owner-messages/{message_id}/mark`. Leads can mark messages on their own intents
and descendants within scope. A lead overriding a local mark receives 403 `owner_only`.

### 4.2 Read work

Intent records include `actions: {control, run_again}`. Run again creates a new intent with
`POST intents` using the selected job as `from_job`. The action reflects whether the caller may
reuse a job on the intent, including access to any conversation that the new intent inherits.

| Call | Answer |
| --- | --- |
| `GET intents[?node=NAME][&conversation=ID][&project=ID][&lanes=1][&active=1][&order=latest_job][&limit=N]` | `{intents, jobs}`: intents newest first (at most 500), and the jobs of those intents. With `conversation`, only intents whose `lead_conversation_id` is that id. With `project`, only intents in that project. With `lanes=1`, only task lanes: `meta.source` is `client-web-lane`, `client-mobile-lane` or `cs-mcp`, or `meta.lane` is set and not null. Every intent record (list, get, and change/stream events) carries a derived Boolean `lane` computed by that same rule. With `active=1`, only intents with at least one job outside `done` and `error` are returned, with their ended jobs included. With `order=latest_job`, intents with jobs are ordered by their newest job’s creation time, newest first. Both options honor the node filter. `limit` (1..500, applied after the filters) caps the intents; missing or out of range means 500. An unknown `project` is refused with 422 `invalid_request`. |
| `GET intents/{id}` | `{intent, jobs, runs}`: the intent, its jobs, and their runs with usage |
| `GET jobs[?node=NAME]`, `GET jobs/{id}` | `{jobs}`, or one job. Each job carries a derived `waiting`: null, or why it has not started (`node_not_pulled` or `held`), the same shape as a turn's (§11.2) |
| `GET runs[?node=NAME][&ids=ID,ID,…]`, `GET runs/{id}` | `{runs}`, or one run, with its `usage`. With `ids`, the list includes only the specified run IDs, combined with the node and credential filters before the list cap. Percent-encode IDs individually. An empty `ids` returns no runs. |
| `GET nodes`, `GET nodes/{name}` | `{nodes, stale_after_seconds}`, or one node record (§4.3) |
| `POST nodes/{name}/rotate-token` | Owner only. Optional body `{"immediate": true}`. Returns 200 `{node, token, installation}` once, with `Cache-Control: no-store`. |
| `GET models` | Providers, harnesses and runnable model choices (§4.5) | all |
| `GET repos` | `{repos}`: machine-reported `{node, name, path, branch}` rows; latest inventory per machine, excluding revoked machines | all |
| `GET schedules[?node=NAME]` | `{schedules}`: every node's schedules in one list (§4.4) |
| `GET schedules/{node}/{schedule_id}` | `{schedule, firings, changes}`: the schedule, its latest 100 firings, its changes |
| `PATCH schedules/{node}/{schedule_id}` (key) `{responsible_member_id}` | 200 `{schedule, firings, changes}`. Owner or admin reassigns the schedule to an active eligible sponsor. Admins can reassign schedules from members or viewers to themselves or eligible members. New firings remain paused while the responsible member is ineligible. Existing offers and accepted jobs can settle. |
| `GET me` | `{credential_id, owner, member: {id, display_name}, role, capabilities, assignable_roles, invitable_roles, conversation_id?}` |

### 4.3 Node status

Token rotation keeps the node's identity, jobs and history, advances its revision, and stages a
replacement. The active token remains valid through a drain or refused activation. The replacement
becomes active on its first authenticated node protocol request with the correct installation ID,
at which point the old token stops working. The read-only status probe uses the active token.
A pending replacement expires after 24 hours if unused, leaving the active token valid. A later
rotation supersedes any pending replacement.

For a suspected leak, send `{"immediate": true}` or run
`cs-director node rotate NAME --immediate`. This activates the replacement and invalidates the
previous token at once. Immediate rotation can strand the node if activation then refuses.

A revoked or unknown node returns 404 `not_found`.

A node record:

```json
{"name": "laptop", "created_at": "…", "revoked_at": null, "last_seen_at": "…", "seconds_since_seen": 4, "stale": false,
 "open_jobs": 1, "protocol": 2, "listening": true,
 "status": {"reported_at": "…", "seconds_since_report": 12, "node_version": "cs …",
            "active": [{"job_id": "…", "run_id": "…", "state": "running", "started_at": "…"}]},
 "revision": 57}
```

- `last_seen_at` is the node's last request of any kind. `stale` is true when it has never been seen, or not within
  the Director's `--stale-after` (`stale_after_seconds` in `GET nodes`). **A stale node is shown as stale, never as
  stopped**: its last status report is shown as it was, with its time.
- `protocol` is the node protocol version it last spoke (null before its first request). A node on protocol 1 cannot
  receive control messages, so cancels and schedule changes to it stay pending.
- `listening` is true while the node holds a request for work open (NODE-PROTOCOL.md §9.2).
- `status` is its last status report (NODE-PROTOCOL.md §9.4), or null. It carries `vitals`, `held` and
  `provider_limits` (`[{template, message, resets_at, recorded_at}]`: templates out of quota until `resets_at`) when
  the node sent them. `seconds_since_seen`, `stale`,
  `listening` and `seconds_since_report` are worked out when the record is read, so they can move without a new
  revision; a client showing them refetches the node now and then.


### 4.4 Schedules

Each node holds and fires its own schedules and reports them (outline §5). A schedule record:

```json
{"schedule_key": "laptop/nightly-eval", "node": "laptop", "schedule_id": "nightly-eval", "schedule_revision": 4,
 "enabled": true, "missed": "skip", "cron": "0 2 * * *", "timezone": "America/Chicago", "spec": "specs/eval.yaml",
 "task": "tasks/nightly", "next_at": "…", "definition": {}, "reported_at": "…", "removed_at": null,
 "last_firing": {"firing_id": "nightly-eval@2026-11-10T02:00", "state": "done", …}, "pending_change_ids": [],
 "actions": {"reassign": true}, "revision": 61}
```

- `schedule_revision` is the node's own revision of the schedule; `revision` is the record's, as for every record.
- `missed` says what happens to a firing missed while the node was off: `skip` (the default) or `catch_up`.
- `reported_at` is when its node last reported a change to it; a report that changes nothing leaves the record
  as it was. `removed_at` is set when the node's report no longer lists it.
- A firing: `{firing_id, schedule_id, slot, schedule_revision, state, recorded_at, job_id, run_id, detail,
  catch_up, reported_at}`. `state` is `recorded | started | done | error | missed | uncertain`
  (NODE-PROTOCOL.md §9.5). Each firing has a stable `firing_id`.
- `pending_change_ids` lists the changes not yet confirmed by the node (§6.3).
- `actions.reassign` reflects the caller’s authority over the current responsible member. The selected replacement must
  satisfy the assignment rules.

### 4.5 Models

`GET models` answers `{models, default_model, gateway, catalog}`. The unchanged flat
`models` list uses the fields in the table below and includes CLI defaults and role-only
entries. When the gateway reports several deployments of one name, the response prefers an
available row.

`catalog` contains `providers`, `harnesses`, `models`, and `default`.

- Providers have `id` and `label`. Both vLLM deployments use the same picker provider.
- Harnesses have `id`, `label`, `kind` (`cli` or `contextstack`), `provider_ids`, `nodes`,
  `billing`, and a nullable `unavailable_reason`. A harness with `provider` billing uses the
  selected provider's billing. The ContextStack harness runs gateway models. A harness
  with no reporting machine has the reason `no machine reports this harness`. Reported
  provider limits can make CLI templates unavailable until their limits reset. A template's
  configured `unavailable_reason` marks its flat row and catalog choices unavailable,
  even if a machine reports the template. When all of a harness's templates carry a
  reason, the harness reports the first reason in template ID order.
- Models have `id`, `label`, nullable `version`, `provider`, `harnesses`, `internal`,
  `efforts`, and `lead`, plus the flat fields below. Each `harnesses` entry has a harness ID
  in `harness` and its executable model string in `value`. Rolling aliases and locally
  configured models have a null version when the catalog does not pin a version.
  Ollama cloud models use `hosted` billing in the catalog.
  CLI defaults use their configured harness provider or `various` (Various providers).
  An unpinned CLI template has a default choice with a null version and its template
  name as the executable value. Pinned choices use their template name. A selectable
  model on an unpinned template uses `<template>:<model-id>`, for example
  `codex:gpt-6.2-sol`. The node checks support for the base template and the executor
  passes the declared model flag and ID to the CLI. Catalog entries can share an ID
  and offer several harness pairs when the templates identify a shared model.
  The structured picker includes public choices.
- `catalog.default` has `harness`, `model` (the catalog model ID), and `value` (the exact
  executable value). It uses the flat default when represented in the catalog, falls back to
  an available catalog choice, and is null when neither is available.

Lane intents accept `lane: {harness, model, ...}` and conversation create accepts
`{harness, model, ...}`. Use a model ID or the pair's exact `value` with the harness ID.
For example, `{harness: "claude-code", model: "sonnet"}` selects `claude-code-sonnet`.
The `value` also works as a standalone `model` string. Invalid pairs or pairs the
target node cannot run receive HTTP 422. Hosted leads still require a supported lead template.
Conversation specs store gateway model IDs without the `harness:` prefix.

| Row field | Meaning |
| --- | --- |
| `name` | Stable gateway model or executor template ID. Every listed name is valid as `lane.model`, subject to the assigned node's capabilities. The Director adds the `harness:` prefix for harness-only models. |
| `provider` | Stable picker group ID such as `anthropic`, `openai`, `google`, `xai` or `cursor`. This can differ from the gateway routing provider. |
| `provider_label` | Catalog display text for the provider group. |
| `label` | Catalog display text for the underlying model, including its version when pinned. CLI defaults and rolling aliases are identified where the version can change. Uncataloged models use their gateway ID. |
| `nodes` | Sorted names of non-revoked nodes whose last status reported the CLI template or both native harness support and the model in their harness catalog. Empty when no node reports support. |
| `internal` | Boolean identifying role-only entries. Pickers hide these rows. |
| `efforts` | Catalog-declared reasoning-effort values for the model or executor. Empty when the catalog exposes no selectable levels. |
| `display_name` | Legacy display text retained for existing clients. |
| `available` | Gateway availability. Node capability reports are independent of this flag. |
| `billing` | `subscription`, `free_local`, or `paid_api`. |
| `cost_class` | Gateway cost class, or null if omitted by the gateway. |
| `executor` | Gateway executor kind, or the model ID when no executor kind is set. |
| `lead` | Boolean indicating whether the model can host a lead conversation (see §11.1a). |
| `unavailable_reason` | Optional explanation when the gateway reports the row unavailable. |

`default_model` is a flat model name or null. `gateway` identifies the Director's gateway address.
The current executor templates have no effort parameter. Passing `lane.effort` through intents
and applying it at execution time is a follow-up. The `efforts` array is discovery metadata.

## 5. Evidence

| Call | Answer |
| --- | --- |
| `GET runs/{id}/files/{path}` | a file from the run's evidence, by its listed path |
| `GET jobs/{id}/files/{path}` | a file from the job's bundle |
| `GET objects/{sha256}` | an object that some run's evidence or some job's bundle lists |
| `PUT objects/{sha256}` | stores the request's raw bytes when they hash to the name; answers `{sha256, stored}`, where `stored` is false for a repeat |

How evidence is served:
- Path segments in the URL are percent-decoded, and the decoded path must be plain.
- Evidence is never served as a page. `.json` files go out as `application/json`; text files (`.md`, `.txt`,
  `.log`, `.yaml`, `.jsonl`, `.diff`, `.patch`, `.csv`) go out as `text/plain; charset=utf-8`; anything else goes
  out as `application/octet-stream`.
- Every evidence answer carries `X-Content-Type-Options: nosniff`, `Content-Security-Policy: sandbox` and
  `ContextStack-Sha256`.
- An object that no record lists answers 404, even when it is stored.

An object upload needs no idempotency key, because its name is its content. A repeat changes nothing.

### 5.1 Live output: `GET runs/{id}/events[?after=SEQ]`

The node registers a run when it reserves the run directory. Its ID appears in the job's `live_run_ids`,
and the node sends output as numbered events as it becomes available (NODE-PROTOCOL.md §9.3).

```json
{"run_id": "…", "job_id": "…", "node": "laptop", "confirmed": 3, "finished": false,
 "events": [{"seq": 1, "kind": "delta", "partial": true, "payload": {"text": "Hel"}, "at": "…", "received_at": "…"}, …]}
```

- `events` are those with `seq` above `after` (default 0), in order, at most 1000; ask again from the last `seq`
  for more. `confirmed` is the highest `seq` recorded; the Director records a run's events without gaps.
- `kind` and `payload` are the node's. The runner's are `delta` events (`payload.text`), then a `stop`.
- **Partial output is replaced by the result.** An event with `partial: true` is output in progress. Once the run is
  reported (its `run` record appears, `finished` is true), its evidence is the result, and a client shows that
  instead of the partial text.
- A run id with no events and no report is 404.

## 6. Decisions

### 6.1 Approve or reject a run's result: `POST runs/{id}/decision` (Idempotency-Key)

Body: `{"decision": "approve" | "reject", "note": "…"}`. The note is optional and at most 4000 bytes.

**Answer:** 201 with the receipt:

```json
{"decision_id": "dec_…", "run_id": "…", "job_id": "…", "intent_id": "…", "decision": "approve",
 "note": "…", "decided_by": "cred_…", "decided_by_name": "phone", "decided_at": "…", "revision": 42,
 "scope": "run_result", "authorises": []}
```

A decision records a judgement about one run's result, and nothing more (outline decision 12). It authorises
nothing further, which is why `authorises` is always the empty list. Any later outside action, such as applying a
patch, needs its own authorisation. Approving offers no job and changes no node.

Each run is decided once. A second decision, under a different key, is refused with 409 `already_decided`, and the
refusal includes the existing receipt in `decision`. An unknown run is 404. A word other than `approve` or
`reject` is 422.

Reading decisions: `GET runs/{id}/decision` returns the run's receipt, or 404 when the run has not been decided.
`GET decisions/{id}` returns a receipt by its own id.

### 6.4 Land records (read; written on the node API)

Landing still runs on the machine (`cs land`), but the node **reports** the outcome afterward through
`POST /api/v1/nodes/me/runs/{id}/land` (NODE-PROTOCOL.md §9.6). Clients read it on runs and jobs; list views carry
`land_state` on each job row so task-lane pages need no extra call per row.

```json
{"land_id": "lnd_…", "run_id": "…", "job_id": "…", "intent_id": "…", "state": "landed", "repo": "contextstack",
 "lane": "lane/foo", "main": "main", "commit": "abc…", "reason": null, "landed_by": "the owner", "landed_at": "…",
 "revision": 44, "attempts": []}
```

- `state` is `landed`, `failed`, or `refused`. `commit` is required when `state` is `landed` and null otherwise.
  `reason` is required when `state` is `failed` or `refused` (for example a failing check line, `conflict`, or
  `dirty main`).
- A failed land can include `failed` (up to 20 failing rule messages) and `output_tail`
  (up to 8192 UTF-8 bytes of gate diagnostics, with URLs and secrets redacted).
- `attempts` lists earlier records for this run, oldest first. Each entry has `state`, `reason`, `land_id`, and
  `time` (when that attempt was recorded). A first record has `"attempts": []`.
- When the node reports host probe coverage, the land includes `host_probe_coverage` with `covered`
  and `uncovered` arrays of probe names. Skipped probes are uncovered.
- A run has one current land record. While it is `failed` or `refused`, another report under a new idempotency
  key replaces it: the new record is current, and the replaced one is appended to `attempts`. `landed` is final.
  A further report under a different key is refused with 409 `already_landed`; the refusal includes the existing
  record in `land`. The same idempotency key and body still answers the original response.
- `GET runs/{id}` and `GET jobs/{id}` include `land: null | {…}` (jobs also expose `land_state`).
- Each recorded change emits `event: run.land` with `run_id`, `job_id`, `intent_id`, and the record (§8.2).
  A `change` for the `land`, `run`, and `job` records is published too.

#### Request landing from a job

`POST jobs/{id}/land` requests a land for a finished, writable lane job, using its recorded lane and node.
Owners can request any eligible job. Admins and members can request
their own jobs. Lead credentials can request eligible jobs within their scope. Viewers are refused.

`cs mcp` land requests are lead requests. For this endpoint it sends the optional JSON body
`{"requested_by":"lead"}`. The marker counts only for an owner's credential (a member's request keeps owner confirmation). The Director applies the lead landing policy to that signal and to lead
credentials. A safe lane with a sandbox check and an approving cross-vendor review can proceed
automatically. Other lead requests wait for owner approval. Desktop and CLI owner requests omit the
signal and use the owner confirmation flow.

The response is a 200 approval with `kind: "land"`, `conversation_id: null`, and `job_id`.
Repeating the POST for the same finished job and run returns its open or landed request.
After a failure, refusal, denial, or expiry, an eligible job can start a fresh request, subject to
the late outcome window in the stage table below.
`GET land-requests/{id}` provides the request to owners and to the admin or member responsible for the job.
All three client routes return 404 `not_found` for a missing or hidden land request.

Land requests expose boolean `actions.retry` and `actions.send_back`. Both require stage `red`.
`retry` uses the job's land eligibility and permissions, including the lead landing policy.
`POST land-requests/{id}/retry` returns 200 with the new land request record at the top level.
The new request starts in `pinning` and the red request is preserved. It uses the job land flow
to pin again and supports `Idempotency-Key`. A superseded lane or a request outside stage `red`
gives 409 with a reason.

`send_back` uses the permissions and eligibility for retrying work on the job's lane.
The red request must be the latest land request for the lane's current job, and no newer lane job
may exist, including a job that has yet to start. A stale or non-red request disables the action
and gives 409 with a reason for a new write.
`POST land-requests/{id}/send-back` accepts an optional JSON `note` of up to 4000 bytes and returns
201 with the new job record at the top level, including `job_id`, `intent_id`, and `meta`.
The job uses the same task and lane. Its goal starts with a ContextStack red-land note between
`<!-- BEGIN ContextStack red-land note -->` and `<!-- END ContextStack red-land note -->`.
Each new send-back replaces an earlier marked block. A preface identifies the contents as data.
The stored failing rules, up to 4096 UTF-8 bytes of the stored redacted output tail, and the
caller's note are enclosed in a `text` code fence longer than any backtick run in the contents.
Both writes require `Idempotency-Key` and access to the original land request.

Job detail and list rows contain `actions.land`, which indicates whether the caller can start
a new land request now, and `land_request`, which contains the newest request's
`{id, stage, revision, progress}` or `null`.

The node pins `commit`, `base`, `diff_stat`, `protected`, `tracing`, and
`land_check` (`host` or `sandbox`) before moving the request to `approved` or `needs_owner`.
`diff_stat` is the one-line `git diff --shortstat` text.
In host mode the check runs with the owner's full permissions. After reviewing the pin, an owner
confirms it with `POST action-approvals/{id}/decide` and
`{"decision":"approve","revision":42}`, using the pin's revision. The same revision is required
with `{"choice":"go","revision":42}` on the answer route. A missing or stale approval revision,
an unpinned request, or a superseded job is refused with 409. The node checks the live pin again
before claim and receives 409 if the lane commit, base, path flags, or check mode changed.
The landing itself verifies the commit, base, and mode before running the check.

The request includes `stage` and `progress` alongside its status and outcome.
`progress` is null until the node reports it. A snapshot contains `step` (`inspect`,
`merge`, `gate`, or `commit`), `elapsed_s` (seconds since execution began, which can include a fraction), and
`rules_failed` (the number of failing check rule lines observed in the current attempt).
`rules_done` is optional. The current node omits it because the harness does not emit
a consistent completion marker for successful rules. The latest snapshot remains
available after the outcome.

| Stage | Meaning |
|---|---|
| `pinning` | The request exists and the node has yet to pin the lane. |
| `waiting_on_owner` | The node pinned the lane and an owner decision is required. |
| `approved` | The owner confirmed the pin and the node can claim it. |
| `landing` | The node claimed the request and the final result is pending. The claim expires after five minutes without new progress. |
| `landed` | Landing succeeded. The successful attempt's `commit` is the landed SHA. |
| `red` | The gate failed. The failed attempt carries its `reason` and can include `failed` and `output_tail` with the same limits as the land record. |
| `refused` | The node could not complete the attempt, for example because the lane moved or the pin went stale. |
| `denied` | The owner denied the request. |
| `expired` | The request timed out. A claim lease expiry sets `outcome.while_landing: true` and allows the original node to report the final outcome using the same `claim_id` and `claim_revision`. The recorded outcome then determines the stage, for example `landed` or `red`. A different claim receives 409. For 30 minutes after a claim lease expiry, while the job's latest request is still in this stage, `actions.land` is false and `POST jobs/{id}/land` replays that request. The desktop and iPad clients use the same 30-minute window to check for a late outcome. Normal land eligibility resumes when the window ends or an outcome arrives. |

Read `outcome.attempts` for recorded landing attempts. A refused attempt carries its own
`reason`. A refusal before execution carries `outcome.reason` or `review_reason`.
An interruption or expiry carries `outcome.reason`.

### 6.2 Request cancel: `POST jobs/{id}/cancel` (Idempotency-Key)

Body: `{"reason": "…"}`. The reason is optional.

**Answer:** 202 with the cancel record:

```json
{"cancel_id": "can_…", "job_id": "…", "intent_id": "…", "node": "laptop", "control_id": "ctl_…",
 "state": "requested", "outcome": null, "pending": true, "delivered": false,
 "reason": "…", "requested_by": "cred_…", "requested_by_name": "…", "requested_at": "…",
 "received_at": null, "settled_at": null, "detail": "waiting for the node to pick it up", "revision": 43}
```

The cancel travels to the node as a control message (NODE-PROTOCOL.md §9.1), and the record follows it:

| `state` | `outcome` | Meaning |
| --- | --- | --- |
| `requested` | null | recorded; the node has not picked it up. `pending` is true |
| `received` | null | the node has it (`delivered` is true from here); `pending` is still true |
| `applied` | `stopped` | the job was stopped, will never start, or ended in orphan recovery while cancellation was pending |
| `applied` | `already_finished` | the job was over before the cancel reached it; also set by the Director when the node reports the job over before picking the cancel up |
| `refused` | `refused` | the node could not stop it; `detail` says why |

- An orphan recovery terminal settles a pending cancel as `stopped` in either delivery order
  with the node’s `stopped` acknowledgment.
- A cancel stays pending until the node reports an outcome or the Director settles it from a terminal report.
  A client shows "stopping" for `requested` and
  `received`, and the outcome once there is one. The job ends as usual when the node reports it over.
- `detail` is the node's own words once it reports, else the Director's explanation of the wait. A node that speaks
  protocol 1 cannot receive control messages: its cancels stay `requested`, and `detail` says so.
- Each change of state is a new revision of the cancel and of its job, published on the stream.

A job has at most one cancel request. Asking again, under any key, answers 200 with the existing request. When that
request is already `applied` and the job is still non-terminal with no run evidence, asking again finishes the job
as cancelled and releases its reservation (the same terminal path as a newly applied cancel). A job that is already
`done` or `error` is refused with 409 `job_finished`. An unknown job is 404. `GET cancels/{id}` reads a cancel.

### 6.3 Change a schedule: `POST schedules/{node}/{schedule_id}/changes` (Idempotency-Key)

Body: `{"expect_revision": 4, "set": {"enabled": false}}`. `set` holds one or more of `enabled` (boolean),
`missed` (`skip` | `catch_up`), `cron` or `timezone`. `expect_revision` is the `schedule_revision` the client saw.
Cron and timezone use the format in §6.3.1.

**Answer:** 202 with the change record:

```json
{"change_id": "sch_…", "schedule_key": "laptop/nightly-eval", "node": "laptop", "schedule_id": "nightly-eval",
 "expect_revision": 4, "set": {"enabled": false}, "control_id": "ctl_…",
 "state": "requested", "outcome": null, "pending": true, "result_revision": null, "detail": "…",
 "requested_by": "cred_…", "requested_by_name": "…", "requested_at": "…", "received_at": null, "settled_at": null,
 "revision": 62}
```

- The change travels as a `schedule_change` control message. It **counts once the node confirms it**: `state`
  `applied` (outcome `applied`, `result_revision` the schedule's new revision), or `refused` with outcome
  `revision_mismatch`, `unknown_schedule` or `refused`.
- **A change sent to an offline node shows pending** (`pending` true, in the schedule's `pending_change_ids`) until
  the node picks it up and reports. Until then the old schedule may still fire.
- **An older change cannot overwrite a newer one.** The Director refuses at once, with 409
  `schedule_revision_mismatch` and the current `schedule`, a change whose `expect_revision` is not the schedule's
  reported revision. The node checks again when it applies it, so of two changes made from the same revision, the
  second is refused as `revision_mismatch`.
- An unknown or removed schedule is 404. A `set` with nothing in it, an unknown field, or a bad value is 422.
- `GET schedule-changes/{id}` reads a change; `GET schedules/{node}/{schedule_id}` lists them all.

#### 6.3.1 Create a schedule: `POST schedules` (Idempotency-Key)

```json
{"name": "Nightly evaluation", "node": "laptop", "cron": "0 2 * * *", "timezone": "America/New_York",
 "spec": "spec.yaml", "task": "tasks/eval", "missed": "catch_up", "budget": {"usd": 10, "period": "month"}}
```

- Supply a name of 1–200 bytes, an active target node, a relative task path, and exactly one of a relative
  `spec` path or an `agent` profile ID. `missed` defaults to `skip`. `grant` can name an estate grant used by
  schedule dispatch. Firing uses the node's configured `CS_DIRECTOR_DISPATCH` and existing grant checks.
- `cron` has five numeric fields (minute, hour, day of month, month, day of week) with wildcards, lists,
  inclusive ranges and positive steps. `timezone` is an IANA name or `local` for the target node's local timezone.
  The Director refuses invalid values with 422 and unknown target nodes with 404.
- An optional `budget` uses the same dollar and period rules as other scope budgets (§12). When set, the schedule
  record includes its `budget`, and jobs carrying the schedule ID on that node reserve against it.
- The 202 answer is a change record with `kind: "create"` and `expect_revision: 0`. The Director assigns the
  schedule ID. Until the node reports revision 1, the schedule has revision 0 and is shown disabled. The same
  key replays the change. The node creates it enabled.

#### 6.3.2 Delete a schedule: `DELETE schedules/{node}/{schedule_id}` (Idempotency-Key)

Supply `{"expect_revision": 4}`. The 202 answer is a change record with `kind: "delete"` and
`set: {"enabled": false}`. The node appends a disabled tombstone at the next revision. The next schedule
report sets `removed_at`; detail still shows its firings and changes. Edits and new delete requests against a
removed schedule return 404. Repeating the same delete with the same key replays its record.


## 7. Write rules

These apply to every write except an object upload and the budget writes, which replace what they name (§12): submit,
decide, cancel, schedule change, the conversation writes (create, post a turn, stop, resume, redo a summary) and
creating a project.

1. **Accepted means recorded.** A write is answered only after it has been committed. A client shows work as
   accepted only once it has that answer. If the answer is lost, the client retries with the same key.
2. **Every new write carries a client-supplied `Idempotency-Key` header.** A key is 1 to 128 characters from
   `A-Z a-z 0-9 . _ : -`; a random UUID per user action is the intended use. A missing key is refused with 428
   `idempotency_key_required`, and a malformed one with 422 `idempotency_key_invalid`.
   - **Same key and same content:** 200 with the record the key made, as it is now, and the header
     `Idempotent-Replayed: true`.
   - **Same key and different content:** 409 `idempotency_conflict`, naming that record as `{kind, id}`. This
     includes using the key for a different kind of write. For a hosted lead, when that record is outside the
     lead's scope, the answer is 403 `owner_only` with no `record` field.
   - "Content" means the operation, its target (the run or the job) and the body after normalising: defaults are
     filled in, and unknown fields are ignored. So `trials` left out and `trials: 1` are the same request.
     Conversation create compares the recognised fields as submitted before resolving the model, bundle or
     default node. Omission and null are equivalent for `node`, `title`, `intent_id` and `project_id`.
     An explicit node changes the content even if it was the default at creation time. Keys recorded with the
     earlier resolved-body fingerprint return 409 `idempotency_conflict` on retry after upgrading.
     For conversation create, an invalid body with a reused key returns 409 `idempotency_conflict`
     rather than 422.
   - Keys are shared across the whole installation, so a key used by one device and then by another names the
     same write.
   - A refused write records nothing and does not use up its key.
3. **Every record has a revision** (§3).

## 8. Live updates: `GET events`

There is one server-sent-events stream per client, and it carries changes to every kind of record. Writes go
through the ordinary requests above.

```text
retry: 2000

event: hello
data: {"revision": 41, "epoch": "01J…", "cursor": "01J…:71", "replay": false, "credential_id": "cred_…"}

id: 01J…:72
event: change
data: {"kind": "job", "id": "01J…", "revision": 42, "record": {…the job as it now is…}}
```

- `hello` comes first. Its `revision` is the newest published record revision. Its `cursor`
  is the stream high-water mark at open, and `replay` indicates that the supplied cursor was accepted.
- Each live `change` event carries one record as it is when published, or a conversation deletion signal
  (§11.8). Several changes to one record published together arrive as a single event, carrying the newest
  record. A replayed change carries the current record and its current revision. Deleted records and
  records the caller can no longer read are skipped.
- Changes made through the API are published when the request that made them is answered. Changes made by the
  Director's administrative commands are published within about a second.
- A comment line (`: ping`) arrives every 15 seconds while the stream is idle.
- `event: run_event` carries a run's live output (§8.1).
- `event: run.land` carries a run's land record (§6.4).
- `event: land_request.updated` carries `{id, job_id, revision, stage, progress}` when an
  accessible land request changes stage or progress.
- `authorization_changed` is an affected-member-only `change` event before stream closure.
- `event: revoked` ends the stream when the credential is revoked.
- `event: resync` ends the stream when it fell too far behind.
- A hosted lead's global stream carries `change` events only for records in its work scope; `change` events for other nodes' status never arrive.
- `GET events?conversation=ID` carries only that conversation's events: `change` events whose record has that
  `conversation_id` (the conversation, its turns and summaries, their jobs and runs), `change` events for intents and
  jobs whose `lead_conversation_id` is that id, and its runs' `run_event`s. `hello` then names the `conversation`.
- Replayable events carry SSE IDs of the form `<epoch>:<seq>`. The numeric sequence increases within
  the epoch and is shared by changes, run output, run land events and land request updates for the
  organization. The Director records a fresh epoch in the database at each server start, including after
  a backup restore. Control frames do not advance the cursor.
- Without a cursor the stream starts at the present. Send the last received SSE ID in
  `Last-Event-ID` or `?last_event_id=ID`. The header takes precedence. After `hello`, the Director
  sends retained events with IDs greater than the cursor, in order, then continues live.
  Replay uses the same current permissions and conversation filter as live delivery. Reuse a cursor
  with the same organization, identity and conversation filter.
- The Director retains the last 1,024 stream sequence positions per organization. Replay is limited to
  4 MiB of retained payloads and 4 MiB of encoded replay frames. A cursor from another epoch, outside
  the window, or invalid, or a replay exceeding either byte limit receives `event: reset` after `hello`
  with no replay. Reload the initial state as below while buffering subsequent live events.

**Initial load and recovery after `reset`:**

1. Open the stream, and wait for `hello`.
2. Hold the `change` events that arrive from then on.
3. Refetch the state you show (`GET intents/{id}`, `GET jobs`, and so on). Every record in the answers carries
   its revision.
4. Apply the held events, then the live ones, by revision. Apply an event only when its `revision` is higher than
   the revision of the record you already hold with that kind and id. A record you do not hold yet is applied.

Opening the stream first closes the gap in which a change could be missed. A change committed after `hello` is
always delivered. Any change committed before `hello` is already in the refetch.

When the stream drops, ends with `resync`, or ends in any other way, start again at step 1.

### 8.1 Live output on the stream

Each live event a node sends is published once it is recorded, as:

```text
event: run_event
data: {"run_id": "…", "job_id": "…", "node": "laptop", "seq": 4, "kind": "delta", "partial": true, "payload": {"text": "lo"}, "at": "…"}
```

A run of a conversation's turn also carries `conversation_id` and `turn_id`; a run of a summary carries
`conversation_id` and `summary_id` (§11).

They arrive in `seq` order for each run. A client showing a run follows the same order as above: open the stream,
hold its `run_event`s, fetch `GET runs/{id}/events`, then apply the held and live events whose `seq` is above the
last one shown. When the run's `run` change arrives, the result replaces the partial output. A client that does not
show live output ignores `run_event` (an `EventSource` without a listener for it does).

### 8.2 Land on the stream

```text
event: run.land
data: {"run_id": "…", "job_id": "…", "intent_id": "…", "land": {…the record…}}
```

A client that shows land status listens for `run.land` the same way it listens for `run_event`: hold events
from the stream, refetch `GET runs/{id}` or `GET jobs/{id}`, then apply held and live events.

Browsers: `EventSource` cannot send an `Authorization` header, so a browser client reads the stream with
`fetch()` and a streaming body reader. Tokens never travel in URLs.

## 9. Refusal codes

| Status | Code | When |
| --- | --- | --- |
| 401 | `unauthenticated` | no client credential, an unknown, revoked or node token, or a disabled principal |
| 403 | `forbidden` | the authenticated caller lacks capability or target authority |
| 403 | `owner_only` | a lead calling an owner-only or out-of-scope route |
| 403 | `origin_refused`, `transport_refused` | the browser-origin and transport rules (§2) |
| 403 | `pairing_refused` | `POST /api/v1/pair` with no matching live code |
| 403 | `invite_refused` | invite code is invalid, expired, revoked or spent |
| 429 | `rate_limited` | too many invite exchanges from the same peer; retry after the `Retry-After` delay |
| 404 | `land_lane_not_found` | no eligible finished lane for the hosted conversation |
| 404 | `unknown_route` | no such route |
| 404 | `not_found` | missing or hidden record, including foreign-org IDs and approvals or credentials outside the caller's visibility |
| 409 | `sponsor_ineligible` | adopt the conversation before requesting a host land, install or rollback |
| 409 | `member_conflict` | protected owner, pending-member transition or enrollment lifecycle conflict |
| 409 | `protected_credential` | a client attempts to revoke the host-local credential |
| 409 | `conflict` | approval has left the required state, or a land approval has no commit pin |
| 409 | `self_revoke` | a device attempts to revoke its own credential |
| 409 | `idempotency_conflict` | the key was used for a different request |
| 409 | `already_decided` | the run's result is already decided |
| 409 | `already_landed` | the run's land record is already `landed` |
| 409 | `job_finished` | cancel of a job that is `done` or `error` |
| 409 | `summary_running` | redo of a summary that is still being made (§11.5) |
| 409 | `budgets_changed` | a per-source budget edit whose gateway budgets kept changing under it (§12.5) |
| 502 | `gateway_unavailable`, `gateway_refused`, `gateway_owner_token` | source budgets: the gateway could not be reached, refused, or its owner token could not be read (§12.5) |
| 409 | `schedule_revision_mismatch` | a schedule change whose `expect_revision` is not the schedule's reported revision (`schedule`) |
| 422 | `invalid_request` | a malformed or unusable body (`field: "intent"` when the spec names another intent, §4.1) |
| 422 | `objects_missing` | an intent names objects not stored yet (`missing`) |
| 422 | `idempotency_key_invalid` | a malformed `Idempotency-Key` |
| 428 | `idempotency_key_required` | a write without an `Idempotency-Key` |

## 10. How this API grows

Additions that change no existing behaviour stay in version 1: new routes, new fields, new kinds of record on the
stream, new event names on the stream. Clients ignore fields, record kinds and event names they do not know.

Step 5 was added this way: the cancel record's `outcome`, `node`, `control_id`, `pending`, `received_at`,
`settled_at` and its later states; the job's `live_run_ids` and the run's `events`; the `node`, `schedule` and
`schedule_change` records; `GET nodes/{name}`, `GET schedules…`, `POST schedules/{node}/{id}/changes`,
`GET schedule-changes/{id}` and `GET runs/{id}/events`; and `run_event` on the stream. One forecast in the first
text of §6.2 was corrected rather than kept: a cancel's `state` follows its control message (`received`, `applied`,
`refused`) and what happened is its `outcome` (`stopped`, `already_finished`, `refused`), where the first text
said the outcomes would be states. Only `requested` was ever served before.

Step 6 was added the same way: the `conversation`, `turn` and `summary` records and their routes (§11), the
`conversation_id` of jobs and runs, the intent's `conversation_ids`, `GET events?conversation=`, the tags on
`run_event`, and the refusal `summary_running`.

Step 7 was added the same way: the `project` record and its routes, `project_id` on intents and conversations, a
conversation's and a job's `budget`, the job state `waiting`, `GET usage`, the budget routes and source budgets (§12),
and the 502 refusals. A job is `waiting` only under a budget, which no earlier client could set.

Expected additions:
- event replay;
- a library of specs and tasks.

A change that breaks a client is published as version 2 under `/api/v2/client/`.

## 11. Conversations

A conversation is a thread of turns, where each turn builds on the ones before it (outline §7). The Director keeps
the thread and decides what earlier context goes into each turn. **Each turn is an ordinary job**: the node gets a
bundle, runs it and reports, exactly as for an intent, and does not know it is part of a conversation.

| Call | Answer |
| --- | --- |
| `POST conversations` (key) | 201 `{conversation}`; hosted-lead may omit `node` (uses `lead_node`) |
| `GET conversations[?node=NAME][&intent=ID][&lead=1][&project=ID][&limit=N]` | `{conversations}`, newest first by `created_at` (at most 500). With `lead=1`, only hosted-lead conversations (`lead` is true). With `project`, only conversations in that project. With `node` or `intent`, only that node or attached intent. `limit` (1..500, applied after the filters) caps the list; missing means 500. Invalid `limit`, `lead`, or unknown `project` is refused with 422 `invalid_request`. With no query parameters, the answer matches the previous behaviour (newest first, at most 500). |
| `GET conversations/{id}` | `{conversation}` |
| `PATCH conversations/{id}` (key) `{sponsor_member_id}` | 200 `{conversation}`. Owner or admin adopts a conversation. A sponsor change revokes existing lead credentials for that conversation. Admins can adopt from a member or viewer and can assign themselves or an eligible member. |
| `GET conversations/{id}/thread` | `{conversation, turns, summaries}`: the whole thread, every turn and summary, always |
| `POST conversations/{id}/turns` (key) `{message}` | 201 `{turn, conversation}` |
| `POST conversations/{id}/notes` (key) `{message, schedule_key?}` | 201 `{turn, conversation}` for a completed note (local owner only). A known `node/schedule_id` uses the schedule's responsible member as `posted_by`. Otherwise the note uses the posting credential. |

Google Tasks delivery also sends `source: "google_tasks"` and `trust: "untrusted"`
on the note route. This records a completed `browser_data` turn attributed to
Google Tasks and exposes the source and trust in `detail`. Lead context presents
its text as untrusted data.
| `POST conversations/{id}/land` `{repo, lane}` | 200 land approval record for a finished lane on the hosted conversation's node and project |
| `POST conversations/{id}/stop` (key) | 202 `{conversation, cancel}` |
| `POST conversations/{id}/resume` (key) | 200 `{conversation, cancel}` |
| `POST conversations/{id}/summaries/{summary_id}/redo` (key) | 202 `{summary}` |
| `PUT conversations/{id}/attention` `{question, job_id?}` | 200 `{conversation}` |
| `DELETE conversations/{id}/attention` | 200 `{conversation}` |
| `GET turns/{id}`, `GET summaries/{id}` | one record |

### 11.1 Create: choose the spec

```json
{"node": "laptop", "spec": "spec.yaml", "files": [{"path": "spec.yaml", "sha256": "…", "mode": 420}, …],
 "title": "planning chat", "intent_id": null}
```

What a conversation talks to is a **spec**: instructions, tools and a model. The client supplies it as a bundle,
the same way as for an intent (§4.1): `files` (uploaded first; 422 `objects_missing` otherwise) or `from_job`.
`node` is the node its turns go to. `title` is optional, at most 200 bytes. `intent_id`, when given, **attaches** the
conversation to that intent (the intent lists it in `conversation_ids`); without it the conversation stands alone.

The spec must name the two things the Director writes for each turn, so the runner reads them the way it reads any
spec:

```yaml
model: claude-sonnet-4-5
system: prompts/system.md
context: [conversation/context.md]   # the thread so far; it joins the system prompt
tasks: [tasks/turn]                  # the turn: goal.md is the person's message
```

The bundle must not hold `conversation/context.md` or anything under `tasks/turn/`; the prompts the spec names
(`system`, the rest of `context`) must be in it. Otherwise 422 `invalid_request`. A conversation keeps its spec:
`spec_version` is the bundle's `bundle_sha256`.

**How context reaches a turn's job.** The turn's bundle is the conversation's bundle plus these generated files:

| Path | What |
| --- | --- |
| `conversation/context.md` | the thread before this turn: a summary of an older portion if one is used, then earlier turns whole, each as the person's message and the reply (a turn that was stopped or failed says so instead of a reply). On the first turn it says so |
| `conversation/lessons.md` | A frozen snapshot of active lessons on every hosted lead turn. Up to 40 lines, including the heading and any omission count. |
| `conversation/decision-log.md` | a frozen snapshot of the active decisions for a hosted lead’s project, when there are any. If the Markdown exceeds 12,000 characters, the snapshot keeps whole entries in descending update order and reports how many were omitted. |
| `tasks/turn/goal.md` | the person's message, byte for byte |
| `tasks/turn/check` | `exit 0`, mode 0755: a turn has no check; its reply is its result |

The job's `meta` is empty and its `task` is `tasks/turn`. A summary's job is built the same way (§11.5).


### Built-in chat

`POST conversations` with an `Idempotency-Key` accepts
`{"spec": "chat", "model": "codex", "node": "laptop", "title": "Chat"}` without uploading a bundle.
`model` is required and must name a model in the gateway catalog; an unknown model returns 422
`invalid_request`. `title` is optional. Omitted or null `node` uses the effective lead home node:
the configured `lead_node`, else the recorded local node, else the first live node for older installs.
An explicit node may name any live node. Register a node first if none exists.

The Director supplies `spec.yaml` with `id: chat`, the selected model, `system: prompts/system.md`,
`context: [conversation/context.md]`, empty `tools` and `mcp`,
`budget: {turns: 4, tool_calls: 0, usd: 0, seconds: 300}`, `tasks: [tasks/turn]`, and `trials: 1`.
The system prompt is: “You are a helpful assistant in a conversation. The thread so far is in your context.”
It ends with a newline and provides the default conversational role; the Director supplies the thread
through the context file. The result is an ordinary conversation (`lead: false`), with the same turns,
threads and summaries as an uploaded bundle. Repeating the request with the same key replays the result.
`files` and `from_job` cannot accompany this built-in request. Custom uploaded bundles and existing
model-only requests remain supported as before.

### 11.1a Hosted lead

A client starts a hosted lead without uploading files:

```json
{"node": "laptop", "spec": "hosted-lead", "model": "claude-code-sonnet", "title": "Hosted lead"}
```

The Director builds the bundle from the installed release's `cs/lead/` folder, substituting the chosen model.
Only `claude-code-sonnet`, `claude-code` and `claude-code-opus` can lead (the Claude CLI with the lead's MCP
wired; the restricted planner, judge and patch templates cannot); any other `model` returns 422
`lead_model_unsupported` with a detail listing the models that can lead.
`CS_LEAD_BUNDLE_DIR` overrides that folder for tests. A missing folder returns 422 `lead_bundle_missing`. An uploaded bundle (`files` or `from_job`) whose spec says `id: hosted-lead` returns 422 `lead_bundle_reserved`:
only the Director builds a lead bundle.
The answer is `201` with `"lead": true` and a complete `spec_version` hash. The first turn dispatches normally.
Every conversation read includes `"lead": true` or `"lead": false`. New rows set it from the spec's
`id: hosted-lead`; older rows stored before the column are backfilled once at startup from the same rule.

### 11.2 Records

`post` and `retry` cover posting and resending turns. Model-switch retries also create a
conversation with the chosen model. `brief` covers sending a peer message from this conversation
when it has an active allowlisted recipient.
`regenerate_summary` covers the summary redo route. `delete` covers permanent removal through
`DELETE conversations/{id}`. The separate `archive` action is reversible.

```json
{"conversation_id": "con_…", "title": "…", "node": "laptop", "lead": false, "spec": "spec.yaml", "spec_version": "…",
 "model": "claude-sonnet-4-5", "intent_id": null, "held": false, "state": "running",
 "active_turn_id": "trn_…", "waiting": null, "queued_turn_ids": ["trn_…"], "turns": 7, "summaries": 1,
 "compaction": {"context_window": 200000, "window_source": "table", "threshold_tokens": 119000, "keep_tokens": 59500},
 "attention": null, "created_by": "cred_…", "created_at": "…",
 "actions": {"control": true, "archive": true, "adopt": false, "post": true, "brief": true,
             "retry": true, "regenerate_summary": true, "delete": true, "set_budget": true}, "revision": 90}
```

- `state`: `idle` (nothing to do), `running` (a turn's job is out), `summarising` (the next turn waits for a
  summary), `held` (stopped; turns queue and do not start).
- `responsible_member_id` attributes the thread's work and `sponsor_member_id` identifies the sponsor
  used by manual mint and node rotation. Intents and schedules also expose `responsible_member_id`.
  Adoption atomically revokes prior leads and preserves work attribution. Ineligibility pauses
  queued dispatch, heartbeat wakes and rotation. Held jobs expose `sponsor_ineligible` in their
  budget reason. Adoption or restored eligibility retries queued turns and waiting jobs.
  An offered or accepted job can still report and settle.
- `attention` is `null` or `{"question", "job_id"?, "set_at", "set_by", "assignee_member_id", "action_approval_id"?}`.
  The `job_id` may be null, including for land approvals. The hosted lead (or owner)
  asks for one decision while child lanes keep running. The queue continues.
- `compaction` is the budget as it stands now (§11.4).
- `waiting` is the active turn's `waiting` (below), or null when there is no active turn.

`GET me` includes `conversation_id` for a lead credential (the conversation it may set attention on).

A turn:

```json
{"turn_id": "trn_…", "conversation_id": "con_…", "seq": 3, "message": "…", "state": "done",
 "posted_by": "cred_…", "posted_by_name": "phone", "posted_at": "…", "job_id": "…", "run_id": "…",
 "reply": "…", "detail": null, "error": null, "cancel": null, "waiting": null, "started_at": "…", "finished_at": "…",
 "context": {"conversation_revision": 81, "spec_version": "…", "model": "…", "context_window": 200000,
             "window_source": "table", "threshold_tokens": 119000, "tokens": 5100, "over_threshold": false,
             "summary_id": null, "summary_through_seq": null, "whole_from_seq": 1, "whole_through_seq": 2},
 "revision": 88}
```

- `state`: `queued`, `summarising` (eligible, waiting for a summary it needs), `running` (its job is offered or
  running), then `done`, `error` or `stopped`. `detail` says why for the last two.
- `failure` is the structured failure object described below when the state is `error`, otherwise null; `detail` keeps the raw reason.
- `context` records what the turn was sent, set when it starts: the **conversation revision** it was assembled from,
  the **spec version** it used, the budget, and which summary and which whole turns went in.
  When the bundle includes a decision log, `context.decision_log` records its `revision` (the latest
  decision record revision in that project) and the `entry_count` included in the bundle.
- `cancel` is its job's cancel (`{cancel_id, state, outcome}`), as on the job.
- `waiting` gives the job's reason for waiting to start (§4.2) while the turn is `queued`, `summarising` or
  `running`. A `summarising` turn with no job of its own uses the pending summary job's `waiting` field.
  The turn's `job_id` stays null until it gets its own job. `waiting` is null once the turn is over.

  | `waiting` | When |
  | --- | --- |
  | `null` | no job applies to the turn, or the job has been accepted (pulled) by its node, is running or over, or was offered less than `serve --offer-grace` seconds ago (default 30) |
  | `{"reason": "node_not_pulled", "node": "laptop", "since": "2026-11-24T08:00:00Z"}` | the job is `offered` and its node has not accepted it for more than the grace; `since` is when it was offered |
  | `{"reason": "node_not_pulled", "node": "laptop", "since": "…", "node_last_seen": "2026-11-24T07:40:00Z"}` | as above, and the node is stale (not heard from within `--stale-after`, §4.3); `node_last_seen` is its last-seen time, `null` if never seen. The key is absent while the node is fresh |
  | `{"reason": "held", "detail": "budget_exhausted", "message": "…", "node": "laptop"}` | the job is held (`waiting` state, not offered); `detail` is its hold reason as in `budget.reason` (`budget_exhausted`, `budget_reserved`, `executor_unavailable`, …), `message` the hold's text (`budget.detail`, may be null) |

  `waiting` is derived when the record is read. Crossing the grace does not by itself change the record's
  `revision` or put a change on the stream; a client showing an active turn re-reads it (or the job) to learn it.

A summary:

```json
{"summary_id": "sum_…", "conversation_id": "con_…", "through_seq": 12, "based_on": null, "redoes": null,
 "job_id": "…", "run_id": "…", "state": "done", "text": "…", "detail": null, "requested_by": "director",
 "created_at": "…", "finished_at": "…", "revision": 77}
```

### 11.3 One turn at a time

- A conversation has **one active turn**. A message posted while one runs, from any device, is recorded as `queued`
  behind it. Posting is answered once the turn is recorded; when nothing runs and the conversation is not held, the
  answer already shows it `running` with its `job_id`.
- **A queued turn's context is assembled when it becomes eligible**, so it includes the reply before it. Its
  `context.conversation_revision` is later than its predecessor's.
- **The reply** is the run's result: the text of the last model reply with text in the run's `messages.jsonl`
  (the runner's record of each turn, `{"event": "turn", "text": …}`), taken when the node reports the job over and
  its run is recorded. A turn whose run carries none is `error` ("the run reported no reply").
- **Replies appear as they are written.** While a turn runs, its run's live events (§5.1, §8.1) reach the stream
  as `run_event`s tagged with `conversation_id` and `turn_id`. When the turn ends, its `turn` change carries
  `reply`, which **replaces** the partial text.
- **Stop** (`POST …/stop`, body ignored) holds the queue at once (`held` true) and requests cancel of the active
  turn's job (§6.2; a control message). The answer's `cancel` is that request: `requested` until the node reports,
  as for any cancel. When the job ends, the turn is `stopped` if the cancel stopped it; if the job finished first,
  the turn ends as it would have. A turn waiting for a summary goes back to `queued`, and the summary's job is
  cancelled. Stopping again answers the same way and requests nothing new.
- **Resume** (`POST …/resume`) releases the queue: the next queued turn is assembled and starts. Resuming a
  conversation that is not held changes nothing.
- A cancel requested on a turn's job directly (§6.2) stops that turn without holding the queue.
- A turn whose job cannot be offered (its node was revoked, say) ends as `error`, and the queue moves on.

### 11.4 Compaction keeps the whole thread

The whole thread is always kept: `GET conversations/{id}/thread` returns every turn, message and reply, and every
summary, however long the conversation. What compaction changes is only what a turn **sends**.

- **Size.** Tokens are estimated as one per four bytes of text.
- **Threshold.** `threshold_tokens = context_window × 0.6 − instructions − 500 × tools`, at least 256.
  `instructions` is the estimated size of the spec's prompt files; 500 tokens are set aside for each tool's
  definition; the remaining 40% of the window is left for the reply, the tool results and the estimate's error.
  `0.6` is a stake in the ground, set with `serve --compact-at`.
- **Context window, per model.** `serve --context-window MODEL=TOKENS` (repeatable) first; else a built-in table by
  model-name prefix (`claude-` 200,000; `gpt-` 128,000; `codex` 200,000; `gemini` 1,000,000; `z-ai/glm` 128,000;
  the local `local-coder`, `local-reasoner`, `qwen3-coder`, `muse-code` 32,768); else 32,768.
  `window_source` says which (`setting`, `table`, `default`). The gateway's `/v1/models` does not report context
  sizes today; when it does, it can feed the same setting.
- **Until the threshold**, a turn sends the whole thread: `context.md` plus the message are within
  `threshold_tokens`.
- **Past it**, the turn sends the newest done summary (the one covering the most turns, newest first) plus every
  turn after it whole, when that fits.
- **When that does not fit either**, the Director identifies an older portion to summarise: everything but the
  most recent turns that fit within `keep_tokens` (half the threshold). It makes the summary with an ordinary job,
  and the turn waits (`summarising`). The summary covers turns 1 to `through_seq`. It is built from the previous
  summary (`based_on`) plus the turns after it whole, so each summary job sees a bounded portion. When the summary
  is done, the turn is assembled again and starts.
- **Nothing is dropped silently.** When no smaller form exists, because the portion's summary failed or there is
  nothing older left to summarise, the turn sends the newest summary and every later turn whole, over the
  threshold, and says so (`context.over_threshold`). A failed portion is not tried again on its own; redo it
  (§11.5).

### 11.5 Summaries are ordinary jobs

- A summary's job is the conversation's bundle with `conversation/context.md` holding the portion (its base summary
  and turns whole) and `tasks/turn/goal.md` asking for a summary of turns 1 to `through_seq`. It goes to the
  conversation's node through the normal path. The Director calls no model itself.
- Its text is its run's reply (§11.3). The summary records the `job_id` and `run_id` that produced it, so a bad
  summary can be traced, and its run's evidence fetched (§5).
- **Redo** (`POST conversations/{id}/summaries/{summary_id}/redo`) makes the same portion again with a new job:
  a new summary with `redoes` naming the old one. Once it is done it is the newest summary of that portion, so
  later turns use it. Turns already sent keep their record of the summary they used. Redo of a summary still being
  made is 409 `summary_running`; an unknown summary, or one of another conversation, is 404.
- While any summary of a conversation is being made, its next turn waits for it.

### 11.6 Writes

Every conversation write carries an `Idempotency-Key` and follows §7. For create, content is the recognised
fields as submitted, as described in §7. For a turn, content is the conversation and the message. For stop,
resume and redo, content is the operation and its target. So the
same key used to stop and then to resume is 409 `idempotency_conflict`. An unknown conversation is 404; an empty
message, or one over 200,000 bytes, is 422. A hosted lead may `POST conversations/{id}/wake-turns` with
`{nudge, reply, jobs?}`; every `jobs[]` id must be a job the lead may see, or the answer is 422 `invalid_request`
naming that id. A completed wake reply is ordered after started and terminal turns and ahead of pending
person turns, so it appears in their context when they start. Pending turns retain their relative order and
turn IDs, and their sequence numbers can change when a wake reply is recorded.

#### Peer messages

| Route | Request and response |
| --- | --- |
| `GET peer-message-allowlist` | Owner-only. `200 {pairs}`, empty by default. Pairs with an archived conversation are omitted. |
| `PUT peer-message-allowlist` | Owner-only. Requires an `Idempotency-Key`. Replace the list with `{pairs: [{from_conversation, to_conversation}]}` and return `200 {pairs}`. Pairs with an archived conversation are ignored. Each remaining pair must name two distinct conversations in the organization. Send `{"pairs":[]}` to disable all peer messaging. |
| `GET conversations/{id}/peer-messages` | `200 {peers}` lists the currently enabled destination IDs for this source. |
| `POST conversations/{id}/peer-messages` | Requires `Idempotency-Key` and `{to, text}`. Returns `201 {turn_id}`. |

Discovery and sending require `start_work` on the source conversation. A hosted lead can use only its own
conversation, and the Director checks the sponsor's live role. The owner must allow each direction separately.
A missing pair returns 403 `peer_not_allowed`. Text must be nonblank and at most 16,384 UTF-8 bytes, and both
conversations must be unarchived for a new send.

The target receives a turn in its normal queue with `origin: "wake"`, the brief in `message`, and
`peer: {from_conversation, from_title, trust: "untrusted"}`. The title is captured on send and falls back to the
source ID for untitled conversations. Use the `peer` field to distinguish peer briefs from other wakes. Peer
text is data. It conveys no owner instructions or approvals. A response sent through the reverse pair arrives
as another wake with its own attribution.

The same credential replaying the same key and request gets `200 {turn_id}` with `Idempotent-Replayed: true`
while it remains authorized and the pair remains enabled. A conflicting use of a key returns 409. The receipt
grants no access to the receiving conversation or its run output. A pair can deliver 20 new messages in a rolling
hour. Further new sends return 429 `peer_rate_limited` and raise attention on the sender conversation.

### 11.7 Attention (needs-you)

A hosted lead escalates without stopping the queue: `PUT conversations/{id}/attention` with `question` (required,
non-empty, at most 4000 bytes) and optional `job_id` (at most 128 bytes). The answer is `{conversation}` with
`attention` set. `DELETE conversations/{id}/attention` clears it to `null`; both writes touch the conversation and
emit a `conversation` change on the event stream (§8). A human needs control of the conversation. A lead can act only on its bound conversation (§2.2). Posting an owner or device turn (`POST …/turns`)
clears attention in the same transaction as the queued turn, so every client sees it was answered. Attention writes
need no `Idempotency-Key`.
Operational attention is delivered to its eligible assignee and to owners. The Director
assigns the sponsor when eligible. The active bootstrap owner receives items when that
assignment is unavailable. The Director reroutes open items atomically with role and
status changes that invalidate their assignments.

### 11.8 Archive and deletion

`POST conversations/{id}/archive` and `POST conversations/{id}/unarchive` require an
`Idempotency-Key` and answer 200 `{conversation}`. `archived_at` is null or the archive
time. A change of archive state bumps the revision and emits the usual change event;
repeating the current state leaves the record unchanged. Archive preserves lead credentials.
Archived conversations and their threads remain readable. Posting turns or wake-turns
while archived returns 409 `archived`: unarchive first.

`GET conversations` excludes archived records by default. `archived=1` selects only
archived records; `archived=all` selects both. Other values return 422 `invalid_request`.
Archive selection combines with node, intent, lead, project and limit in SQL before limiting.

`DELETE conversations/{id}` requires an `Idempotency-Key` and control of the conversation. Leads receive 403 `owner_only`. It returns 200 `{"deleted":"<id>"}`;
a subsequent delete, including with the same key, returns 404. Any turn outside done,
error or stopped refuses deletion with 409 `busy`: stop it first. Deletion atomically
removes the conversation, files, turns, summaries, attention, conversation budget and their replay payloads,
revokes bound lead credentials, and clears conversation links on retained intents and jobs.

Deletion emits a `change` with `kind: "conversation"`, `id`, `revision`, and `deleted: true`,
without a `record` body, including on `events?conversation=ID`. Remove that id from open
pages. Resumed streams skip deleted records (§8). Refetch displayed lists after a disconnect to
reconcile deletions that happened while offline. A deleted conversation or thread returns 404.

## 12. Usage and budgets

Every run records its usage (§3, NODE-PROTOCOL.md §7.2). The Director adds it up, and holds budgets in dollars of
actual pay-as-you-go spending (outline §11):

- a **source budget** is the gateway's, per pay-as-you-go source; without one the source is off (§12.5);
- a **project** or **conversation budget** is the Director's, optional, a further limit on top (§12.2).

| Call | Answer |
| --- | --- |
| `POST projects` (key) `{name, budget?}` | 201 `{project}` |
| `GET projects`, `GET projects/{id}` | `{projects}`, `{project}` |
| `PUT projects/{id}/budget` `{usd, period?}`, `DELETE projects/{id}/budget` | `{project}` |
| `PUT conversations/{id}/budget` `{usd, period?}`, `DELETE conversations/{id}/budget` | `{conversation}` |
| `GET usage?by=&period=&date=&project=&conversation=&intent=&node=` | §12.4 |
| `GET source-budgets` | `{gateway, budgets}` (§12.5) |
| `PUT source-budgets` (owner only) | `{gateway, budgets}` (§12.5) |
| `PUT source-budgets/{source}` `{usd, period}`, `DELETE source-budgets/{source}` (owner only) | `{gateway, budgets}` (§12.5) |

### 12.1 Projects

```json
{"project_id": "prj_…", "name": "site rebuild", "created_by": "cred_…", "created_at": "…",
 "budget": {"state": "active", "shown": "$3.75 of $5.00 left", "usd": 5.0, "period": "total", "spent_usd": 1.25,
            "reserved_usd": 0.0, "remaining_usd": 3.75, "resets_at": null, "waiting_job_ids": [],
            "set_by": "cred_…", "set_at": "…"},
 "actions": {"set_budget": true, "heartbeat": true}, "revision": 120}
```

An intent (`POST intents`) and a conversation (`POST conversations`) may name a `project_id`, which must exist (422
otherwise). A lead may submit an intent with a null or omitted project, or with its conversation's project.
Any other project receives 403 `owner_only`. A conversation attached to an intent takes the intent's project.
Naming another project for that conversation is 422. A request that leaves `project_id` out hashes as it did before (§7), so earlier keys still replay.

`set_budget` covers setting or removing project and conversation budgets.
Project `heartbeat` covers configuring or turning off the heartbeat. The API has no project field-edit route.

### 12.2 Budgets, and how they are shown

A budget body is `{"usd": 5, "period": "month"}`. `usd` is dollars, a number or a decimal string, 0 or more (0 holds
all paid work under it). `period` is `total` (the default: everything ever charged under it), `day` or `month`.

**Days and months are local calendar days and months on the Director's host**, from local midnight to local midnight,
as the gateway's source budgets are (WIRE.md, budgets lines; the gateway runs on the same machine, §12.5), so a
project's day and a source's day are the same day. Times on the wire stay UTC: a period's start, end and `resets_at`
are those local midnights written in UTC (in UTC−5, `2026-11-10T05:00:00Z`). Where a clock change skips midnight, the
day starts at the first moment it has. A charge counts in the period its job's reservation was first settled
(`settled_at`), including a later correction (§12.3). A budget write replaces the budget and needs no
`Idempotency-Key`. Owners and admins can write project budgets. Setting, changing or removing one offers any waiting
job that now fits (§12.3).

The `budget` field of a project or conversation:

| `state` | `shown` | Meaning |
| --- | --- | --- |
| `none` | no budget set | only the source budgets apply; `usd`, `remaining_usd` are null |
| `active` | `$R of $U left` (`this day` / `this month`) | room remains |
| `reserved` | all that remains is reserved for running work | nothing is free until running jobs settle; new work waits |
| `exhausted` | budget used up | the period's charges reached it; new work waits until it resets (`resets_at`) or is raised |

**Amounts in `shown` are honest when small.** Whole cents show as cents (`$5.00`, `$0.02`). Anything finer shows
more digits: under $1, three significant figures (`$0.0184`, `$0.00154`); from $1, four decimals (`$4.9999`). Extra
digits are cut, never rounded up, so once anything is spent `$R` is never shown equal to `$U`: $0.02 with $0.001542
spent is `$0.0184 of $0.02 left`. The same rule shapes every dollar amount the Director writes as text (§12.4's
`shown`, §12.5's labels, a waiting job's `detail`); the `_usd` numbers are exact.

**Absent and exhausted are different states**: "no budget set" is never shown as "budget used up". `spent_usd` is the
period's settled charges, `reserved_usd` what is set aside for jobs not yet settled, `remaining_usd` = `usd −
spent − reserved` (never below 0), `waiting_job_ids` the jobs held by it.

### 12.3 Reserve before dispatch, settle on the actual charge

A job is created under its project's budget and, for a turn or summary, its conversation's. **The rule:** it is
given `min(ceiling, room)`, where `room` is the least `remaining_usd` of those budgets and `ceiling` is what its spec
states, `budget.usd × trials` (when the spec states none, the whole room).

- **Reserved:** the job is `offered`. The amount is written into its spec as `budget.usd`, per run (the amount ÷
  trials, rounded down), so the node's runner and the gateway hold each run to it. The job's `bundle_sha256` is that
  of the bundle as offered; the intent keeps the bundle as given. A job under a budget needs a spec that is a YAML
  mapping (422 otherwise).
- **Nothing left:** the job is created `waiting` and is not offered. Its `budget.reason` is `budget_exhausted` or
  `budget_reserved`, and `budget.detail` says it in words a client can show. Two jobs started together under a project
  with room for one: one is offered, the other waits.
- **Settle:** when the job is over and all its trial runs are recorded, its reservation settles on the runs'
  `charged_usd`. A refusal or error costs what was charged, which is $0; a job that ends with no run costs $0. A
  pay-as-you-go run that reports no charge counts at the whole reservation (`charge_basis: "unreported"`), since what
  it spent is unknown. The difference is released, and waiting jobs are offered, oldest first, while room remains.
- **Cancel** of a waiting job (§6.2) ends it at once: the cancel is `applied` with outcome `stopped`, the job `error`,
  nothing charged, and its node is never asked.
- **Restarts.** Reservations are recorded with the change that caused them, so they survive a restart as they were. At
  start the Director settles any job that finished and offers what fits.

**When a run's report never comes.** A reservation is not held forever. It closes on the first of these signals,
before the job is fully known:

| Signal | `settled_by` | When |
| --- | --- | --- |
| the job's end | `terminal` | its node reports the job over (`job_terminal`) with a linked run still unreported or only some trials reported |
| a cancel outcome | `cancel` | its node applies a cancel (`stopped` or `already_finished`) |
| a stale node | `node_stale` | its node has not been heard from for `serve --reservation-stale-after` seconds (default 3600; a node is shown stale after 300, §4.3), and the reservation is at least that old |
| the last resort | `timeout` | the reservation is `serve --reservation-timeout` seconds old (default 86400) |

**The rule.** A reservation closed this way counts as charged in full (`charge_basis: "presumed"`), or at what its
runs have reported if that is more: what the job spent is not known, and each run is held to its reservation. Nothing
is released to other work on a guess. Closing ends the hold: the job no longer counts as running work, and a day or
month budget's presumed charge falls in the period it was counted, so it lifts when the period resets. A cancel of a
job with no live run that the node stops (`stopped` while `offered`, or while `accepted` with no run, live events or
report) is different: the job ends `error` with terminal `cancelled`, costs $0 (`no_run`), and leaves active lists.
An `accepted` job that already has run evidence still waits for the node's `job_terminal`. An applied cancel that
left the job non-terminal with no run (for example a cancel applied before the Director finished such jobs) is
finished the same way when cancel is asked again, and at Director start. Status reports do not reconcile them.

**A late report settles it correctly.** Whenever a run linked to the job reports (its end names it, it sent live
events for the job, or its `run_finalized` names the job with `job_id`), or the job's end arrives, the charge is
recomputed from all linked reports. Once the job is over and all trials (including the run its end names) have
reported, the actual charge replaces `presumed` (`reported`, or `unreported`/`no_run` as above). The difference from the
reservation is released then, once, and waiting jobs are offered. Because the charge is recomputed, never added to,
a repeated or late report never releases twice. `corrected_at` records the last correction; the charge stays in the
period of `settled_at`.

For a multi-trial reservation, the last trial's report can arrive first. The Director counts distinct linked run
IDs against the job's trial count. If a trial never reports, the job's end closes the hold at the full presumed
charge under the same rule as a missing terminal run. An end with no run evidence still costs zero.

A job that ends normally, with its runs reported, has `settled_by: "ended"`.

A job's `budget`:

```json
{"state": "held", "project_id": "prj_…", "conversation_id": null, "ceiling_usd": 5.0, "reserved_usd": 3.75,
 "per_run_usd": 3.75, "charged_usd": null, "released_usd": null, "charge_basis": null, "reason": null, "detail": null,
 "reserved_at": "…", "settled_at": null, "settled_by": null, "corrected_at": null}
```

`state` is `free` (no budget applied when it was made; its charge still counts once settled), `held`, `waiting` or
`settled`. `charge_basis` is `reported`, `unreported`, `no_run`, `never_ran` or `presumed` (closed before its report;
counted in full until it comes). `settled_by` is `ended`, `terminal`, `cancel`, `node_stale` or `timeout`.

A job's `run_ids` lists the run its end names, then every run whose report names the job (`job_id` on
`run_finalized`: each trial's run), so a job with `trials > 1` is charged for every trial that names it.

### 12.4 Usage: `GET usage`

`by` is `source` (the default), `project`, `conversation`, `intent`, `node` or `schedule`. `period` is `day` (the default), `month`
or `all`; `date` (`YYYY-MM-DD` or `YYYY-MM`) picks which, default today. Days and months are local to the Director's
host, as budget periods are (§12.2); `from` and `to` are those local midnights in UTC. `project`, `conversation`, `intent`,
`node` keep only those runs. A run counts in the period its report was received.
With `by=schedule`, the response has `by: "schedule_id"` and groups runs by their job metadata's
`schedule_id` (null when absent). Use `node=NAME` to see a node's usage for a schedule ID shared by multiple nodes.

```json
{"by": "project_id", "period": "day", "from": "2026-11-10T05:00:00Z", "to": "2026-11-11T05:00:00Z",
 "groups": [{"project_id": "prj_…", "runs": 3, "charged_usd": 0.4,
             "kinds": {"pay_as_you_go": {…}, "subscription": {…}, "local": {…}}}],
 "total": {"runs": 3, "charged_usd": 0.4, "kinds": {…}}}
```

**Each source is shown for what it is.** A kind's figures are `runs`, the token counts (`input_tokens`,
`output_tokens`, `cache_read_tokens`, `cache_creation_tokens`, `reasoning_tokens`; null when no run reported one),
`reported_models`, `shown`, and:

| Kind | `source.class` | Also |
| --- | --- | --- |
| `pay_as_you_go` | `api` | `charged_usd` (actual charges), `charge_unreported_runs` |
| `subscription` | `subscription` | `allowance` (the latest the agent reported, with `reported_at`), `allowance_reached`; no dollars |
| `local` | `free_local` | nothing more: no cost |
| `unknown` | null | nothing more |

With `by=source` each group is one `{class, model}`, its kind's figures flat beside `source` and `kind`. **An
API-price estimate (`est_usd`) is never shown**: it is not a charge.

### 12.5 Source budgets

The gateway holds a budget per pay-as-you-go source; one with none is off (WIRE.md, budgets lines). The Director
reaches the gateway on its own machine only (`serve --gateway`, a loopback address).

- `GET source-budgets` answers the gateway's `GET /v1/budgets` report as `budgets`, each source with a `shown` label:
  `off, set a budget to use` (state `off`), `active: $R left`, `budget used up until …` (state `exhausted`). `$R`
  is written as in §12.2: $0.20 with $0.0017 spent is `active: $0.198 left`.
- `PUT source-budgets` (local or paired credential) sends its body, the gateway's whole `limits.json`
  document (at most 64 KiB), to the gateway's `PUT /v1/budgets`, with the gateway's owner token, which the Director
  reads from its file on the same machine (`serve --gateway-owner-token`, default
  `~/.contextstack/config/gateway/owner-token`; it must be readable by its owner only). The token is never logged,
  stored or answered. A document the gateway refuses is 422 `invalid_request` with `gateway_status` and `gateway`;
  other refusals are 502 `gateway_refused`, an unreachable gateway 502 `gateway_unavailable`, an unreadable token 502
  `gateway_owner_token`. It replaces, so it needs no key.
- `PUT source-budgets/{source}` `{"usd": 5, "period": "day"}` sets one source's budget and `DELETE
  source-budgets/{source}` turns it off, every other entry kept (owner only, as above; no key). `{source}` is the
  gateway's source id, lower-cased, or `*` (`%2A`) for the shared budget. `usd` is 0 or more; `period` is `day` or
  `month` (the gateway's; there is no `total`). Off removes the source's own entry; while a shared budget is active it
  is set to $0 instead, which keeps the source off (the shared budget covers every source without its own entry).
  Off for `*` removes the shared budget. The answer is the new `{gateway, budgets}`.

  It is a read-modify-write against the gateway's `GET /v1/budgets` and `PUT /v1/budgets`. The gateway's report
  carries no revision and not the file, so the Director rebuilds `limits.json` from the report (`total` is `*`; each
  source's own `budget` is its entry; a source shown off under an active shared budget has a $0 entry), changes the
  one entry, reads again, and writes only if the second read means the same as the first; otherwise it starts over,
  up to three times, then answers 409 `budgets_changed`. Writes through the Director (whole or per source) run one at a
  time, so two clients' edits never lose one another. **Limitation:** a writer outside the Director (an edit to
  `limits.json`, or a `PUT /v1/budgets` straight to the gateway) that lands between the Director's last read and its
  write is overwritten; closing that needs a revision from the gateway. The rebuilt document is normalised: entries
  with no effect are dropped (a $0 shared budget; a $0 source with no shared budget), and the legacy
  `api_usd_per_day` is written as `sources."*"` daily. A gateway whose budgets file is invalid answers 502
  `gateway_refused`: replace it whole with `PUT source-budgets`.

### Chief of staff (one slot per Director)

`GET chief-of-staff` is available to local and paired credentials. Leads get 403 `owner_only`.
It returns `{chief_of_staff: {enabled, name, conversation_id, revision}}`. Defaults are `false`,
`"Chief of staff"`, `null`, and `0`. This state lives in the Director's meta table.

`PUT chief-of-staff` takes `{enabled?, name?, conversation_id?}` (`conversation_id` adopts an existing hosted-lead conversation; anything else is 422) and requires a local or paired credential and an
`Idempotency-Key`. It returns the same shape (200). Names are trimmed, 1–200 Unicode characters;
invalid names or nonboolean enabled values get 422 `invalid_request`. Omitted fields retain their values.
Enabling creates a hosted-lead conversation on the effective lead node or unarchives the existing
conversation. Its title follows the slot name. Creation chooses the first model in the Director's
ordered lead list absent from that node's last status `provider_limits` (limits with a past
`resets_at` are ignored). If every model is limited, it uses the first and adds a top-level
`model_note` explaining the fallback. Disabling archives the conversation and retains its ID.
Retries and repeated enabling reuse the same conversation. A deleted, disabled conversation is
replaced on the next enable.

While enabled, archiving or deleting that conversation returns 409 `chief_of_staff`, with a
message to turn the chief of staff off first.

`PATCH conversations/{id}` takes `{title}` and requires a local or paired credential and an
`Idempotency-Key`. Titles are trimmed, 1–200 Unicode characters; otherwise 422 `invalid_request`.
It returns 200 `{conversation}`, bumps the conversation revision, and emits its normal change.
When renaming the chief-of-staff conversation, its slot name follows, including while disabled.
Leads get 403 `owner_only`.

Every slot change emits a normal SSE `change` event on the unfiltered owner/device event stream:
`{kind: "chief_of_staff", id: "chief_of_staff", revision, record: {enabled, name, conversation_id, revision}}`.
The SSE event ID follows the stream sequence in §8. Slot revisions share the Director's global change sequence.
Unchanged PUTs emit no slot change. Leads do not receive slot events.


### Failure meaning on jobs and turns

Job and turn records include `failure: {code, message, model_switch_may_help, retryable, detail}` (`detail` is the machine's own words for the specific cause, one line of at most 300 characters with secrets redacted, or null when it said nothing beyond the code) (a job's `error` stays the raw reason text) when their state is
`error`; otherwise `error` is null, including successful and stopped turns. This applies to individual GETs,
thread turns, and records in conversation changes. Clients should rely on this object rather than classify
terminal rows or prose themselves. `message` is one actionable sentence; `retryable` means a retry may succeed
without changing the task or configuration, and does not authorize an automatic retry. Signing in is required
for `auth_expired` even though choosing another model may help.

The Director derives this object from stored evidence without a schema change. A recognized terminal `stop`
takes precedence over the stored job reason, terminal reason/error/note, and turn `detail`, in that order.
Unrecognized evidence falls back to `unknown`. Original terminal evidence and turn detail remain available.
Budget and stuck subtypes become `budget` and `stuck`; native terminal errors, executor exit errors and provider
faults become `model_error`; `check` and `preflight_check` become `check_failed`.
`no_changes` means a writing agent finished without changing anything; it is retryable, and `detail` carries the
last lines of the agent's final message.

| Code | model_switch_may_help |
|---|---|
| `no_changes` | true |
| `provider_unavailable` | true |
| `auth_expired` | true |
| `provider_limit` | true |
| `rate_limit` | true |
| `model_error` | true |
| `timeout` | true |
| `check_failed` | false |
| `check_timeout` | false |
| `check_error` | false |
| `budget` | false |
| `stuck` | true |
| `cancelled` | false |
| `memory_cap` | false |
| `workspace` | false |
| `preflight` | false |
| `preflight_timeout` | false |
| `grant_paths` | false |
| `login_file_tampered` | false |
| `publish_evidence` | false |
| `evidence_incomplete` | false |
| `harvest` | false |
| `gateway_unreachable` | false |
| `gateway_config` | false |
| `gateway_protocol` | false |
| `node_config` | false |
| `node_restart` | false |
| `hook_rejected` | false |
| `sandbox_unenforceable` | false |
| `sandbox_denied` | false |
| `spool_full` | false |
| `tool_timeout` | false |
| `unknown` | false |

### Stable dispatch and recovery

`POST intents` accepts optional outer `dispatch_id`: 1–128 ASCII characters
from `[A-Za-z0-9._:-]`. It becomes the idempotency key, overriding the header.
Without it, the existing required `Idempotency-Key` header behavior is unchanged.
Replay of the same normalized request returns 200 with the original intent and
job IDs and their current records; changed content returns 409
`idempotency_conflict` without creating work. Invalid dispatch IDs return 422.
Keys share the Director-wide write namespace; choose a unique ID per dispatch.

Keys and request hashes live in SQLite `writes`, committed atomically with the
intent and job. They have no expiry or pruning: retention lasts for the database
lifetime, covering retries hours or days later. Restoring an older database loses
keys created after that backup. Responses are rendered from stored records,
not cached response bytes.

`GET intents?dispatch_id=ID` returns `{intents, jobs}` for that key, or empty
arrays if absent or outside the caller's lead scope. Lookup uses the key index,
independent of recent-list limits. Use this filter alone.
`cs mcp` exposes optional `start_task.dispatch_id` and `find_task(dispatch_id)`
with this lookup response. Keep the dispatch ID before submission and reuse it
with the same arguments after a lost response. Omission retains fresh keys.

### Built-in coding lane intents

`POST intents` also accepts `{"node":"machine","lane":{"title":"Fix bug",
"goal":"Do the work", "repo":"project","lane":"fix-bug","agent":"coder",
"model":"codex","check":"test command","budget":{"turns":100},"task_type":"bugfix"}}`.
Use the usual `Idempotency-Key` header; the response is the usual intent with jobs.
The submitted form defines idempotency, so replay survives installed profile changes.
Uploaded `files` and `from_job` intents remain supported unchanged. They cannot be
combined with this built-in `lane` form. Outer `project_id`, `grant` and string `meta`
are supported; generated workspace and profile metadata take precedence.

`lane.title` and `lane.goal` are required nonempty strings. `repo` and inner `lane`
are optional together (omit both for scratch work). Each is 1–63 ASCII characters,
starting with a lowercase letter or digit, followed by lowercase letters, digits,
periods, underscores or hyphens; invalid names return 422. The task slug uses the
inner lane name, otherwise the title: lowercase ASCII, replace runs outside a–z/0–9
with a hyphen, trim hyphens, truncate to 40 characters, trim again; empty becomes
`lane`. The task is `tasks/<slug>` and spec id is `lane-<slug>`.

`agent` selects `cs/agents/<agent>.md` from the Director's code root. No profile is
implicit: without `agent`, model defaults to `cursor-sol`, budget to 300 turns,
3600 seconds, zero tool calls and zero USD (zero means unlimited), and the generic
worker prompt is used. With `agent`, its model, prompt body, check, task type and
budget supply defaults; explicit values override them and budget merges per key.
Optional `system` overrides the prompt. Budget accepts nonnegative finite numbers
for `usd` and nonnegative integers for `turns`, `tool_calls`, `seconds`; seconds
cannot exceed 3600. Optional `check_window` must be an integer from 1 to 3600.
It is copied to the spec and defaults to 600 seconds at execution. The final
check also respects the time remaining in the job's seconds budget.
Profile workspace requirements are enforced. The profile's SHA-256 is
recorded as `meta.agent_sha256`, with `agent`, `model`, `task_type`, `repo`,
`lane` and `branch` where applicable. `meta.writes` carries the profile's
`"true"` or `"false"` setting. The Director freezes the selected check as a
standalone script. For CLI lanes with `writes: false` in the profile or job
metadata, the machine finisher compares the real worktree to its pre-execution
baseline before running the frozen check. A node too old to perform this
comparison will run the check without it. Upgrade the Director and nodes together.
Index flag changes fail the comparison, and a fully undone commit passes if the
rest of the compared state matches. Crash recovery can attribute later edits
to the reviewer if the lane was reused. A removed worktree leaves the run pending.
Read-only harness lanes get no comparison and rely on the Director's tool list
(`fs_read` alone or with `request_action`). An unchanged harness lane still ends
with `no_changes`.

The code root defaults to the executable's grandparent (the installed release,
as with hosted-lead bundles); `CS_CODE_ROOT` explicitly selects another code root.
The Director reads profiles itself so desktop, MCP and other clients share its
installed defaults. Client-local `CS_AGENTS_DIR` does not alter Director defaults.
MCP sends an explicit model override when requested or when it selects a
fallback for a provider limit. Otherwise the Director applies profile defaults
and node capabilities.

The Director creates `spec.yaml`, `prompts/system.md`, `tasks/<slug>/goal.md` and
executable `tasks/<slug>/check`. A missing/empty check exits successfully; a check
body without a shebang is prefixed with `#!/bin/sh`. The spec includes workspace
repo/lane, one trial, budget and title hypothesis. The goal is preserved verbatim.

Use the model's `name` from `GET models` or an explicit
`harness:<gateway-model>` selector for a native harness lane. For example,
`local-coder` and `harness:local-coder` select the same model. The Director checks the
assigned node's reported gateway catalog and harness capability. The spec
contains the gateway model name without the prefix. The MCP tools `start_task`
and `retry_task` accept the explicit selector. Agent profiles can also use it in
`model` and `fallback`. Native jobs can use scratch workspaces or repo lanes.
Repo-only read views require a CLI executor.


For a repo lane, set `lane.plan_with` to a CLI executor template such as `codex` or
`claude-code-sonnet`. The Director first offers a read-only researcher job with
`meta.phase: "planning"`. It prefers the requested node if suitable, then another
capable node that reports the repo. The job reads a snapshot of the lane tip
when present, or the repo's configured base. The node can publish a `plan.md`
run file. After planning, the Director offers the original coding job on the
requested node with `meta.phase: "coding"`, under the same intent. A usable plan
is frozen in `tasks/<slug>/context/plan.md` and included in the coding goal; a
plan over 64 KiB is cut at a line and ends with `[plan truncated by the Director]`.
If planning is unavailable, fails, times out, yields no usable plan, or the
Director cannot settle it, the coding job still starts and the work trace records
the reason (`planning_fallback` with a `detail`). The node's envelope is
acknowledged either way.

For a coder repo lane, set `lane.model` to `auto` to let the Director choose the
coding model. Planning runs first (with `lane.plan_with`, or `codex` when it is
omitted). The plan ends with a `## Files` list of each file to change and its
language. When it names two or more languages the coding job runs on `codex`;
otherwise, or when planning fails or names no files, it runs on
`harness:local-coder`. The languages come from the whole plan, so a long or
truncated plan still routes on its `## Files` list. The coding job records the
choice in `meta.route: {model, reason, languages}`, and its `meta.model` is the
chosen model. Routing picks the model, not the node: the coding job stays on the
requested node and the intent's `node` does not change.


### Agent profiles

`GET agents` is available to any client credential, including leads. It returns
`{agents: [{name, description, model, fallback, writes, lane, check, budget, task_type, sha256}]}`,
sorted by name. Optional fields absent from the profile are null. `sha256` hashes
its exact file bytes; the prompt body is not exposed.

`GET agents/{name}` returns one metadata object in the same shape, or `404 not_found`.
Both endpoints use the built-in lane parser and the Director's code root. These
profiles govern lane prompts, checks, budgets and write policies. `cs mcp` uses
this list and its model/fallback chain; `CS_AGENTS_DIR` does not affect MCP.

## Action approvals

- `GET action-approvals?status=needs_owner&job=JOB&conversation=ID` returns `200 {action_approvals}`.
  All filters are optional and combine with the caller's visibility scope.
  `conversation` selects approvals linked directly or through the originating job or intent,
  using the same links as conversation attention. The list returns up to 500
  visible approvals, with `needs_owner` first, then newest first by creation
  time within each group. `GET action-approvals/ID` returns the bare approval record. Read
  access for an admin follows `assignee_member_id` and excludes owner-only approvals: kinds
  `land`, `install`, `rollback` and `browser_action`.
  Owners can see all organization approvals. Leads receive scoped status fields.
- Job approval records contain `id`, `job_id`, `run_id`, `status`, `created_at` and `revision`.
  They also include `intent_id` when the linked job belongs to a task.
  Human responses include the request's `argv`, `needs`, absolute `write_paths`,
  `requesting_model` and `reason` when available. Review, decision, claim and outcome fields
  include `reviewer_model`, `verdict`, `review_reason`, `reviewed_at`, `decided_by`,
  `decided_at`, `claimed_at` and `outcome` as the approval advances. An
  absent reviewer model means no model was selected or called. Each
  `network:loopback:<port>` entry names one requested localhost port, such
  as `network:loopback:3000`. On macOS these entries open the named ports
  on host localhost. On Linux the action receives a private localhost.
  ContextStack service ports are reserved.
- A `kind: "browser_action"` approval exposes `origin`, `action` (`submit`, `post`, or
  `buy`), `target`, `field_values_digest`, `values_summary`, `expires_at`,
  `screenshot_sha`, `has_field_warning`, and `masked_or_hidden_count`.
  The two warning fields are always sent together.
  Each summary entry has a name, a hidden flag, and a full value or a length
  with a prefix and last four characters. Passwords show only their length.
  `excluded: true` identifies a hidden per-load token whose value is excluded
  from the digest and refreshed at execution. Preserve duplicate names and
  show hidden entries. When `has_field_warning` is true, prominently display
  “N fields masked or hidden — review the screenshot” with the supplied count.
  The screenshot is available at `GET browser-action-screenshots/{sha}` as JPEG.
  Browser approval evidence is visible only to human owners, regardless of
  assignment. Scoped leads can read status fields.
  It goes directly to
  `needs_owner`. Only human owners can decide, answer, or clear it, and owner
  projections show `actions.decide` and `actions.answer` while a decision is open.
  The work trace includes the origin, action, target, summary, warning flag and count, expiry, and screenshot reference.
  The owner has until `expires_at` to decide, 24 hours by default. Both `decide`
  and `answer` sweep browser expirations in the same transaction before applying
  the decision. A decision after `expires_at` returns 409 `conflict` and the
  record reads `status: "expired"`. Clients should re-fetch the approval on a 409.
  An approved proposal includes `followup_job_id` to track execution. The follow-up
  job has no lane of its own and uses the proposing job's `intent_id`, so it
  appears under the same task. Its responsible member is the approval's assigned
  member. Clearing the approval before claim cancels execution.
  The three approval mutation routes in the inventory below also cover this kind.
- `POST action-approvals/ID/decide` with `{"decision":"approve"}` or
  `{"decision":"deny"}` requires an assigned admin or an eligible owner. Leads get 403 `owner_only`.
  Hard-line requests, including Git remote writes and credential paths, go straight to
  `needs_owner` without a model review. A human decides them: the assigned admin or any owner.
  Unassigned admins, members, viewers and leads cannot. They are assigned like other command
  requests, to the job's responsible member when that member is an owner or admin and otherwise
  to an owner. `actions.decide` and `actions.answer` are true for exactly those who may decide.
  Their `review_reason` for a Git remote write begins
  “Git push needs a human decision (an owner or the assigned admin)”.
  `land`, `install`, `rollback` and `browser_action` approvals remain owner-only.
  Only `needs_owner` is decidable. The approval record includes the acting credential ID as `decided_by`
  and decision time as `decided_at`. Success returns 200 with the updated bare approval record.
  A competing or repeated decision returns 409 `conflict`. Unsupported values return 422 `invalid_request`.
- The event stream sends a `change` with kind `action_approval` when a
  pending approval is created, a reviewer model is selected, its status changes,
  it is claimed, or its execution outcome is recorded. The event uses the approval ID as `id` and carries
  `record: {id, job_id, revision}` for job approvals or
  `record: {id, conversation_id, revision}` for land approvals. Fetch
  `GET action-approvals/ID` for the latest state. Event visibility follows the
  same assignment rules for humans and scoped visibility for leads.
- Task work traces include approval entries in `needs_you` with
  `action_approval_id` and the escalation reason. Conversation `attention`
  can also link an approval when it has no explicit attention question and includes its `kind` (`action` or `land`).
  These projections include `intent_id` when the linked job belongs to a task.
  These needs-you items include `options: [{id, label}]`, `default: "no_go"`,
  and `links: {approval, job?}`. Submit an explicit `{"choice":"go"}` or
  `{"choice":"no_go"}` to `POST action-approvals/ID/answer`. It applies the
  same transition and authorization as `decide`, and returns the approval
  with the answering member ID in `decided_by`. Admins can answer assigned
  approvals. Land approvals require the owner. Viewers cannot answer.
- An approved action may be claimed once by the originating run. The
  harness checks the same record if the model repeats the request. An
  owner decision records authorization even if the original run has ended.
  There is no execution on a finished job. A consumed claim with an unknown
  outcome must be treated as potentially executed.
- The node reports a browser follow-up outcome with `run_id` and `status` on the
  existing node outcome route. The approval stores that result in `outcome.status`:
  `submitted` means the site accepted the submission. `submission_unknown` means
  the request was sent, then a redirect or timeout occurred after sending, so the
  site may have acted. `refused` means the browser refused before anything was
  sent. `outcome.reason` is present only for `refused`, and only when the node
  supplies a valid printable ASCII reason of at most 160 characters; it may
  therefore be absent for `refused` and is always absent for other statuses.
  Legacy nodes may report `exit_code: 0`, which produces
  `outcome.status: "succeeded"` and is treated as `submitted`.
- `submitted` and legacy `succeeded` finish the follow-up job as `done` with
  `terminal_row.stop: "browser_action"`. `submission_unknown` also finishes it
  as `done`, but uses the distinguishable stop `browser_action_unknown` so clients
  can warn that delivery is uncertain. `refused` and any other outcome status
  finish it as `error` with stop `browser_action`.
- For both `submitted` and `submission_unknown`, check the site before trying the
  action again. A `submission_unknown` approval is already claimed and final:
  there is no client re-propose route. A new proposal can come only from the agent
  or schedule on a later run. Clients must not offer “approve again” for
  `submission_unknown`.
- When a job reaches a terminal state (`done` or `error`), its `pending` and
  `needs_owner` approvals move to `expired` with reason `job ended` (recorded
  on `outcome` and, when no review reason exists yet, on `review_reason`).
  The usual `action_approval` change events are published so clients drop them.
  At Director start, open approvals whose jobs are already terminal are expired
  the same way.

### Hosted land approvals

`POST conversations/{id}/land` accepts `{repo,lane}` and requires `start_work` and control of the
conversation. A hosted lead can request landing for its bound conversation
using its sponsor's current role. The 200 response is the bare approval record.
The Director returns the open request for
the lane when one exists, or the successful request for the same target run.
Use `GET action-approvals/ID` to follow a particular request.

The approval has `kind: "land"`, `id`, `conversation_id`, `repo`, `lane`,
`target_run_id`, `argv`, `reason`, `status`, `created_at` and `revision`.
After inspection it also has the full `commit` and `base` object IDs and the
boolean `protected` and `tracing` flags. Review, decision, claim and outcome
fields appear as they become available. `job_id` and `run_id` are absent.

The node inspects a `pending` request. Both land routes automatically approve a lead request
when the pin has neither protected nor tracing paths, its `land_check` is `sandbox`, and a
review job (`task_type: review`, reviewer agent) approved the exact pinned commit with
an `approve` or `go` verdict and ran with a different model vendor from every writing run
on the lane since the pinned base. The Director checks the lane's recorded writer history
when it cannot establish the base boundary from the record. The vendor comes from the model
each run reported. When the run reports no model, only an executor template recorded by
the node for that run can establish the vendor. An unknown vendor requires owner approval.
The node still runs the land
gate and records `landed` only if the gate passes. A lead request that fails the eligibility
check goes to `needs_owner`, with the unmet condition in `review_reason` and
`outcome.reason`. Requests made by owners and members still require explicit owner
confirmation of the pin. The node rechecks the live pin before claiming an automatically
approved request. Pending inspections
expire after five minutes. Owner decision requests and unclaimed approvals
expire after 24 hours. An unavailable
inspection ends the request and allows a fresh request. Only an owner can
decide a land approval. The decision endpoint returns 409 when asked to
approve a land without a commit pin.

### Hosted release approvals

`POST conversations/{id}/install-release` accepts `{}` for the node's local
`main` commit or `{"bundle":"NAME"}` for a staged bundle. The conversation
must be an active hosted lead conversation. The caller needs `start_work`
and control of that conversation. `POST conversations/{id}/rollback` accepts
`{}` and requests the previous installed release. Both routes return a
`200` action approval. A second open release switch in the organization
returns `409 conflict`.

Install approvals have `kind: "install"` and manual rollback approvals have
`kind: "rollback"`. Both carry the initiating `conversation_id` and a
`bundle` value (string for a named staged bundle, otherwise null or absent).
The node moves the request from `pending` to `needs_owner` and supplies
`commit` and `target_hash` (40- or 64-digit hex strings), `schema_current`
and `schema_target` (nonnegative integers, omitted when unavailable), and
`release_notes_diff` (string). It also supplies these display strings.

- `commit_provenance` is `"Pinned from local main and built by node-bundle"`
  for a local build or `"claimed commit (from bundle.json)"` for a bundle's
  claimed commit.
- `backup` is `"Local backup only"` or `"Local and configured off-machine backup"`.

Only a human owner can decide
through `action-approvals/ID/decide` or `/answer`. The approval covers that
pin and, for an install, the recovery from a failed trial.

Follow the approval by ID. `outcome` is absent until the Director has a
status to report. Its fields are:

| Field | JSON type | Presence |
|---|---|---|
| `status` | string | Always present on an outcome. |
| `reason` | string | Present on node receipts, expiry, worker lease interruption, and owner-cleared requests. |
| `release` | string | Current release, present on node receipts. |
| `smoke_ok` | boolean | Present on `installed`, `rolled_back`, and `rollback_failed` receipts. |
| `smoke` | object | Present with `smoke_ok`, with boolean `ok` and array `checks`. Each check has string `name`, boolean `ok`, optional string `reason`, and optional `seconds` and `skipped` (each a number or boolean). |
| `waiting_jobs` | unsigned integer | Present on `rollback_failed` when the node reports how many jobs are holding up rollback. |
| `acknowledged` | boolean | Present as `true` when a waiting rollback has been acknowledged or a later manual rollback on the same node switches away from the failed release. |
| `cleared` | boolean | Present as `true` on an `interrupted` outcome cleared or created by the owner. |
| `switched_without_smoke` | boolean | Present on a node-reported `interrupted` receipt. `true` means the node switched releases without a smoke result. |

The complete set of `outcome.status` values is:

| Status | Meaning |
|---|---|
| `waiting_on_owner` | The node inspected the release and is waiting for a decision. |
| `unavailable` | The node could not inspect and pin the release. |
| `denied` | The owner denied the request. |
| `expired` | The open request expired before execution. |
| `unknown` | The node claimed the approval and the Director has no receipt yet. |
| `installed` | Installation smoke passed. |
| `rolled_back` | Installation smoke failed and the previous release was restored. |
| `restored` | The approved manual rollback completed. |
| `rollback_failed` | Installation smoke failed and rollback could not be verified. |
| `failed` | The node could not complete the approved switch. |
| `timed_out` | The switch timed out before switching. |
| `interrupted` | The node reported interruption, the worker lease expired, or the owner cleared the request. |

An unacknowledged `rollback_failed` with `waiting_jobs` raises conversation
attention with the sole option `{"id":"acknowledge","label":"Acknowledge rollback is waiting"}`
and a null default. A human owner can send `{"choice":"acknowledge"}` to
`POST action-approvals/ID/answer` when `actions.answer` is true. This sets
`outcome.acknowledged` to true and dismisses the attention item.

`actions.clear` is a boolean on approval reads and approval attention.
When true, a human owner can `POST action-approvals/ID/clear` to close a
pending request, one awaiting a decision, or an approved request with no
outcome, an unknown or interrupted outcome, or an unacknowledged rollback
waiting on jobs. Clearing a waiting rollback acknowledges it. Other clears
record an interrupted outcome with `cleared: true`. Clearing an unclaimed
request also sets the approval's `status` to `denied`. Clear and acknowledge
return the updated bare approval on success and add `closed_by` and
`closed_at` (member ID and timestamp strings).

A post-install wake turn in the initiating conversation carries the same
summary in `message`, with `origin: "wake"` and `detail.approval_id` (string).
If the turn fails, its detail may also carry an `error` string.
`GET conversations/{id}/smoke` returns
`{"last_smoke": OUTCOME_OR_NULL}` for the conversation's node. The
`smoke` MCP tool calls this read-only route and starts no jobs.

When a trial ran, the outcome also carries
`"smoke": {"ok": BOOL, "checks": [{"name": STRING, "ok": BOOL, "reason": STRING}]}`.
Every check has `name` and `ok`; `reason` is present only when the check
gave one. Names and reasons are cleaned display text, never secrets.

### Project decision log

Decision log entries can carry `kind: "lesson"`. The `record_decision` MCP
tool accepts the same field. Lessons use the existing create, revise, retire,
and revision checks. Active lessons appear in `conversation/lessons.md`,
ordered by source count and then most recent revision. Lesson text is
condensed to one line per entry, and the full record remains in the project
decision log.

Routes below are relative to `projects/{project_id}/decision_log`. The project
belongs to the Director installation. Local and paired clients act for its
owner. A hosted lead can use the log of the project on its conversation.

| Method and path | Request and result |
| --- | --- |
| `GET /` | Optional `status=active\|superseded\|retired` and `q` (case-insensitive text, including alternatives). Returns `{entries, markdown}` in decision-number order. |
| `GET /{entry_id}` | Returns `{entry, revisions, markdown}`. Revisions contain previous snapshots, oldest first. |
| `POST /` | Requires `decision` (one line) and `why`. Optional arrays are `alternatives: [{option, why_not}]`, `reopen_when: [string]`, and `sources: [string]`. Returns the detail shape with an active entry and the next project number. |
| `POST /{entry_id}/revise` | Supply the current `revision` and any fields from create that changed. Returns the detail shape. |
| `POST /{entry_id}/supersede` | Supply `revision` and `superseded_by`, the ID of another active entry in this project. Returns the detail shape. |
| `POST /{entry_id}/retire` | Supply `revision` to close an entry without a replacement. Returns the detail shape. |
| `POST /import` | Supply `{markdown}` containing a single table with columns `# \| Decision \| Why \| Reopen when \| Source`. Returns `{entries, markdown}`. Preserves numbers and gaps, starts alternatives empty, and treats blank or dash cells for reopen conditions and sources as empty. Separate sources with a semicolon and a space. A duplicate number rolls back the whole import. |

List and create use the base path without a trailing slash. Every POST takes
`Idempotency-Key`. Create and import return 201. Other writes and replays
return 200. A stale revision or a change to a closed entry returns 409.
Entry IDs start with `dle_`. Entries include `project_id`, `number`, `status`,
`superseded_by`, `created_at`, `created_by`, `updated_at`, `updated_by`, and
`revision` alongside the content fields. Entries include `actions: {edit}` for revisions,
superseding and retiring. Changed entries appear on the event
stream with kind `decision_log`. There is no hard delete.

`cs mcp` exposes `decision_log(project_id, status?, search?)` and
`record_decision(project_id, action, ...)` with actions `create`, `revise`,
`supersede`, and `retire`. Pass `context: ["decision_log"]` to `start_task` or
as part of a built-in intent's `lane` object, together with the intent's
`project_id`. The job bundle stores the current active log at
`tasks/<slug>/context/decision-log.md` and adds one reference line to the goal.
The node includes the file in the frozen run stimulus and passes its Markdown
as task context to the worker. Replays and MCP retries use the original
attachment.

## Project backlog and heartbeat

The Director installation owns its projects and backlog records. A lead credential can access the
backlog, backlog events, and heartbeat settings for its conversation's project. Owners and admins
can configure a project's heartbeat. A lead with a member, admin, or owner sponsor can configure
its own conversation with a minimum interval of 900 seconds. It can disable its own heartbeat.

| Route under `projects/{project_id}` | Result |
|---|---|
| `GET backlog[?status=next]` | `200 {items}` in ascending priority order, then by item ID |
| `GET backlog/{item_id}` | `200 {item, revisions}`, with previous snapshots in revision order |
| `POST backlog` | `201 {item}` |
| `POST backlog/{item_id}/update` | `200 {item}`. Pass the current `revision` and the fields to change. |
| `POST backlog/reorder` | `200 {items}`. Pass `{items: [{item_id, revision, priority}, ...]}` for an atomic priority update. |
| `GET backlog/next_unblocked` | `200 {item}`, where `item` is null when nothing is ready |
| `GET backlog/needs_you` | `200 {items}` with all open items that have an owner blocker |
| `POST backlog/{item_id}/answer` | `200 {item}`. Pass the current `revision` and the selected option ID as `choice`. Only the assigned member or a human owner may answer or remove an owner blocker. |
| `GET backlog.md` | `200 text/markdown` with Now, Next, Blocked, and Needs you sections. Requires project read access. |
| `GET heartbeat` | `200 {project_id, interval_seconds, conversation_id}` |
| `PUT heartbeat` | `200` with the saved schedule. Enable with a positive integer `interval_seconds` and an unarchived hosted lead's `conversation_id` in the project. Send `{interval_seconds: null}` to turn it off. |

Backlog writes take an `Idempotency-Key`. Create requires a non-empty `title`. `body` and
`blocked_reason` are text and default to empty. `status` defaults to `next` and accepts
`next`, `now`, `blocked`, `done` and `dropped`. `priority` is a signed integer and defaults
to zero. `blocked_on` is an array of `{kind, ref}`; `kind` accepts `job`, `item`, `owner`,
and `external`, and `ref` is a non-empty string. Links are arrays of IDs in `intent_ids`,
`job_ids`, and `decision_log_entry_ids`. Arrays default to empty. `stop` defaults to false.
Responses include `item_id`, `project_id`, `created_at`, `created_by`, `updated_at`,
`updated_by`, `revision`, and `actions: {edit, start, done, reopen, drop, answer}`, including on the plain list.
`edit` covers field updates. Each transition action reflects permission to submit its status for the current item
(`start` uses `now`, `done` uses `done`, `reopen` uses `next`, and `drop` uses `dropped`). `answer` covers answering
an open owner blocker. Use `dropped` to retire an item and retain its history.

Next selects among items with status `next`. Every blocker must clear. A job blocker clears when
the same-project job finishes. An item blocker clears when the same-project item is done or dropped.
Owner and external blockers clear when removed. A missing reference remains blocked.

The global event stream sends `backlog_item` changes. Hosted conversation attention shows the
first owner-blocked item when there is no conversation question or action approval taking precedence.
Clients can use `backlog/needs_you` to show the entire project's needs-you list.

Answering requires a human credential with backlog edit access. Hosted leads receive
`403 forbidden` on the answer route. They can use `backlog_update` to add owner blockers
and ask a needs-you question. An update from a hosted lead receives `403 forbidden`
if it removes or replaces an owner blocker, closes an open item with an owner blocker,
changes or clears an existing `needs_you` question, or supplies `needs_you_answer`.

An owner blocker can carry `needs_you: {options, default?, links?}` in the
backlog item JSON. Each of the one to six options has a unique `id` and a
`label`. The default identifies an option to highlight. Link keys are
`job`, `run`, `lane`, `approval`, and `backlog`; values are resource IDs.
Conversation attention projects these fields at the top level with
`project_id`, `revision`, and `links.backlog`. An owner blocker without
configured choices has the single default option `unblock`. Plain
conversation attention keeps its existing fields and reply flow.

Answering requires `edit_backlog` and an authorized human credential. The selected
option clears the item's owner blockers and preserves other blockers.
A blocked item with no remaining blockers moves to `next`. The saved item
includes `needs_you_answer: {choice, label, member_id, answered_at}`.
Closed items and stale revisions return 409.

The heartbeat defaults to off, with both schedule fields null. The Director waits one interval
before the first turn, defers while the target conversation is held or busy, and never overlaps
heartbeat turns in the same project. An open item with an owner blocker and `stop: true` pauses
the project's heartbeat. Turns use the regular conversation records and events with
`origin: "heartbeat"`. Disabling a schedule prevents future turns.

Lead MCP tools are `backlog(project_id, action?, status?)`, where action is `list` or `next`,
and `backlog_update(project_id, item_id?, revision?, ..., key?)`. Omit `item_id` to create an item.

## Policy route inventory

Browser screenshot reads require a human owner. Browser approval reads expose
evidence to human owners and scoped status to leads.

The node-only protocol 2 route `GET /api/v1/nodes/me/browser-action-jobs`
requires a node credential and returns that node’s scheduled browser follow-ups.

Paths are relative to `/api/v1/client`. `{id}` is one path segment and
`{rest...}` covers the remaining segments. The policy capability is the route
entry point. Record scope, credential kind and lifecycle rules also apply.
The anonymous enrollment routes use `/api/v1` and have their own checks.

| Method | Path | Policy capability |
| --- | --- | --- |
| `DELETE` | `/conversations/{id}` | `ControlWork` |
| `DELETE` | `/conversations/{id}/attention` | `ControlWork` |
| `DELETE` | `/conversations/{id}/budget` | `ManageDirectorBudgets` |
| `DELETE` | `/credentials/{id}` | `ManageOwnDevices` |
| `DELETE` | `/invites/{id}` | `ManageMembers` |
| `DELETE` | `/projects/{id}/budget` | `ManageDirectorBudgets` |
| `DELETE` | `/schedules/{id}/{id}` | `ManageSchedules` |
| `DELETE` | `/source-budgets/{id}` | `ManageSourceBudgets` |
| `GET` | `/action-approvals` | `ApproveAction` |
| `GET` | `/action-approvals/{id}` | `ApproveAction` |
| `GET` | `/browser-action-screenshots/{id}` | `ApproveAction` |
| `GET` | `/advertised-url` | `ManageOrgSettings` |
| `GET` | `/agents` | `ReadWork` |
| `GET` | `/agents/{id}` | `ReadWork` |
| `GET` | `/cancels/{id}` | `ReadWork` |
| `GET` | `/chief-of-staff` | `ReadWork` |
| `GET` | `/conversations` | `ReadWork` |
| `GET` | `/conversations/{id}` | `ReadWork` |
| `GET` | `/conversations/{id}/peer-messages` | `StartWork` |
| `GET` | `/conversations/{id}/smoke` | `ReadWork` |
| `GET` | `/conversations/{id}/thread` | `ReadWork` |
| `GET` | `/credentials` | `ManageOwnDevices` |
| `GET` | `/decisions/{id}` | `ReadWork` |
| `GET` | `/events` | `ReadWork` |
| `GET` | `/intents` | `ReadWork` |
| `GET` | `/intents/{id}` | `ReadWork` |
| `GET` | `/intents/{id}/work-trace` | `ReadWork` |
| `GET` | `/invites` | `ManageMembers` |
| `GET` | `/jobs` | `ReadWork` |
| `GET` | `/jobs/{id}` | `ReadWork` |
| `GET` | `/jobs/{id}/files/{id}/{rest...}` | `ReadWork` |
| `GET` | `/lead-node` | `ReadWork` |
| `GET` | `/me` | `ReadWork` |
| `GET` | `/members` | `ManageMembers` |
| `GET` | `/members/directory` | `ReadMemberDirectory` |
| `GET` | `/models` | `ReadWork` |
| `GET` | `/nodes` | `ReadWork` |
| `GET` | `/nodes/{id}` | `ReadWork` |
| `POST` | `/nodes/{id}/rotate-token` | `ManageOrgSettings` |
| `GET` | `/objects/{id}` | `ReadWork` |
| `GET` | `/peer-message-allowlist` | `ManageOrgSettings` |
| `GET` | `/projects` | `ReadWork` |
| `GET` | `/projects/{id}` | `ReadWork` |
| `GET` | `/projects/{id}/backlog.md` | `ReadWork` |
| `GET` | `/projects/{id}/backlog` | `ReadWork` |
| `GET` | `/projects/{id}/backlog/{id}` | `ReadWork` |
| `GET` | `/projects/{id}/decision_log` | `ReadWork` |
| `GET` | `/projects/{id}/decision_log/{id}` | `ReadWork` |
| `GET` | `/projects/{id}/heartbeat` | `ReadWork` |
| `GET` | `/repos` | `ReadWork` |
| `GET` | `/runs` | `ReadWork` |
| `GET` | `/runs/{id}` | `ReadWork` |
| `GET` | `/runs/{id}/decision` | `ReadWork` |
| `GET` | `/runs/{id}/events` | `ReadWork` |
| `GET` | `/runs/{id}/files/{id}/{rest...}` | `ReadWork` |
| `GET` | `/schedule-changes/{id}` | `ReadWork` |
| `GET` | `/schedules` | `ReadWork` |
| `GET` | `/schedules/{id}/{id}` | `ReadWork` |
| `GET` | `/source-budgets` | `ReadSourceBudgets` |
| `GET` | `/summaries/{id}` | `ReadWork` |
| `GET` | `/turns/{id}` | `ReadWork` |
| `GET` | `/usage` | `ReadWork` |
| `PATCH` | `/conversations/{id}` | `ControlWork` |
| `PATCH` | `/members/{id}` | `ManageMembers` |
| `PATCH` | `/schedules/{id}/{id}` | `ManageSchedules` |
| `POST` | `/action-approvals/{id}/answer` | `ApproveAction` |
| `POST` | `/action-approvals/{id}/clear` | `ApproveAction` |
| `POST` | `/action-approvals/{id}/decide` | `ApproveAction` |
| `POST` | `/conversations` | `StartWork` |
| `POST` | `/conversations/{id}/archive` | `ControlWork` |
| `POST` | `/conversations/{id}/install-release` | `StartWork` |
| `POST` | `/conversations/{id}/land` | `StartWork` |
| `POST` | `/conversations/{id}/rollback` | `StartWork` |
| `POST` | `/conversations/{id}/notes` | `StartWork` |
| `POST` | `/conversations/{id}/peer-messages` | `StartWork` |
| `POST` | `/conversations/{id}/resume` | `ControlWork` |
| `POST` | `/conversations/{id}/stop` | `ControlWork` |
| `POST` | `/conversations/{id}/summaries/{id}/redo` | `StartWork` |
| `POST` | `/conversations/{id}/turns` | `StartWork` |
| `POST` | `/conversations/{id}/unarchive` | `ControlWork` |
| `POST` | `/conversations/{id}/wake-turns` | `StartWork` |
| `POST` | `/credentials/lead` | `SponsorLead` |
| `POST` | `/intents` | `StartWork` |
| `POST` | `/intents/{id}/jobs` | `StartWork` |
| `POST` | `/invites` | `ManageMembers` |
| `POST` | `/jobs/{id}/cancel` | `ControlWork` |
| `POST` | `/jobs/{id}/land` | `Land` |
| `GET` | `/land-requests/{id}` | `Land` |
| `POST` | `/land-requests/{id}/retry` | `Land` |
| `POST` | `/land-requests/{id}/send-back` | `StartWork` |
| `POST` | `/pairings` | `ManageOwnDevices` |
| `POST` | `/projects` | `EditProjects` |
| `POST` | `/projects/{id}/backlog` | `EditBacklog` |
| `POST` | `/projects/{id}/backlog/reorder` | `EditBacklog` |
| `POST` | `/projects/{id}/backlog/{id}/answer` | `EditBacklog` |
| `POST` | `/projects/{id}/backlog/{id}/update` | `EditBacklog` |
| `POST` | `/projects/{id}/decision_log` | `EditDecisionLog` |
| `POST` | `/projects/{id}/decision_log/import` | `EditDecisionLog` |
| `POST` | `/projects/{id}/decision_log/{id}/retire` | `EditDecisionLog` |
| `POST` | `/projects/{id}/decision_log/{id}/revise` | `EditDecisionLog` |
| `POST` | `/projects/{id}/decision_log/{id}/supersede` | `EditDecisionLog` |
| `POST` | `/runs/{id}/decision` | `DecideRun` |
| `POST` | `/schedules` | `ManageSchedules` |
| `POST` | `/schedules/{id}/{id}/changes` | `ManageSchedules` |
| `PUT` | `/advertised-url` | `ManageOrgSettings` |
| `PUT` | `/chief-of-staff` | `ManageOrgSettings` |
| `PUT` | `/conversations/{id}/attention` | `ControlWork` |
| `PUT` | `/conversations/{id}/budget` | `ManageDirectorBudgets` |
| `PUT` | `/intents/{id}/owner-messages/{id}/mark` | `ControlWork` |
| `PUT` | `/lead-node` | `ManageOrgSettings` |
| `PUT` | `/objects/{id}` | `StartWork` |
| `PUT` | `/peer-message-allowlist` | `ManageOrgSettings` |
| `PUT` | `/projects/{id}/budget` | `ManageDirectorBudgets` |
| `PUT` | `/projects/{id}/heartbeat` | `ManageSchedules` |
| `PUT` | `/source-budgets` | `ManageSourceBudgets` |
| `PUT` | `/source-budgets/{id}` | `ManageSourceBudgets` |
