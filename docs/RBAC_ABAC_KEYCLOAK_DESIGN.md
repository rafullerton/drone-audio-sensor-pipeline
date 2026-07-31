# RBAC/ABAC Redesign — Keycloak-centered (design proposal)

**Status:** proposal / design only. **No system changes are implied by this document.**
It is a decision aid for a stronger authorization model than the current hand-rolled
admin auth and the lightweight [`admin/src/admin/authz.py`](../admin/src/admin/authz.py)
scaffold. Nothing here is wired or deployed.

**Author context:** Azure **Government** (`MCHMR` / `BattleLabAFTAC`), Container Apps,
Cosmos DB, Redis, Blob. **No Entra ID / Azure AD is available** in this environment —
every design choice below assumes a self-hosted identity provider.

---

## 1. Goals

A more secure authentication + authorization model for **human operators** of the admin
web app (and, by extension, service-to-service calls), covering:

1. **Individual user accounts** — no shared logins; every action attributable to a person.
2. **Self-service credential management** — users change their own password; **email-based
   password reset / verification (one-time link or code to the user's email)**; MFA.
3. **Fine-grained RBAC + ABAC** — beyond today's `admin`/`viewer` + single `site` attribute:
   distinct verbs (view, export, command, locate, ota, edit_config, set_capture_mode,
   manage_users) scoped by **site**, **origin/ring**, and **classification/need-to-know**.
4. **Comprehensive access auditing** — *who*, *from where* (source IP + geolocation +
   device), *what page*, and *what action*, with a **hardened, tamper-evident trail** and
   **step-up / dual-control for actions that directly affect sensors in the field**
   (OTA push, device-config, enroll/revoke, capture on/off, remote wipe/reboot).
5. **Multiple viable options** are presented (§7) with a recommendation.

**Non-goals / explicitly out of scope**
- Replacing the **device plane**. The "Barrel Proof" ES256 JWS device-signing model
  ([`ingest/src/ingest/signing.py`](../ingest/src/ingest/signing.py),
  [`verify.py`](../ingest/src/ingest/verify.py),
  [`registry.py`](../ingest/src/ingest/registry.py)) is already a cryptographically strong,
  per-device PKI with enrollment, key-rotation slots, and revocation. It stays as-is and is
  treated as a set of **machine principals**, *not* folded into Keycloak (§8).
- Boiling the ocean. A **phased, non-breaking migration** is in §10.

---

## 2. Current state (as-built) and its gaps

Grounded summary of what exists today (file anchors in the linked source):

| Plane | Mechanism | Notes |
|---|---|---|
| **Admin humans** | Local username/password → signed session cookie (`itsdangerous`, Argon2id, per-email+per-IP lockout) | `auth/principal.py`, `auth/sessions.py`, `auth/passwords.py`, `auth/lockout.py` |
| **Roles** | `admin` / `viewer` only | `auth/models.py:7-9` |
| **ABAC** | One attribute: `allowed_sites` (`["*"]` = all) enforced by `filter_by_site()` + inline `p.sees_all/can_see` | `site.py:67-74`, ~15 call sites in `server.py` |
| **Policy point** | `authz.py` `authorize(p, action, site)` exists as the intended single decision point but is **not wired** — enforcement is scattered across `require()` + `filter_by_site()` | `admin/src/admin/authz.py` |
| **Second factor for sensitive writes** | `ENTRA_ONLY = {manage_users}` — requires `source=="entra"` | **Dormant**: no Entra in gov, so `source=="entra"` is unreachable in prod |
| **Users / audit store** | Cosmos `users` + `audit` (1-yr TTL) via managed identity | `auth/store.py`, `auth/audit.py` |
| **Device plane** | ES256 JWS "Barrel Proof", kid=SHA-256(SPKI), enrollment/rotation/revocation | strong; keep |
| **Service / gov** | Shared SAS bearer (gov_receiver, **not constant-time**), per-device bearer tokens, `x-report-token`, OTA HMAC | `receiver.py:751-757`, `app.py:444-478`, `server.py:1708` |
| **Infra identity** | **One** user-assigned managed identity (`drone-audio-ingest-id`) for every app; Cosmos data-plane RBAC; secrets in Container Apps (not Key Vault) | `acr.tf`, `containerapp.tf`, `admin.tf` |

**Security gaps this redesign addresses**

1. **No real MFA.** Password-only. A phished/stolen password = full session (up to 8 h).
2. **`ADMIN_REQUIRE_AUTH` defaults to False** (anonymous-admin R&D backdoor). Prod flips it,
   but the default is fail-open (`principal.py:80-82`).
3. **The step-up rule is dead.** `ENTRA_ONLY` can never be satisfied without Entra, so
   "sensitive writes need a stronger identity" is currently unenforceable.
4. **Coarse roles.** `admin` is all-or-nothing — the person who exports a CSV and the person
   who **pushes OTA to a field sensor** hold the same role. `authz.py` already *names* the
   finer verbs (`command`, `locate`, `ota`, `edit_config`, `set_capture_mode`) but they all
   collapse to `admin`.
5. **Lockout fails open** if Redis is down (`lockout.py:33`).
6. **Audit is coarse.** Login/logout/user-mutation events are captured, but **page views and
   field-impacting actions are not systematically audited with source IP + target sensor**.
7. **Shared service secrets.** gov SAS is one shared string (string-equality compare);
   per-device bearer tokens and the report token are static.
8. **Self-service is absent.** No user-driven password change / email reset / account console.

---

## 3. Why Keycloak (and why self-hosted)

- **No Entra available.** We need an identity provider we run ourselves inside the gov
  boundary. Keycloak is the mature, open-source, self-hostable OIDC/OAuth2 + SAML IdP.
- **Already in the ecosystem.** The GANON/QST path is already a Keycloak *client*
  (`--qst-keycloak-url https://auth.project-argos.com`, realm `qst`, client_credentials —
  `ganon_cli_v4.py:221-233,768-796`). The team has operational familiarity; this proposal
  makes the pipeline a Keycloak **relying party** (inbound), not just an outbound client.
- **Delivers the requirements out of the box:** individual users, self-service **Account
  Console** (password change), **email password-reset + verification** (SMTP), **TOTP/WebAuthn
  MFA**, brute-force detection, session management, and a **login/admin event stream** for
  audit — none of which we should hand-roll.
- **Standards-based.** OIDC Authorization Code + PKCE for humans; client_credentials for
  services. Portable; not locked to a cloud vendor.

> Keycloak covers **authentication + coarse RBAC + self-service + user event auditing**. The
> **fine-grained ABAC decision** (site × origin × classification × action × target device) is
> the one place with a genuine architectural choice — see the three options in §7.

---

## 4. Constraints to design around (Azure Gov)

- **No Entra/AAD.** Keycloak is the sole IdP. The dormant `entra=True` gate is replaced by a
  Keycloak **ACR step-up** rule (§6.3).
- **SMTP / email egress is a hard prerequisite** for self-service reset. Gov networks often
  restrict outbound mail. **This is the single most important prerequisite to confirm** — see
  §5.2 for options and fallbacks if no relay exists.
- **FIPS 140-2/3.** Run Keycloak in **FIPS mode** (FIPS-validated JVM + BouncyCastle FIPS)
  for gov compliance/ATO.
- **Perimeter.** Keycloak sits behind the same SCIF CIDR allow-list the admin uses
  (`admin.tf:84-95`); admin↔Keycloak is service-internal.
- **Secrets → Key Vault.** The redesign is the moment to finally wire Azure Key Vault (already
  flagged as intended in `deps.py:9-11`) for the Keycloak DB password, client secrets, and
  signing keys, instead of Container Apps plaintext secrets.
- **DR/ATO.** Keycloak realm export + Postgres backup; the realm config is
  **infrastructure-as-code** (realm JSON / `kcadm`) so it is reproducible and reviewable.

---

## 5. Target architecture (common to all options)

```
                       ┌──────────────────────────────────────────┐
   Operator browser ── │  Keycloak (self-hosted, gov boundary)     │
        │  OIDC AuthN   │  realm: drone-pipeline                    │
        │  Code+PKCE    │  • individual users, groups→roles         │
        ▼               │  • TOTP/WebAuthn MFA, brute-force         │
   ┌─────────────┐      │  • Account Console (self-service pw)      │
   │  Admin app  │◄────▶│  • email verify + password reset (SMTP)   │
   │ (RP / PEP)  │ JWKS │  • login/admin EVENT stream → audit       │
   └──────┬──────┘      └──────────────────────────────────────────┘
          │ authorize(subject_claims, action, resource_attrs)
          ▼
   ┌─────────────┐   allow/deny + obligations (step-up, dual-control, reason)
   │   PDP       │   ── policy-as-code, versioned, testable ──
   │ (§7 choice) │   OPA / Keycloak-AS / Cedar
   └─────────────┘
          │ every decision → 
          ▼
   ┌───────────────────────────────────────────────┐
   │  Audit sink (append-only, tamper-evident)      │
   │  who · from-where(IP+geo) · page · action ·    │
   │  target sensor · decision · policy · reqId     │
   └───────────────────────────────────────────────┘
```

### 5.1 Identity & claims model

- **Realm:** `drone-pipeline` (separate from the external `qst` realm).
- **Users:** individual accounts; email is the username and the reset channel. Migrate the
  existing Cosmos `users` records (email + role + `allowed_sites`) into Keycloak users +
  attributes (one-time import; §10 Phase 1).
- **Groups → roles (RBAC):** e.g. `/operators/site-admins`, `/operators/viewers`,
  `/operators/field-techs`, `/security/user-admins`. Group membership maps to realm/client
  **roles**; roles carry the coarse verb set.
- **User attributes (ABAC subject attrs), surfaced as JWT claims via protocol mappers:**
  - `allowed_sites` (multi-valued; `*` = all) — replaces today's `allowed_sites`.
  - `allowed_origins` (e.g. `device`, `gov`, `sim`) / `allowed_rings` (quad/owa/hold).
  - `clearance` / `need_to_know` tags (for classification-scoped views).
  - `can_field_command` (boolean) — the high-privilege bit gating sensor-affecting actions.
- **Tokens:** short-lived access token (5–10 min) + refresh; **`acr`/`amr` claims** record
  whether MFA was satisfied (drives step-up in §6.3). The admin validates the token via the
  realm **JWKS** (RS256) — the first inbound OIDC verification in the codebase.

### 5.2 Self-service password + email (requirement #2)

- **Account Console:** users change their own password, enroll TOTP/WebAuthn, view active
  sessions — all Keycloak-native, no admin app code.
- **Forgot password:** Keycloak "reset credentials" flow emails a **single-use, time-boxed
  reset link** (or configurable email OTP). Email **verification** is required on account
  creation (`Verify Email` required action).
- **Admin-initiated reset:** a user-admin can trigger "reset password" / "send reset email"
  from the Keycloak admin console (audited as an admin event).
- **Password policy + MFA:** enforce ≥14 chars / classes (parity with today's
  `passwords.py`), password history, brute-force detection (Keycloak-native, not our Redis
  lockout that fails open), and **TOTP required** for privileged groups; **WebAuthn/FIDO2**
  offered as phishing-resistant MFA (works fully offline — no Entra needed).
- **SMTP dependency & fallbacks (confirm first):**
  1. **Preferred:** an approved internal/gov SMTP relay Keycloak can reach.
  2. **If no egress:** an internal mail server or a one-way relay in the boundary.
  3. **If truly air-gapped:** disable email self-reset; use **admin-initiated reset with an
     out-of-band OTP** (delivered by the security officer) + mandatory change-on-next-login.
     Self-service password *change* (while logged in) still works without SMTP.

---

## 6. Authorization model (RBAC + ABAC)

### 6.1 One Policy Enforcement Point (PEP)

Consolidate all checks onto the **existing seam**: `admin/src/admin/authz.py` `authorize()`.
Today enforcement is scattered across `require()` (`server.py:518-536`), `filter_by_site()`
(`site.py:67-74`), and ~15 inline `p.sees_all/can_see` checks. The redesign makes `authorize()`
the **only** decision call; it packages the request into a decision input and delegates to the
**PDP** (§7):

```
authorize(
  subject  = { sub, email, roles[], allowed_sites[], allowed_origins[], clearance, can_field_command, acr },
  action   = "ota" | "edit_config" | "set_capture_mode" | "command" | "locate" | "view" | "export" | "manage_users",
  resource = { type: "sensor"|"detection"|"page", site, origin, ring, device_id, classification },
  context  = { src_ip, geo, ts, session_id, request_id }
) -> Decision{ allow, reason, obligations[] }
```

`filter_by_site()` becomes a **query-shaping call** that asks the PDP for the subject's
permitted `sites/origins` and filters rows — same UX, one policy source.

### 6.2 RBAC (coarse) — in Keycloak

Roles carry verb sets. Illustrative:

| Role | view | export | locate | command | set_capture_mode | ota | edit_config | manage_users |
|---|---|---|---|---|---|---|---|---|
| `viewer` | ✅ | ✅ | | | | | | |
| `analyst` | ✅ | ✅ | ✅ | | | | | |
| `operator` | ✅ | ✅ | ✅ | ✅ | ✅ | | | |
| `field-admin` | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | |
| `user-admin` | ✅ | | | | | | | ✅ |

This finally splits **"reads a dashboard"** from **"pushes firmware to a field sensor."**

### 6.3 ABAC (fine) — attributes + step-up

Every action is additionally constrained by attribute rules, e.g.:

- **Site/origin scope:** `resource.site ∈ subject.allowed_sites` (∗ bypass) AND
  `resource.origin ∈ subject.allowed_origins`.
- **Classification:** `subject.clearance ≥ resource.classification`.
- **Field-impacting actions** (`ota`, `edit_config`, `set_capture_mode`, `command`,
  remote wipe/reboot) require **all** of:
  1. role grants the verb, **and**
  2. `subject.can_field_command == true`, **and**
  3. **step-up**: token `acr` indicates **fresh MFA** (`max_age` re-auth, e.g. ≤ 5 min) —
     this is the **replacement for the dead `ENTRA_ONLY` rule**, using Keycloak MFA instead
     of Entra, **and**
  4. optionally **dual-control** (two-person rule): a second `field-admin` approves within N
     minutes for the highest-impact actions (remote wipe, fleet-wide OTA). Modeled as a PDP
     **obligation** the admin app enforces via a pending-approval record.

Obligations returned by the PDP (e.g. `require_step_up`, `require_second_approver`,
`audit_as_sensor_impacting`) let policy stay declarative while the app performs the workflow.

---

## 7. The one real choice — the Policy Decision Point (options)

All three use Keycloak for AuthN + coarse RBAC + self-service + user events. They differ in
**where fine-grained ABAC lives**.

### Option A — Keycloak (OIDC) + **OPA** (Open Policy Agent) as the PDP  ⭐ recommended
- ABAC policy is **Rego**, versioned in this repo, unit-tested (`opa test`), decoupled from
  Keycloak. Admin calls a local **OPA sidecar** (or embedded WASM) with the decision input;
  gets `allow` + obligations.
- **Pros:** most expressive + portable; policy-as-code with CI tests and code review; the
  *same* PDP can later authorize ingest/validator/gov service calls; decision logs are a
  natural audit source; no coupling of policy to the IdP.
- **Cons:** one more component to run (a lightweight sidecar); Rego learning curve.
- **Best when:** ABAC will grow (multiple sites, origins, classification, dual-control) and
  you want policy reviewed like code. **This is the recommendation.**

### Option B — Keycloak **Authorization Services** (all-in-one)
- Model resources/scopes/policies **inside Keycloak** (role, attribute/JS, time, aggregate
  policies). Admin asks Keycloak for permissions (UMA ticket / entitlement API / token
  introspection).
- **Pros:** fewest moving parts (one system to run/patch/ATO); central admin UI; no extra
  sidecar.
- **Cons:** policy is **coupled to Keycloak** and less expressive/portable than Rego/Cedar;
  JS policies are harder to unit-test and are being de-emphasized upstream; every
  fine-grained decision may add a Keycloak round-trip (mitigate with RPT caching).
- **Best when:** you want the smallest operational/ATO footprint and ABAC stays moderate.

### Option C — Keycloak (OIDC) + **Cedar** (open-source policy language) as the PDP
- Like Option A but policy is **Cedar** (schema-typed, purpose-built for authZ, supports
  **formal analysis** of policies). Run via `cedar-agent` or embedded.
- **Pros:** typed schema catches policy errors; formal reasoning ("can anyone ever do X?");
  clean subject/action/resource model that fits this domain well.
- **Cons:** smaller ecosystem than OPA today; another runtime to introduce; team ramp-up.
- **Best when:** provable authorization properties matter for ATO and you value a typed schema.

### Comparison

| Criterion | A: KC + OPA ⭐ | B: KC Authorization Services | C: KC + Cedar |
|---|---|---|---|
| Policy expressiveness | High (Rego) | Medium | High (typed) |
| Policy-as-code / CI tests | ✅ strong | ⚠️ limited | ✅ strong |
| Portable to services (ingest/gov) | ✅ | ⚠️ Keycloak-bound | ✅ |
| Operational footprint (ATO surface) | +1 sidecar | **smallest** | +1 sidecar |
| Formal analysis | ❌ | ❌ | ✅ |
| Ecosystem maturity | **largest** | large | growing |
| Coupling to IdP | low | **high** | low |

**Recommendation:** **Option A (Keycloak + OPA).** It best satisfies the finer verbs, the
site/origin/classification ABAC, dual-control obligations, and future service-plane reuse,
with policy reviewed and tested like code. Choose **Option B** if minimizing components/ATO
scope outweighs expressiveness; choose **Option C** if provable policy properties are required.

---

## 8. Service plane & device plane

- **Service-to-service (recommended alongside any option):** replace the shared **gov SAS
  bearer** (`receiver.py:751-757`, not constant-time), static **per-device bearer tokens**,
  and **`x-report-token`** with **Keycloak `client_credentials`** — one client per service
  (`ingest`, `validator`, `admin`, `gov-receiver`, report-cron), each with scoped roles and
  **rotatable** secrets (in Key Vault). Same Keycloak the QST path already uses. This closes
  the shared-secret and non-constant-time-compare gaps.
- **Device plane stays separate.** The Barrel Proof JWS registry (per-device ES256 keys,
  enrollment, rotation slots, revocation) is a stronger fit for tens of thousands of devices
  than Keycloak clients, and it already does hardware attestation and site-secrecy
  (`enrollment.py:345-347`). Devices are **machine principals**; their `device_id → site/origin`
  binding is consumed **as a resource attribute** by the PDP (e.g. "who may push OTA to a
  `GRANITE-*` sensor at site X"), not as Keycloak identities.

---

## 9. Auditing design (requirement #4 — the field-impact focus)

Two complementary streams, both retained and forwarded to a SIEM:

1. **Keycloak events** — login success/failure, logout, MFA, password reset, admin mutations
   (user create/disable/role-change). Native; export via Keycloak's event listener SPI /
   `admin-events` to the audit sink.
2. **Application access audit** (the new, primary requirement) — emitted at the PEP on **every
   authorization decision**, structured:

   ```json
   {
     "ts": "2026-07-28T14:03:11Z", "request_id": "…", "session_id": "…",
     "actor": { "sub": "…", "email": "jane@…", "roles": ["field-admin"] },
     "from": { "src_ip": "…", "geo": "…", "user_agent": "…", "acr": "mfa" },
     "page": "/sensors/GRANITE-014",
     "action": "ota",
     "resource": { "type": "sensor", "device_id": "GRANITE-014", "site": "…", "origin": "device" },
     "decision": "allow", "policy": "opa:sensor.ota.v3",
     "sensor_impacting": true,
     "obligations": ["step_up_satisfied", "second_approver:john@…"],
     "before": { "capture": true }, "after": { "ota_version": "Gen 3.52" }
   }
   ```

   - **From where:** `src_ip` + **geolocation** + user-agent captured at the PEP (behind the
     SCIF-CIDR ingress, so the source is meaningful).
   - **What page / what action:** route + verb + resource, for **every** request, not just
     logins.
   - **Sensor-impacting flag:** actions that reach a field device — `ota`, `edit_config`,
     `set_capture_mode`, `command`, remote **wipe/reboot** (via `/v1/device-config`,
     `enrollment.py:270-319`) — are tagged `sensor_impacting: true`, carry the **target
     device_id** and a **before/after** snapshot, and require the step-up/dual-control
     obligations from §6.3.

- **Tamper-evidence / retention:** append-only. Keep the Cosmos `audit` container (1-yr TTL
  already, `config.py:114-115`) but **write-once** (no updates), and additionally **hash-chain**
  sensor-impacting entries (each record includes the prior record's hash) and/or mirror to
  **immutable (WORM) blob storage** so the field-action trail is provably unaltered. Forward
  both streams to the gov SIEM for alerting (e.g. alert on `ota` outside change windows, or
  any `deny` on a field action).

---

## 10. Migration path (phased, non-breaking)

Each phase is independently deployable and reversible. **This document itself changes nothing.**

- **Phase 0 — Stand up Keycloak (isolated).** Deploy Keycloak (Container App/AKS) + Postgres +
  Key Vault, FIPS mode, behind the SCIF perimeter. Realm-as-code. Wire SMTP (or decide the
  fallback, §5.2). No app change yet.
- **Phase 1 — Admin becomes an OIDC RP (dual-auth).** Add OIDC Code+PKCE login **alongside**
  the existing local password (feature-flagged). Import `users` → Keycloak users + attributes.
  Validate tokens via JWKS. `ADMIN_REQUIRE_AUTH` semantics preserved.
- **Phase 2 — Single PEP.** Route `require()`, `filter_by_site()`, and inline checks through
  `authz.py` `authorize()`. Behavior-preserving (still maps to today's admin/viewer + site) —
  a pure refactor gated by tests + the existing Authz Test page (`server.py:1762-1816`).
- **Phase 3 — Introduce the PDP + step-up.** Add the chosen engine (OPA/KC-AS/Cedar) behind
  `authorize()`. Introduce finer roles, ABAC attributes, and the **step-up/dual-control** for
  sensor-impacting actions. Turn on the full audit stream.
- **Phase 4 — Service clients + retire local password.** Move gov/report/service auth to
  Keycloak `client_credentials`; disable the local password path once all operators are on
  Keycloak + MFA. Secrets → Key Vault.

**Rollback:** each phase leaves the prior mechanism in place until cutover; feature flags allow
instant revert.

---

## 11. What each requirement maps to

| Requirement | Where it's satisfied |
|---|---|
| Individual users | Keycloak realm users (§5.1); import from Cosmos `users` |
| Self-service password change | Keycloak Account Console (§5.2) |
| Email password reset (OTP/link) | Keycloak reset-credentials flow + SMTP (§5.2) — **confirm SMTP egress** |
| MFA (no Entra) | Keycloak TOTP + WebAuthn/FIDO2 (§5.2) |
| Fine RBAC | Keycloak roles → verb sets (§6.2) |
| ABAC (site/origin/classification) | PDP over subject+resource attrs (§6.3, §7) |
| Step-up for sensitive writes (replaces dead `ENTRA_ONLY`) | Keycloak `acr`/`max_age` step-up (§6.3) |
| Audit: who / from where / page / action | PEP access-audit stream (§9) |
| Field-impacting actions specially handled | `sensor_impacting` flag + step-up + dual-control + hash-chain (§6.3, §9) |
| No Entra | Self-hosted Keycloak throughout |

---

## 12. Prerequisites & open questions (decide before Phase 0)

1. **SMTP/email egress** in the gov boundary — the gating dependency for self-service reset
   (§5.2). Which of the three fallbacks applies?
2. **Keycloak hosting** — Container App vs AKS vs VM; HA replica count; Postgres tier; FIPS JVM.
3. **PDP choice** — A (OPA, recommended), B (Keycloak-AS), or C (Cedar).
4. **ATO impact** — adding Keycloak (+ optional PDP sidecar) expands the accreditation
   boundary; confirm the security officer's appetite (Option B minimizes this).
5. **Dual-control scope** — which actions require a second approver (suggest: remote wipe,
   fleet-wide OTA) vs step-up only.
6. **Break-glass** — a Keycloak-independent emergency admin path (today: `seed_admin.py` CLI)
   must be preserved and audited.
7. **Device-plane binding** — confirm the PDP should read `device_id → site/origin` from the
   registry (`registry.py`) as resource attributes.

---

## 13. Relationship to the existing scaffold

The lightweight [`admin/src/admin/authz.py`](../admin/src/admin/authz.py) + Authz Test page
(commit `53d5384`) is **not wasted** — it is exactly the **PEP seam** this design builds on. The
simple version answers *"does role R with sites S do action A?"* today; this design keeps that
call signature and swaps the body for **Keycloak identity + a real PDP + audit obligations**.
The simple solution can ship first (immediate consolidation); this is its hardened successor.

---

## 14. Org / multi-site tenancy (e.g., Marine / USMC)

A recurring need beyond per-site scoping: group **many sites under one org / service
branch** ("Marine" → USMC) and give that org its **own detection flow and its own
reporting**, while keeping authorization coherent. This section records the target
shape and the decisions behind it. **Design only — nothing here is built.**

### 14.1 Today
There is **no org / tenant / branch concept** in the codebase. The user record
([`auth/models.py`](../admin/src/admin/auth/models.py)) carries only `role`
(`admin`/`viewer`) + `allowed_sites`. The data plane already partitions by
**site → ring** — `stream_for_site()` ([`ingest/config.py`](../ingest/src/ingest/config.py))
routes a burst to the OWA ring vs the quad ring by site membership. That seam is
where an **org → ring** dimension hooks in.

### 14.2 Target shape (decisions)

| Layer | Decision | Mechanism |
|---|---|---|
| **Identity** | `org` attribute on the user (Marine → `org=USMC`), expands to that org's sites | new `org` field + an `org→sites` map; `filter_by_org` mirrors `filter_by_site`; in Keycloak a **"USMC" group → `org` claim** |
| **Ingest routing** | Org sites route to their own ring | extend `stream_for_site` → e.g. `audio_bursts_usmc` (same pattern as today's quad/OWA split) |
| **Detectors** (eventual) | **Own detectors per org** | dedicated `detector-usmc` + `validator-usmc` on the org ring → `detections_usmc` |
| **Cosmos** | **Shared** `detections` container, `org`-tagged; isolation is **RBAC-only** | per-org validators upsert to the same container with `org=USMC` |
| **Reporting** | **Different output per org** | `detections_usmc` → org-scoped `tak_publisher` → the org's own TAK/CoT feed + org-scoped admin views |

### 14.3 Key implication — shared Cosmos makes RBAC the sole isolation control
Because the detections store is shared, **RBAC is the only thing preventing
cross-org detection leakage** (separate containers would fail *closed*; a shared
container fails *open* if a filter regresses). Accepted trade for one store / one
schema / one backup / lower cost — but it means:
- `org` must be a **first-class ABAC attribute at the single PEP** (§6.1), **default-deny**,
  and **tested** — the same rigor as the field-impact rules (§6.3).
- `org` is both a **subject** attribute (who) and a **resource** attribute (which flow):
  the policy reads *"a USMC operator sees/acts only on `org=USMC` streams & detections."*
- Every detection doc carries `org`; every org-scoped query is org-filtered at the PEP,
  not by container boundary.

### 14.4 Scaling rationale — org is also the shard key
Splitting flows by org is not only isolation; it is the **horizontal-scale path**, so
the "own detectors eventually" plan and the "we'll outgrow one stream" plan are the
**same move**:

- A single `audio_bursts` stream is **validated to ~1,000 sensors** (~200 bursts/s on
  Redis P1 6 GB, zero evictions, ~1.2 s p50 at saturation — see
  [STRESS_TEST_1K.md](STRESS_TEST_1K.md)). It **breaks down around ~2,000** — the
  stress-test doc's own *"clustering path for 2k+."*
- The wall is **Redis bandwidth × consumer fan-out**, not CPU: `audio_bursts` has
  **5–6 consumer groups** (voice-filter, detector, detector-16k, resampler, archiver,
  +Specter) that each re-read every entry, so effective egress ≈
  `(sensors/5) × ~60 KB × ~6` → ~72 MB/s at 1k, ~144 MB/s at 2k (over a single node).
  A secondary wall is **retention** (`MAXLEN / bursts-per-s` shrinks as the fleet grows;
  when the window drops below a consumer's worst-case lag, unread bursts trim = silent loss).
- **The multiplier is the fan-out, not the sensor count.** Sharding `audio_bursts` into
  `audio_bursts_usmc` + `audio_bursts_<other>` puts a fraction of the sensors **and** a
  fraction of the fan-out on each stream — so **per-org rings roughly double headroom per
  split** while delivering the tenancy separation. Org is a natural shard key.

### 14.5 Two-phase path (non-breaking)
1. **Logical first** — add `org` to the user model + `org→sites` map; tag bursts &
   detections with `org` through the **shared** detectors; stand up org-scoped
   `detections_<org>` reporting streams + org-scoped RBAC/TAK. Delivers **distinct
   reporting immediately**, cheaply; Cosmos stays shared + `org`-tagged.
2. **Physical detectors later** — route the org onto its own ring + dedicated
   `detector-<org>` / `validator-<org>` when compute isolation or scale past ~1–2k
   demands it. The Cosmos + RBAC model is **unchanged** across both phases.

### 14.6 Worked example — "Camp Lejeune as a Marine site"
- **Today.** Camp Lejeune is identifiable as a **site** the standard way — add a row to
  `SITE_CODEWORDS` ([`admin/site.py`](../admin/src/admin/site.py)) + the parity-guarded
  [`ingest/codewords.py`](../ingest/src/ingest/codewords.py), with its own device-id
  codeword prefix. What the pipeline **honors today is per-*site* RBAC**: a user with
  `allowed_sites=["Camp Lejeune"]` sees only its sensors/detections. There is **no "Marine"
  grouping** and **no separate Marine flow** — as a US site it rides the shared quad ring
  like everyone else (`validator="Phantom"`, one `detections` store, one TAK feed). If
  "Marine" spans several bases, today you must **list every base** in `allowed_sites`.
- **Under §14.** Camp Lejeune becomes one member of `org=USMC` (`org→sites: USMC → [Camp
  Lejeune, …]`). A Marine user gets `org=USMC` (not a hand-listed site set); ingest routes
  USMC sites to `audio_bursts_usmc`; eventually `detector-usmc`/`validator-usmc` confirm into
  the **shared** Cosmos tagged `org=USMC`; and USMC reporting goes to its **own TAK feed**.
  The pipeline **honors the org end-to-end** — routing, detection, and reporting.

### 14.7 Org construct — options, decisions, and when Keycloak is needed

The org construct must serve **two consumers**: the admin/RBAC side (per-request:
"who is this human, what may they see") and the **pipeline** (per-burst,
**server-authoritative from `device_id`**: "what org does this device/site belong to
→ which ring / reporting"). Five ways to model it:

| Option | Representation | RBAC use | Pipeline use | Trade |
|---|---|---|---|---|
| **A. Flat tag** | `org` string on the codeword row + user + bursts/detections | `allowed_orgs` + `resource.org` | derive org from device→site→org | simplest, no new store; org duplicated across admin+ingest codeword tables; flat |
| **B. Org registry** | dedicated `orgs` entity `{id,name,parent,sites[],ring,tak_endpoint}` | resolve `user.org` → registry | ingest reads (cached) org→ring; reporting reads org→TAK | centralized/extensible; a new store both services must read |
| **C. Hierarchy** | org tree (DoD→Navy→USMC→base) | scope at a node → see subtree | ring/reporting per node | matches DoD, roll-up; most complex |
| **D. Keycloak groups** | group path `/USMC/Camp-Lejeune` → `org` claim | token carries org (self-service/MFA/audit come with it) | **not in per-burst path** — needs a mirrored org→site/ring map | best human side + hierarchy; can't serve the hot path alone |
| **E. Codeword-derived** | org baked into the device codeword; derived server-side like site | `allowed_orgs`; detections carry derived org | **zero new per-burst lookup** — same codeword resolution ingest already does | perfect trust-model fit; ties org to provisioning |

**Layered recommendation (adopted).** Single source of truth in a **registry (B)**,
org **derived server-side from the codeword (E)** for the hot path, surfaced to humans
via **Keycloak groups (D)** when the IdP lands; **start flat (A)** in Phase 1.

**Decisions (2026-07-31):**
- **Cardinality 1:N** — joint bases get **distinct site names/codewords per org** (no M:N).
- **Hot-path rule confirmed** — org is derived **server-side from `device_id`**, never
  device-sent, never a per-burst IdP call (same trust model as site).
- **Authoritative source today = the codeword table** (`SITE_CODEWORDS → {site, org}` +
  the parity-guarded `ingest/codewords.py` copy) — populatable now; promote to the
  registry (B) at >1 org.
- **Super-user views** — a role/attribute that sees **all** orgs (`allowed_orgs=["*"]`,
  mirroring today's `sees_all` site bypass).

**When is Keycloak needed?** **Not for the org construct or pipeline tenancy** — the
whole org side runs on today's stack (org tag on codewords + the `users` store,
`filter_by_org`, super-user bypass, codeword-derived pipeline routing, per-org reporting
streams — all on the existing local-password session auth + the [`authz.py`](../admin/src/admin/authz.py)
seam). Keycloak is triggered only by **operator-credential** features, none of which the
org model provides:
1. **Self-service password reset via email** — the **first real trigger** (today's store
   does admin-set + force-change, not self-service email reset).
2. **MFA / step-up** (TOTP/WebAuthn) for field-impacting actions.
3. **Hardened audit / session control** (login events, non-fail-open brute-force, revocation).
4. Later: group-hierarchy management at scale, SSO, service-to-service `client_credentials`.

**Bottom line: org + pipeline tenancy can ship now without Keycloak; Keycloak enters
when you want self-service email reset + MFA + hardened audit for operators** — the
human-identity layer, decoupled from the tenancy.

### 14.8 MFA readiness (build-ready, enable later)

MFA is **not** being enabled now, but the design keeps it **one config flip away** —
readiness costs almost nothing and enabling it is a toggle, not a rebuild:

1. **Step-up seam present from day one.** The PEP's field-impacting-action rule
   (§6.3) already references an **auth-strength / `acr`** attribute on the subject.
   Today it is **permissive** (satisfied at password strength) — nothing is enforced,
   but the check exists, so enabling MFA later is a **policy tightening, not a new code
   path**. Even on the pre-Keycloak local-password stack, keep the `authorize()` input
   carrying an `acr` / auth-strength field (always `"pw"` today).
2. **Deploy Keycloak MFA-capable, MFA-off.** When the IdP lands (driven by the first
   real trigger — self-service email reset, §14.7), stand it up with **TOTP +
   WebAuthn/FIDO2 authenticators configured but the conditional/required-MFA flow
   disabled**. Tokens carry `acr`/`amr` from the start; enrollment can be opt-in before
   it is mandatory.
3. **Enabling later = configuration, not code.** Turn on Keycloak's conditional-MFA
   authentication flow (optionally scoped to privileged groups / field-command roles)
   and tighten the PEP policy to require `acr=mfa` for field-impacting actions (§6.3).
   No app rework, no schema change, no fleet re-enrollment.

Net: MFA is a **latent capability** — the enforcement point and the IdP support are
provisioned now; the switch is a Keycloak flow toggle + a one-line policy change when
you are ready.

### 14.9 Initial org assignment + per-org endpoints (decided 2026-07-31)

**Initial orgs (4)** — cardinality **1:N** (a site belongs to one org; joint bases get
distinct site names). This mapping is a **config artifact** for now — **not yet wired to
routing** (that's the Phase-1 build):

| Org | Sites |
|---|---|
| **Jackalope** | Jordan, Israel, Kuwait, Germany, Saudi Arabia, Palestinian Territories (the OWA-ring / OCONUS gov feed) |
| **Shaw** | Shaw (the `SH###` gov feed) |
| **Marine** | Camp Lejeune (display name kept; codeword `LEJEUNE`, legacy `MESO`) + future Lejeune-area sites |
| **Patrick** | Patrick, R&D, + the gov-but-quad sites (Florida, New York, Hawaii, Honolulu, Null Island) + unmapped |

**Codeword cleanup (done 2026-07-31 — maintenance, not org-wiring).** `SITE_CODEWORDS`
is now `{Patrick: PATRICK, Camp Lejeune: LEJEUNE, R&D: BENCH}`. Retired Shaw's `IRONWOOD`
(Shaw is the `SH###` gov feed now → `FEED_SITES`) and Buffalo Trace's `COOPER` (dead R&D).
Camp Lejeune's codeword renamed `MESO → LEJEUNE` (display name unchanged); the 8 legacy
`MESO-###` phones map via a `normalize_site` alias and stay signature-enforced (`MESO-`
kept in `ENFORCE_SIGNED_PREFIXES` alongside the new `LEJEUNE-`).

**Per-org endpoints:**
- **Reporting / TAK** — always **separate per org** (the org's own CoT feed).
- **Admin / operator access** — **Option 2 recommended**: a separate Container App from
  the *same image*, its own ingress hostname/port + its own **SCIF-CIDR `ip-restrictions`**,
  `ADMIN_ORG=<org>`. (Container Apps `ip-restrictions` are per-app ingress, not
  per-hostname, so a single app with extra hostnames **cannot** carry per-org network
  ACLs.) This is the network boundary that complements the **RBAC-only Cosmos** isolation.
  **Option 1** (one app, extra hostname, org pinned by `Host` header) is the lightweight
  alternative — a scoped front door sharing one network policy. Either way, pin `org` from
  the **URL** and cross-check against the user's `allowed_orgs`; a super-user
  (`allowed_orgs=["*"]`) may use any org's URL.
- **Ingest** — **never** per-org (device-facing; `org` is derived server-side from
  `device_id`).
