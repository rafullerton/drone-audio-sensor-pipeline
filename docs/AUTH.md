# Admin dashboard auth + site RBAC

The admin dashboard (`drone-audio-admin`) gates every page behind an
authenticated, provisioned user and filters all site-bearing data to the
caller's allowed sites. The co-tenant QST app is **not** affected — it keeps its
"all" view (the old `review/` app was deleted 2026-06-13).

## Model

Two login paths feed **one identity**, then one lookup decides access:

| Path | How | Who |
|---|---|---|
| **Entra** (Easy Auth) | Container Apps sets `X-MS-CLIENT-PRINCIPAL-NAME` | org users outside the SCIF (MFA via Entra) |
| **Local** | username/password → signed session cookie | SCIF operators (no Entra MFA possible) |

Both resolve to an email, then the **`users` Cosmos container** (one doc per
email) yields `role` (`admin`/`viewer`) + `allowed_sites` (`["*"]` = all).
The same container is the credential vault: local users have a `password_hash`
(Argon2id), Entra users don't. **Default-deny:** no record (or `disabled`) → no
access. The cookie is an identity assertion only — role/sites are re-read every
request, so disabling a user takes effect immediately.

Site filtering is one choke point: detections/sensors/devices are already
normalized to a site (`site.py: normalize_site`), and `filter_by_site` drops
anything not in the caller's set (admins bypass). Sites today: **Patrick, Shaw,
Buffalo Trace, Camp Lejeune, Honolulu, R&D** (the codeword map in `site.py` is
the source of truth).

### Compensating controls (single-factor local logins)

Because SCIF local admins authenticate with a password only:
Argon2id hashing + a ≥14-char policy + forced change on first login;
Redis-backed login lockout (5 fails / 15 min); `HttpOnly`/`Secure`/`SameSite=Strict`
cookie; full audit trail (`audit` container, 1-yr TTL); and an optional **IP
allowlist** on ingress (`admin_allowed_cidrs`) — the strongest control, locking
the login surface to SCIF egress ranges.

## Bootstrap & rollout (do in this order)

The store starts empty; seed the first admin out-of-band, *then* turn auth on
(flipping it first only fails safe — the UI denies everyone, but the seed CLI
writes Cosmos directly and still works).

1. **Apply infra** (creates `users` + `audit` containers, session secret, env):
   ```
   tofu apply -target=azurerm_cosmosdb_sql_container.users \
              -target=azurerm_cosmosdb_sql_container.audit \
              -target=azurerm_container_app.admin -var-file=mchmr.auto.tfvars
   ```
2. **Deploy the admin image** with the auth code (build `admin:vNN`, update app).
3. **Seed the SCIF admins** — run with your own Entra creds (a **time-bound**
   ~1h token via `az login`; no standing key). One admin per person:
   ```
   az login
   export ADMIN_COSMOS_ENDPOINT=https://<cosmos-acct>.documents.azure.us
   export ADMIN_COSMOS_DATABASE=drone
   python -m admin.seed_admin --email ops1@you.us --role admin --sites '*'
   python -m admin.seed_admin --email ops2@you.us --role admin --sites '*'
   # site-scoped viewer example:
   python -m admin.seed_admin --email shaw-watch@you.us --role viewer --sites Shaw
   ```
   (Or run it inside the container.) New local users are flagged
   `must_change_pw` — they set their own password on first login.
4. **Turn auth on:** set `admin_require_auth = true` and re-apply the admin app.
5. **(Recommended) Lock ingress to the SCIF:** set
   `admin_allowed_cidrs = ["<egress>/24", ...]` and re-apply.

After step 4, admins manage everyone else from the **Users** page in the UI —
no CLI needed for day-to-day.

## Entra Easy Auth (optional — for org viewers outside the SCIF)

Local auth needs none of this; do it only to let Entra users sign in. It needs a
Gov-tenant app registration (your Entra admin), so it isn't fully in Terraform.
Set Easy Auth to **allow unauthenticated** so the local path still works — the
app enforces auth itself.

```
# 1) Register an app in the Entra (Gov) tenant; capture the client id.
# 2) Wire Easy Auth on the Container App, unauthenticated allowed:
az containerapp auth microsoft update -g BattleLabAFTAC -n drone-audio-admin \
  --client-id <app-client-id> \
  --issuer https://login.microsoftonline.us/<tenant-id>/v2.0
az containerapp auth update -g BattleLabAFTAC -n drone-audio-admin \
  --unauthenticated-client-action AllowAnonymous
```

Entra users still need a `users` record to be authorized — add them via the
Users page (check **Entra**, no password) or:
```
python -m admin.seed_admin --email jdoe@you.us --role viewer --sites Patrick --entra-only
```

## Rotating the session secret

`random_password.admin_session_secret` lives in TF state. To force every local
session to re-login: `tofu taint random_password.admin_session_secret` then apply.
