# Threat Register — Drone Audio Sensor Pipeline — Azure Government

_Generated from `drone-audio-threat-model.json` (`python3 report.py`). This is the threat list that lives behind the diagram — in Threat Dragon you see it per-element in the side panel; here it is flattened._

> The not-yet-deployed Blob Finalizer redesign adds landing, recovery,
> source-ledger, catalog-currentness, and `archive_mode` trust boundaries. Its
> pre-cutover STRIDE review is maintained in
> [`BLOB_FINALIZER_ADDENDUM.md`](BLOB_FINALIZER_ADDENDUM.md). It is intentionally
> separate until an approved rollout updates the deployed-system diagram.

**36 threats across 20 elements.** Coverage matrix (● = threat of that STRIDE type on the element):

| Element | S | T | R | I | D | E |
|---|---|---|---|---|---|---|
| Field Sensor Phone (Android GRANITE/BENCH) | ● | ● | ● |  |  |  |
| Gov Feed Provider (RedVox / ENSCO) | ● | ● |  |  |  |  |
| Stillhouse Edge Sensor (on-device detect) | ● | ● |  |  |  |  |
| Ops / Admin User | ● |  |  |  |  |  |
| TAK Client (consumer) |  |  |  | ● |  |  |
| Ingest — Site Router (FastAPI, verify JWS) |  | ● |  |  | ● | ● |
| Signed Mgmt API /v1/* (enroll·rotate·SoH·OTA) |  | ● |  |  |  | ● |
| gov_receiver — Dispatch |  |  |  |  | ● |  |
| gov-worker — Geo Router (KEDA, unzip) | ● |  |  |  |  |  |
| Detector (Angels Envy / Specter-16k) |  | ● |  |  |  |  |
| Validator — GANON (quad only) |  |  |  |  | ● |  |
| Thrifty — OWA Detector (direct publish) |  |  | ● |  | ● |  |
| Voice Filter — Silero VAD (PII sidecar) |  | ● |  | ● |  |  |
| Redis — rings / candidates / detections / tracks |  | ● |  | ● | ● |  |
| Cosmos DB (detections·SoH·keys·audit) |  | ● |  | ● |  |  |
| Azure Blob — Archive (FLAC + rd-playback) |  | ● |  | ● |  |  |
| Bloodhound Tracker (multi-sensor fusion) |  | ● |  |  |  |  |
| tak_publisher (→ CoT XML / TCP) | ● |  |  |  |  |  |
| Admin Web App (ops dashboard + TAK tab) |  |  | ● | ● |  | ● |
| QST Backend API (co-tenant) | ● |  |  | ● |  |  |

<sub>S = Spoofing · T = Tampering · R = Repudiation · I = Information disclosure · D = Denial of service · E = Elevation of privilege</sub>

---

## Field Sensor Phone (Android GRANITE/BENCH)  <sub>(Actor)</sub>

| # | STRIDE | Severity | Threat | Mitigation | Status |
|---|---|---|---|---|---|
| 1 | Spoofing | 🔴 High | Rogue device impersonates an enrolled sensor | Per-device keypair enrollment (Rickhouse/Barrel Proof); every /v1/* call is JWS-signed and verified server-side; new phones sit in a pending-approval (White Dog) gate before being trusted; device fingerprint/kid (Proofmark). | Open |
| 2 | Tampering | 🟠 Medium | Compromised/rooted phone alters audio or SoH before signing | Android Device Owner lockdown on edge units; app-signature/attestation on enrollment; server-side anomaly checks on SoH; crash-reporter self-telemetry. | Open |
| 3 | Repudiation | ⚪ Low | Device denies having sent a detection/burst | JWS signatures bind each payload to a device key; server stamps site + proofmark and records to the audit/soh history. | Open |

## Gov Feed Provider (RedVox / ENSCO)  <sub>(Actor)</sub>

| # | STRIDE | Severity | Threat | Mitigation | Status |
|---|---|---|---|---|---|
| 4 | Spoofing | 🟠 Medium | Fabricated gov station data injected into the feed | Feed pulled over authenticated blob SAS/HTTP; stations auto-created and geo-routed; 0/0 (Null Island) stations are archive-only and never generate detections. | Open |
| 5 | Tampering | 🔴 High | Poison / malformed / zip-bomb payload | Poison zips parked to a quarantine container (30d TTL); inbound kept flat with held-drain TTL; gov-worker is KEDA-scaled (min1/max8) and isolated from the dispatcher. | Open |

## Stillhouse Edge Sensor (on-device detect)  <sub>(Actor)</sub>

| # | STRIDE | Severity | Threat | Mitigation | Status |
|---|---|---|---|---|---|
| 6 | Spoofing | 🔴 High | Forged signed decision bypassing the cloud cascade | Decisions posted as signed /v1/detections bound to the device key; same convergence + downstream handling as cloud detections; event audio via signed /v1/segments. | Open |
| 7 | Tampering | 🟠 Medium | On-device model or decision logic tampered | Android Device Owner; Chaquopy-sandboxed runtime; signature verification of decision + event audio. | Open |

## Ops / Admin User  <sub>(Actor)</sub>

| # | STRIDE | Severity | Threat | Mitigation | Status |
|---|---|---|---|---|---|
| 8 | Spoofing | 🔴 High | Credential theft / session hijack | Argon2id password hashing; signed session cookies (itsdangerous) with secure+httponly+samesite=strict; Entra SSO required for user-management writes. | Open |

## TAK Client (consumer)  <sub>(Actor)</sub>

| # | STRIDE | Severity | Threat | Mitigation | Status |
|---|---|---|---|---|---|
| 9 | Information disclosure | 🟠 Medium | Drone track locations broadcast to TAK | TAK delivery confined to the authorized network; callsign=site and remarks are codename-sanitized (no model/internal identifiers). | Open |

## Ingest — Site Router (FastAPI, verify JWS)  <sub>(Process)</sub>

| # | STRIDE | Severity | Threat | Mitigation | Status |
|---|---|---|---|---|---|
| 10 | Tampering | 🟠 Medium | Client-supplied site trusted → burst mis-routed | Ingest verifies JWS then stamps the site SERVER-SIDE, ignoring any client-declared site; each burst XADDed to exactly one ring. | Open |
| 11 | Denial of service | 🔴 High | Burst flood exhausts ingest / Redis rings | Redis on Premium P1 (6 GB) with MAXLEN trim; per-origin enforcement; scale-reflector monitoring of stream depth. | Open |
| 12 | Elevation of privilege | 🔴 High | Unauthenticated burst accepted | JWS verification is mandatory; unsigned/invalid payloads are rejected at ingress. | Open |

## Signed Mgmt API /v1/* (enroll·rotate·SoH·OTA)  <sub>(Process)</sub>

| # | STRIDE | Severity | Threat | Mitigation | Status |
|---|---|---|---|---|---|
| 13 | Elevation of privilege | 🔴 High | Rogue enrollment or key rotation | Barrel Proof signed protocol; enrollment (Rickhouse) requires White Dog pending-approval; device fingerprint/kid (Proofmark) binds identity. | Open |
| 14 | Tampering | 🔴 High | Malicious OTA/config/command pushed to a device | config/OTA/cmd are Azure-signed; the device verifies the signature before applying; no IoT Hub (decommissioned) — signed HTTPS only. | Open |

## gov_receiver — Dispatch  <sub>(Process)</sub>

| # | STRIDE | Severity | Threat | Mitigation | Status |
|---|---|---|---|---|---|
| 15 | Denial of service | 🟠 Medium | Dispatcher backlog / listing stall | Dispatcher only enqueues one event per zip (no inline unzip); Storage Queue decouples it from the scaled workers; inbound kept flat. | Open |

## gov-worker — Geo Router (KEDA, unzip)  <sub>(Process)</sub>

| # | STRIDE | Severity | Threat | Mitigation | Status |
|---|---|---|---|---|---|
| 16 | Spoofing | 🟠 Medium | Wrong-geography routing / fake station | Geography routing (US→Quad / OCONUS→OWA) from server-side geolocation + group map; uncalibrated altitude ignored; 0/0 archive-only. | Open |

## Detector (Angels Envy / Specter-16k)  <sub>(Process)</sub>

| # | STRIDE | Severity | Threat | Mitigation | Status |
|---|---|---|---|---|---|
| 17 | Tampering | 🟠 Medium | Model/config swap (debug-image class of incident) | Image pinning + pull-before-deploy; config via DETECTOR_ env prefix (unprefixed ignored); deploy from main only. | Open |

## Validator — GANON (quad only)  <sub>(Process)</sub>

| # | STRIDE | Severity | Threat | Mitigation | Status |
|---|---|---|---|---|---|
| 18 | Denial of service | 🟠 Medium | Per-candidate pool spawn / resource exhaustion | RF pool-free warm config; right-sized resources; validator is quad-only and gated (TP/FP model). | Open |

## Thrifty — OWA Detector (direct publish)  <sub>(Process)</sub>

| # | STRIDE | Severity | Threat | Mitigation | Status |
|---|---|---|---|---|---|
| 19 | Denial of service | 🟠 Medium | OOM under OCONUS surge | Right-sized to 2 CPU / 4 Gi; KEDA scale-to-zero wakes on stream data; MIN_SECONDS_OVER persistence brake limits false-fire volume. | Open |
| 20 | Repudiation | ⚪ Low | Direct-publish detections skip validator/correlator | Persistence gate + threshold on-device; detections recorded to the shared convergence store with device/site provenance. | Open |

## Voice Filter — Silero VAD (PII sidecar)  <sub>(Process)</sub>

| # | STRIDE | Severity | Threat | Mitigation | Status |
|---|---|---|---|---|---|
| 21 | Information disclosure | 🔴 High | Voice/PII survives if VAD is bypassed or fails | fail_closed=True — strip when no verdict exists; parallel consumer OFF the hot path (~17 ms); verdict kept internal (voice:<id>, short TTL). | Open |
| 22 | Tampering | 🟠 Medium | Spoofed 'no-voice' verdict prevents stripping | Verdicts written only by the sidecar to an internal Redis key with TTL; archiver strips unless a positive not-voice verdict exists within the window. | Open |

## Redis — rings / candidates / detections / tracks  <sub>(Store)</sub>

| # | STRIDE | Severity | Threat | Mitigation | Status |
|---|---|---|---|---|---|
| 23 | Information disclosure | 🔴 High | Raw audio (possible voice/PII) resident in memory | Memory-only (no persistence); network-isolated (no public endpoint); voice stripped at flush; MAXLEN/TTL trim. | Open |
| 24 | Denial of service | 🟠 Medium | Candidate-stream eviction drops positives | Premium P1 6 GB; MAXLEN trim; monitored via the scale-reflector pipeline. | Open |
| 25 | Tampering | 🟠 Medium | Unauthorized writes to detections/tracks | VNet/network isolation; access keys; no public ingress to the cache. | Open |

## Cosmos DB (detections·SoH·keys·audit)  <sub>(Store)</sub>

| # | STRIDE | Severity | Threat | Mitigation | Status |
|---|---|---|---|---|---|
| 26 | Information disclosure | 🔴 High | Detections, SoH, device keys, site identities exposed | Azure Gov cloud; managed-identity/keys with least privilege; TTL (sim 1h / prod 1y); codename sanitization on outward outputs. | Open |
| 27 | Tampering | 🟠 Medium | Detection/config records altered | Managed identity + least-privilege containers; append-only audit container records actor/action/target. | Open |

## Azure Blob — Archive (FLAC + rd-playback)  <sub>(Store)</sub>

| # | STRIDE | Severity | Threat | Mitigation | Status |
|---|---|---|---|---|---|
| 28 | Information disclosure | 🔴 High | Archived audio may contain voice/PII; telemetry blobs | Voice-strip fail_closed at archive; PRIVATE containers (public access OFF); tiered lifecycle with delete for sim; Gov region (usgovvirginia). | Open |
| 29 | Tampering | 🟠 Medium | Archived audio modified or deleted | RBAC/managed identity; lifecycle/retention policy; prod audio retained (sim aged out). | Open |

## Bloodhound Tracker (multi-sensor fusion)  <sub>(Process)</sub>

| # | STRIDE | Severity | Threat | Mitigation | Status |
|---|---|---|---|---|---|
| 30 | Tampering | 🟠 Medium | Track fusion poisoned by injected detections | Consumes only the post-validation detections stream; per-site geofences bound plausible tracks. | Open |

## tak_publisher (→ CoT XML / TCP)  <sub>(Process)</sub>

| # | STRIDE | Severity | Threat | Mitigation | Status |
|---|---|---|---|---|---|
| 31 | Spoofing | 🟠 Medium | Spoofed CoT messages injected toward TAK | Publisher emits within the trusted network; tak_receiver is a controlled test sink; callsign=site with sanitized remarks. | Open |

## Admin Web App (ops dashboard + TAK tab)  <sub>(Process)</sub>

| # | STRIDE | Severity | Threat | Mitigation | Status |
|---|---|---|---|---|---|
| 32 | Elevation of privilege | 🔴 High | Viewer escalates to admin actions | require(admin=True) role checks; user-management writes gated to Entra (SSO) callers; per-site filtering (filter_by_site) scopes visible data. | Open |
| 33 | Information disclosure | 🟠 Medium | Site codenames / model details leak via UI or TAK | Codename sanitization (validator_correlation alias, TAK callsign=site, no model in remarks); site-scoped views; rd-playback served auth-gated from a private blob. | Open |
| 34 | Repudiation | ⚪ Low | Admin action later denied | Append-only audit container records actor/action/target for every mutation. | Open |

## QST Backend API (co-tenant)  <sub>(Process)</sub>

| # | STRIDE | Severity | Threat | Mitigation | Status |
|---|---|---|---|---|---|
| 35 | Information disclosure | 🔴 High | Co-tenant reads core audio rings + shared detections | Separate app with its own qst_users auth; read-only scoped STATIC_DATA_SOURCES ring taps; qst_* containers isolated; QST managed out-of-band (not in this repo's TF). | Open |
| 36 | Spoofing | 🟠 Medium | QST operator impersonation | qst_users login; per-station qst_signatures; qst_audit trail (1y). | Open |
