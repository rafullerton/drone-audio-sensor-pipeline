#!/usr/bin/env python3
"""Generate an OWASP Threat Dragon v2 model for the drone-audio-sensor-pipeline."""
import json, uuid

def uid(): return str(uuid.uuid4())

_tnum = [0]
def threat(ttype, title, sev, desc, mit, status="Open"):
    _tnum[0] += 1
    return {"id": uid(), "title": title, "status": status, "severity": sev,
            "type": ttype, "description": desc, "mitigation": mit,
            "modelType": "STRIDE", "new": False, "number": _tnum[0], "score": ""}

def ports():
    groups = {}
    for pos in ("top", "right", "bottom", "left"):
        groups[pos] = {"position": pos, "attrs": {"circle": {"r": 4, "magnet": True,
            "stroke": "#5F95FF", "strokeWidth": 1, "fill": "#fff",
            "style": {"visibility": "hidden"}}}}
    items = {pos: uid() for pos in ("top", "right", "bottom", "left")}
    return {"groups": groups,
            "items": [{"group": g, "id": items[g]} for g in ("top", "right", "bottom", "left")]}, items

NODES, EDGES, BOUNDS = [], [], []
REG = {}   # key -> (id, ports_items, cx, cy)
_z = [1]

def node(key, shape, name, x, y, w, h, threats):
    p, pitems = ports()
    ttype = {"process": "tm.Process", "store": "tm.Store", "actor": "tm.Actor"}[shape]
    data = {"type": ttype, "name": name, "description": "", "outOfScope": False,
            "reasonOutOfScope": "", "hasOpenThreats": bool(threats), "threats": threats}
    if shape == "process":
        data.update({"handlesCardPayment": False, "handlesGoodsOrServices": False,
                     "isWebApplication": False, "privilegeLevel": ""})
        attrs = {"text": {"text": name}, "body": {"stroke": "#333333", "strokeWidth": 1.5, "strokeDasharray": None}}
    elif shape == "store":
        data.update({"isALog": False, "isEncrypted": False, "isSigned": False,
                     "storesCredentials": False, "storesInventory": False})
        attrs = {"text": {"text": name}, "topLine": {"strokeWidth": 1.5, "strokeDasharray": None},
                 "bottomLine": {"strokeWidth": 1.5, "strokeDasharray": None}}
    else:
        data.update({"providesAuthentication": False})
        attrs = {"text": {"text": name}, "body": {"stroke": "#333333", "strokeWidth": 1.5, "strokeDasharray": None}}
    _z[0] += 1
    nid = uid()
    NODES.append({"position": {"x": x, "y": y}, "size": {"width": w, "height": h},
                  "attrs": attrs, "visible": True, "shape": shape, "zIndex": _z[0],
                  "ports": p, "id": nid, "data": data})
    REG[key] = (nid, pitems, x + w / 2, y + h / 2)

def edge(src, tgt, label, threats=None, protocol="", enc=False, pub=False):
    sid, sp, scx, scy = REG[src]
    tid, tp, tcx, tcy = REG[tgt]
    dx, dy = tcx - scx, tcy - scy
    if abs(dx) >= abs(dy):
        sport, tport = (sp["right"], tp["left"]) if dx >= 0 else (sp["left"], tp["right"])
    else:
        sport, tport = (sp["bottom"], tp["top"]) if dy >= 0 else (sp["top"], tp["bottom"])
    _z[0] += 1
    data = {"type": "tm.Flow", "name": label, "description": "", "outOfScope": False,
            "reasonOutOfScope": "", "hasOpenThreats": bool(threats), "isBidirectional": False,
            "isEncrypted": enc, "isPublicNetwork": pub, "protocol": protocol,
            "threats": threats or []}
    EDGES.append({"shape": "flow",
        "attrs": {"line": {"stroke": "#333333", "targetMarker": {"name": "block"},
                           "sourceMarker": {"name": ""}, "strokeDasharray": None}},
        "width": 200, "height": 100, "zIndex": _z[0],
        "labels": [{"markup": [{"tagName": "ellipse", "selector": "labelBody"},
                               {"tagName": "text", "selector": "labelText"}],
            "attrs": {"labelText": {"text": label, "textAnchor": "middle", "textVerticalAnchor": "middle"},
                      "labelBody": {"ref": "labelText", "refRx": "50%", "refRy": "60%", "fill": "#fff", "strokeWidth": 0}},
            "position": {"distance": 0.5, "args": {"keepGradient": True, "ensureLegibility": True}}}],
        "connector": "smooth", "data": data, "id": uid(),
        "source": {"cell": sid, "port": sport}, "target": {"cell": tid, "port": tport},
        "vertices": []})

def boundary(name, x1, y1, x2, y2, verts):
    _z[0] += 1
    BOUNDS.append({"shape": "trust-boundary-curve", "width": 200, "height": 100, "zIndex": _z[0],
        "labels": [{"markup": [{"tagName": "ellipse", "selector": "labelBody"},
                               {"tagName": "text", "selector": "labelText"}],
            "attrs": {"labelText": {"text": name, "textAnchor": "middle", "textVerticalAnchor": "middle"},
                      "labelBody": {"ref": "labelText", "refRx": "50%", "refRy": "60%", "fill": "#fff", "strokeWidth": 0}},
            "position": {"distance": 0.5, "args": {"keepGradient": True, "ensureLegibility": True}}}],
        "connector": "smooth",
        "data": {"type": "tm.Boundary", "name": name, "description": "", "isTrustBoundary": True, "hasOpenThreats": False},
        "id": uid(), "source": {"x": x1, "y": y1}, "target": {"x": x2, "y": y2},
        "vertices": verts})

# ───────────────────────── ACTORS (external interactors) ─────────────────────────
node("phone", "actor", "Field Sensor Phone\n(Android GRANITE/BENCH)", 40, 90, 150, 70, [
    threat("Spoofing", "Rogue device impersonates an enrolled sensor",
        "High", "An attacker registers or spoofs a device to inject fabricated audio bursts or detections into the pipeline.",
        "Per-device keypair enrollment (Rickhouse/Barrel Proof); every /v1/* call is JWS-signed and verified server-side; new phones sit in a pending-approval (White Dog) gate before being trusted; device fingerprint/kid (Proofmark)."),
    threat("Tampering", "Compromised/rooted phone alters audio or SoH before signing",
        "Medium", "A rooted device modifies captured audio or health telemetry prior to signing, so the signature covers tampered data.",
        "Android Device Owner lockdown on edge units; app-signature/attestation on enrollment; server-side anomaly checks on SoH; crash-reporter self-telemetry."),
    threat("Repudiation", "Device denies having sent a detection/burst",
        "Low", "A sensor could deny authorship of a burst or detection.",
        "JWS signatures bind each payload to a device key; server stamps site + proofmark and records to the audit/soh history.")])
node("gov_feed", "actor", "Gov Feed Provider\n(RedVox / ENSCO)", 40, 340, 150, 70, [
    threat("Spoofing", "Fabricated gov station data injected into the feed",
        "Medium", "An attacker submits zip{json,wav} payloads posing as a legitimate ENSCO/RedVox station.",
        "Feed pulled over authenticated blob SAS/HTTP; stations auto-created and geo-routed; 0/0 (Null Island) stations are archive-only and never generate detections."),
    threat("Tampering", "Poison / malformed / zip-bomb payload",
        "High", "A crafted zip crashes the unzip worker or wedges the inbound backlog.",
        "Poison zips parked to a quarantine container (30d TTL); inbound kept flat with held-drain TTL; gov-worker is KEDA-scaled (min1/max8) and isolated from the dispatcher.")])
node("edge", "actor", "Stillhouse Edge Sensor\n(on-device detect)", 40, 600, 150, 70, [
    threat("Spoofing", "Forged signed decision bypassing the cloud cascade",
        "High", "Edge nodes post detections that BYPASS the detector/GANON cascade; a forged decision would land directly at convergence.",
        "Decisions posted as signed /v1/detections bound to the device key; same convergence + downstream handling as cloud detections; event audio via signed /v1/segments."),
    threat("Tampering", "On-device model or decision logic tampered",
        "Medium", "The on-device GANON/Specter model or its output is modified on a compromised unit.",
        "Android Device Owner; Chaquopy-sandboxed runtime; signature verification of decision + event audio.")])
node("admin_user", "actor", "Ops / Admin User", 1470, 300, 130, 60, [
    threat("Spoofing", "Credential theft / session hijack",
        "High", "An attacker obtains admin credentials or a session cookie.",
        "Argon2id password hashing; signed session cookies (itsdangerous) with secure+httponly+samesite=strict; Entra SSO required for user-management writes.")])
node("qst_user", "actor", "QST Operator\n(co-tenant)", 1470, 700, 130, 70, [])
node("tak_client", "actor", "TAK Client\n(consumer)", 1470, 60, 130, 70, [
    threat("Information disclosure", "Drone track locations broadcast to TAK",
        "Medium", "CoT messages carry drone positions/tracks.",
        "TAK delivery confined to the authorized network; callsign=site and remarks are codename-sanitized (no model/internal identifiers).")])

# ───────────────────────── INGRESS / MGMT ─────────────────────────
node("ingest", "process", "Ingest — Site Router\n(FastAPI, verify JWS)", 300, 80, 150, 70, [
    threat("Tampering", "Client-supplied site trusted → burst mis-routed",
        "Medium", "If the client's declared site were trusted, a device could route bursts to the wrong ring/pipeline.",
        "Ingest verifies JWS then stamps the site SERVER-SIDE, ignoring any client-declared site; each burst XADDed to exactly one ring."),
    threat("Denial of service", "Burst flood exhausts ingest / Redis rings",
        "High", "A flood of bursts overruns the memory-only Redis rings (candidate-stream eviction drops positives).",
        "Redis on Premium P1 (6 GB) with MAXLEN trim; per-origin enforcement; scale-reflector monitoring of stream depth."),
    threat("Elevation of privilege", "Unauthenticated burst accepted",
        "High", "An unsigned or invalidly-signed burst is processed.",
        "JWS verification is mandatory; unsigned/invalid payloads are rejected at ingress.")])
node("mgmt_api", "process", "Signed Mgmt API\n/v1/* (enroll·rotate·SoH·OTA)", 300, 220, 160, 70, [
    threat("Elevation of privilege", "Rogue enrollment or key rotation",
        "High", "An attacker enrolls a rogue device or rotates a victim's key to gain trust.",
        "Barrel Proof signed protocol; enrollment (Rickhouse) requires White Dog pending-approval; device fingerprint/kid (Proofmark) binds identity."),
    threat("Tampering", "Malicious OTA/config/command pushed to a device",
        "High", "A forged config, OTA image, or command is delivered to sensors.",
        "config/OTA/cmd are Azure-signed; the device verifies the signature before applying; no IoT Hub (decommissioned) — signed HTTPS only.")])
node("gov_receiver", "process", "gov_receiver — Dispatch", 240, 360, 140, 60, [
    threat("Denial of service", "Dispatcher backlog / listing stall",
        "Medium", "A surge of inbound zips backs up the single dispatcher/lister.",
        "Dispatcher only enqueues one event per zip (no inline unzip); Storage Queue decouples it from the scaled workers; inbound kept flat.")])
node("gov_worker", "process", "gov-worker — Geo Router\n(KEDA, unzip)", 780, 470, 150, 70, [
    threat("Spoofing", "Wrong-geography routing / fake station",
        "Medium", "A payload with manipulated location could be routed to the wrong ring or auto-create a bogus station.",
        "Geography routing (US→Quad / OCONUS→OWA) from server-side geolocation + group map; uncalibrated altitude ignored; 0/0 archive-only.")])

# ───────────────────────── DETECTION PIPELINE ─────────────────────────
node("detector", "process", "Detector\n(Angels Envy / Specter-16k)", 540, 60, 160, 60, [
    threat("Tampering", "Model/config swap (debug-image class of incident)",
        "Medium", "A wrong detector image/config reaches prod (previously a debug image scoped to one device ran in prod).",
        "Image pinning + pull-before-deploy; config via DETECTOR_ env prefix (unprefixed ignored); deploy from main only.")])
node("validator", "process", "Validator — GANON\n(quad only)", 760, 60, 150, 60, [
    threat("Denial of service", "Per-candidate pool spawn / resource exhaustion",
        "Medium", "A pool-config regression defeats the warm path and spawns a pool per candidate, exhausting resources.",
        "RF pool-free warm config; right-sized resources; validator is quad-only and gated (TP/FP model).")])
node("thrifty", "process", "Thrifty — OWA Detector\n(direct publish)", 720, 340, 150, 70, [
    threat("Denial of service", "OOM under OCONUS surge",
        "Medium", "The OWA detector OOM-looped under load at insufficient memory.",
        "Right-sized to 2 CPU / 4 Gi; KEDA scale-to-zero wakes on stream data; MIN_SECONDS_OVER persistence brake limits false-fire volume."),
    threat("Repudiation", "Direct-publish detections skip validator/correlator",
        "Low", "Thrifty publishes confirmed detections directly (no GANON/correlator), so there is no second-stage record.",
        "Persistence gate + threshold on-device; detections recorded to the shared convergence store with device/site provenance.")])
node("voice", "process", "Voice Filter — Silero VAD\n(PII sidecar)", 300, 500, 160, 70, [
    threat("Information disclosure", "Voice/PII survives if VAD is bypassed or fails",
        "High", "Human speech in captured audio could reach archive if the voice gate is skipped or errors.",
        "fail_closed=True — strip when no verdict exists; parallel consumer OFF the hot path (~17 ms); verdict kept internal (voice:<id>, short TTL)."),
    threat("Tampering", "Spoofed 'no-voice' verdict prevents stripping",
        "Medium", "A forged verdict could mark voice audio as clean.",
        "Verdicts written only by the sidecar to an internal Redis key with TTL; archiver strips unless a positive not-voice verdict exists within the window.")])

# ───────────────────────── ARCHIVING ─────────────────────────
node("archiver", "process", "Archiver — quad\n(hourly FLAC, voice-strip)", 540, 460, 160, 70, [])
node("archiver_owa", "process", "Archiver-OWA\n(dedicated)", 560, 600, 140, 60, [])

# ───────────────────────── STORES ─────────────────────────
node("redis", "store", "Redis — rings / candidates\n/ detections / tracks", 980, 240, 160, 70, [
    threat("Information disclosure", "Raw audio (possible voice/PII) resident in memory",
        "High", "audio_bursts / _owa / _segments hold raw audio in memory.",
        "Memory-only (no persistence); network-isolated (no public endpoint); voice stripped at flush; MAXLEN/TTL trim."),
    threat("Denial of service", "Candidate-stream eviction drops positives",
        "Medium", "Under memory pressure the candidate stream evicts, losing confident detections.",
        "Premium P1 6 GB; MAXLEN trim; monitored via the scale-reflector pipeline."),
    threat("Tampering", "Unauthorized writes to detections/tracks",
        "Medium", "A network-adjacent attacker writes forged detections or tracks.",
        "VNet/network isolation; access keys; no public ingress to the cache.")])
node("cosmos", "store", "Cosmos DB\n(detections·SoH·keys·audit)", 1220, 240, 160, 70, [
    threat("Information disclosure", "Detections, SoH, device keys, site identities exposed",
        "High", "Cosmos holds detections, soh_history, audio_catalog, device_keys, users, audit.",
        "Azure Gov cloud; managed-identity/keys with least privilege; TTL (sim 1h / prod 1y); codename sanitization on outward outputs."),
    threat("Tampering", "Detection/config records altered",
        "Medium", "An over-privileged principal alters detection or device-config records.",
        "Managed identity + least-privilege containers; append-only audit container records actor/action/target.")])
node("blob", "store", "Azure Blob — Archive\n(FLAC + rd-playback)", 980, 470, 160, 70, [
    threat("Information disclosure", "Archived audio may contain voice/PII; telemetry blobs",
        "High", "Hourly FLACs and the rd-playback bench telemetry live in blob.",
        "Voice-strip fail_closed at archive; PRIVATE containers (public access OFF); tiered lifecycle with delete for sim; Gov region (usgovvirginia)."),
    threat("Tampering", "Archived audio modified or deleted",
        "Medium", "An attacker alters or destroys archived evidence.",
        "RBAC/managed identity; lifecycle/retention policy; prod audio retained (sim aged out).")])
node("queue", "store", "Storage Queue\n(gov-inbound-events)", 440, 360, 140, 60, [])
node("qst_store", "store", "Cosmos qst_*\n(users·audit·signatures)", 980, 720, 150, 70, [])

# ───────────────────────── CONVERGENCE / CONSUMERS ─────────────────────────
node("tracker", "process", "Bloodhound Tracker\n(multi-sensor fusion)", 980, 80, 150, 70, [
    threat("Tampering", "Track fusion poisoned by injected detections",
        "Medium", "Forged detections could bend fused tracks/corridors.",
        "Consumes only the post-validation detections stream; per-site geofences bound plausible tracks.")])
node("tak_publisher", "process", "tak_publisher\n(→ CoT XML / TCP)", 1200, 60, 140, 60, [
    threat("Spoofing", "Spoofed CoT messages injected toward TAK",
        "Medium", "An attacker on the TAK path injects forged Cursor-on-Target events.",
        "Publisher emits within the trusted network; tak_receiver is a controlled test sink; callsign=site with sanitized remarks.")])
node("admin", "process", "Admin Web App\n(ops dashboard + TAK tab)", 1200, 440, 160, 70, [
    threat("Elevation of privilege", "Viewer escalates to admin actions",
        "High", "A viewer-role user attempts admin-only mutations or user management.",
        "require(admin=True) role checks; user-management writes gated to Entra (SSO) callers; per-site filtering (filter_by_site) scopes visible data."),
    threat("Information disclosure", "Site codenames / model details leak via UI or TAK",
        "Medium", "Internal codenames or model identifiers could surface in the UI, TAK, or exports.",
        "Codename sanitization (validator_correlation alias, TAK callsign=site, no model in remarks); site-scoped views; rd-playback served auth-gated from a private blob."),
    threat("Repudiation", "Admin action later denied",
        "Low", "An operator disputes performing a state change (e.g., device state, approval).",
        "Append-only audit container records actor/action/target for every mutation.")])
node("qst_backend", "process", "QST Backend API\n(co-tenant)", 1200, 700, 150, 70, [
    threat("Information disclosure", "Co-tenant reads core audio rings + shared detections",
        "High", "QST taps the core Redis audio rings (LIVE spectrogram) and reads shared Cosmos detections — a cross-tenant exposure surface.",
        "Separate app with its own qst_users auth; read-only scoped STATIC_DATA_SOURCES ring taps; qst_* containers isolated; QST managed out-of-band (not in this repo's TF)."),
    threat("Spoofing", "QST operator impersonation",
        "Medium", "An attacker poses as a QST operator.",
        "qst_users login; per-station qst_signatures; qst_audit trail (1y).")])

# ───────────────────────── FLOWS ─────────────────────────
edge("phone", "ingest", "signed audio burst (HTTPS/JWS, 16k 5s FLAC)", enc=True, pub=True, protocol="HTTPS")
edge("phone", "mgmt_api", "signed /v1/* (enroll·rotate·SoH·OTA)", enc=True, pub=True, protocol="HTTPS")
edge("edge", "redis", "signed /v1/detections + /v1/segments (bypass cascade)", enc=True, pub=True, protocol="HTTPS")
edge("gov_feed", "gov_receiver", "zip{json,wav} (blob SAS / HTTP)", enc=True, pub=True, protocol="HTTPS")
edge("gov_receiver", "queue", "enqueue 1 event / zip")
edge("queue", "gov_worker", "dequeue (KEDA scaled)")
edge("gov_worker", "redis", "5 s FLAC bursts → ring (US→quad / OCONUS→owa)")
edge("ingest", "redis", "XADD burst to site ring")
edge("mgmt_api", "cosmos", "device_keys / soh_history")
edge("redis", "detector", "audio_bursts")
edge("detector", "redis", "detection_candidates")
edge("redis", "validator", "candidates")
edge("validator", "redis", "confirmed detections")
edge("redis", "thrifty", "audio_bursts_owa")
edge("thrifty", "redis", "detections (direct publish)")
edge("redis", "voice", "audio tap (parallel)")
edge("voice", "redis", "voice:<id> verdict")
edge("redis", "archiver", "audio_bursts (grp archiver)")
edge("redis", "archiver_owa", "audio_bursts_owa")
edge("archiver", "blob", "hourly FLAC (voice-stripped)")
edge("archiver", "cosmos", "audio_catalog")
edge("archiver_owa", "blob", "hourly FLAC (owa)")
edge("redis", "tracker", "detections")
edge("tracker", "redis", "tracks:live")
edge("redis", "tak_publisher", "detections")
edge("tak_publisher", "tak_client", "CoT XML (TCP)", enc=False)
edge("redis", "admin", "live detections / sensors / tracks")
edge("cosmos", "admin", "detections / SoH / audit")
edge("blob", "admin", "rd-playback (private, auth-gated)")
edge("admin_user", "admin", "HTTPS login (Argon2id / Entra SSO)", enc=True, pub=True, protocol="HTTPS")
edge("redis", "qst_backend", "LIVE spectrogram tap (XREAD rings)")
edge("cosmos", "qst_backend", "shared detections (read)")
edge("qst_store", "qst_backend", "qst_users / audit / signatures")
edge("qst_user", "qst_backend", "HTTPS / WS login", enc=True, pub=True, protocol="HTTPS")

# ───────────────────────── TRUST BOUNDARIES ─────────────────────────
boundary("Public Internet / Edge  →  Azure Gov ingress", 210, 20, 210, 780,
         [{"x": 215, "y": 300}, {"x": 205, "y": 520}])
boundary("External operators  →  cloud", 1440, 20, 1440, 800,
         [{"x": 1445, "y": 300}, {"x": 1435, "y": 560}])
boundary("Co-tenant (QST) boundary", 900, 660, 1440, 660,
         [{"x": 1100, "y": 665}, {"x": 1300, "y": 655}])

# ───────────────────────── ASSEMBLE ─────────────────────────
diagram = {"id": 0, "title": "End-to-end data flow (STRIDE)",
    "diagramType": "STRIDE", "placeholder": "Drone Audio Sensor — Azure Government end-to-end data flow",
    "thumbnail": "./public/content/images/thumbnail.stride.jpg", "version": "2.3.0",
    "cells": BOUNDS + NODES + EDGES}

n_threats = sum(len(n["data"]["threats"]) for n in NODES)
model = {"version": "2.3.0",
    "summary": {"title": "Drone Audio Sensor Pipeline — Azure Government",
        "owner": "Health / Ops",
        "description": ("STRIDE threat model of the acoustic drone-detection pipeline: Android field "
            "sensors and a government RedVox/ENSCO feed stream signed audio into Azure US Government, "
            "where two quad detectors (Angels Envy / Specter-16k) plus GANON validation and a separate "
            "OWA (Thrifty) path converge on Redis detections, fan out to TAK, Cosmos, a Bloodhound "
            "tracker, an admin dashboard and a co-tenant QST web app. A Stillhouse on-device edge plane "
            "posts signed decisions that bypass the cloud cascade. Generated from LLM_CONTEXT.md / "
            "the data-flow diagram."),
        "id": 0},
    "detail": {"contributors": [{"name": "Health / Ops chat"}],
        "diagrams": [diagram], "diagramTop": 1,
        "reviewer": "Security architect (pending)", "threatTop": _tnum[0]}}

import sys
out = sys.argv[1] if len(sys.argv) > 1 else "model.json"
json.dump(model, open(out, "w"), indent=2)
print(f"wrote {out}: {len(NODES)} nodes, {len(EDGES)} flows, {len(BOUNDS)} boundaries, {n_threats} threats")
