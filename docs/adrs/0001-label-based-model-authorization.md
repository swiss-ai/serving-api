# ADR-0001: Model authorization is a launch-time OpenTela label, resolved by the client

**Status**: Accepted (2026-08-03) — one consequence amended by [ADR-0002](0002-post-launch-access-overrides.md)

**Deployment**: experimental and off by default. It is enabled per deployment with `MODEL_AUTHORIZATION_ENABLED=true`. While off, every model is treated as public: `authorization` labels and stored overrides are ignored, the inference gate does nothing, `/v1/model-access/*` answers 404 and no card offers "Manage access". See "Labels are self-asserted" under Consequences for why this is not yet a confidentiality guarantee.

## Context

Every model served on the OpenTela mesh was visible to and usable by every user of the Serving API. We need per-user access control: a launcher must be able to restrict a model to themselves or to an explicit set of collaborators.

Two structural facts shape the solution:

- The gateway is **stateless with respect to launches**. Models appear by joining the mesh (SML wraps the framework process in OpenTela) and disappear when their SLURM job ends. The gateway has no launch registry, no model table, and no notion of who launched what — everything it knows about a model comes from the DNT table (peer entries with labels such as `launched_by`, `worker_group_id`, `expires_at`).
- User identity already exists on both sides: the Serving API maps API keys to `owner_email` (the `APIKey` table), and SML already holds the user's CSCS API key for health checks.

## Decision

### Authorization travels as a peer label, like every other launch-time fact

A new OpenTela peer label `authorization` carries the access policy. Its grammar:

- `public` — anyone, including anonymous `/v1/models` callers.
- `email1,email2,...` — only the listed users (normalized: stripped, lowercased; the gateway also compares case-insensitively as defense in depth).
- **Missing/empty label — public.** Every model launched before this feature keeps working and stays visible; no migration, no flag day.

**The default is `public`** — on the SML side (`--authorization`, overridable with `SML_AUTHORIZATION`) and as the reading of an absent label. Restricting a model is an explicit act, so this feature cannot silently make a previously-visible model disappear.

The gateway derives a `model_id → [authorization values]` map from the same DNT table the models router already reads (including the `served_model_name` label fallback for pending/follower peers).

Ids are looked up as the caller spelled them, plus — for the `SwissAI-Research/<org>/<model>` alias, which the proxy strips before forwarding — the upstream form; both entries' labels are pooled, so the alias cannot be used to route around a policy attached to the bare id.

### Multi-entry semantics: one policy or refuse

A model id may be advertised by many peer entries. Each entry's label is normalized to a *policy* — public, or a set of lowercased emails — so reordered/re-cased lists, whitespace, and `public` vs a missing label all compare equal. Then:

- **All entries share one policy** → apply it. This covers every legitimate multi-entry case: replicas and followers of one launch, consecutive-chain handovers, and a same-name relaunch with an unchanged list.
- **Entries disagree** → the name is in **conflict** and the gateway refuses to route it for *everyone* (403 naming the conflict), until one side is relaunched under a unique name or with a matching label.

A refused name is **out of service**, and the listing says so rather than leaving the caller to discover it one 403 at a time: every entry of a conflicted name carries `authorization_conflict`, and the model card shows it as unavailable — red status dot, "Out of service" badge, an inert Chat button, and one line on the collapsed tile saying that separate launches disagree about who may use it. "Manage access" stays live, since that is where an owner resolves it.

The gateway computes that flag over **all** launches serving the name, before either listing filter runs, and the frontend does not second-guess it. Both filters hide entries that are still routable and still collide: `platform_namespaced` drops entries for advertising reasons (an old OpenTela, a below-minimum SML), and per-caller filtering hides the other launch from anyone its policy excludes — which is most people, since a disagreement usually means one side is restricted. A client-side comparison of the payload would therefore go quiet in exactly the case that matters most: the caller sees one healthy-looking launch and every request to it fails.

Deny-all on conflict is deliberate. OpenTela load-balances a model name across every peer advertising it, and the gateway cannot pin a request to a particular launch's replicas — so once two launches with different policies share a name, *any* routed request may land on a replica its caller never chose to trust. The alternatives are all worse: **union** (any entry grants) lets a same-named `public` launch silently widen access to a restricted model — an attacker-triggerable bypass; **intersection** still routes an all-lists-approved caller's prompts to the colliding launcher's replica, which could log them. A collision with differing policies is either a misconfiguration or an attack; both deserve a loud, attributable failure (the DNT records each entry's `launched_by`) rather than best-effort routing. The cost is a denial-of-service handle — a colliding launch can make a name unroutable — but a same-named peer already receives a share of the traffic and can garbage it, so that handle exists with or without authorization.

### "private" is resolved by SML, never seen by the gateway

`--authorization private` means "only the launcher" — but the gateway does not know who the launcher is. Rather than teach it, SML translates `private` into the launcher's own email **before submission** by calling the new `GET /v1/whoami` (bearer = the user's API key → `{"email": ...}`). The literal value `private` therefore never reaches the mesh, and the gateway's grammar stays two-valued (public / email list). A validator in SML rejects an unresolved `private` at `LaunchArgs` construction as a guardrail.

### Enforcement and filtering at the gateway

- Every inference proxy route checks the model's authorization after body parsing and before proxying; an unauthorized caller gets **403** in the OpenAI `permission_error` envelope. A model id unknown to the DNT falls through to the upstream (which 404s), unchanged.
- `/v1/models` and `/v1/models_detailed` take an **optional** bearer: absent → public entries only; valid API key → public + entries listing the caller; present-but-unknown key → 401 (fail loud, not a silently narrower list).
- Passthrough providers (CSCS L1, RCP) are always public — they are upstream-hosted and carry no labels.

### The listing names people; it never publishes their addresses

Both listing endpoints are anonymously readable — the public model list has to render for a logged-out visitor — and every peer now carries its launcher's address (`launched_by_email`) and, on a restricted model, its collaborators'. Echoing the labels straight out therefore turned the catalogue into a mailing list that a scraper collects with one unauthenticated GET, and the model card's "extra labels" block printed the same values onto a public web page.

So the gateway translates before it answers: entries carry `launched_by_name` (from `apikey.owner_name`, recorded from the IdP's `name` claim on profile load, else derived from the address' local part) and an `authorization` rendered as those display names, `launched_by_email` and the raw label are removed from the entry *and* from its `labels` dict, and `can_manage_access` reports the owner-or-admin check the frontend used to make for itself out of two addresses. A derived name is a guess at a name but never a routable address, because the domain is dropped unconditionally.

Translating in the frontend was the obvious cheaper option and is not a fix at all: rendering a name from a payload that still contains the address leaves it in the network tab, in `curl`, and in every crawler — for the same reason filtering the listing client-side was rejected below. Raw addresses remain on the endpoints that need them and already gate on identity: `/v1/model-access/<model>` (owner or admin, for the list they are editing) and `/v1/profile` (your own).

Since the listing has to name the *effective* policy to be honest about a model restricted after launch, it reports the override where there is one — which incidentally fixes a "Restricted" badge that used to follow the stale launch label until the access panel was opened.

### Failure policy: availability over strictness

The authorization map is cached in **Redis**, alongside the token-validity and identity caches, under two keys with deliberately different lifetimes: a `~10s` freshness sentinel recording that a refresh was *attempted*, and the fetched map itself, servable as stale data for up to an hour. The sentinel is what bounds cost — one fetch retry per interval across all replicas, so a down DNT cannot add its fetch timeout to every request — while the long data TTL is what bounds risk: enforcing a stale map is strictly safer than the fail-open below, so it should outlive the sentinel by a wide margin.

On fetch failure the stale map keeps serving. Only at **true cold start** — no successful fetch by any replica, or an outage that has outlasted the stale window — does enforcement fail open, with a logged warning. A DNT blip must never 500 (or wrongly 403) inference traffic; if the DNT is down long enough for this to matter, OpenTela routing is typically down too.

Shared rather than per-process for the same reason identity resolution is (see Consequences): prod runs several serving-api replicas. A module-level map gave each replica its own cold start — its own fail-open window — on every deploy or scale-out, and let one replica keep enforcing a policy the others had already refreshed past. An in-process `asyncio` lock is still held around the refresh, since it collapses a burst on one replica into a single fetch rather than a stampede of identical ones.

## Consequences

- Authorization lives and dies with the peer: when the job ends, the policy disappears with the model. There is no ACL store to garbage-collect and no second source of truth.
- **Labels are self-asserted; the mesh is the trust boundary.** Anyone who can join the mesh can set any labels — including copying a restricted model's exact `authorization` list onto their own same-named peer, which the gateway cannot distinguish from a legitimate relaunch. Conflict detection therefore protects against *accidental* collisions and *policy-changing* squatting, not against a peer that impersonates the policy verbatim. Closing that hole needs mesh-level name ownership / authenticated labels in OpenTela, which is out of scope here. `sml preconfigured` mitigates by salting generated names (`<model>-<4-char salt>`); `sml advanced` users choosing explicit names should treat them as claims on a shared namespace.
- A conflicted name recovers by attrition: peers expire with their SLURM jobs, and the moment the surviving entries agree the model routes again — no gateway state to reset.
- ~~A permission change requires a relaunch (labels are set at peer start). Acceptable for SLURM-scheduled models whose lifetime is hours.~~ **Amended by [ADR-0002](0002-post-launch-access-overrides.md):** the label is now only the *initial* policy; an owner can change a running model's audience through a launch-scoped override table, and reset it back to the label.
- Identity is the API key's `owner_email`. Identity resolution (`get_email_for_token`) is cached ~5 min in **Redis**, alongside the existing token-validity cache, and key rotation evicts the rotated key so `/v1/whoami` and `/v1/models` stop honoring it immediately — on every replica, not just the one that served the rotation. A per-process cache was the first cut and was wrong for prod, which runs several serving-api replicas: the two that did not handle a rotation would keep resolving the old key to its owner for the rest of the TTL, and those two endpoints authenticate on identity alone (no `require_auth`), so the stale entry was the whole check. Redis is already consulted on every authed request by `verify_token`, so this adds no dependency or extra hop; when it is unreachable the client falls back to a per-process dict, which is the old behaviour rather than an outage.
- The *policy* — who may use a model — is visible to whoever can see the model, which is exactly the set of people on the list (or everyone, for public models). Their **addresses** are not: the listing renders the policy as display names (see above), so what a public model discloses is that a person launched it, not how to mail them.
- Display names are only as good as the IdP claim behind them. A user who has never loaded the web UI has no `owner_name` row, and their launches read as a name derived from the local part ("john.doe2@ethz.ch" → "John Doe", "s1234567@student.ethz.ch" → "S1234567"). Names are for display only: every decision the UI makes about a model — who may manage it, whether it is out of service — is reported by the gateway as its own field, so two users with the same display name change nothing but what is printed.
- An explicit email list does **not** auto-include the launcher. Spec-literal: `--authorization a@x.ch` means exactly that user, so a launcher can hand a model to someone else — or lock themselves out. SML could auto-append the launcher later without a gateway change.
- 403 (not 404) for unauthorized access deliberately trades a small information leak — the model id exists — for a debuggable error. Restricted ids contain a random launch salt, so the leak is minimal.

## Alternatives considered

1. **ACL table in the Serving API database.** Rejected: requires a launch-registration API, ties gateway state to SLURM job lifecycles it cannot observe, and creates a second source of truth next to the mesh. Labels already model "facts about a launch".

2. **Resolve `private` server-side.** The gateway would need to know the launcher, which means SML registering launches — the same registry we just rejected. Client-side resolution reuses two things that already exist: the whoami-able API key and the label channel.

3. **Fail closed when the DNT is unreachable.** Rejected: it converts an infrastructure blip into a full inference outage for public and restricted models alike. Fail-open is bounded to the never-fetched cold-start state and logged.

4. **Filter `/v1/models` client-side in the frontend.** Rejected: hiding is not access control, and anonymous visitors would receive restricted entries in the payload. The backend filters; the frontend only chooses which credential to send.

5. **Publish the addresses and let the frontend show names.** Rejected: the disclosure happens in the payload, not in the DOM. Same reasoning as (4) — see "The listing names people" above. A variant that publishes addresses only to the caller who already knows them (the owner, an admin) was also dropped: it keeps a second, conditional shape of the response for no gain, since the owner's own address is on `/v1/profile` and the list they may edit is on `/v1/model-access`.

6. **Union / intersection / first-launch-wins on a name collision.** All rejected in favor of deny-all — see "Multi-entry semantics" above. Union widens access under attacker control; intersection and priority rules still route prompts to replicas the caller never trusted, because routing (OpenTela's) and policy (the gateway's) are decided in different places.

## Related

- Companion SML change: swiss-ai/model-launch#193 (`--authorization` flag, whoami client, label emission).
- Introduced in swiss-ai/serving-api#91.
- Label semantics and endpoint docs: README, "Model Authorization".
