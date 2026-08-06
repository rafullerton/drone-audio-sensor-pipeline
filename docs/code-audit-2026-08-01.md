# Code audit — Bourbon Trail pipeline

**Date:** 2026-08-01, revised 2026-08-02 · **Scope:** entire repo (258 Python, 129 Kotlin, 24 Terraform, 20 Dockerfiles) plus identity/access verified against the live `MCHMR` tenant and the running `drone-audio-admin` app.

Every finding below was verified by reading the code or querying live infrastructure, not taken from tool output. Several tool findings did **not** survive that check — they are recorded in [§7](#7-investigated-and-dismissed) rather than deleted, so the same false leads don't get re-investigated later.

**Related:** [docs/threat-model/](threat-model/) holds an OWASP Threat Dragon v2 STRIDE model (25 elements, 36 threats). It is the architectural threat register; this document is the code/infrastructure audit. Overlaps are cross-referenced where they exist.

## Tooling

All free / open source. Installed into an isolated venv (nothing added to project deps).

| Tool | Version | License | Covers |
|---|---|---|---|
| **Ruff** | 0.16.1 | MIT | Python lint, bugs, `S` = flake8-bandit security ruleset |
| **Trivy** | 0.71.1 | Apache-2.0 | Dependency CVEs, secrets, IaC/Dockerfile misconfig, SBOM |
| **Threat Dragon** | 2.6.2 | Apache-2.0 | STRIDE threat model (pre-existing, see `docs/threat-model/`) |

Bandit was dropped as redundant — Ruff's `S` rules are a direct port of Bandit's checks, and Bandit stalled scanning `ingest/.venv`.

Reproduce:

```bash
ruff check . --exclude .venv-backfill --isolated --select S --statistics   # security
ruff check . --exclude .venv-backfill --statistics                          # quality
trivy fs . --scanners vuln,secret,misconfig --skip-dirs "<see sbom/generate_sbom.sh>"
```

There is **no ruff/flake8/mypy config anywhere in the repo** — the quality numbers below come from Ruff's built-in defaults. Adding a `pyproject.toml` with an agreed ruleset is step one for making this repeatable.

---

## 1. Security

**Headline: no secrets are leaked in git.** That was the highest-stakes question and it comes back clean — the 219 CRITICAL secret hits and 5 SQL-injection hits were all verified false. Details in [§7](#7-investigated-and-dismissed).

### Real, worth fixing

| Sev | Finding | Location |
|---|---|---|
| **Low** | `xml.etree.ElementTree.fromstring` parses CoT XML off a socket. Tested: both XXE and entity expansion are refused (§7). No external ingress, `tier=test` component. Runtime is `python:3.11-slim`, whose expat version is **unverified** — check with `python -c "import pyexpat; print(pyexpat.version_info)"` in the image. `defusedxml` is optional belt-and-braces. | [tak_receiver/src/tak_receiver/main.py:34](../tak_receiver/src/tak_receiver/main.py#L34) |
| **High** | Storage account has **no `network_rules` block at all**, so Azure applies its default of `default_action = "Allow"` — the account's data endpoints accept connections from any network. Not anonymous access (`allow_nested_items_to_be_public = false`, container is `private`), so a credential is still required — but `shared_access_key_enabled = true` (with an in-file TODO to disable it) means a leaked account key is usable from anywhere on the internet with no network barrier. Those keys sit in plaintext local `terraform.tfstate`. For a Gov audio store this is the missing layer of defense in depth. **Caveat: TF state has drifted from live — confirm against the running account before acting.** | [infra/terraform/storage.tf:11-35](../infra/terraform/storage.tf#L11-L35) |
| Medium | SHA-1 used in `hashlib`. Fine if it's a cache/dedup key, a real problem if it authenticates anything — worth a look. | [gov_receiver/receiver.py:254](../gov_receiver/receiver.py#L254) |
| Medium | All 19 Dockerfiles run as **root** (`DS-0002`). Add a non-root `USER`. | all services |
| Medium | Storage account: no logging, no CMK, no infrastructure encryption (`AZU-0057/0060/0061`). Likely matters for the gov/OCONUS posture. | [infra/terraform/storage.tf](../infra/terraform/storage.tf) |
| Low | 19 Dockerfiles have no `HEALTHCHECK`. Container Apps has its own probes, so this is cosmetic unless you run these outside ACA. | all services |

Dependency CVEs: **18 total (12 HIGH)** — all `urllib3 2.6.3` and `yt-dlp 2026.3.17`, and all confined to `*/ganon_v4_pkg/requirements.txt`. **The Dockerfiles install the service-level `requirements.txt`, not the ganon one, so none of these ship to production.** They're a local research-tooling concern (yt-dlp is there for pulling the OWA/YouTube training audio).

---

## 2. SBOM & CVE monitoring — the headline problem

Generated: `sbom/sbom-cyclonedx.json` (CycloneDX 1.7), `sbom/sbom-spdx.json`. **Both are close to useless as-is, and the reason is structural.**

Trivy can only place a component in an SBOM when it can resolve an exact version. Only `==` pins qualify. Across 23 requirements files, **72 of ~223 declared deps are pinned** — and the SBOM contains exactly those 72. The other ~151 (`redis>=5.0`, `numpy>=1.26`, `azure-cosmos>=4.5`, …) are simply absent.

It gets worse when you ask *which* 72:

| Components | Manifest | Ships to prod? |
|---|---|---|
| 31 | `validator/ganon_v4_pkg/requirements.txt` | **No** |
| 31 | `admin/ganon_v4_pkg/requirements.txt` | **No** |
| 6 | `gov_receiver/requirements.txt` | Yes |
| 2 | `validator/requirements.txt` | Yes |
| 1 | `detector/requirements.txt` | Yes |
| 1 | `admin/requirements.txt` | Yes |

**62 of 72 components come from a research package the Dockerfiles never install. Ten components represent the actual deployed footprint of 20 services.** The SBOM inventories what doesn't ship and misses what does — so CVE monitoring built on it would be worse than none, because it would look green.

Also entirely missing:
- **Transitive dependencies** — requirements.txt lists direct deps only. The real installed closure is several hundred packages.
- **All Android/Kotlin deps** — 32 declared across 3 Gradle modules, 0 lockfiles, 0 components in the SBOM. The phone app (Bonded) has no CVE visibility at all.

### The fix

Do **not** try to solve this by pinning everything by hand — that fights the problem from the wrong end.

1. **Generate the SBOM from built images, not source.** `trivy image` reads the installed site-packages and the OS layer, giving exact resolved versions and full transitives regardless of how the requirements file is written. `sbom/generate_sbom.sh image <acr> <tag>` does this per service. This single change takes coverage from 10 real components to the true several-hundred.
2. **Then** add `pip freeze`-style constraint files (or move to `uv`/`pip-compile` lockfiles) so builds are reproducible and the image SBOM is stable between builds.
3. **Android:** enable Gradle dependency locking (`dependencyLocking { lockAllConfigurations() }`) to get `gradle.lockfile`s that Trivy can read.
4. **Continuous monitoring:** feed the per-image CycloneDX files to OWASP **Dependency-Track** (free, self-hostable — the natural fit for an air-gapped/gov posture). It re-evaluates stored SBOMs against new CVEs continuously, so you learn about a new CVE without rebuilding. Alternatively run `trivy image` on a schedule in CI and fail on HIGH+.
5. Commit SBOMs as **CI artifacts, not repo files** — the two files in `sbom/` are a point-in-time snapshot and will go stale.

---

## 3. Architecture — SOA / microservices

**Verdict: genuinely microservice-*shaped*, but services integrate through a shared database rather than through contracts. That's the defining weakness.**

### What's right

- **20 independently deployable services**, each with its own `Dockerfile` and `requirements.txt`, each its own Container App. Deployment independence is real.
- **Redis Streams as an async event bus** between stages (ingest → AE → GANON/Phantom → detections). Event-driven, not a synchronous call chain — this is the right backbone and it keeps stages decoupled in time.
- **Clean layering inside `admin/`**: `server.py` (HTTP) → `repos/` (persistence) → Cosmos. The repository pattern is used properly, and the Azure SDK is *almost* confined to `repos/` + `auth/`.
- Sensible bounded contexts — ingest, validation, archival, detection, TAK egress are the right seams.

### What's wrong

**1. Shared-database integration (the big one).** Twenty files across `admin/`, `ingest/`, `validator/`, `archiver/`, `ast_filter/`, `ambient_filler/`, `ota_converge/`, `tools/`, and `scripts/` write Cosmos directly. Three *independent* services write the **same `detections` container**:

- `validator/src/validator/cosmos_store.py` (Phantom)
- `ingest/src/ingest/detections.py` (Cask)
- `admin/src/admin/mirror.py` (OWA thrifty-direct mirror)

This is the classic microservices antipattern: the database *is* the integration contract. The symptom is already documented in this repo — a "behavioral parity guard" across admin↔ingest↔validator, and `site_norm`/`load_site_registry` logic that must be kept byte-identical in three places. Any schema change needs a lockstep deploy of three services. The fix is for one service to own the container and expose writes via API or event, with the others publishing events instead.

**2. Vendored code duplication.** `ganon_cli_v4.py` is **byte-identical** (md5 `e413138d…`) in `admin/ganon_v4_pkg/` and `validator/ganon_v4_pkg/`, with a third near-copy in `stillhouse/app/src/main/python/ganon_pkg/`. That's ~8.8–9.5k lines copied three ways with no versioning. Combined with the triplicated `site_norm`, this is the single largest maintenance liability in the repo. It should be one versioned internal package installed by pin.

**3. God object.** [admin/src/admin/server.py](../admin/src/admin/server.py) is **2,563 lines**. The `repos/` layer below it is clean; the HTTP layer above it is not. Split by feature area.

**4. Layering leak.** [admin/src/admin/replay.py:133-136](../admin/src/admin/replay.py#L133-L136) instantiates `CosmosClient` directly, bypassing `repos/`. Minor, but it's the crack the boundary erodes through.

**5. Inconsistent service structure.** 11 services use `src/<pkg>/`; `ambient_filler` and `gov_receiver` are flat scripts (`gov_receiver/receiver.py` is 804 lines). Pick one.

**6. Near-total absence of interface seams.** Only 4 files in the entire service tree use `Protocol`/`ABC`/`abstractmethod`. Services bind to concrete Azure clients directly, which is what makes §4 hard.

---

## 4. Cloud portability

**Verdict: not portable. Azure is wired through the application layer, not isolated behind it.**

| Dimension | State |
|---|---|
| Infrastructure | Terraform is **100% `azurerm`** (the only non-Azure resource is `random`). 16 `azurerm_container_app`, Cosmos, Blob, Redis, Log Analytics, ACR. |
| SDK coupling | `azure.cosmos` (30), `azure.identity` (27), `azure.storage.blob` (20) imported across ~20 service directories — not behind adapters. |
| Auth | `DefaultAzureCredential` / managed identity throughout. |
| Gov cloud | `azure.us` endpoints — already committed to Azure Government. |
| Abstraction | Only 4 files use interfaces; `CosmosClient(` is instantiated directly in 15+ places, including outside repo layers. |

What *is* portable: everything is containerized, and **Redis is the one genuinely swappable dependency** — the event bus would move to any Redis anywhere unchanged. Container Apps → Kubernetes is a well-trodden path.

What isn't: **Cosmos DB is the hard lock-in.** The SQL-ish query API, `_ts` semantics, partition-key design, and `enable_cross_partition_query` are baked into query strings across many services. There is no repository abstraction outside `admin/`, so a move to Postgres/DynamoDB means rewriting persistence in every service. Blob → S3/GCS is mechanical by comparison.

Realistic cost to make it portable: introduce a persistence port (`Protocol`) per aggregate and push Azure behind adapters — `admin/repos/` already shows the pattern, it just needs to exist in the other 19 services. That's a significant refactor and only worth doing if multi-cloud is an actual requirement. **If Azure Gov is the permanent target, this lock-in is a reasonable trade** and the effort is better spent on §3's shared-database problem.

---

## 5. Code quality

940 findings from Ruff defaults. The distribution is more interesting than the total:

| Count | Rule | Read |
|---|---|---|
| 222 | `BLE001` broad `except Exception:` | **Not a reliability finding** — counts breadth, not silence; only 60 are truly silent and all sampled ones are legitimate. Full reasoning in [§7](#7-investigated-and-dismissed). Treat as style/consistency. |
| 111 | `SIM115` file not opened via context manager | Descriptor leaks in long-running services. Worth fixing. |
| 116 | `I001` unsorted imports | Cosmetic — auto-fixable. |
| 80 | `EXE001` shebang not executable | Noise. |
| 66 | `RUF046` unnecessary `int()` cast | Noise. |
| 33 | `PLW1510` `subprocess.run` without `check=` | A failed command returns a non-zero code that is never inspected. Distribution: `data/` 22, `scripts/` 8, `tools/` 2, `admin/` 1 — effectively all in analysis and tooling, one in a service. Low urgency. |
| 30 / 30 | unused imports / variables | Auto-fixable. |
| 230 | `S101` `assert` | Almost all in tests. Ignore. |

257 are auto-fixable with `ruff check --fix`.

---

## 6. Identity & access control

Verified against the live tenant and the running admin app on 2026-08-02.

### How access is actually enforced

Two layers, both in [admin/src/admin/server.py](../admin/src/admin/server.py).

**Route gates** — everything funnels through `require()` ([server.py:723-741](../admin/src/admin/server.py#L723-L741)). The 401/403 split is deliberate: **401** = no identity → redirect to `/login`; **403** = authenticated but no `users` record (default-deny), kept distinct so an unprovisioned user isn't bounced into a login loop.

| Gate | Routes | Requires |
|---|---|---|
| `require(request)` | 36 | any provisioned, enabled user |
| `require(admin=True)` | 15 | `admin` role |
| `_require_super(request)` | 5 | admin **+ all sites AND all orgs** |
| `_dev_only()` | 7 | `DEV_TOOLS` set, else **404** (not 403 — route reads as nonexistent in prod) |
| `entra=True` | **0** | dead code — see below |

**Data scoping** — passing a gate doesn't mean seeing everything. Org is pushed *into* the Cosmos query (`_query_orgs`, [server.py:759-765](../admin/src/admin/server.py#L759-L765)) so `LIMIT` applies after org scoping; site is filtered *after* (`filter_by_site`) as defense in depth. That ordering is why `_rlimit` ([server.py:746-750](../admin/src/admin/server.py#L746-L750)) gives scoped viewers a *larger* cap — the base cap is applied fleet-wide before the site filter, and without the bump a narrowly-scoped viewer's rows get starved.

**Auth is on in production, and the wiring was verified** — not assumed. `require_auth` defaults to `False` ([config.py:112](../admin/src/admin/config.py#L112)), which would make an unauthenticated caller an anonymous admin seeing all sites. The live app sets `ADMIN_REQUIRE_AUTH=true`, and `_env` prepends `ADMIN_` ([config.py:9-10](../admin/src/admin/config.py#L9-L10)), so the variable is genuinely read. Worth checking explicitly because a prefix mismatch here is the same silent-ignore bug class as the detector env-prefix incident, and it would have left the dashboard open with no error.

### Findings

| Sev | Finding |
|---|---|
| **Medium** | `admin_allowed_cidrs` defaults to `[]` ([admin.tf:223-227](../infra/terraform/admin.tf#L223-L227)) = **no IP restriction**. [AUTH.md:30-37](AUTH.md#L30-L37) calls this "the strongest control" compensating for single-factor SCIF logins, but the mechanism is only wired, not necessarily engaged — the `mchmr.auto.tfvars` that would set it is not in the repo. **Confirm whether it is set live.** If empty, password-only SCIF login is reachable from any network. |
| **Medium** | **SCIF operators are single-factor.** [AUTH.md:12-15](AUTH.md#L12-L15) is explicit: Entra users get MFA, local users are password-only. Compensating controls are real (Argon2id, ≥14-char policy, 5-fail/15-min Redis lockout, `HttpOnly`/`Secure`/`SameSite=Strict`, 1-yr audit) but no second factor exists. See "MFA options" below. |
| **Low** | **Dead `entra` gate with a misleading docstring.** `require(..., entra=True)` has an enforcement branch and a docstring claiming *"a local username/password admin can view but not mutate the user store"* — but **zero routes pass it**, so local admins *can* mutate it. That is correct for where the product landed (`/user-admin` is all-local), but the code reads as enforced when it isn't. Delete the parameter and branch. |

### Entra: what is actually available

The Keycloak design doc states *"No Entra ID / Azure AD is available in this environment"* ([RBAC_ABAC_KEYCLOAK_DESIGN.md:11-12](RBAC_ABAC_KEYCLOAK_DESIGN.md#L11-L12)). **That premise is factually wrong and should be corrected**, because it is load-bearing in a document that drives an architecture decision.

Measured against the live tenant:

| Capability | Result |
|---|---|
| Entra tenant | **Exists** — `MCHMR` / `mchmr.onmicrosoft.us`, `AzureUSGovernment` |
| Operator identity | **Exists** — `joe@mchmr.us`, a real Entra user |
| Graph read | Works — self, other users, all 37 app registrations |
| Create app registrations | **Allowed** — tenant policy `allowedToCreateApps: true` |
| Easy Auth on `drone-audio-admin` | **Not configured** (`{}`) |
| Privileged directory roles | **None** (only the group "AFTAC Users (BattleLab Integration)") |
| Create Entra users for others | **No** — requires User Administrator |
| `authenticationMethodsPolicy` | **Forbidden** — cannot see or set which MFA factors are enabled |
| Conditional Access policies | **Forbidden** — cannot see whether MFA is enforced |

**The correct conclusion is narrower than "no Entra," and it still rules Entra out for operators:** Easy Auth can only ever authenticate the one person who has a tenant identity. Every other operator would need an Entra account that cannot be provisioned here. The design goal is access to **webtools and data, not to Azure** — so a self-hosted directory is right, for this reason rather than the one currently written down.

### MFA options, given those constraints

Entra CBA/CAC and Conditional Access are all blocked on tenant-admin permissions that aren't held, so MFA must be self-hosted:

1. **Hardware TOTP fobs on the local path** — lowest lift. `pyotp` plus a `totp_secret` field; [models.py](../admin/src/admin/auth/models.py) is a clean dataclass with symmetric `to_doc`/`from_doc`, so the schema change is small. Fobs rather than phone apps, since the SCIF is the binding constraint. Real work is enrollment, encrypting the secret at rest, replay rejection, and backup codes; [lockout.py](../admin/src/admin/auth/lockout.py) already covers throttling.
2. **WebAuthn/FIDO2** — stronger and phishing-resistant; better hosted by an IdP than hand-rolled in FastAPI.
3. **Keycloak** — gets TOTP *and* WebAuthn, self-service reset, and an audit event stream without hand-rolling any of it. Heaviest lift, but it is the option where users are provisioned locally.
4. **GEOAxIS federation** — the only path giving real MFA without any tenant permission, because identity comes from GEOAxIS and no account is ever provisioned. Note: the `users` container is **email-keyed** ([models.py:43-44](../admin/src/admin/auth/models.py#L43-L44)), while CAC identity is durably **EDIPI**. Add EDIPI as the join key *before* federating, or identities get migrated later against a live audit trail.

---

## 7. Investigated and dismissed

Recorded so they are not re-investigated. Each was checked by reading code or running the attack.

| Claim | Verdict |
|---|---|
| 219 CRITICAL leaked Azure storage keys (Trivy) | **False.** 218 are in `terraform.tfstate` + `.backup`, both gitignored (`.gitignore:9-10`) and never committed (`git log --all` empty). The 219th is Microsoft's public Azurite emulator key. No secrets in git. |
| 5 SQL injection sites (`S608`) | **False.** Interpolated fragments are literal strings and generated `@org{i}` placeholder *names*; every value goes through `parameters=`. |
| 5 hardcoded passwords (`S105`/`S106`) | **False.** `s1_pass` is a GANON stage-1 threshold; the rest are test fixtures. |
| `tak_receiver` XXE / billion-laughs | **Overstated — downgraded to Low.** Tested: ElementTree refuses external entities, libexpat ≥ 2.6 refuses entity expansion (`limit on input amplification factor breached`). The app has **no external ingress** (internal TCP 8087) and is `tier=test`. `defusedxml` is optional belt-and-braces. |
| ~280 silently swallowed exceptions | **Withdrawn.** `BLE001` counts breadth, not silence — most handlers log, and 122 carry deliberate `# noqa` with reasons. Only 60 are truly silent, and every one sampled on the detection path is legitimate. The validator hot path is well built: per-candidate catch *with* logging, per-candidate ack, plus a `gather(return_exceptions=True)` guard ([pipeline.py:122-193](../validator/src/validator/pipeline.py#L122-L193)). |
| `entra=True` is a latent lockout | **False.** Zero routes pass it, so it never fires. The real issue is the opposite — a documented restriction that isn't enforced (§6). |

---

## Recommended order

1. **Confirm `admin_allowed_cidrs` is set live.** A variable check, not a project — and if it's empty, single-factor SCIF login is internet-reachable. Cheapest risk reduction available.
2. **Set the storage account network default to `Deny`.** One line, the only CRITICAL infra finding. Confirm against the running account first — TF state has drifted.
3. **Switch SBOM generation to image-based** (`sbom/generate_sbom.sh image`) and stand up Dependency-Track. Without this there is no real CVE monitoring, and the current SBOM gives false comfort by inventorying what doesn't ship.
4. **Correct the "No Entra available" premise** in [RBAC_ABAC_KEYCLOAK_DESIGN.md](RBAC_ABAC_KEYCLOAK_DESIGN.md) (§6). The conclusion survives; the stated reason doesn't, and it's the kind of claim a reviewer disproves in thirty seconds.
5. **Pick an MFA path for SCIF operators** (§6). Hardware TOTP is the pragmatic default; GEOAxIS is the strongest if the onboarding lead time is acceptable. Add EDIPI to the user model either way — it's additive and safe ahead of the decision.
6. **De-duplicate `ganon_v4_pkg`** into one versioned internal package.
7. **Give `detections` a single writing owner**; convert the other two to events.
8. Add a `pyproject.toml` ruff config + `--fix` the 257 mechanical findings, then gate CI on it.
9. Delete the dead `entra=True` parameter and its stale docstring.
10. Non-root `USER` in the 19 Dockerfiles; Gradle dependency locking for the phone app.
