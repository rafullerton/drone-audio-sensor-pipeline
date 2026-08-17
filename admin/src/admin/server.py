"""Admin FastAPI app: status + registered pages, lifecycle commands, JSON APIs."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote_plus

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import (HTMLResponse, JSONResponse, RedirectResponse, Response,
                               StreamingResponse)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .auth import Authenticator
from .auth.models import ALL_ORGS, ALL_SITES, ROLE_ADMIN, ROLE_VIEWER, Principal, User
from .auth.passwords import policy_error
from .auth.principal import client_ip
from .auth.sessions import COOKIE_NAME
from .config import Config
from .pipeline import PipelineStatus, cost_estimate
from .replay import BACKENDS, ReplayRunner
from .repos import pairing
from .repos.catalog import CatalogRepo, live_coverage, window_bounds
from .repos.cot import CotReceivedRepo
from .repos.detections import build_detection_repo
from .repos.devices import build_device_repo
from .repos.sensors import SensorsRepo, audio_ages
from .site import (AZURE_ORG, KNOWN_SITES, SITE_CODEWORDS, filter_by_site,
                   known_orgs, known_sites, normalize_site, org_for)
from . import authz

log = logging.getLogger("admin")


# ── Org-scope helpers (Phase-1 enforcement) ──────────────────────────────────
# filter_by_site now also applies org scope (see site.py), so list endpoints +
# derived site dropdowns + individual-fetch visible-sets are org-aware for free.
# These cover the manual sees_all/count checks that bypass filter_by_site.
def _org_ok(p, site) -> bool:
    """Whether principal p may see a single row's owning org (super-users see all)."""
    return p.sees_all_orgs or org_for(site) in p.allowed_orgs


def _can_view_site(p, site) -> bool:
    """Combined site + org visibility for one row's (normalized) site."""
    return (p.sees_all or p.can_see(site)) and _org_ok(p, site)


def _full_scope(p) -> bool:
    """Unrestricted on BOTH sites and orgs — the only case where a fleet-wide
    aggregate (global count) may be shown without leaking cross-org scale."""
    return p.sees_all and p.sees_all_orgs


def _can_pipeline(p) -> bool:
    """Pipeline Status is the Azure cloud view — admins carrying the Azure org
    (or all-orgs) only."""
    return p.is_admin and (p.sees_all_orgs or AZURE_ORG in p.allowed_orgs)


# ── User-administration authorization (the /user-admin page) ──────────────────
# A super-admin (all orgs) administers every account. An org-scoped admin may only
# see/modify users whose ENTIRE org scope sits within their own orgs — never a
# super/all-orgs user, never a cross-org one — and may only GRANT orgs they hold
# (never ALL_ORGS or the Azure infra org). This keeps an org admin from escalating
# anyone (incl. themselves) beyond their tenancy.
def _manageable_orgs(p) -> set[str] | None:
    """Orgs whose users `p` may administer, or None for a super-admin (all).
    Excludes the ALL_ORGS wildcard and the non-grantable Azure infra org."""
    if p.sees_all_orgs:
        return None
    return {o for o in p.allowed_orgs if o and o not in (ALL_ORGS, AZURE_ORG)}


def _can_manage_user(p, target) -> bool:
    """Whether admin `p` may view/modify user `target`. Super-admins: everyone.
    Org-scoped admins: only users fully inside their orgs (a super/all-orgs or
    cross-org target is off-limits — super-admins only)."""
    if p.sees_all_orgs:
        return True
    torgs = list(getattr(target, "allowed_orgs", None) or [])
    if not torgs or ALL_ORGS in torgs:
        return False   # unscoped / super user — only a super-admin may touch them
    return set(torgs) <= (_manageable_orgs(p) or set())


# Liveness window for slow-cadence health monitors (Gauger reports every ~5 min
# idle). ~2 idle beats before stale, ~4 before offline — so a healthy idle monitor
# stays green between heartbeats instead of flickering on the default 3/10 min.
_MONITOR_STALE_S = 660
_MONITOR_OFFLINE_S = 1320

BASE_DIR = Path(__file__).parent

# Device lifecycle states + which transitions the UI offers.
STATES = ["active", "lost", "revoked", "wipe_requested"]
NEEDS_CONFIRM = {"revoked", "wipe_requested"}


def _fmt_ms(v) -> str:
    try:
        v = int(v)
    except (TypeError, ValueError):
        return "—"
    if not v:
        return "—"
    return datetime.fromtimestamp(v / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")


def _fmt_dur(v) -> str:
    """Human duration. **Under 2 s shows milliseconds** ('847ms') — the in-cloud
    data-detect latency is sub-second, so seconds rounding hides it. >=2 s uses
    's' / 'm s' / 'h m'. '—' if missing/negative. Catches broadly (incl. Jinja
    Undefined for a field absent on the doc) so a missing latency never 500s."""
    try:
        f = float(v)
    except Exception:
        return "—"
    if f < 0:
        return "—"
    if f < 2.0:
        return f"{int(round(f * 1000))}ms"
    s = int(round(f))
    if s < 60:
        return f"{s}s"
    m, sec = divmod(s, 60)
    if m < 60:
        return f"{m}m {sec}s"
    h, m = divmod(m, 60)
    return f"{h}h {m}m"


def _fmt_bytes(v) -> str:
    """Human byte size, scaling B/KB/MB/GB/TB/PB (1024-based). '—' if missing."""
    try:
        n = float(v or 0)
    except Exception:
        return "—"
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if n < 1024 or unit == "PB":
            return (f"{int(n)} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}")
        n /= 1024.0


def _validator_label(v) -> str:
    """Friendly validator name for the Detections view: the 8 kHz GANON pipeline
    (stored as `ganon-v6p`/`ganon-*`) shows as **Phantom**; the 16 kHz branch
    (`specter`) as **Specter**; on-device edge detections (Stillhouse, stored as
    `cask`) as **Cask**. Anything else passes through. Covers historical docs
    regardless of the GANON version stamped in storage."""
    s = str(v or "").strip()
    if not s:
        return "—"
    low = s.lower()
    if "specter" in low:
        return "Specter"
    if "cask" in low:
        return "Cask"
    if low.startswith("ganon") or low == "phantom":
        return "Phantom"
    return s


# How a detection is DRAWN on the map. Same matching as `_detector_emblem`, so the
# map and the Detections table never disagree about which detector a row came from.
# Returns a stable key; the colours live in the template with the rest of the map
# styling.
def detection_family(validator, model_name=None) -> str:
    """``phantom`` | ``navi`` | ``specter`` | ``cask`` | ``other``.

    Falls back to the model only when there is no validator, because the
    validator is what actually confirmed the detection — an OWA detection is
    `validator=navi-direct` with `model_name=navi`, while a quad one is
    `validator=Phantom` with `model_name=angels-envy`, and keying off the model
    would label the quad pipeline by its stage-1 gate rather than its validator.
    """
    s = str(validator or "").strip().lower()
    if not s:
        s = str(model_name or "").strip().lower()
    if not s:
        return "other"
    if "phantom" in s or s.startswith("ganon"):
        return "phantom"
    if "navi" in s:
        return "navi"
    if "specter" in s:
        return "specter"
    if "cask" in s:
        return "cask"
    return "other"


def _detector_emblem(validator, model_name):
    """Emblem badge for the Detections 'Model' column. Show the **validator** that
    confirmed the detection, falling back to the detector model only when there is
    no validator. Emblems exist only for **Phantom** (the quad GANON validator,
    stored `Phantom` / `ganon-*`) and **Navi** (the OWA GANON detector). Other
    detectors — Angels Envy, Thrifty (≠ Navi), Specter — have no emblem, so those
    rows show the model text alone. Returns {"src","title"} or None; assets under
    static/img/."""
    s = str(validator or "").strip().lower()
    if not s:
        s = str(model_name or "").strip().lower()
    if not s:
        return None
    if "phantom" in s or s.startswith("ganon"):
        return {"src": "phantom-emblem-badge.png", "title": "Phantom"}
    if "navi" in s:
        return {"src": "navi-emblem.png", "title": "Navi"}
    return None


# ── Detections / TAK view helpers ────────────────────────────────────────────
# Shared by the server-rendered page routes and their JSON poll endpoints so the
# table rows and map points are byte-for-byte identical whether painted by Jinja
# on first load or by JS on a poll (single source of truth, no client/server drift).
def _det_map_points(dets):
    pts = []
    for x in dets:
        lat, lon = x.get("lat"), x.get("lon")
        if isinstance(lat, (int, float)) and isinstance(lon, (int, float)) and (lat or lon):
            pts.append({"lat": lat, "lon": lon, "dev": x.get("device_id"),
                        "site": x.get("site"), "t": x.get("confirmed_ms") or x.get("captured_ms")})
    return pts


def _det_row(x):
    corr = x.get("kilo_correlation")
    if corr is None:
        corr = x.get("ganon_correlation")
    lat, lon = x.get("lat"), x.get("lon")
    return {
        "time": _fmt_ms(x.get("confirmed_ms") or x.get("captured_ms")),
        "device_id": x.get("device_id") or "—",
        "site": x.get("site") or "—",
        "lat": (f"{lat:.5f}" if isinstance(lat, (int, float)) and lat is not None else "—"),
        "lon": (f"{lon:.5f}" if isinstance(lon, (int, float)) and lon is not None else "—"),
        "model": f'{x.get("model_name")}/{x.get("model_version")}',
        "peak": (f'{float(x["ae_peak"]):.2f}' if isinstance(x.get("ae_peak"), (int, float)) else "—"),
        "validator": _validator_label(x.get("validator")),
        "corr": (f"{float(corr):.2f}" if isinstance(corr, (int, float)) else "—"),
        "emblem": _detector_emblem(x.get("validator"), x.get("model_name")),
    }


def _tak_is_hb(e):
    return e.get("type") == "a-f-G-E-S" or (e.get("uid", "").endswith(".publisher"))


def _tak_row(e):
    return {
        "received": _fmt_ms(e.get("received_ms")),
        "callsign": e.get("callsign") or "—",
        "type": e.get("type") or "—",
        "uid": e.get("uid") or "—",
        "lat": e.get("lat") or "—",
        "lon": e.get("lon") or "—",
        "remarks": e.get("remarks") or "—",
    }


def _tak_map_points(events):
    pts = []
    for e in events:
        try:
            lat, lon = float(e.get("lat") or ""), float(e.get("lon") or "")
        except (TypeError, ValueError):
            continue
        if lat or lon:
            pts.append({"lat": lat, "lon": lon, "uid": e.get("uid"),
                        "callsign": e.get("callsign"), "t": int(e.get("received_ms") or 0)})
    return pts


# ── R&D Status (live bench-phone thermal) ────────────────────────────────────
# Ambient AIR diurnal (°C) by local hour (GMT+3), anchored to Open-Meteo past-week
# highs/lows: Kuwait day ~47/night ~33; Israel/Negev day ~33/night ~20.
_KW_AIR = {0: 35, 1: 34.5, 2: 34, 3: 33.5, 4: 33, 5: 33, 6: 34, 7: 36, 8: 38, 9: 40,
           10: 42, 11: 44, 12: 45.5, 13: 46.5, 14: 47, 15: 47.5, 16: 47, 17: 46.5,
           18: 45.5, 19: 44, 20: 42, 21: 40, 22: 38.5, 23: 37}
_IL_AIR = {0: 22, 1: 21.5, 2: 21, 3: 20.5, 4: 20, 5: 19.5, 6: 20, 7: 22, 8: 23, 9: 23.5,
           10: 26, 11: 28.5, 12: 31, 13: 32.5, 14: 33, 15: 33, 16: 32.5, 17: 31.5,
           18: 30, 19: 28, 20: 26, 21: 24.5, 22: 23, 23: 22.5}
# Bench (Gauger) monitor ↔ co-located gov phone + region (pairing.py: same device).
_RD_MATCH = {"BENCH-001": ("EE0CE", "Israel"), "BENCH-003": ("EP0E8", "Kuwait"),
             "BENCH-004": ("EP0E5", "Kuwait"), "BENCH-005": ("EP0E9", "Kuwait"),
             "BENCH-006": ("EP0F9", "Kuwait"), "BENCH-010": ("EE0FB", "Israel")}
# Deployment "Site #" per gov station, from the CAO Site Tracker (external — no live
# source). 007/008/009 stations aren't Azure-named in the tracker yet but their coords
# match sites 33/27/112; update if a station moves.
_RD_SITE = {"EE0CE": "90", "EP0E8": "42", "EP0E5": "103", "EP0E9": "123",
            "EP0F9": "16", "EP0D7": "33", "EP0E2": "27", "EP0E6": "112", "EE0FB": "89"}
# Policy-change markers (thermal mitigations), newest last. Shown on the R&D chart
# and header so pre/post effects are legible. Keep in sync with policy_markers.csv.
_RD_POLICY = [
    {"ts": 1784415824, "label": "02:03 19Jul · 30s screen timeout + emergency notifications off"},
    {"ts": 1784432008, "label": "06:33 19Jul · battery protection on (charge cap ~80%)"},
]


def _rd_state(hr, bt):
    """Thermal state 0..5 (nominal/light/moderate/severe/critical/emergency) from
    thermal headroom, falling back to battery temp when headroom is absent."""
    if isinstance(hr, (int, float)):
        if hr >= 1.1:
            return 4
        if hr >= 1.0:
            return 3
        if hr >= 0.85:
            return 2
        if hr >= 0.7:
            return 1
        return 0
    if not isinstance(bt, (int, float)):
        return 0
    return 4 if bt >= 52 else 3 if bt >= 50 else 2 if bt >= 45 else 1 if bt >= 40 else 0


# Android PowerManager thermal status. The phone reports thermalState as the NAME
# (e.g. "critical"), not the int — so treat both. shutdown(6) clamps to emergency(5).
_TS_NAMES = {"none": 0, "light": 1, "moderate": 2, "severe": 3,
             "critical": 4, "emergency": 5, "shutdown": 5,
             # the Pi kit's word for "fine" — without this it fell through to the
             # headroom heuristic, which a Pi never reports
             "nominal": 0}


def _rd_thermal_state(ts, hr, bt):
    """Device thermalState (int 0-6 or string name) normalized to 0..5; falls back
    to the headroom/temp heuristic only when the device doesn't report a usable one."""
    if isinstance(ts, bool):
        ts = None
    if isinstance(ts, (int, float)):
        return max(0, min(5, int(ts)))
    if isinstance(ts, str):
        v = _TS_NAMES.get(ts.strip().lower())
        if v is not None:
            return v
    return _rd_state(hr, bt)


_IMU_KEYS = ("imuStatus", "imuMoving", "imuMotionEvents", "imuLastMotionAgeS",
             "imuMotionWatch", "imuAccelMagG", "imuAccelWobbleG", "imuGyroMagDps",
             "imuTiltDeg", "imuOrientation", "imuSamples", "imuSensors")


def imu_block(d: dict) -> dict:
    """The SOH card's IMU badge: ``{state, label, tip}``.

    Three states, because that is what the badge can honestly say:

    ``none``    no usable reading — the device reports no imu* fields at all, or
                reports a status other than ok. Grey.
    ``still``   reporting, and nothing moved this interval. Green.
    ``moving``  movement. Red.

    "Movement" is deliberately BOTH signals, not just ``imuMoving``. That flag is
    the one-shot sample's verdict at heartbeat time; ``imuMotionEvents`` is the
    hardware latch counting bumps BETWEEN heartbeats that the sample never saw. A
    unit knocked and then left alone reports ``imuMoving: false`` with a non-zero
    latch, and calling that "still" would hide exactly the event worth seeing.
    Both are per-interval, so the badge goes green again once a quiet heartbeat
    lands rather than latching red forever.

    Every field is optional by design — the probe degrades field-by-field on
    hardware that lacks a gyro or significant-motion support — so nothing here
    assumes a key exists.
    """
    have = {k: d[k] for k in _IMU_KEYS if d.get(k) is not None}
    if not have:
        return {"state": "none", "label": "IMU n/a", "tip": "no IMU data reported"}

    status = str(d.get("imuStatus") or "").strip()
    events = int(d.get("imuMotionEvents") or 0)
    moving = bool(d.get("imuMoving"))

    def _n(key, fmt="{:.2f}"):
        v = d.get(key)
        return fmt.format(v) if isinstance(v, (int, float)) else None

    lines = []
    if d.get("imuSensors"):
        lines.append(f"sensors: {d['imuSensors']}")
    orient = d.get("imuOrientation")
    tilt = _n("imuTiltDeg", "{:.1f}")
    if orient or tilt:
        lines.append(" · ".join(x for x in (orient, f"tilt {tilt}°" if tilt else None) if x))
    phys = [x for x in (
        f"accel {_n('imuAccelMagG')} g" if _n("imuAccelMagG") else None,
        f"wobble {_n('imuAccelWobbleG')} g" if _n("imuAccelWobbleG") else None,
        # Absent on hardware with no gyro — say so rather than showing a blank,
        # because "no gyro" changes how much the stillness verdict is worth.
        f"gyro {_n('imuGyroMagDps', '{:.1f}')} °/s" if _n("imuGyroMagDps") else "gyro: none",
    ) if x]
    if phys:
        lines.append(" · ".join(phys))
    if d.get("imuSamples") is not None:
        lines.append(f"samples: {d['imuSamples']}")

    motion = f"{events} motion event{'' if events == 1 else 's'} since last report"
    age = d.get("imuLastMotionAgeS")
    if isinstance(age, (int, float)) and age > 0:
        motion += f" · last {int(age) // 60}m {int(age) % 60}s ago"
    lines.append(motion)
    if str(d.get("imuMotionWatch") or "") == "unsupported":
        # Without the latch, a quiet reading only means "quiet at sample time".
        lines.append("⚠ no motion-detect hardware — brief bumps between heartbeats "
                     "are NOT caught")
    if status and status != "ok":
        lines.append(f"⚠ status: {status}")

    if status and status != "ok":
        return {"state": "none", "label": f"IMU {status}", "tip": "\n".join(lines)}
    # The block is marked "IMU" and the COLOUR carries the state; only motion adds
    # a word, so the badge is quiet until there is something to say. Grey keeps an
    # explicit "n/a" because no-data vs normal is the one pair worth not leaving to
    # colour alone.
    if moving or events > 0:
        label = "⚠ IMU MOVING" if moving else f"⚠ IMU MOVED ×{events}"
        return {"state": "moving", "label": label, "tip": "\n".join(lines)}
    return {"state": "still", "label": "IMU", "tip": "\n".join(lines)}
# Which app a device is running, inferred from its version string. There is no
# software-name field to read: a pending enrollment stores only kid / site /
# attestation_level / reason / public_key_jwk / model / app_version / first_seen,
# and the apps do not send a package or app name at all. `monitorType` DOES exist
# as a real field — but only in SoH, which arrives after approval, so it cannot
# help on the Pending page where the decision is actually made.
#
# The version prefix is the only signal, and it is a CONVENTION, not a contract.
# An unrecognised string therefore reports "unknown" rather than being guessed
# into a family — on a screen whose job is deciding what to admit, a confident
# wrong label is worse than an honest blank.
_APP_FAMILIES = (
    ("gg ", "Gauger"),          # GG 1.20 — health/connectivity monitor
    ("sh ", "Stillhouse"),      # SH 1.12 — on-device detector
    ("bonded", "Bonded"),       # Bonded 4.2 — audio streamer (current naming)
    ("gen ", "Bonded"),         # Gen 3.50 — same app, pre-4.x naming
    ("pi-kit", "Pi kit"),       # pi-kit-1.1.0 — Raspberry Pi audio kit
)


def monitor_kind(app_version: str) -> str:
    """``"GG 1.20"`` -> ``"Gauger"``. Empty string when it cannot be told."""
    v = str(app_version or "").strip().lower()
    if not v:
        return ""
    for prefix, family in _APP_FAMILIES:
        if v.startswith(prefix):
            return family
    return "unknown"


def device_kind(soh: dict) -> str:
    """Which telemetry dialect this sensor speaks: ``phone`` | ``pi`` | ``station``.

    The SOH card was written against one device model — an Android phone — and
    reads battery/screen/thermal-headroom fields directly. A Raspberry Pi kit
    reports none of those and a rich set of its own instead, so it rendered as an
    empty, permanently-greyed card despite streaming audio with ~1 s delivery
    latency. Gov ENSCO stations only escaped that because `gov_receiver`
    synthesizes `batteryPercent`/`batteryTemperatureDeciC` for them.

    Detected from what the device reports rather than from a registry, so a new
    kit type shows up as soon as it heartbeats instead of after someone
    remembers to enrol it somewhere.
    """
    dt = str(soh.get("deviceType") or "")
    av = str(soh.get("appVersion") or "")
    if "raspberry" in dt.lower() or av.startswith("pi-kit") or soh.get("piModel"):
        return "pi"
    if "ensco" in dt.lower():
        return "station"
    return "phone"


def _pi_stress(d: dict) -> float | None:
    """A Pi's analogue of the phone's thermal-headroom bar, on the same 0..1.2
    scale so one gauge serves both.

    The Pi does not report headroom; it reports what the firmware DID — an
    under-voltage / throttle / soft-temp-limit / frequency-cap flag, each with a
    "now" and an "ever" form. Active beats historical: a board throttling right
    now is the same operational fact as a phone at headroom 1.0, while "it
    happened at some point since boot" is a warning, not a fault.
    """
    now = [d.get("underVoltageNow"), d.get("throttledNow"),
           d.get("softTempLimitNow"), d.get("freqCappedNow")]
    ever = [d.get("underVoltageEver"), d.get("throttledEver"),
            d.get("softTempLimitEver"), d.get("freqCappedEver")]
    if any(v is not None for v in now + ever):
        if any(bool(v) for v in now):
            return 1.0
        if any(bool(v) for v in ever):
            return 0.75
        return 0.0
    return None


def soh_slots(d: dict, kind: str) -> dict:
    """Fill the SOH card's fixed slots with whatever that device class actually
    measures, so a Pi and a phone stay side-by-side comparable.

    The card keeps ONE layout; only the source of each slot changes. Everything
    genuinely shared — audio delivery, SoH age, network, GPS, site — is read the
    same way for every kind and is deliberately not in here.

        slot     phone                     pi
        temp     battery temperature       CPU temperature
        pwr      battery %                 core voltage
        stress   thermal headroom          throttle / under-voltage flags
        cap      capture mode              capture enabled + mic active
        health   battery health            power healthy / rootfs read-only
    """
    if kind == "pi":
        cap_on = d.get("captureEnabled")
        mic = d.get("microphoneActive")
        vol = d.get("coreVoltageV")
        spool = d.get("spoolBacklogFiles")
        if spool is None:
            spool = d.get("spoolDepth")
        health = None
        if d.get("powerHealthy") is not None:
            health = "power OK" if d.get("powerHealthy") else "POWER FAULT"
        return {
            "temp": d.get("cpuTempC"), "temp_label": "CPU",
            "pwr": round(vol, 2) if isinstance(vol, (int, float)) else None,
            "pwr_label": "CORE", "pwr_unit": "V",
            "stress": _pi_stress(d), "stress_label": "THROTTLE",
            "cap_label": "CAPTURE",
            "cap": (1 if (cap_on and mic is not False) else 0) if cap_on is not None else None,
            "health": health,
            "health_bad": d.get("powerHealthy") is False,
            # Pi-only facts with no phone equivalent — the upload spool is the one
            # that says "this box is falling behind" before the audio gap appears.
            # A self-reported "nominal" must not outrank the firmware saying it is
            # throttling right now, so the card floors severity on the live flags.
            # "It happened once since boot" deliberately does NOT floor: that is
            # near-universal on a Pi and belongs on the gauge, not the status badge.
            "state_floor": 3 if any(bool(d.get(k)) for k in (
                "underVoltageNow", "throttledNow", "softTempLimitNow", "freqCappedNow")) else 0,
            "extra": [x for x in (
                # exceptions only — a healthy board shows the power row, not a
                # list of zeros
                (f"spool {spool}" if isinstance(spool, (int, float)) and spool > 0 else None),
                (f"drops {d['spoolDropped']}" if d.get("spoolDropped") else None),
                (f"upload fails {d['uploadFailures']}" if d.get("uploadFailures") else None),
                ("NTP unsynced" if d.get("ntpSynchronized") is False else None),
                # Brownout/throttle SINCE BOOT, with nothing active now. Deliberately
                # text and not gauge colour: on a board whose job is continuous
                # capture this is worth knowing, but I have one Pi to judge the base
                # rate from, and a permanently amber gauge across a future fleet
                # would be pure alarm fatigue. Promote it if it proves rare.
                ("brownout since boot" if (d.get("underVoltageEver")
                                           and not d.get("underVoltageNow")) else None),
                ("throttled since boot" if (d.get("throttledEver")
                                            and not d.get("throttledNow")
                                            and not d.get("underVoltageEver")) else None),
                ("rootfs RW" if d.get("rootfsReadOnly") is False else None),
            ) if x],
        }
    bt = d.get("batteryTemperatureDeciC")
    return {
        "temp": round(bt / 10.0, 1) if isinstance(bt, (int, float)) else None,
        "temp_label": "BATT",
        "pwr": d.get("batteryPercent"), "pwr_label": "BATT", "pwr_unit": "%",
        "stress": d.get("thermalHeadroom"), "stress_label": "HEADROOM",
        "cap_label": "SCREEN",
        "cap": (1 if d.get("screenOn") else 0) if d.get("screenOn") is not None else None,
        "health": None, "health_bad": False, "extra": [], "state_floor": 0,
    }


async def _rd_airwx(r, coords, now):
    """Live 2 m air temp per unique (lat, lon) from Open-Meteo, cached 15 min in Redis
    (shared across replicas). `coords` is an iterable of (lat, lon) floats already
    rounded near the phone. Returns (temps{"lat,lon": °C}, live_bool, fetched_ms).
    On a stale cache we refetch every wanted coord in ONE batch call; any failure
    (e.g. gov-cloud egress blocked) just yields an empty/again-cached result and the
    caller falls back to the diurnal model — the page never blocks or breaks."""
    key = "rd:airwx"
    temps, fetched_ms, live = {}, 0, False
    if r is not None:
        try:
            raw = await r.get(key)
            if raw:
                obj = json.loads(raw)
                temps = obj.get("temps", {}) or {}
                fetched_ms = int(obj.get("fetched_ms", 0) or 0)
                live = bool(obj.get("live", False))
        except Exception:  # noqa: BLE001
            pass
    if fetched_ms and (now - fetched_ms / 1000) < 900:  # fresh within 15 min
        return temps, live, fetched_ms
    uniq = sorted({f"{la},{lo}" for la, lo in coords})
    got = dict(temps)  # keep prior values as a soft fallback
    live = False
    if uniq:
        try:
            import aiohttp
            lats = ",".join(k.split(",")[0] for k in uniq)
            lons = ",".join(k.split(",")[1] for k in uniq)
            url = ("https://api.open-meteo.com/v1/forecast?latitude=" + lats
                   + "&longitude=" + lons + "&current=temperature_2m&timezone=UTC")
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6)) as s:
                async with s.get(url) as resp:
                    data = await resp.json()
            if isinstance(data, dict):  # single coord returns one object, not a list
                data = [data]
            for i, k in enumerate(uniq):
                if i < len(data):
                    t = (data[i].get("current") or {}).get("temperature_2m")
                    if isinstance(t, (int, float)):
                        got[k] = t
            live = True
        except Exception:  # noqa: BLE001
            live = False
    fetched_ms = int(now * 1000)
    if r is not None:
        try:
            await r.set(key, json.dumps({"fetched_ms": fetched_ms, "temps": got, "live": live}), ex=1200)
        except Exception:  # noqa: BLE001
            pass
    return got, live, fetched_ms


def narrow_to_window(allowed: list[dict], have_ids: set[str],
                     sel: str = "") -> list[dict]:
    """Availability's sensor picker: the sensors worth offering for a window.

    ``allowed`` is the RBAC-filtered full set, ``have_ids`` those holding audio
    inside the selected window. Offering a sensor whose grid renders empty is
    the complaint this answers.

    Two rules that are easy to get wrong:

    * The result is for DISPLAY ONLY. Authorization must keep checking
      ``allowed`` — reusing this narrowed list as the permission test would 404
      a sensor the user may legitimately see, simply because they moved the
      window off its data.
    * An explicit selection is kept even with nothing in the window, flagged
      ``empty``. Dropping it would blank the ``<select>``, which reads as the
      page losing the selection rather than as an answer about the station.
    """
    out = _one_row_per_sensor(o for o in allowed if o["device_id"] in have_ids)
    if sel and not any(o["device_id"] == sel for o in out):
        keep = next((o for o in allowed if o["device_id"] == sel), None)
        if keep:
            out = sorted([*out, {**keep, "empty": True}],
                         key=lambda o: o["device_id"])
    return out


# A site whose only meaning is "we could not place this sensor" — never the label
# to show when the same sensor also has a real one.
_PLACEHOLDER_SITES = {"", "Null Island", "North Atlantic", "Unknown"}


def _one_row_per_sensor(rows) -> list[dict]:
    """Collapse ``(device_id, site)`` pairs to one option per sensor.

    The catalog is queried with ``SELECT DISTINCT c.device_id, c.site``, which is
    distinct on the PAIR — so a sensor whose site label changed over its life
    comes back once per label and the picker listed it that many times. Live
    catalog: 253 rows for 190 sensors, 57 of them repeated (MV6A appears four
    times as Maryland / Null Island / Florida / New York).

    Picking the label by recency would be the honest rule, but a cross-partition
    `MAX()` per group is rejected by Cosmos ("only supports 'VALUE
    <AggregateFunc>'"), and a full scan to compute it would cost far more than
    this control is worth. So: prefer a real site over a placeholder, then take
    the alphabetically first so the choice is stable across requests rather than
    flipping with result order. A stale-but-plausible label on a picker entry is
    a much smaller problem than the same sensor listed four times.
    """
    def rank(r: dict) -> tuple[bool, str]:
        site = r.get("site") or ""
        return site in _PLACEHOLDER_SITES, site      # real first, then alphabetical

    best: dict[str, dict] = {}
    for r in rows:
        dev = r["device_id"]
        if dev not in best or rank(r) < rank(best[dev]):
            best[dev] = r
    return sorted(best.values(), key=lambda o: o["device_id"])


def _decimate_soh(series: list[dict], target: int = 400) -> list[dict]:
    """Downsample a per-device SoH series to ~`target` points for the overview
    chart. SoH lands every ~60 s, so a 48 h window is ~2900 points/device — far
    more than a chart needs and slow to ship + render. Bucket the time span into
    ~target windows and emit one SUMMARY point per bucket: MAX for temps/headroom
    (never hide a thermal peak), mean for current, last for battery %/state/time.
    (A dedicated analysis page will serve every raw point.) Returns the series
    unchanged when it's already under target."""
    n = len(series)
    if n <= target:
        return series
    span = series[-1]["t"] - series[0]["t"]
    if span <= 0:
        return series[-target:]
    bucket = max(60, span // target)

    def _summ(b: list[dict]) -> dict:
        def mx(k):
            vs = [p[k] for p in b if isinstance(p.get(k), (int, float))]
            return max(vs) if vs else None
        def mean(k):
            vs = [p[k] for p in b if isinstance(p.get(k), (int, float))]
            return round(sum(vs) / len(vs), 1) if vs else None
        last = b[-1]
        return {"t": last["t"], "bt": mx("bt"), "cpu": mx("cpu"), "hr": mx("hr"),
                "cur": mean("cur"), "pct": last.get("pct"), "st": mx("st")}

    out, cur_b, acc = [], None, []
    for pt in series:
        b = pt["t"] // bucket
        if b != cur_b:
            if acc:
                out.append(_summ(acc))
            cur_b, acc = b, [pt]
        else:
            acc.append(pt)
    if acc:
        out.append(_summ(acc))
    return out


def _attach_ambient(points: list[dict], amb_pts: list[dict]) -> None:
    """Set each point's `amb` to the most recent stored ambient sample at/before
    it. Both oldest-first: `points` by `t` (seconds), `amb_pts` by `at_ms`. Points
    earlier than the first ambient sample keep no `amb` (the client falls back to
    the live air value). Ambient is hourly, so this is a cheap two-pointer merge.
    Mutates `points` in place."""
    if not amb_pts:
        return
    j, n, cur = 0, len(amb_pts), None
    for pt in points:
        t_ms = pt["t"] * 1000
        while j < n and amb_pts[j]["at_ms"] <= t_ms:
            cur = amb_pts[j]["ambient_c"]
            j += 1
        if cur is not None:
            pt["amb"] = cur


# ── SOH: gov audio sensor ⟷ co-located Bench (Gauger) monitor ────────────────
# The Kuwait/Israel gov phones report only basic SoH (battery temp); their
# co-located Bench monitor is a backdoor with the rich thermal SoH. On the SOH
# page we key by the AUDIO sensor (name + site) and overlay the bench fields, and
# don't surface the bench id on its own. Pairing source of truth: sensors:pairing
# (auto co-location); _RD_MATCH is the fallback for known kit not yet pinned.
_BENCH_RICH_KEYS = ("cpuTempC", "gpuTempC", "thermalHeadroom", "batteryCurrentNowUa",
                    "thermalState", "screenOn", "networkType", "wifiRssiDbm",
                    "cellularRssiDbm", "batteryHealth",
                    # IMU (Gauger GG 1.21+). A gov audio sensor has no inertial
                    # hardware of its own, and the Gauger is bolted into the same
                    # kit — so a bump to the Gauger IS a bump to the station. Same
                    # reasoning that already makes the Gauger's GPS authoritative
                    # for a gov feed. Without these the reading is stranded: the
                    # BENCH unit is filtered off /soh by design (`_is_bench`), so
                    # its paired station is the ONLY place the IMU can surface.
                    *_IMU_KEYS)


def _is_bench(device_id) -> bool:
    return str(device_id or "").upper().startswith("BENCH")


def _supports_locate(app_version) -> bool:
    """Whether a device's software can action the `locate` (Force GPS) command.
    Bonded (phone) Gen 3.51+, Stillhouse SH 1.11+, and Gauger GG 1.17+ implement it;
    gov feeds (no app) and older builds can't, so the SOH page hides the button for
    them. A gov audio sensor with no app of its own can still be located via its
    co-located Gauger (GG 1.17+) — see soh_status_api. `app_version` is the SoH
    `appVersion` string, e.g. "Gen 3.51" / "SH 1.11" / "GG 1.17"."""
    parts = str(app_version or "").strip().split()
    if len(parts) < 2:
        return False
    fam, nums = parts[0].lower(), parts[1].split(".")
    try:
        ver = (int(nums[0]), int(nums[1]))
    except (ValueError, IndexError):
        return False
    if fam == "gen":                       # Bonded phone app
        return ver >= (3, 51)
    if fam in ("sh", "stillhouse"):        # Stillhouse edge
        return ver >= (1, 11)
    if fam in ("gg", "gauger"):            # Gauger health monitor
        return ver >= (1, 17)
    return False


def _supports_capture_mode(app_version) -> bool:
    """Whether a device can act on the `capture_mode` config (Data / Edge / Both).
    Only Bonded (phone) Gen 3.52+ — the field is read from signed /v1/device-config.
    NOTE: currently inert on-device — capture_mode support + the ingest allowlist
    passthrough ship with the unified Gen 4.x build (gen4-capture-mode, unmerged);
    Edge mode in particular requires that build. Gauger/Stillhouse/gov never get it."""
    parts = str(app_version or "").strip().split()
    if len(parts) < 2:
        return False
    fam, nums = parts[0].lower(), parts[1].split(".")
    try:
        ver = (int(nums[0]), int(nums[1]))
    except (ValueError, IndexError):
        return False
    return fam == "gen" and ver >= (3, 52)


def _is_bonded4(app_version) -> bool:
    """Bonded phone on the unified Gen 4.x build — the first Bonded build that runs
    detection ON-DEVICE (the Edge/Both capture modes). Gen 3.x always streams to the
    cloud cascade, so the SOH detector badge derives a phone's backend from
    capture_mode only for Gen 4.x."""
    parts = str(app_version or "").strip().split()
    if len(parts) < 2:
        return False
    fam, nums = parts[0].lower(), parts[1].split(".")
    try:
        major = int(nums[0])
    except (ValueError, IndexError):
        return False
    return fam == "gen" and major >= 4


# Samsung model number -> common marketing name (the fleet is rugged Samsungs).
# Keyed by the base SM-G###; the trailing region/variant suffix (U/U1/B/…) is
# stripped before lookup. Unknown models fall back to the raw string.
_MODEL_NAMES = {
    "SM-G766": "Galaxy XCover7 Pro",
    "SM-G736": "Galaxy XCover6 Pro",
    "SM-G715": "Galaxy XCover Pro",
    "SM-G525": "Galaxy XCover5",
    "SM-G950": "Galaxy S8",
    "SM-G955": "Galaxy S8+",
    "SM-G973": "Galaxy S10",
    "SM-G991": "Galaxy S21 5G",
    "SM-G780": "Galaxy S20 FE",
    "SM-G781": "Galaxy S20 FE 5G",
}
_MODEL_RE = re.compile(r"SM-[A-Z]\d{3,4}")


def _friendly_model(device_type, with_model=True):
    """Map a phone's raw deviceType ('<maker> <model>', e.g. 'samsung SM-G766U1')
    to a common name. with_model=True keeps the SKU in parens ('Samsung Galaxy
    XCover7 Pro (SM-G766U1)') — for the SOH tooltip; with_model=False gives the
    clean recognizable name ('Samsung Galaxy XCover7 Pro') — for the Sensors table.
    Non-phone or unknown values (e.g. 'ENSCO station') pass through unchanged."""
    s = str(device_type or "").strip()
    if not s:
        return None
    m = _MODEL_RE.search(s.upper())
    if not m:
        return s                                  # already descriptive
    name = _MODEL_NAMES.get(m.group(0))
    if not name:
        return s                                  # unknown model -> raw string
    maker = (s[:m.start()].strip().title() or "Samsung")
    raw = s[m.start():].split()[0]                # full model token, e.g. SM-G766U1
    return f"{maker} {name} ({raw})" if with_model else f"{maker} {name}"


# GANON edge-config keys the phone reports in SoH (present only when the detector
# is built — edge/both). Shared by the SOH tooltip and the Edge Config page.
_GANON_KEYS = ("captureMode", "ganonBackend", "ganonActive", "ganonName",
               "ganonVersion", "ganonConfigVersion", "ganonConfigSource",
               "ganonDetectionConfig", "ganonTemplateBank", "ganonProbTpThreshold",
               "ganonWindowMs", "ganonHopMs", "edgePhase", "edgeSpoolBytes",
               "edgePendingMsgs", "edgeCorrelation")


def _ganon_pkg_files(cfg) -> dict:
    """Best-effort list of GANON detection configs (*.json) and template banks
    (*.npz) bundled in the ganon package dir — hints for the Edge Config form. The
    baked set on a phone may differ; these are suggestions, not a hard allowlist."""
    root = getattr(cfg, "replay_pkg_root", "") or ""
    out = {"configs": [], "templates": []}
    try:
        for fn in sorted(os.listdir(root)):
            if fn.endswith(".npz"):
                out["templates"].append(fn)
            elif fn.endswith(".json"):
                out["configs"].append(fn)
    except Exception:  # noqa: BLE001 — dir may be absent in some builds
        pass
    return out


def _ganon_running(d: dict) -> dict | None:
    """Normalize a phone's reported GANON SoH keys into the Edge Config shape.
    None when the phone reports no edge detector (raw-only / not built)."""
    if not any(d.get(k) is not None for k in
               ("ganonBackend", "ganonName", "ganonActive", "ganonConfigVersion")):
        return None
    return {
        "name": d.get("ganonName"), "version": d.get("ganonVersion"),
        "active": d.get("ganonActive"), "backend": d.get("ganonBackend"),
        "config_version": d.get("ganonConfigVersion"),
        "config_source": d.get("ganonConfigSource"),
        "detection_config": d.get("ganonDetectionConfig"),
        "template_bank": d.get("ganonTemplateBank"),
        "threshold": d.get("ganonProbTpThreshold"),
        "window_ms": d.get("ganonWindowMs"), "hop_ms": d.get("ganonHopMs"),
        "phase": d.get("edgePhase"), "correlation": d.get("edgeCorrelation"),
    }


async def _gov_bench_pairing(r) -> dict:
    """gov audio-sensor id -> co-located Bench (Gauger) monitor id."""
    out: dict = {}
    if r is not None:
        try:
            for pv in (await r.hgetall("sensors:pairing")).values():
                rec = json.loads(pv)
                if rec.get("gov_id") and rec.get("gauger_id"):
                    out[rec["gov_id"]] = rec["gauger_id"]
        except Exception:  # noqa: BLE001
            pass
    for bench, gm in _RD_MATCH.items():   # fallback for known, not-yet-pinned kit
        out.setdefault(gm[0], bench)
    return out


async def _bench_to_sensor(r) -> dict:
    """Bench (Gauger) monitor id -> the gov sensor it watches. Inverse of
    `_gov_bench_pairing`.

    Mag frames were once filed under the reporting Bench, and an unpaired Bench
    still is (ingest's `resolve_sensor` falls back to the monitor id). Both leave
    `mag/BENCH-*/` prefixes in the archive. Where a Bench IS mapped to a real
    sensor, its data belongs to that sensor and gets read under it — the Bench is
    never a selectable identity of its own.
    """
    return {bench: gov for gov, bench in (await _gov_bench_pairing(r)).items()}


def _merge_bench_soh(gov: dict, bench: dict) -> dict:
    """Overlay a Bench monitor's rich thermal SoH onto a gov sensor's basic SoH.
    Gov keeps identity/battery-temp/audio/report-time; bench supplies CPU/GPU/
    headroom/current/thermal-state/screen/network. A gov feed has no real GPS of
    its own (its lat/lon is a static pin at best), so the co-located Gauger's live
    position is authoritative — overlay it whenever the bench actually has a fix."""
    if not bench:
        return gov
    out = dict(gov or {})
    for k in _BENCH_RICH_KEYS:
        v = bench.get(k)
        if v is not None:
            out[k] = v
    if out.get("batteryPercent") is None and bench.get("batteryPercent") is not None:
        out["batteryPercent"] = bench["batteryPercent"]
    # A gov feed reports "ENSCO station" (or nothing) for its model; the co-located
    # Gauger is the real hardware, so its model wins for display. (appVersion is NOT
    # overlaid here — it drives the locate/gen4 capability logic below; the info
    # tooltip surfaces the Gauger's appVersion separately.)
    if bench.get("deviceType") is not None:
        out["deviceType"] = bench["deviceType"]
    # Co-located Gauger GPS wins for the gov sensor. Overlay the bench's position
    # (lat/lon + altitude/accuracy/location object) when it reports a real fix;
    # the SoH report time rides along as the fix time for the synthesized 📍 below.
    blat, blon = bench.get("latitude"), bench.get("longitude")
    if (isinstance(blat, (int, float)) and isinstance(blon, (int, float))
            and not (blat == 0 and blon == 0)):
        out["latitude"], out["longitude"] = blat, blon
        for k in ("altitude", "gpsAccuracyM", "location"):
            if bench.get(k) is not None:
                out[k] = bench[k]
        if bench.get("sohReportedAtMs") is not None:
            out["_loc_fix_ms"] = bench["sohReportedAtMs"]   # Gauger fix time (≠ gov report-time)
    return out


# Normalized (snake_case, read_soh()) fields a paired Bench/Gauger owns for a gov
# sensor — hardware / health / position / model / software. The gov keeps its
# NAME, site, audio liveness (online/last_audio_ms), and signing; everything here
# comes from the co-located Gauger, which is the only real hardware at the site.
_BENCH_OWN_NORM = (
    "device_type", "app_version",
    "lat", "lon", "altitude",
    "battery_percent", "battery_temp_c", "battery_health", "battery_voltage_mv",
    "charging", "power_state",
    "cpu_temp_c", "gpu_temp_c", "thermal_state", "thermal_zones", "cpu_usage_pct",
    "network_type", "cell_rssi_dbm", "wifi_rssi_dbm", "free_disk_bytes",
    "soh_reported_ms", "loc_fix_age_s",
)


def _overlay_bench_norm(row: dict, bench: dict | None) -> bool:
    """Overlay a paired Gauger's normalized SoH onto a gov sensor row — the bench
    wins for each field it actually HAS (non-None); the gov keeps everything else
    (name/site/audio-liveness/signing). Returns True if anything was overlaid."""
    if not bench:
        return False
    hit = False
    for k in _BENCH_OWN_NORM:
        v = bench.get(k)
        if v is not None:
            row[k] = v
            hit = True
    return hit


def _overlay_bench_series(gov_pts: list[dict], bench_pts: list[dict]) -> None:
    """Fill a gov sensor's decimated series with the paired Bench monitor's rich
    metrics (cpu/hr/cur/st) by nearest time (both oldest-first by `t` seconds).
    Only fills where the gov point lacks the metric; mutates gov_pts in place."""
    if not bench_pts:
        return
    j, n = 0, len(bench_pts)
    for pt in gov_pts:
        while j + 1 < n and bench_pts[j + 1]["t"] <= pt["t"]:
            j += 1
        cand = bench_pts[j]
        if j + 1 < n and abs(bench_pts[j + 1]["t"] - pt["t"]) < abs(cand["t"] - pt["t"]):
            cand = bench_pts[j + 1]
        if abs(cand["t"] - pt["t"]) <= 1800:
            for k in ("cpu", "hr", "cur", "st"):
                if pt.get(k) is None and cand.get(k) is not None:
                    pt[k] = cand[k]


class _AuthChallenge(HTTPException):
    """401 when no identity (browser -> redirect to /login), distinct from a 403
    when the caller IS authenticated but not provisioned/authorized."""


def create_app(cfg: Config | None = None) -> FastAPI:
    cfg = cfg or Config()
    detections = build_detection_repo(cfg)
    devices = build_device_repo(cfg, detections)
    sensors = SensorsRepo(cfg)
    catalog = CatalogRepo(cfg)
    cot = CotReceivedRepo(cfg)
    from .repos.config_store import DeviceConfigRepo
    device_config = DeviceConfigRepo(cfg)
    from .repos.pending import PendingRepo
    pending_repo = PendingRepo(cfg)
    from .repos.site_registry import SiteRegistryRepo
    site_registry = SiteRegistryRepo(cfg)
    from .repos.flyby_audio import FlybyAudioRepo
    from .repos.mag import (HEADING_WINDOW_S, MAX_PLOT_POINTS, NOISE_FLOOR_UT,
                            MagRepo, anomaly_bearing, decimate, decimate_bearings,
                            events, field_health, field_residual)
    from .repos.mag import frame_segments as mag_segments
    from .repos.mag_anomalies import MagAnomalyRepo
    flyby_audio = FlybyAudioRepo(cfg)
    mag = MagRepo(cfg)
    mag_anomalies = MagAnomalyRepo(cfg)
    from .repos.soh_history import SohHistoryRepo
    soh_history = SohHistoryRepo(cfg)
    from .repos.ambient_history import AmbientHistoryRepo
    ambient_history = AmbientHistoryRepo(cfg)
    from .repos.sensor_meta import SensorMetaRepo
    sensor_meta = SensorMetaRepo(cfg)
    auth = Authenticator(cfg)
    replay = ReplayRunner(cfg)
    pipeline = PipelineStatus(cfg)
    from .sim.track import TrackSim
    track_sim = TrackSim(None)   # redis set on first sensors.connect
    from .mirror import DetectionMirror
    det_mirror = DetectionMirror()   # redis+cosmos injected in lifespan
    templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
    templates.env.filters["ms"] = _fmt_ms
    templates.env.filters["dur"] = _fmt_dur
    templates.env.filters["hsize"] = _fmt_bytes
    templates.env.filters["validator_label"] = _validator_label
    templates.env.globals["detector_emblem"] = _detector_emblem
    # Expose the dev/prod gate flags to every template (nav-link gating in base.html).
    templates.env.globals["dev_tools"] = cfg.dev_tools
    templates.env.globals["replay_enabled"] = cfg.replay_enabled
    templates.env.globals["tak_enabled"] = cfg.tak_enabled

    def _dev_only() -> None:
        """Guard for dev-only endpoints: 404 them in a production deployment
        (DEV_TOOLS unset). 404 (not 403) so the route reads as nonexistent in prod.
        The Track Sim injects fabricated detections into the SAME Cosmos the
        operator reads, so this must gate REGISTRATION-equivalent access, not just
        the nav link."""
        if not cfg.dev_tools:
            raise HTTPException(status_code=404)

    async def _require_super(request: Request):
        """Auth + admin + FULL scope (all sites AND all orgs) — a 'super user'.
        Gates tools that must not reach org-scoped admins (e.g. Track Sim, which
        injects fabricated detections into the shared detections store)."""
        p = await require(request, admin=True)
        if not _full_scope(p):
            raise HTTPException(status_code=403,
                                detail="restricted to unrestricted (all-orgs) admins")
        return p

    async def require(request: Request, *, admin: bool = False, entra: bool = False):
        """Resolve the authorized Principal or raise. 401 (no identity) ->
        browser redirect to /login; 403 (authenticated but unauthorized, a
        viewer hitting an admin route, or a non-Entra caller hitting an
        Entra-only action like user management). `admin` role grants every
        PAGE; `entra` additionally restricts certain WRITE actions to Entra
        (SSO) callers — a local username/password admin can view but not mutate
        the user store."""
        p = await auth.resolve(request)
        if p is None:
            if getattr(request.state, "auth_email", None):
                raise HTTPException(status_code=403, detail="not authorized for this dashboard")
            raise _AuthChallenge(status_code=401, detail="login required")
        if admin and not p.is_admin:
            raise HTTPException(status_code=403, detail="admin role required")
        if entra and p.source != "entra":
            raise HTTPException(status_code=403,
                                detail="managing users requires an Entra (SSO) sign-in")
        return p

    def _is_api(request: Request) -> bool:
        return request.url.path.startswith("/api/")

    def _rlimit(p) -> int | None:
        """detections.recent() cap for principal p. Scoped viewers need a much
        larger set because the cap is applied fleet-wide BEFORE the visibility
        filter — the base cap would starve them. None => the repo's base limit."""
        return None if _full_scope(p) else cfg.scoped_recent_limit

    async def _visible_sites(p) -> list[str]:
        """Every site the caller can see — from the sensor list (org+site filtered),
        NOT from whatever has data in the current window. Site dropdowns list
        AVAILABLE SITES so a scoped/sparse org still sees all of its sites."""
        return sorted({s["site"] for s in filter_by_site(await sensors.list_sensors(), p)
                       if s.get("site")})

    def _query_orgs(p) -> list[str] | None:
        """Orgs to push into a detections query. None for a super-user (all orgs);
        else the caller's allowed_orgs, so the DB scopes to their org and the LIMIT
        applies there (detections carry a server-stamped `org`). This is the exact,
        efficient successor to the interim fleet-wide over-fetch — filter_by_site
        still runs after for the site dimension + defense in depth."""
        return None if p.sees_all_orgs else list(p.allowed_orgs)

    def _scope_sites(p) -> list[str]:
        """All KNOWN sites (hardcoded + admin registry) the principal's org scope
        allows — for pickers that must list sites even with zero sensors (the
        approve-target dropdown). Sensor-independent (unlike _visible_sites); org
        enforcement reuses filter_by_site so there's one gate."""
        rows = [{"site": s} for s in known_sites()]
        return [r["site"] for r in filter_by_site(rows, p)]

    def _creatable_orgs(p) -> list[str]:
        """Orgs a principal may assign a NEW site to. Super-users: every known org
        (and they can mint a new one in the form). Org-scoped admins: only their own
        org(s), never the Azure infra org."""
        if _full_scope(p) or p.sees_all_orgs:
            return known_orgs()
        return [o for o in p.allowed_orgs if o and o not in (AZURE_ORG, "*")]

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal devices
        logging.basicConfig(
            level=getattr(logging, cfg.log_level.upper(), logging.INFO),
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )
        await detections.connect()
        # Track sim mirrors injected test detections into the same Cosmos
        # container the admin reads (stream-only records are invisible to the
        # Detections/Map/Tracking pages when ADMIN_DETECTIONS_SOURCE=cosmos).
        track_sim._cosmos = getattr(detections, "_container", None)
        det_mirror._cosmos = getattr(detections, "_container", None)
        try:
            await devices.connect()
        except Exception as e:
            # An IoT Hub registry connect failure (e.g. an unbound/empty
            # IOTHUB_CONNECTION_STRING secret) must NOT take down the whole
            # admin app — degrade the Registered tab to local mode instead.
            log.error("IoT Hub device repo unavailable (%s); "
                      "falling back to local device source", e)
            from .repos.devices import LocalDeviceRepo
            devices = LocalDeviceRepo(cfg, detections)
            await devices.connect()
        try:
            await sensors.connect()
            track_sim._r = sensors._r   # share the same Redis connection
            det_mirror._redis_url = cfg.redis_url
            # OWA/Thrifty records skip the validator (the only other Cosmos
            # writer) — mirror them here or the admin never sees them.
            det_mirror.start()
        except Exception as e:
            log.warning("sensors heartbeat repo unavailable: %s", e)
        try:
            await auth.connect()
        except Exception as e:
            log.error("auth backend unavailable: %s", e)
        try:
            await catalog.connect()
        except Exception as e:
            log.warning("audio catalog unavailable (%s); Availability degraded", e)
        try:
            await cot.connect()
        except Exception as e:
            log.warning("cot_received reader unavailable (%s); TAK tab degraded", e)
        try:
            await device_config.connect()
        except Exception as e:
            log.warning("device config store unavailable (%s); capture writes IoT-only", e)
        try:
            await pending_repo.connect()
        except Exception as e:
            log.warning("pending-enrollment queue unavailable (%s); accept-phones degraded", e)
        try:
            await site_registry.connect()   # merges admin-created sites into the in-process maps
        except Exception as e:
            log.warning("site registry unavailable (%s); using hardcoded sites only", e)
        try:
            await flyby_audio.connect()
            await mag.connect()
        except Exception as e:
            log.warning("flyby audio unavailable (%s); Flyby Review audio download degraded", e)
        try:
            await mag_anomalies.connect()
        except Exception as e:
            log.warning("mag anomalies unavailable (%s); the detection picker stays empty", e)
        try:
            await soh_history.connect()
        except Exception as e:
            log.warning("soh history unavailable (%s); Sensors charts degraded", e)
        try:
            await ambient_history.connect()
        except Exception as e:
            log.warning("ambient history unavailable (%s); Δ-above-ambient history degraded", e)
        try:
            await sensor_meta.connect()
        except Exception as e:
            log.warning("sensor_meta unavailable (%s); site dropdown degraded", e)
        yield
        await site_registry.close()
        await flyby_audio.close()
        await mag.close()
        await mag_anomalies.close()
        await sensor_meta.close()
        await ambient_history.close()
        await soh_history.close()
        await cot.close()
        await catalog.close()
        await replay.close()
        await pipeline.close()
        await auth.close()
        await sensors.close()
        await devices.close()
        await detections.close()

    app = FastAPI(title="Drone Sensor Admin", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

    # CSP allows 'unsafe-inline' for script/style because the server-rendered pages
    # use inline scripts (the Detections Leaflet init) + inline styles; Jinja
    # autoescaping is the XSS control. img-src allows https/data so map tiles +
    # Leaflet markers load. Could be tightened to nonces later.
    _CSP = ("default-src 'self'; img-src 'self' data: https:; "
            "script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'self'")

    @app.middleware("http")
    async def _security_headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        resp.headers.setdefault("Content-Security-Policy", _CSP)
        # Admin pages are dynamic and have no ETag/Last-Modified — never let a browser
        # serve a stale cached page after a deploy (this hid recent UI fixes).
        if resp.headers.get("content-type", "").startswith("text/html"):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.exception_handler(HTTPException)
    async def _auth_aware_errors(request: Request, exc: HTTPException):
        # Browsers get a login redirect on 401 and an HTML page on 403; APIs and
        # other statuses keep JSON.
        if not _is_api(request):
            if exc.status_code == 401:
                nxt = request.url.path
                return RedirectResponse(f"/login?next={nxt}", status_code=303)
            if exc.status_code == 403:
                return templates.TemplateResponse(
                    request, "forbidden.html",
                    {"cfg": cfg, "detail": exc.detail,
                     "who": getattr(request.state, "auth_email", None)},
                    status_code=403,
                )
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)

    def _set_session(resp, email: str) -> None:
        resp.set_cookie(
            COOKIE_NAME, auth.issue_cookie(email),
            max_age=cfg.session_max_age_seconds, httponly=True,
            secure=cfg.cookie_secure, samesite="strict", path="/",
        )

    # ---- login / logout / account --------------------------------------------
    @app.get("/login", response_class=HTMLResponse)
    async def login_form(request: Request, next: str = "/", error: str = ""):
        # Already authenticated? Skip the form.
        if await auth.resolve(request) is not None:
            return RedirectResponse(next or "/", status_code=303)
        return templates.TemplateResponse(
            request, "login.html", {"cfg": cfg, "next": next or "/", "error": error},
        )

    @app.post("/login")
    async def login_submit(request: Request, email: str = Form(...),
                           password: str = Form(...), next: str = Form("/")):
        principal, reason = await auth.login(email, password, client_ip(request))
        if principal is None:
            return templates.TemplateResponse(
                request, "login.html",
                {"cfg": cfg, "next": next or "/", "error": reason},
                status_code=401,
            )
        dest = "/account/password" if principal.must_change_pw else (next or "/")
        resp = RedirectResponse(dest, status_code=303)
        _set_session(resp, principal.email)
        return resp

    @app.post("/logout")
    async def logout(request: Request):
        p = await auth.resolve(request)
        if p and p.source == "local":
            await auth.audit.record(actor=p.email, action="logout", ip=client_ip(request))
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(COOKIE_NAME, path="/")
        return resp

    @app.get("/account/password", response_class=HTMLResponse)
    async def password_form(request: Request, error: str = ""):
        p = await require(request)
        if p.source != "local":
            raise HTTPException(status_code=400, detail="Entra users change their password in Entra")
        return templates.TemplateResponse(
            request, "change_password.html", {"cfg": cfg, "principal": p, "error": error},
        )

    @app.post("/account/password")
    async def password_change(request: Request, current: str = Form(...),
                              new: str = Form(...), confirm: str = Form(...)):
        p = await require(request)
        if p.source != "local":
            raise HTTPException(status_code=400, detail="Entra-managed password")
        chk, _ = await auth.login(p.email, current, client_ip(request))
        if chk is None:
            return templates.TemplateResponse(
                request, "change_password.html",
                {"cfg": cfg, "principal": p, "error": "Current password is incorrect."},
                status_code=400)
        if new != confirm:
            return templates.TemplateResponse(
                request, "change_password.html",
                {"cfg": cfg, "principal": p, "error": "New passwords do not match."},
                status_code=400)
        err = policy_error(new)
        if err:
            return templates.TemplateResponse(
                request, "change_password.html",
                {"cfg": cfg, "principal": p, "error": f"Password rejected: {err}"},
                status_code=400)
        await auth.set_password(p.email, new, actor=p.email, ip=client_ip(request))
        resp = RedirectResponse("/", status_code=303)
        _set_session(resp, p.email)  # refresh
        return resp

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz() -> JSONResponse:
        try:
            await detections.recent()
            return JSONResponse({"ready": True})
        except Exception as e:
            return JSONResponse({"ready": False, "error": str(e)}, status_code=503)

    # Status detection window: selectable day / month / all.
    WINDOWS = {"hour": 3600, "day": 86400, "month": 2592000, "all": 0}
    WINDOW_LABELS = {"hour": "last hour", "day": "last 24h", "month": "last 30 days", "all": "all time"}

    def _nav_last_hour(rows_filtered, principal) -> int | None:
        # Admins see the global DB count (cheap); for a site-scoped viewer that
        # would leak cross-site volume, so derive it from their filtered rows.
        return None if principal.sees_all else sum(
            1 for r in rows_filtered if (r.get("_ts") or 0) >= int(time.time() - 3600)
        )

    @app.get("/", response_class=HTMLResponse)
    async def status_page(request: Request, window: str = "day", site: str = ""):
        p = await require(request)
        if window not in WINDOWS:
            window = "day"
        secs = WINDOWS[window]
        dets = filter_by_site(await detections.recent(secs, limit=_rlimit(p), orgs=_query_orgs(p)), p)
        voice = await detections.recent_voice(secs)
        for v in voice:  # recent_voice doesn't normalize; do it so RBAC + UI match
            v["site"] = normalize_site(v.get("site"), v.get("device_id"), v.get("origin"))
        voice = filter_by_site(voice, p)
        # Site dropdown = every site the caller can see (not only sites with data
        # in the window); then narrow both tables to the picked one.
        sites = sorted(set(await _visible_sites(p)) | set(_scope_sites(p)))
        if site:
            dets = [d for d in dets if d.get("site") == site]
            voice = [v for v in voice if v.get("site") == site]
        det_total = (await detections.count_recent(secs)) if (_full_scope(p) and not site) else len(dets)
        det_last_hour = (await detections.count_recent()) if (_full_scope(p) and not site) else _nav_last_hour(dets, p)
        return templates.TemplateResponse(
            request,
            "status.html",
            {
                "detections": dets[:100], "det_total": det_total, "det_shown": len(dets[:100]),
                "voice": voice[:100], "voice_total": len(voice), "cfg": cfg, "principal": p,
                "window": window, "windows": list(WINDOWS.keys()),
                "window_label": WINDOW_LABELS[window],
                "sites": sites, "site": site,
                "det_last_hour": det_last_hour,
                "detections_source": detections.source, "devices_source": devices.source,
            },
        )

    @app.get("/detections", response_class=HTMLResponse)
    async def detections_page(request: Request, window: str = "hour", site: str = ""):
        p = await require(request)
        if window not in WINDOWS:
            window = "hour"
        secs = WINDOWS[window]
        dets = filter_by_site(await detections.recent(secs, limit=_rlimit(p), orgs=_query_orgs(p)), p)
        # Site dropdown = every site the caller can see (not only sites with data
        # in the window); then narrow the rows to the picked one.
        sites = sorted(set(await _visible_sites(p)) | set(_scope_sites(p)))
        if site:
            dets = [d for d in dets if d.get("site") == site]
        total = (await detections.count_recent(secs)) if (_full_scope(p) and not site) else len(dets)
        # Map points: detections with valid coordinates, for the right-hand map.
        pts = _det_map_points(dets)
        map_cfg = {"tile_url": cfg.map_tile_url, "attribution": cfg.map_tile_attribution,
                   "lat": cfg.map_default_lat, "lon": cfg.map_default_lon, "zoom": cfg.map_default_zoom}
        return templates.TemplateResponse(
            request, "detections.html",
            {"cfg": cfg, "principal": p, "detections": dets, "det_total": total,
             "det_shown": len(dets), "window": window, "windows": list(WINDOWS.keys()),
             "window_label": WINDOW_LABELS[window], "map_points": pts, "map_cfg": map_cfg,
             "sites": sites, "site": site,
             # Poll the table + map in place instead of reloading the whole page
             # (a full reload rebuilds the Leaflet map and resets pan/zoom).
             "no_auto_refresh": True, "poll_ms": max(5000, int(cfg.refresh_seconds) * 1000),
             "detections_source": detections.source, "devices_source": devices.source},
        )

    @app.get("/api/detections/state")
    async def detections_state_api(request: Request, window: str = "hour", site: str = ""):
        p = await require(request)
        if window not in WINDOWS:
            window = "hour"
        secs = WINDOWS[window]
        dets = filter_by_site(await detections.recent(secs, limit=_rlimit(p), orgs=_query_orgs(p)), p)
        if site:
            dets = [d for d in dets if d.get("site") == site]
        total = (await detections.count_recent(secs)) if (_full_scope(p) and not site) else len(dets)
        return JSONResponse({
            "det_total": total, "det_shown": len(dets),
            "window_label": WINDOW_LABELS[window],
            "rows": [_det_row(x) for x in dets],
            "points": _det_map_points(dets),
        })

    @app.get("/tak", response_class=HTMLResponse)
    async def tak_page(request: Request):
        p = await require(request)
        if not cfg.tak_enabled:
            raise HTTPException(status_code=503, detail="TAK is temporarily unavailable")
        # Presence heartbeats (publisher liveness) are summarized as a single
        # "last heartbeat" at the top — they don't belong on the map/table, which
        # show actual detection CoT.
        all_events = await cot.recent(200)
        last_hb_ms = max((int(e.get("received_ms") or 0) for e in all_events if _tak_is_hb(e)), default=0)
        events = [e for e in all_events if not _tak_is_hb(e)]
        pts = _tak_map_points(events)
        map_cfg = {"tile_url": cfg.map_tile_url, "attribution": cfg.map_tile_attribution,
                   "lat": cfg.map_default_lat, "lon": cfg.map_default_lon, "zoom": cfg.map_default_zoom}
        return templates.TemplateResponse(
            request, "tak.html",
            {"cfg": cfg, "principal": p, "events": events, "evt_count": len(events),
             "last_hb_ms": last_hb_ms, "map_points": pts, "map_cfg": map_cfg,
             "cot_stream": cfg.cot_stream,
             # Poll heartbeat + table + map in place instead of a full-page reload.
             "no_auto_refresh": True, "poll_ms": max(5000, int(cfg.refresh_seconds) * 1000),
             "detections_source": detections.source, "devices_source": devices.source},
        )

    @app.get("/api/tak/state")
    async def tak_state_api(request: Request):
        p = await require(request)  # noqa: F841 — enforces auth on the poll endpoint
        if not cfg.tak_enabled:
            raise HTTPException(status_code=503, detail="TAK is temporarily unavailable")
        all_events = await cot.recent(200)
        last_hb_ms = max((int(e.get("received_ms") or 0) for e in all_events if _tak_is_hb(e)), default=0)
        events = [e for e in all_events if not _tak_is_hb(e)]
        return JSONResponse({
            "evt_count": len(events),
            "last_hb_ms": last_hb_ms,
            "last_hb": (_fmt_ms(last_hb_ms) if last_hb_ms else None),
            "rows": [_tak_row(e) for e in events],
            "points": _tak_map_points(events),
        })

    async def _sensor_heartbeat(dev: str) -> dict:
        """Live position / sample-rate for one sensor from the `sensors:audio`
        heartbeat, for the sensor grid's header. Best-effort — the grid renders
        from the catalog alone if Redis is unreachable."""
        import json as _json

        import redis.asyncio as aioredis
        r = None
        try:
            r = aioredis.from_url(cfg.redis_url, decode_responses=True)
            raw = await r.hget(cfg.heartbeat_hash, dev)
            return _json.loads(raw) if raw else {}
        except Exception as e:  # noqa: BLE001
            log.warning("heartbeat read failed for %s: %s", dev, e)
            return {}
        finally:
            if r is not None:
                await r.aclose()

    @app.get("/availability", response_class=HTMLResponse)
    async def availability_page(request: Request):
        p = await require(request)
        q = request.query_params
        mode = (q.get("mode") or "site").lower()
        if mode not in ("site", "sensor"):
            mode = "site"
        sel_site = q.get("site") or ""
        sel_sensor = q.get("sensor") or ""
        try:
            days = max(1, min(int(q.get("days") or 30), 365))
        except ValueError:
            days = 30
        end = q.get("end") or ""

        # Selector options, RBAC-filtered to what this principal may see.
        try:
            all_sensors = await catalog.sensors()
        except Exception as e:  # noqa: BLE001
            log.warning("sensor list failed: %s", e)
            all_sensors = []
        allowed, sites = [], set()
        for s in all_sensors:
            ns = normalize_site(s.get("site"), s["device_id"], None)
            if not _can_view_site(p, ns):
                continue
            allowed.append({"device_id": s["device_id"], "site": ns})
            sites.add(ns)

        # In sensor mode the picker lists only sensors holding audio INSIDE the
        # selected window. Authorization still runs against `allowed` below.
        options, windowed = allowed, False
        if mode == "sensor":
            _, _, lo_ms, hi_ms = window_bounds(days, end)
            try:
                have = {s["device_id"]
                        for s in await catalog.sensors(lo_ms=lo_ms, hi_ms=hi_ms)}
                options, windowed = narrow_to_window(allowed, have, sel_sensor), True
            except Exception as e:  # noqa: BLE001 — fall back to the full list
                log.warning("windowed sensor list failed: %s", e)

        grid = heartbeat = None
        site_rows: list[dict] = []
        if mode == "sensor" and sel_sensor:
            if not any(o["device_id"] == sel_sensor for o in allowed):
                raise HTTPException(status_code=404, detail="unknown sensor")
            grid = await catalog.hourly_coverage(sel_sensor, days=days, end=end)
            heartbeat = await _sensor_heartbeat(sel_sensor)

        cov = await catalog.coverage()  # {tier: {dev: {hours,bytes,first,last,site}}}
        if mode == "site":
            # One row per sensor in the chosen site, summed across every tier.
            agg: dict[str, dict] = {}
            for tier, devs in cov.items():
                for dev, d in devs.items():
                    ns = normalize_site(d.get("site"), dev, None)
                    if not _can_view_site(p, ns) or (sel_site and ns != sel_site):
                        continue
                    a = agg.setdefault(dev, {"device_id": dev, "site": ns, "hours": 0.0,
                                             "windows": 0, "bytes": 0, "first": "",
                                             "last": "", "tiers": {}})
                    a["hours"] += d.get("hours", 0.0)
                    a["windows"] += d.get("windows", 0)
                    a["bytes"] += d.get("bytes", 0)
                    a["tiers"][tier] = a["tiers"].get(tier, 0) + d.get("windows", 0)
                    for k in ("first", "last"):
                        v = d.get(k) or ""
                        if v:
                            a[k] = min(a[k] or v, v) if k == "first" else max(a[k] or v, v)
            site_rows = sorted(agg.values(), key=lambda x: x["device_id"])

        try:
            live = await live_coverage(cfg)
        except Exception as e:  # noqa: BLE001
            log.warning("live coverage failed: %s", e)
            live = {"devices": {}}
        # Live (Redis) first, then the archive tiers freshest-first. Build the
        # archive list from what's ACTUALLY in the catalog (Hot/Cool/Cold/Archive —
        # Azure has a Cold tier between Cool and Archive, and the archiver stamps it)
        # plus any future tier name, so no tier is ever silently dropped.
        _AGE_ORDER = ["Hot", "Cool", "Cold", "Archive"]
        archive_tiers = ([t for t in _AGE_ORDER if t in cov]
                         + sorted(t for t in cov if t not in _AGE_ORDER))
        rows = []
        for tier in ["Live"] + archive_tiers:
            devs = live.get("devices", {}) if tier == "Live" else (cov.get(tier) or {})
            unit = "bursts buffered" if tier == "Live" else "hours"
            src = f"Redis (recent {cfg.live_scan} bursts)" if tier == "Live" else "catalog"
            kept = {}
            for dev, d in devs.items():
                ns = normalize_site(d.get("site"), dev, None)
                if _can_view_site(p, ns):
                    kept[dev] = {**d, "norm_site": ns}
            rows.append({"tier": tier, "unit": unit, "src": src,
                         "ndevices": len(kept),
                         "hours": sum(x["hours"] for x in kept.values()),
                         "bytes": sum(x.get("bytes", 0) for x in kept.values()),
                         "devices": dict(sorted(kept.items()))})
        return templates.TemplateResponse(
            request, "availability.html",
            {"cfg": cfg, "principal": p, "tiers": rows, "catalog_ok": catalog.configured,
             "mode": mode, "sites": sorted(sites), "sensors": options,
             "windowed": windowed, "n_all_sensors": len(allowed),
             "sel_site": sel_site, "sel_sensor": sel_sensor, "days": days,
             "end": end, "grid": grid, "heartbeat": heartbeat, "site_rows": site_rows,
             "detections_source": detections.source, "devices_source": devices.source},
        )

    async def _sensors_with_soh(p):
        """Sensor liveness rows joined with SoH, shared by the full Sensors page and
        the /sensors/rows partial it polls. Returns (rows, status counts).
        PRIMARY SoH source is the signed `/v1/soh` path (Redis sensors:soh,
        transport-neutral — the IoT-cutover replacement); IoT-Hub twins are a
        transition fallback for any device not yet on the signed path. Best-effort."""
        sensor_list = filter_by_site(await sensors.list_sensors(), p)
        try:
            soh_by_id = await sensors.read_soh()
        except Exception as e:  # pragma: no cover
            log.warning("sensors signed-SoH read failed: %s", e)
            soh_by_id = {}
        try:
            for d in await devices.list_devices():  # twin fallback (device not in sensors:soh)
                soh_by_id.setdefault(d["device_id"], d)
        except Exception as e:  # pragma: no cover
            log.warning("sensors twin-SoH fallback failed: %s", e)
        for s in sensor_list:
            d = soh_by_id.get(s["device_id"]) or {}
            s["battery_percent"] = d.get("battery_percent")
            s["battery_temp_c"] = d.get("battery_temp_c")
            s["charging"] = d.get("charging")
            s["cell_rssi_dbm"] = d.get("cell_rssi_dbm")
            s["wifi_rssi_dbm"] = d.get("wifi_rssi_dbm")
            s["network_type"] = d.get("network_type")
            s["app_version"] = d.get("app_version")
            s["device_type"] = d.get("device_type")
            # Recognizable model name for the Sensors table (raw SKU kept on hover):
            # "samsung SM-G950U1" -> "Samsung Galaxy S8"; unknown/gov pass through.
            s["device_model"] = _friendly_model(d.get("device_type"), with_model=False)
            s["lat"] = d.get("lat") if d.get("lat") is not None else s.get("lat")
            s["lon"] = d.get("lon") if d.get("lon") is not None else s.get("lon")
            s["altitude"] = d.get("altitude") if d.get("altitude") is not None else s.get("altitude")
            # Power state (⚡ charging / 🔌 plugged-idle / 🔌🔥 heat-cut / on-battery)
            # and the rest of the SoH detail the row template renders inline. These
            # are produced by read_soh() but were never propagated onto the row, so
            # the template fell back to the legacy `charging` bool (showing ⚡ for a
            # plugged-but-idle phone) and the thermal/health/crash detail stayed blank.
            s["power_state"] = d.get("power_state")
            s["battery_health"] = d.get("battery_health")
            s["battery_voltage_mv"] = d.get("battery_voltage_mv")
            s["free_disk_bytes"] = d.get("free_disk_bytes")
            s["cpu_usage_pct"] = d.get("cpu_usage_pct")
            s["cpu_temp_c"] = d.get("cpu_temp_c")
            s["gpu_temp_c"] = d.get("gpu_temp_c")
            s["thermal_state"] = d.get("thermal_state")
            s["thermal_zones"] = d.get("thermal_zones")
            s["soh_reported_ms"] = d.get("soh_reported_ms")
            s["last_crash"] = d.get("last_crash")
            s["capture_active"] = d.get("capture_active")
            s["capture_restarts"] = d.get("capture_restarts")
            s["capture_escalations"] = d.get("capture_escalations")
            s["capture_recycles"] = d.get("capture_recycles")
            s["audio_input"] = d.get("audio_input")
            s["delivery_latency_ms"] = d.get("delivery_latency_ms")
            s["delivery_latency_ewma_ms"] = d.get("delivery_latency_ewma_ms")
            s["monitor_type"] = d.get("monitor_type")
            s["enrollment_id"] = d.get("enrollment_id")
            s["loc_fix_age_s"] = d.get("loc_fix_age_s")
        # Monitor↔gov pairing: a Gauger health monitor and the gov agent on the
        # SAME phone are separate devices; correlate by co-location (pinned by
        # enrollment id) and cross-link both rows. Best-effort — never blocks the page.
        try:
            pins = await pairing.refresh(sensors._r, sensor_list)
            by_gov = {rec["gov_id"]: rec for rec in pins.values()}
            for s in sensor_list:
                pk = pairing.pin_key(s)                          # enrollment id, or device_id (Gauger has no ESID)
                if pk and pk in pins:
                    s["paired_with"] = pins[pk]["gov_id"]        # monitor row → its gov sensor
                rec = by_gov.get(s["device_id"])
                if rec:
                    s["paired_health"] = rec["gauger_id"]        # gov row → its health monitor
        except Exception as e:  # pragma: no cover
            log.warning("pairing annotate failed: %s", e)
        # Bench/Gauger precedence: a co-located Gauger is the only real hardware at a
        # gov sensor's site, so overlay its position/model/health onto the gov row —
        # keeping the gov's name, site, and audio liveness. Uses the same gov→Gauger
        # map as the SOH page (sensors:pairing + known-kit fallback); bench wins per
        # field only where it HAS a value, so a Gauger with no GPS fix doesn't blank
        # a gov sensor's pinned coordinates.
        try:
            gov2bench = await _gov_bench_pairing(sensors._r)
            for s in sensor_list:
                g = gov2bench.get(s["device_id"])
                if g and _overlay_bench_norm(s, soh_by_id.get(g)):
                    s["device_model"] = _friendly_model(s.get("device_type"), with_model=False)
                    s["bench_source"] = g
        except Exception as e:  # pragma: no cover
            log.warning("bench overlay failed: %s", e)
        # Site-Tracker metadata presence → the per-row "site" toggle. One cached
        # id-set query, not a per-sensor join (the card lazy-loads on click).
        meta_ids = await sensor_meta.ids()
        for s in sensor_list:
            s["has_meta"] = s["device_id"] in meta_ids
        # Health monitors (Gauger) report on a slow adaptive cadence — up to ~5 min
        # when the phone is cool — so the default stale/offline windows (3/10 min)
        # would flag a perfectly healthy idle monitor. Give monitorType=gauger a
        # longer window keyed off that cadence so it reads online between beats.
        now_ms = time.time() * 1000
        for s in sensor_list:
            if s.get("monitor_type") == "gauger" and s.get("last_soh_ms"):
                age = (now_ms - s["last_soh_ms"]) / 1000
                s["online"] = ("online" if age <= _MONITOR_STALE_S
                               else "stale" if age <= _MONITOR_OFFLINE_S else "offline")
        counts = {
            "online": sum(1 for s in sensor_list if s["online"] == "online"),
            "stale": sum(1 for s in sensor_list if s["online"] == "stale"),
            "offline": sum(1 for s in sensor_list if s["online"] == "offline"),
        }
        return sensor_list, counts

    @app.get("/sensors", response_class=HTMLResponse)
    async def sensors_page(request: Request):
        p = await require(request)
        sensor_list, counts = await _sensors_with_soh(p)
        sites = sorted({s.get("site") for s in sensor_list if s.get("site")} | set(_scope_sites(p)))
        # no_auto_refresh: this page updates its table in place via /sensors/rows
        # (JS poll), so it opts out of base.html's whole-page meta refresh.
        return templates.TemplateResponse(
            request,
            "sensors.html",
            {
                "sensors": sensor_list, "counts": counts, "total": len(sensor_list),
                "sites": sites,
                "cfg": cfg, "principal": p, "no_auto_refresh": True,
                "det_last_hour": (await detections.count_recent()) if _full_scope(p) else None,
                "detections_source": detections.source, "devices_source": devices.source,
            },
        )

    @app.get("/sensors/rows", response_class=HTMLResponse)
    async def sensors_rows(request: Request):
        """Table-body rows only — polled by the Sensors page to refresh in place
        without a full reload. Same data load and site-RBAC as /sensors."""
        p = await require(request)
        sensor_list, _counts = await _sensors_with_soh(p)
        return templates.TemplateResponse(request, "_sensor_rows.html", {"sensors": sensor_list})

    @app.get("/api/sensors", response_class=JSONResponse)
    async def sensors_api(request: Request):
        p = await require(request)
        return JSONResponse({"sensors": filter_by_site(await sensors.list_sensors(), p)})

    @app.get("/api/sensors/{device_id}/soh", response_class=JSONResponse)
    async def sensor_soh_history(request: Request, device_id: str, hours: float = 24):
        """Per-device SoH time series (Cosmos soh_history) for the Sensors chart.
        Site-RBAC: the device must be visible to the caller — same filter as the
        sensors list, so a viewer can't chart a site they can't see."""
        p = await require(request)
        visible = {s["device_id"] for s in filter_by_site(await sensors.list_sensors(), p)}
        if device_id not in visible:
            raise HTTPException(status_code=404, detail="unknown device")
        # History is retained indefinitely; allow any span (clamp only to a sane
        # 10-year ceiling). Long spans come back server-side downsampled.
        hours = max(1.0, min(hours, 24 * 365 * 10.0))
        points = await soh_history.history(device_id, hours=hours)
        return JSONResponse({
            "device_id": device_id, "hours": hours,
            "downsampled": bool(points and points[0].get("bucketed")),
            "points": points,
        })

    @app.get("/api/sensors/{device_id}/meta", response_class=JSONResponse)
    async def sensor_meta_get(request: Request, device_id: str):
        """Per-device Site-Tracker metadata (Cosmos sensor_meta) for the Sensors
        'site' dropdown. Same site-RBAC as the SoH endpoint. IMEIs are masked to
        the last 4 for non-admin viewers; full value for admins."""
        p = await require(request)
        visible = {s["device_id"] for s in filter_by_site(await sensors.list_sensors(), p)}
        if device_id not in visible:
            raise HTTPException(status_code=404, detail="unknown device")
        doc = await sensor_meta.get(device_id)
        if doc and not p.is_admin:
            for k in ("imei1", "imei2"):
                v = doc.get(k)
                if v:
                    doc[k] = "•••• " + str(v)[-4:]
        return JSONResponse({"device_id": device_id, "meta": doc})

    @app.get("/api/sensors/{device_id}/soh/latest", response_class=JSONResponse)
    async def sensor_soh_latest(request: Request, device_id: str):
        """Full latest SoH doc (schema-less, as reported) for the 'health' inspector
        panel — surfaces every field the device sends, including the rich monitor
        fields no row column maps. Same site-RBAC as the other per-device endpoints;
        IMEI masked to last-4 for non-admin viewers."""
        p = await require(request)
        visible = {s["device_id"] for s in filter_by_site(await sensors.list_sensors(), p)}
        if device_id not in visible:
            raise HTTPException(status_code=404, detail="unknown device")
        soh = await sensors.read_soh_raw(device_id)
        if soh and not p.is_admin and soh.get("imei"):
            soh["imei"] = "•••• " + str(soh["imei"])[-4:]
        return JSONResponse({"device_id": device_id, "soh": soh})

    async def _map_sensors(p):
        """Minimal per-sensor data for the live Map — Redis only (list_sensors +
        signed-SoH lat/lon), no Cosmos twin fallback, so it's cheap to poll live.
        Returns [{dev, site, lat, lon, status}]; lat/lon None when unknown."""
        rows = filter_by_site(await sensors.list_sensors(), p)
        try:
            soh = await sensors.read_soh()   # Redis sensors:soh — better lat/lon for phones
        except Exception as e:  # pragma: no cover
            log.warning("map SoH read failed: %s", e)
            soh = {}
        try:
            gov2bench = await _gov_bench_pairing(getattr(sensors, "_r", None))
        except Exception:  # noqa: BLE001
            gov2bench = {}
        out = []
        for s in rows:
            d = soh.get(s["device_id"]) or {}
            # A co-located Gauger's live GPS is authoritative for a gov sensor —
            # prefer it when it has a fix, else the gov's own SoH, else list_sensors.
            bd = soh.get(gov2bench.get(s["device_id"])) or {}
            lat = (bd.get("lat") if bd.get("lat") is not None
                   else (d.get("lat") if d.get("lat") is not None else s.get("lat")))
            lon = (bd.get("lon") if bd.get("lon") is not None
                   else (d.get("lon") if d.get("lon") is not None else s.get("lon")))
            out.append({
                "dev": s["device_id"], "site": s.get("site"),
                "lat": lat if isinstance(lat, (int, float)) else None,
                "lon": lon if isinstance(lon, (int, float)) else None,
                "status": s.get("online"),
                "ring": s.get("ring", "quad"),
                # last report (audio delivery, or SoH for edge) — for the map's hide-stale filter
                "last_ms": max(int(s.get("last_audio_ms") or 0), int(s.get("last_soh_ms") or 0)),
            })
        return out

    def _map_cfg():
        return {"tile_url": cfg.map_tile_url, "attribution": cfg.map_tile_attribution,
                "lat": cfg.map_default_lat, "lon": cfg.map_default_lon, "zoom": cfg.map_default_zoom}

    # ── Track simulation (admin-only test harness) ────────────────────────────

    @app.get("/test/track", response_class=HTMLResponse)
    async def test_track_page(request: Request):
        _dev_only()
        p = await _require_super(request)
        # Build sensor list per-site for the picker, with lat/lon for map init
        site_sensors: dict[str, list[dict]] = {}
        for s in await sensors.list_sensors():
            site = s.get("site") or "—"
            lat, lon = s.get("lat"), s.get("lon")
            site_sensors.setdefault(site, []).append({
                "device_id": s["device_id"],
                "lat": lat, "lon": lon,
                "ring": s.get("ring", "quad"),
            })
        # Compute centroid per site (for initial map focus)
        site_centers: dict[str, dict] = {}
        for site, ss in site_sensors.items():
            located = [s for s in ss if s["lat"] is not None and s["lon"] is not None]
            if located:
                site_centers[site] = {
                    "lat": sum(s["lat"] for s in located) / len(located),
                    "lon": sum(s["lon"] for s in located) / len(located),
                }
        return templates.TemplateResponse(request, "test_track.html", {
            "cfg": cfg, "principal": p, "no_auto_refresh": True,
            "map_cfg": _map_cfg(),
            "site_sensors": site_sensors,
            "site_centers": site_centers,
            "detections_source": detections.source,
            "devices_source": devices.source,
        })

    # Shahed preset (Jordan): ingress ~10 km north of the anchor, run south past
    # the turn point, bank southwest through the via sensor's detection radius,
    # then north to the fixed impact point (Joe's coordinates, 2026-07-11).
    # Corners are rounded by generate_route (~4 km bank turns). Anchors are
    # LIVE sensor positions at start time.
    SHAHED_JORDAN = {
        "site": "Jordan",
        "anchor": "EJ0E1",        # start = 10 km north of this sensor
        "turn": "EJ0E0",          # southern turn entry
        "via": "EJ0EF",           # smooth turn sweeps through this radius
        "impact": {"lat": 31.8308198, "lon": 36.7936680},
        "speed_mps": 50.0,        # Shahed-136 cruise ≈ 180 km/h
        "detect_radius_m": 10000.0,
        "ring": "owa",
    }
    # Shahed-238 (jet variant): same ingress point, STRAIGHT line to the same
    # impact — no turn. ~37 km at 165 m/s ≈ a 3.7-minute flight.
    SHAHED238_JORDAN = {
        "site": "Jordan",
        "anchor": "EJ0E1",
        "impact": {"lat": 31.8308198, "lon": 36.7936680},
        "speed_mps": 165.0,       # jet cruise ≈ 600 km/h
        "detect_radius_m": 10000.0,
        "ring": "owa",
    }
    # Ground vehicle on the ACTUAL roads between the same endpoints (Hwy 10 →
    # Azraq → south; geometry from OSRM, 47.3 km): the classifier-discrimination
    # counterpart to the 238's straight line. Fires the same two sensors
    # (EJ0E1, EJ0DE) but at road speed — 25 m/s ≈ 90 km/h, ~31 min drive.
    # ring stays "owa" (that's the SENSORS' hearing radius, not the target).
    CAR_JORDAN = {
        "site": "Jordan",
        # Start is ~2 km of ROAD before EJ0E1's 10 km radius (11.8 km out on
        # Hwy 10), so the pickup happens on camera ~80 s into the drive.
        "road": [
            [32.12318, 37.04862], [32.0958, 37.02399], [32.07905, 37.0108],
            [32.05803, 36.99436], [32.04166, 36.98316], [31.99955, 36.94539],
            [31.97341, 36.92091], [31.94986, 36.89679], [31.93797, 36.88085],
            [31.93484, 36.87397], [31.91976, 36.84881], [31.91182, 36.83542],
            [31.90541, 36.83507], [31.89447, 36.83548], [31.88693, 36.83559],
            [31.88196, 36.83181], [31.88043, 36.82869], [31.87866, 36.82585],
            [31.87608, 36.82551], [31.87381, 36.82555], [31.86921, 36.82335],
            [31.86054, 36.82118], [31.85165, 36.81908], [31.84174, 36.81675],
            [31.83738, 36.81371], [31.84083, 36.80639], [31.84597, 36.79687],
            [31.8408, 36.79165], [31.83142, 36.79643], [31.83168, 36.7936],
        ],
        "speed_mps": 25.0,        # highway ≈ 90 km/h
        "detect_radius_m": 10000.0,
        "ring": "owa",
        "turn_radius_m": 200.0,   # cars corner tightly
        "jitter_m": 8.0,          # lane-level wobble
    }

    @app.post("/api/test/track/start")
    async def test_track_start(request: Request):
        _dev_only()
        await _require_super(request)
        if track_sim._r is None:
            raise HTTPException(status_code=503, detail="Redis not connected")
        if track_sim.running:
            return JSONResponse({"ok": False, "reason": "already running"})
        body = await request.json()
        profile = body.get("profile", "quad")
        site = body.get("site", "Shaw")
        if profile in ("shahed", "shahed238", "car"):
            site = SHAHED_JORDAN["site"]
        # Fast replay for video capture: wall-clock accelerated, detection
        # timestamps stay on the synthetic timeline so fusion is identical.
        time_scale = max(1.0, min(float(body.get("time_scale", 1)), 120.0))
        # Real-time countdown before the drone moves (recording setup time).
        start_delay_s = max(0.0, min(float(body.get("start_delay_s", 0)), 60.0))
        # Sensor list for the requested site
        all_sensors = await sensors.list_sensors()
        site_sensors = [
            {"device_id": s["device_id"], "lat": s.get("lat"), "lon": s.get("lon")}
            for s in all_sensors if s.get("site") == site
                                 and s.get("lat") is not None
                                 and s.get("lon") is not None
        ]
        if not site_sensors:
            raise HTTPException(status_code=400, detail=f"no located sensors for site {site!r}")
        by_id = {s["device_id"]: s for s in site_sensors}

        if profile == "car":
            p = CAR_JORDAN
            waypoints = [{"lat": la, "lon": lo} for la, lo in p["road"]]
            track_sim.start_route(
                site=site, sensors=site_sensors, waypoints=waypoints,
                speed_mps=float(body.get("speed_mps", p["speed_mps"])),
                detect_radius_m=float(body.get("detect_radius_m", p["detect_radius_m"])),
                ring=p["ring"], time_scale=time_scale, start_delay_s=start_delay_s,
                turn_radius_m=p["turn_radius_m"], jitter_m=p["jitter_m"],
            )
            return JSONResponse({"ok": True, "profile": profile,
                                 "waypoints": len(waypoints), "sensors": len(site_sensors)})

        if profile in ("shahed", "shahed238"):
            p = SHAHED_JORDAN if profile == "shahed" else SHAHED238_JORDAN
            anchor = by_id.get(p["anchor"])
            if anchor is None:
                raise HTTPException(status_code=400,
                    detail="shahed preset anchors missing from live sensor list")
            start = {"lat": anchor["lat"] + 10_000 / 111_000.0, "lon": anchor["lon"]}
            waypoints = [start]
            if p.get("turn"):
                turn = by_id.get(p["turn"])
                if turn is None:
                    raise HTTPException(status_code=400,
                        detail="shahed preset anchors missing from live sensor list")
                waypoints.append({"lat": turn["lat"], "lon": turn["lon"]})
            via = by_id.get(p.get("via") or "")
            if via is not None:
                waypoints.append({"lat": via["lat"], "lon": via["lon"]})
            waypoints.append(dict(p["impact"]))
            track_sim.start_route(
                site=site, sensors=site_sensors, waypoints=waypoints,
                speed_mps=float(body.get("speed_mps", p["speed_mps"])),
                detect_radius_m=float(body.get("detect_radius_m", p["detect_radius_m"])),
                ring=p["ring"], time_scale=time_scale,
                start_delay_s=start_delay_s,
            )
            return JSONResponse({"ok": True, "profile": profile,
                                 "waypoints": waypoints, "sensors": len(site_sensors)})

        radius_m = float(body.get("radius_m", 1500))
        speed_mps = float(body.get("speed_mps", 10))
        n_laps = float(body.get("n_laps", 2))
        detect_radius_m = float(body.get("detect_radius_m", 300))
        # Centroid as sim center
        center_lat = sum(s["lat"] for s in site_sensors) / len(site_sensors)
        center_lon = sum(s["lon"] for s in site_sensors) / len(site_sensors)
        track_sim.start_orbit(
            site=site, sensors=site_sensors,
            center_lat=center_lat, center_lon=center_lon,
            radius_m=radius_m, speed_mps=speed_mps,
            n_laps=n_laps, detect_radius_m=detect_radius_m,
            time_scale=time_scale, start_delay_s=start_delay_s,
        )
        return JSONResponse({"ok": True, "profile": profile,
                             "center": {"lat": center_lat, "lon": center_lon},
                             "sensors": len(site_sensors)})

    @app.post("/api/test/track/clear")
    async def test_track_clear(request: Request):
        """Forget the last finished run (state + path) so the sim page loads
        clean — e.g. before recording a fresh take."""
        _dev_only()
        await _require_super(request)
        if track_sim.running:
            return JSONResponse({"ok": False, "reason": "sim is running"})
        if track_sim._r is not None:
            await track_sim._r.delete("test:track:state", "test:track:path")
        return JSONResponse({"ok": True})

    @app.post("/api/test/track/stop")
    async def test_track_stop(request: Request):
        _dev_only()
        await _require_super(request)
        track_sim.stop()
        return JSONResponse({"ok": True})

    @app.get("/api/test/track/state")
    async def test_track_state(request: Request):
        _dev_only()
        await _require_super(request)
        if track_sim._r is None:
            return JSONResponse({"status": "idle", "running": False})
        state_raw = await track_sim._r.get("test:track:state")
        path_raw  = await track_sim._r.get("test:track:path")
        state = json.loads(state_raw) if state_raw else {"status": "idle"}
        state["running"] = track_sim.running
        state["path"] = json.loads(path_raw) if path_raw else []
        return JSONResponse(state)

    @app.get("/tracking", response_class=HTMLResponse)
    async def tracking_page(request: Request):
        p = await require(request)
        smap = await _map_sensors(p)
        sites = sorted({s["site"] for s in smap if s.get("site")} | set(_scope_sites(p)))
        return templates.TemplateResponse(request, "tracking.html", {
            "cfg": cfg, "principal": p, "no_auto_refresh": True,
            "map_cfg": _map_cfg(), "sites": sites, "sensors": smap,
            "poll_ms": max(1000, int(cfg.map_poll_seconds) * 1000),
            "detections_source": detections.source, "devices_source": devices.source,
        })

    @app.get("/map", response_class=HTMLResponse)
    async def map_page(request: Request):
        p = await require(request)
        smap = await _map_sensors(p)
        sites = sorted({s["site"] for s in smap if s.get("site")} | set(_scope_sites(p)))
        # no_auto_refresh: the map manages its own live state via /api/map/state.
        return templates.TemplateResponse(request, "map.html", {
            "cfg": cfg, "principal": p, "no_auto_refresh": True,
            "map_cfg": _map_cfg(), "sites": sites, "sensors": smap,
            "poll_ms": max(1000, int(cfg.map_poll_seconds) * 1000),
            "detections_source": detections.source, "devices_source": devices.source,
        })

    @app.get("/api/map/state", response_class=JSONResponse)
    async def map_state(request: Request, since: float = 0):
        """Live map poll: current sensor status + detections newer than `since`
        (server ms; pass back the returned `now`). First call (since<=0) returns
        the last 60 s of detections so an in-progress alert shows on load."""
        p = await require(request)
        now_ms = int(time.time() * 1000)
        smap = await _map_sensors(p)
        floor = since if since > 0 else (now_ms - 60_000)
        lookback_s = 60 if since <= 0 else int(max(5, min(300, (now_ms - since) / 1000 + 5)))
        try:
            dets_all = filter_by_site(await detections.recent(lookback_s, limit=_rlimit(p), orgs=_query_orgs(p)), p)
        except Exception as e:  # pragma: no cover
            log.warning("map detections read failed: %s", e)
            dets_all = []
        dets = []
        for x in dets_all:
            t = x.get("confirmed_ms") or x.get("captured_ms") or 0
            if not t or t <= floor:
                continue
            lat, lon = x.get("lat"), x.get("lon")
            dets.append({
                "dev": x.get("device_id"), "site": x.get("site"),
                "lat": lat if isinstance(lat, (int, float)) else None,
                "lon": lon if isinstance(lon, (int, float)) else None, "t": t,
                # Which detector confirmed it — the map draws Phantom and Navi
                # differently so a quad confirmation and an OWA direct-publish are
                # not the same red circle.
                "v": detection_family(x.get("validator"), x.get("model_name")),
                "vl": _validator_label(x.get("validator")),
            })
        # Fused tracks from the tracker service (Bloodhound) — GeoJSON features,
        # same site-RBAC as everything else on the map.
        tracks = [
            f for f in await sensors.read_tracks()
            if _can_view_site(p, normalize_site(
                (f.get("properties") or {}).get("site"), None, None))
        ]
        return JSONResponse({"now": now_ms, "sensors": smap, "detections": dets,
                             "tracks": tracks})

    @app.post("/api/tracks/clear")
    async def tracks_clear(request: Request):
        """Admin reset between test runs: wipe live + history track keys and
        signal the tracker (tracks:reset) to drop its in-memory fusion window,
        so old detections can't re-publish the track."""
        _dev_only()
        p = await require(request, admin=True)
        if sensors._r is None:
            raise HTTPException(status_code=503, detail="Redis not connected")
        await sensors._r.delete("tracks:live", "tracks:history", "tracks:history:index")
        await sensors._r.set("tracks:reset", int(time.time() * 1000), ex=3600)
        log.info("user=%s cleared tracks (live+history+window reset)", p.email)
        await auth.audit.record(actor=p.email, action="tracks_clear", ip=client_ip(request))
        return JSONResponse({"ok": True})

    @app.get("/api/tracks/history", response_class=JSONResponse)
    async def tracks_history(request: Request, hours: float = 48):
        """Recent confirmed tracks (live + already-ended), newest first — the
        Tracking page's list. Same site-RBAC as the live map tracks."""
        p = await require(request)
        hours = max(0.5, min(hours, 96.0))
        feats = [
            f for f in await sensors.read_track_history(hours)
            if _can_view_site(p, normalize_site(
                (f.get("properties") or {}).get("site"), None, None))
        ]
        return JSONResponse({"tracks": feats})

    # ── SOH — generic per-site sensor health (R&D card layout, any site) ────────
    @app.get("/soh", response_class=HTMLResponse)
    async def soh_page(request: Request):
        """SOH — whatever SoH each site's sensors report, in the R&D card layout but
        driven by a Site selector (any site). Ambient is pulled only once a site is
        chosen."""
        p = await require(request)
        return templates.TemplateResponse(request, "soh.html", {
            "cfg": cfg, "principal": p, "no_auto_refresh": True, "poll_ms": 20000})

    @app.get("/api/soh/sites", response_class=JSONResponse)
    async def soh_sites_api(request: Request):
        p = await require(request)
        # Bench (Gauger) monitors are a backdoor SoH source shown under their paired
        # gov audio sensor — not a site of their own, so drop them from the picker.
        sites = sorted({s["site"] for s in filter_by_site(await sensors.list_sensors(), p)
                        if s.get("site") and not _is_bench(s.get("device_id"))}
                       | set(_scope_sites(p)),
                       key=lambda x: (int(x) if str(x).isdigit() else 9999, str(x)))
        return JSONResponse({"sites": sites})

    @app.get("/api/soh/status", response_class=JSONResponse)
    async def soh_status_api(request: Request, site: str = "", sensor: str = ""):
        """Latest SoH per sensor, plus live 2 m air temp. `site` is OPTIONAL (no
        site => all sensors); `sensor` narrows to one device. The sensor dropdown is
        populated from `site_members` (the site's full set) so it survives a
        one-device filter."""
        p = await require(request)
        allsen = filter_by_site(await sensors.list_sensors(), p)
        sites = sorted({s["site"] for s in allsen if s.get("site")} | set(_scope_sites(p)),
                       key=lambda x: (int(x) if str(x).isdigit() else 9999, str(x)))
        now = time.time()
        devices, air_val, air_live, air_at = [], None, False, 0
        # Simulated feeders (origin="sim") carry no real SoH — keep them off /soh.
        # Site optional: empty => every sensor; a site limits the set. `sensor` then
        # narrows to one device (its dropdown is filled from site_members below).
        site_members = [s for s in allsen
                        if s.get("origin") != "sim"
                        and not _is_bench(s.get("device_id"))   # bench = backdoor, shown under its gov sensor
                        and (not site or str(s.get("site")) == str(site))]
        members = [s for s in site_members if not sensor or s.get("device_id") == sensor]
        if members:
            r = getattr(sensors, "_r", None)
            try:
                audio = await r.hgetall("sensors:audio") if r is not None else {}
            except Exception:  # noqa: BLE001
                audio = {}
            gov2bench = await _gov_bench_pairing(r)
            parsed, coords = [], set()
            for s in members:
                d = (await sensors.read_soh_raw(s["device_id"])) or {}
                _bench = gov2bench.get(s["device_id"])   # overlay the co-located bench's rich SoH
                _bench_soh = ((await sensors.read_soh_raw(_bench)) or {}) if _bench else {}
                if _bench:
                    d = _merge_bench_soh(d, _bench_soh)
                lat, lon = d.get("latitude"), d.get("longitude")
                wll = None
                if (isinstance(lat, (int, float)) and isinstance(lon, (int, float))
                        and not (lat == 0 and lon == 0)):
                    wll = (round(lat, 2), round(lon, 2)); coords.add(wll)
                parsed.append((s, d, wll, _bench, _bench_soh))
            temps, air_live, air_at = await _rd_airwx(r, coords, now) if coords else ({}, False, 0)
            livevals = []
            for s, d, wll, _bench, _bench_soh in parsed:
                dev = s["device_id"]
                ck = f"{wll[0]},{wll[1]}" if wll else None
                air = round(temps[ck], 1) if (ck and ck in temps) else None
                if air is not None:
                    livevals.append(air)
                bt = d.get("batteryTemperatureDeciC")
                bt = round(bt / 10.0, 1) if isinstance(bt, (int, float)) else None
                hr = d.get("thermalHeadroom")
                cur = d.get("batteryCurrentNowUa")
                rep = d.get("sohReportedAtMs")
                scr = d.get("screenOn")
                net = (d.get("networkType") or "").lower() or None
                rssi = d.get("wifiRssiDbm") if net == "wifi" else d.get("cellularRssiDbm")
                # Delivery age drives the verdict, capture age rides along — one
                # shared rule with the Sensors page, see `sensors.audio_ages`.
                aud_age, cap_age = audio_ages(audio.get(dev), now)
                # `location` can arrive as a stringified object (some phones send its
                # Kotlin toString() "{lat=…, lon=…}" instead of JSON) — guard so a
                # non-dict value never 500s the whole /api/soh/status request.
                _loc = d.get("location")
                _loc = _loc if isinstance(_loc, dict) else {}
                # A structured location:{ts,accM} object (Bonded phones) drives the 📍
                # fix line. Gov feeds and Gaugers report bare latitude/longitude with
                # no object, so synthesize the fix from the report time + gpsAccuracyM
                # — a real position shows as a dated fix instead of "no GPS fix".
                _loc_ms = _loc.get("ts")
                _loc_acc = _loc.get("accM")
                if (_loc_ms is None and isinstance(d.get("latitude"), (int, float))
                        and isinstance(d.get("longitude"), (int, float))
                        and not (d.get("latitude") == 0 and d.get("longitude") == 0)):
                    _loc_ms = d.get("_loc_fix_ms") or rep      # Gauger fix time, else own report
                    if _loc_acc is None:
                        _loc_acc = d.get("gpsAccuracyM")
                # Force GPS: the device's own app can locate (Bonded Gen 3.51+ /
                # Stillhouse SH 1.11+), or a co-located Gauger (GG 1.17+) can force a
                # fix on the gov sensor's behalf — the command then targets the Gauger.
                can_locate = _supports_locate(d.get("appVersion"))
                locate_target = dev
                if not can_locate and _bench and _supports_locate(_bench_soh.get("appVersion")):
                    can_locate, locate_target = True, _bench
                # On-device GANON edge config (Bonded 4.1 edge/both only). These keys
                # are present in SoH ONLY when the detector is built, so raw-only
                # phones contribute nothing and the tooltip's GANON section stays
                # hidden. Passed through verbatim for the hover tooltip so an admin
                # can verify each edge phone's running config + that a ganon_push
                # landed (ganonConfigVersion + ganonConfigSource == "pushed").
                _g = {k: d.get(k) for k in _GANON_KEYS if d.get(k) is not None}
                # Which telemetry dialect this sensor speaks, and the card's fixed
                # slots filled from it. One layout, class-appropriate sources —
                # see `soh_slots`.
                kind = device_kind(d)
                slots = soh_slots(d, kind)
                devices.append({
                    "id": dev, "site": s.get("site"), "origin": s.get("origin") or "",
                    "kind": kind, **slots, "imu": imu_block(d),
                    "bt": bt, "amb": air,
                    "dt": round(bt - air, 1) if (bt is not None and air is not None) else None,
                    "cpu": d.get("cpuTempC"), "gpu": d.get("gpuTempC"),
                    "scr": 1 if scr else (0 if scr is not None else None),
                    "hr": hr, "bh": d.get("batteryHealth"),
                    "cur": round(cur / 1000) if isinstance(cur, (int, float)) else None,
                    "pct": d.get("batteryPercent"),
                    # Severity from whatever this class measures: a Pi actively
                    # throttling is the same operational fact as a phone at
                    # headroom 1.0, so it must not read as nominal.
                    "state": max(
                        _rd_thermal_state(d.get("thermalState"),
                                          slots.get("stress") if kind == "pi" else hr,
                                          slots.get("temp") if kind == "pi" else bt),
                        slots.get("state_floor", 0)),
                    "net": net, "rssi": rssi if isinstance(rssi, (int, float)) else None,
                    "age": int(now - int(rep) / 1000) if rep else None,
                    # Same offline threshold as the Sensors page (STALE_OFFLINE_SECONDS)
                    # rather than a second hardcoded constant that can drift from it.
                    "aud": ((1 if aud_age < cfg.stale_offline_seconds else 0)
                            if aud_age is not None else None),
                    "aud_age": aud_age,
                    "cap_age": cap_age,
                    # Approved in the admin but no SoH heartbeat yet — show as
                    # "provisioned" instead of a dead/offline sensor.
                    "awaiting": bool(s.get("awaiting_soh")),
                    # Show Force GPS where the device — or its co-located Gauger
                    # (GG 1.17+) — can action the locate command. locate_target is
                    # the device the command is sent to (the Gauger for gov feeds).
                    "can_locate": can_locate,
                    "locate_target": locate_target,
                    # Capture-mode switch (Data/Edge/Both) — Bonded Gen 3.52+ only.
                    # capture_mode is what the phone reports; the device_config desired
                    # value is filled in below when the phone hasn't reported one yet.
                    "capture_mode": d.get("capture_mode"),
                    "can_mode": (s.get("origin") == "device") and _supports_capture_mode(d.get("appVersion")),
                    # On-device detector backend. Stillhouse edge units report
                    # "ganon"/"specter-native"; Bonded phones report none, so the SOH
                    # badge derives a Bonded 4.x phone's backend from capture_mode
                    # (Edge/Both = on-device, Data = cloud cascade). `edge` flags a
                    # Stillhouse unit; `gen4` flags a Bonded 4.x phone (runs on-device).
                    "detector": d.get("detectorBackend"),
                    "edge": bool(s.get("edge")),
                    "gen4": _is_bonded4(d.get("appVersion")),
                    "ganon": _g or None,
                    # Last GPS fix time + accuracy (from the location object the phone
                    # reports). loc_ms is the fix timestamp, distinct from the SoH
                    # time — a held GPS fix can be older than the heartbeat.
                    "loc_ms": _loc_ms,
                    "loc_acc": _loc_acc,
                    # Extra device metadata for the SOH card's hover tooltip (model,
                    # software, OS, identity, …) — surfaced on demand, kept off the
                    # card face. Best-effort; only known fields render in the tooltip.
                    "info": {
                        "model": _friendly_model(d.get("deviceType")),
                        # Software: the paired Gauger's build when present (a gov feed
                        # has none) — display only; the capability logic still keys off
                        # the device's own appVersion, not this.
                        "sw": _bench_soh.get("appVersion") or d.get("appVersion"),
                        "vc": d.get("appVersionCode"),
                        "os": d.get("osRelease"),
                        "sdk": d.get("sdkInt"),
                        "patch": d.get("securityPatch"),
                        "knox": d.get("knoxVersion"),
                        "mic": d.get("audioInput"),
                        "data_gen": d.get("cellDataGen"),
                        "ram_total": d.get("ramTotalBytes"),
                        "ram_avail": d.get("ramAvailBytes"),
                        "uptime_ms": d.get("bootUptimeMs"),
                        "enroll": d.get("enrollmentId"),
                        "kiosk": d.get("kioskEnabled"),
                        "doze": d.get("dozeExempt"),
                    },
                })
            devices.sort(key=lambda x: str(x["id"]))
            # For mode-capable devices that haven't reported a capture_mode via SoH
            # yet (until gen4 ships, that's all of them), fall back to the desired
            # value set in device_config so the switch reflects what an admin picked.
            for dv in devices:
                if dv.get("can_mode") and dv.get("capture_mode") is None:
                    dv["capture_mode"] = await device_config.get_capture_mode(dv["id"])
            air_val = round(sum(livevals) / len(livevals), 1) if livevals else None
        return JSONResponse({
            "now": now, "site": site, "sensor": sensor, "sites": sites,
            # Full sensor list for the site (independent of the one-device filter)
            # so the sensor dropdown stays complete when a single sensor is picked.
            "sensors": sorted(m["device_id"] for m in site_members),
            "air": air_val, "air_live": bool(air_live), "air_at": air_at, "devices": devices,
        })

    @app.get("/api/soh/history", response_class=JSONResponse)
    async def soh_history_api(request: Request, site: str = "", sensor: str = "", hours: float = 1.0):
        """Backfill for the SOH chart: per sensor, battery temp + thermal state over
        the last `hours` (Cosmos soh_history), server-decimated to ~400 points/device
        so a wide window stays fast. `sensor` scopes to one device (fast path); else
        `site` scopes to a site. All-sites history is intentionally skipped (too
        heavy — the live poll covers it, and a detailed page will serve raw points)."""
        p = await require(request)
        hours = max(0.25, min(336.0, hours))   # up to 14 days (soh_history bucketed for wide windows)
        out = []
        air_by_hour: dict = {}   # at_ms -> [ambient_c,...] across the site's sensors
        allsen = [s for s in filter_by_site(await sensors.list_sensors(), p)
                  if not _is_bench(s.get("device_id"))]   # bench shown under its gov sensor
        if sensor:
            members = [s for s in allsen if s.get("device_id") == sensor]
        elif site:
            members = [s for s in allsen if str(s.get("site")) == str(site)]
        else:
            members = []
        if members:
            gov2bench = await _gov_bench_pairing(getattr(sensors, "_r", None))
            for s in members:
                dev = s["device_id"]
                # Stored hourly ambient for this sensor — reused for the per-point Δ
                # join AND aggregated into the site-level air line below.
                amb_pts = []
                if ambient_history.configured:
                    try:
                        amb_pts = await ambient_history.history(dev, hours=hours)
                    except Exception:  # noqa: BLE001
                        amb_pts = []
                for _a in amb_pts:
                    air_by_hour.setdefault(_a["at_ms"], []).append(_a["ambient_c"])
                try:
                    pts = await soh_history.history(dev, hours=hours)
                except Exception:  # noqa: BLE001
                    pts = []
                series = []
                for pt in pts:
                    t = pt.get("at_ms")
                    if t is None:
                        continue
                    hd = pt.get("thermal_headroom")
                    bt = pt.get("battery_temp_c")
                    st = pt.get("thermal_state")
                    if st is None and hd is not None:
                        st = _rd_state(hd, bt)
                    series.append({"t": int(t / 1000), "bt": bt, "st": st,
                                   "cpu": pt.get("cpu_temp_c"), "hr": hd,
                                   "cur": pt.get("battery_current_ma"),
                                   "pct": pt.get("battery_percent")})
                if series:
                    dec = _decimate_soh(series)
                    # Overlay the paired Bench monitor's rich metrics (cpu/hr/cur/st)
                    # — the gov feed doesn't report them; bench is the backdoor source.
                    _bench = gov2bench.get(dev)
                    if _bench:
                        try:
                            bser = [{"t": int(b["at_ms"] / 1000), "cpu": b.get("cpu_temp_c"),
                                     "hr": b.get("thermal_headroom"),
                                     "cur": b.get("battery_current_ma"),
                                     "st": (b.get("thermal_state") if b.get("thermal_state") is not None
                                            else (_rd_state(b.get("thermal_headroom"), b.get("battery_temp_c"))
                                                  if b.get("thermal_headroom") is not None else None))}
                                    for b in await soh_history.history(_bench, hours=hours)
                                    if b.get("at_ms") is not None]
                            _overlay_bench_series(dec, _decimate_soh(bser))
                        except Exception:  # noqa: BLE001
                            pass
                    # Join stored hourly ambient onto each point so Δ-above-ambient
                    # plots across the window (the live poll only carries current air).
                    _attach_ambient(dec, amb_pts)
                    out.append({"id": dev, "pts": dec})
        # Site air line = hourly mean ambient across the site's sensors, so the
        # graph's "site air" dashed line spans the window instead of only the live
        # in-session buffer. Grows one point/hour as the ambient-filler Job runs.
        air = [{"t": int(ms / 1000), "v": round(sum(v) / len(v), 1)}
               for ms, v in sorted(air_by_hour.items())]
        return JSONResponse({"hours": hours, "site": site, "sensor": sensor,
                             "devices": out, "air": air})

    @app.post("/api/soh/locate/{device_id}", response_class=JSONResponse)
    async def soh_locate(request: Request, device_id: str):
        """Admin-only: queue the `locate` command on a device — it forces a fresh
        high-accuracy GPS fix and reports it immediately (Bonded Gen 3.51+ /
        Stillhouse SH 1.11+). Delivered via the signed device_config.command."""
        p = await require(request, admin=True)
        cmd_id = await device_config.set_command(device_id, "locate", by=p.email)
        await auth.audit.record(actor=p.email, action="locate", target=device_id,
                                ip=client_ip(request))
        if cmd_id is None:
            return JSONResponse({"ok": False, "error": "device_config unavailable"}, status_code=503)
        log.info("locate command queued for %s by %s (id=%s)", device_id, p.email, cmd_id)
        return JSONResponse({"ok": True, "device_id": device_id, "command_id": cmd_id})

    @app.post("/api/soh/mode/{device_id}", response_class=JSONResponse)
    async def soh_mode(request: Request, device_id: str, mode: str = ""):
        """Admin-only: set a Bonded phone's capture_mode — `raw` (Data / stream raw
        audio), `edge` (on-device detection), or `both`. Writes it to device_config
        + bumps config_version; the phone reads it via signed /v1/device-config, the
        same channel as capture_enabled. NOTE: only the unified (Gen 4.x) build acts
        on it — inert on the current Gen 3.x fleet (Edge needs the unified build)."""
        p = await require(request, admin=True)
        mode = (mode or "").strip().lower()
        if mode not in ("raw", "edge", "both"):
            return JSONResponse({"ok": False, "error": "mode must be raw|edge|both"}, status_code=400)
        ver = await device_config.set_capture_mode(device_id, mode, by=p.email)
        await auth.audit.record(actor=p.email, action="capture_mode:" + mode, target=device_id,
                                ip=client_ip(request))
        if ver is None:
            return JSONResponse({"ok": False, "error": "device_config unavailable"}, status_code=503)
        log.info("capture_mode=%s set for %s by %s (config v%s)", mode, device_id, p.email, ver)
        return JSONResponse({"ok": True, "device_id": device_id, "mode": mode, "config_version": ver})

    # ── Edge Config — per-phone GANON config for Bonded 4.x edge phones ───────
    # Shows each Bonded 4.x phone's running GANON config and lets an admin push a
    # config-only update (writes device_config.ganon — the same mechanism as
    # scripts/ganon_push.py). Uploading a NEW template bank (.npz) stays on the CLI.
    @app.get("/edge-config", response_class=HTMLResponse)
    async def edge_config_page(request: Request):
        p = await require(request, admin=True)
        files = _ganon_pkg_files(cfg)
        return templates.TemplateResponse(request, "edge_config.html", {
            "cfg": cfg, "principal": p, "no_auto_refresh": True,
            "config_files": files["configs"], "template_files": files["templates"],
        })

    @app.get("/api/edge/config", response_class=JSONResponse)
    async def edge_config_api(request: Request):
        """Every Bonded 4.x phone with its running GANON config (from SoH) + the
        desired config pushed via device_config, and whether the push has landed."""
        p = await require(request, admin=True)
        allsen = filter_by_site(await sensors.list_sensors(), p)
        phones = []
        for s in allsen:
            if s.get("origin") != "device" or _is_bench(s.get("device_id")):
                continue
            d = (await sensors.read_soh_raw(s["device_id"])) or {}
            if not _is_bonded4(d.get("appVersion")):
                continue
            running = _ganon_running(d)
            desired = await device_config.get_ganon(s["device_id"])
            rv = (running or {}).get("config_version")
            dv = (desired or {}).get("config_version")
            pending = bool(desired and (rv is None or (dv is not None and int(dv) > int(rv))))
            phones.append({
                "id": s["device_id"], "site": s.get("site"),
                "app_version": d.get("appVersion"),
                "capture_mode": d.get("captureMode") or d.get("capture_mode"),
                "running": running, "desired": desired, "pending": pending,
            })
        phones.sort(key=lambda x: str(x["id"]))
        return JSONResponse({"phones": phones})

    @app.post("/api/edge/ganon/{device_id}", response_class=JSONResponse)
    async def edge_ganon_push(request: Request, device_id: str,
                              detection_config: str = "", template_bank: str = ""):
        """Admin-only config-only GANON push (the CONFIG-ONLY shape of ganon_push):
        set device_config.ganon.detection_config (+ optional already-baked
        template_bank) and auto-bump the ganon config_version. The phone's
        ConfigPoller applies it on its next poll (~2 min) and the edge detector
        reloads (baked-in fallback on failure)."""
        p = await require(request, admin=True)
        detection_config = (detection_config or "").strip()
        template_bank = (template_bank or "").strip()
        if not detection_config:
            return JSONResponse({"ok": False, "error": "detection_config required"}, status_code=400)
        gver = await device_config.set_ganon_config(
            device_id, detection_config, template_bank, by=p.email)
        await auth.audit.record(actor=p.email, action="ganon_push", target=device_id,
                                detail=f"det={detection_config} tpl={template_bank or '-'} v={gver}",
                                ip=client_ip(request))
        if gver is None:
            return JSONResponse({"ok": False, "error": "device_config unavailable"}, status_code=503)
        log.info("ganon config-only push for %s by %s (det=%s tpl=%s v=%s)",
                 device_id, p.email, detection_config, template_bank or "-", gver)
        return JSONResponse({"ok": True, "device_id": device_id, "config_version": gver,
                             "detection_config": detection_config, "template_bank": template_bank or None})

    @app.get("/pipeline", response_class=HTMLResponse)
    async def pipeline_page(request: Request):
        p = await require(request)
        if not _can_pipeline(p):
            raise HTTPException(status_code=403,
                                detail="Pipeline Status requires an admin with the Azure org")
        backlogs = await pipeline.backlogs()
        servers = await pipeline.servers()
        reports = await pipeline.reports(3)
        gov = await pipeline.gov_feed()
        finalizer = await pipeline.finalizer_feed()
        redis = await pipeline.redis_health()
        latest = reports[0] if reports else None
        return templates.TemplateResponse(request, "pipeline.html", {
            "cfg": cfg, "principal": p,
            "backlogs": backlogs, "servers": servers, "reports": reports, "latest": latest,
            "gov": gov, "finalizer": finalizer, "redis": redis,
            "live_rec": pipeline.live_rec(backlogs),
            "cost": cost_estimate(servers, await pipeline.sensor_count()),
            "quad": await pipeline.quad_detector(),
        })

    @app.post("/api/pipeline/report")
    async def pipeline_report_ingest(request: Request):
        # Token-auth (not a browser session): the operator's 30-min cron POSTs the
        # report here. Distinct from the session-cookie pages.
        token = request.headers.get("x-report-token")
        if not cfg.report_token or token != cfg.report_token:
            raise HTTPException(status_code=401, detail="bad report token")
        await pipeline.add_report(await request.json())
        return JSONResponse({"ok": True})

    @app.get("/registered", response_class=HTMLResponse)
    async def registered_page(request: Request):
        p = await require(request)
        device_list = filter_by_site(await devices.list_devices(), p)
        return templates.TemplateResponse(
            request,
            "registered.html",
            {
                "devices": device_list, "states": STATES,
                "needs_confirm": NEEDS_CONFIRM, "can_command": devices.can_command,
                "cfg": cfg, "principal": p,
                "det_last_hour": (await detections.count_recent()) if _full_scope(p) else None,
                "detections_source": detections.source, "devices_source": devices.source,
            },
        )

    @app.post("/devices/{device_id}/state")
    async def set_state(request: Request, device_id: str, state: str = Form(...)):
        p = await require(request)
        if state not in STATES:
            raise HTTPException(status_code=400, detail=f"invalid state {state}")
        # Site-scope the command: caller must be able to see the device's site.
        if not _full_scope(p):
            dev = next((d for d in await devices.list_devices() if d["device_id"] == device_id), None)
            if dev is None or not _can_view_site(p, dev.get("site")):
                raise HTTPException(status_code=403, detail="device not in your sites/org")
        log.info("user=%s set_state device=%s state=%s", p.email, device_id, state)
        await auth.audit.record(actor=p.email, action="device_state", target=device_id,
                                detail=state, ip=client_ip(request))
        if state == "wipe_requested":
            # Signed-config command (phones are IoT-free post-cutover) + IoT C2D
            # for any device still on IoT.
            try:
                await device_config.set_command(device_id, "wipe", by=p.email)
            except Exception as e:  # pragma: no cover
                log.warning("device_config set_command(wipe) failed: %s", e)
            await devices.send_command(device_id, "wipe")
        else:
            # Write the transport-neutral config (phone reads via signed
            # /v1/device-config) AND the IoT path during the cutover transition.
            try:
                await device_config.set_capture(device_id, state == "active", by=p.email)
            except Exception as e:  # pragma: no cover
                log.warning("device_config set_capture failed: %s", e)
            await devices.set_state(device_id, state)
        return RedirectResponse("/registered", status_code=303)

    # ── Authorization (RBAC/ABAC) — test page + policy API ───────────────────
    # A read-only scaffold over admin/authz.py. Nothing here changes enforcement;
    # it makes the current model (role + allowed_sites + source) explicit and lets
    # us prototype decisions before moving call sites onto authz.authorize().
    @app.get("/authz/test", response_class=HTMLResponse)
    async def authz_test_page(request: Request):
        p = await require(request, admin=True)
        sample_sites = sorted(KNOWN_SITES)[:6]
        matrix = []
        for a in authz.ACTIONS:
            matrix.append({
                "action": a,
                "role_grants": a in authz.ROLE_PERMS.get(p.role, set()),
                "nosite": authz.authorize(p, a).to_dict(),
                "cells": [{**authz.authorize(p, a, site=s).to_dict(), "site": s}
                          for s in sample_sites],
            })
        return templates.TemplateResponse(request, "authz_test.html", {
            "cfg": cfg, "principal": p, "no_auto_refresh": True,
            "actions": authz.ACTIONS, "role_perms": authz.ROLE_PERMS,
            "roles": sorted(authz.ROLE_PERMS), "sample_sites": sample_sites,
            "matrix": matrix, "perms": authz.effective_permissions(p),
            "known_sites": sorted(KNOWN_SITES),
        })

    @app.get("/api/authz/whoami", response_class=JSONResponse)
    async def authz_whoami(request: Request):
        """The caller's authenticated identity + role-granted permissions."""
        p = await require(request)
        return JSONResponse({
            "email": p.email, "role": p.role, "source": p.source,
            "is_admin": p.is_admin, "sees_all": p.sees_all,
            "allowed_sites": p.allowed_sites, "sites_label": p.sites_label,
            "permissions": authz.effective_permissions(p),
        })

    @app.get("/api/authz/check", response_class=JSONResponse)
    async def authz_check(request: Request, action: str, site: str = ""):
        """Decision for the CURRENT principal on (action, site)."""
        p = await require(request)
        d = authz.authorize(p, action, site=site or None)
        return JSONResponse({"action": action, "site": site or None, **d.to_dict()})

    @app.get("/api/authz/simulate", response_class=JSONResponse)
    async def authz_simulate(request: Request, role: str, action: str,
                             sites: str = "", site: str = "", source: str = "local"):
        """Admin what-if: evaluate the policy for a SYNTHETIC principal (no login
        as that user needed). The core seam for testing RBAC/ABAC changes."""
        await require(request, admin=True)
        synthetic = Principal(
            email="(simulated)", role=role, source=source,
            allowed_sites=[s.strip() for s in sites.split(",") if s.strip()],
        )
        d = authz.authorize(synthetic, action, site=site or None)
        return JSONResponse({
            "role": role, "sites": synthetic.allowed_sites, "source": source,
            "action": action, "site": site or None,
            "permissions": authz.effective_permissions(synthetic), **d.to_dict(),
        })

    @app.get("/pending", response_class=HTMLResponse)
    async def pending_page(request: Request):
        p = await require(request)
        if not p.is_admin:
            raise HTTPException(status_code=403, detail="admin only")
        try:
            rows = await pending_repo.list_pending()
        except Exception as e:  # pragma: no cover
            log.warning("pending list failed: %s", e)
            rows = []
        # Which app each pending device is running. Derived, because nothing in the
        # enrollment record names the software — see `monitor_kind`.
        for r in rows:
            r["monitor"] = monitor_kind(r.get("app_version"))
        is_super = _full_scope(p) or p.sees_all_orgs
        my_sites = _scope_sites(p)          # approve targets in the caller's org scope
        my_orgs = _creatable_orgs(p)        # orgs a new site may be filed under
        return templates.TemplateResponse(
            request, "pending.html",
            {"pending": rows, "count": len(rows), "cfg": cfg, "principal": p,
             "known_sites": my_sites, "site_codewords": SITE_CODEWORDS,
             "create_orgs": my_orgs, "is_super": is_super,
             "flash": request.query_params.get("msg"),
             "flash_err": request.query_params.get("err")},
        )

    @app.post("/pending/site")
    async def pending_create_site(request: Request, name: str = Form(...),
                                  codeword: str = Form(""), org: str = Form(""),
                                  new_org: str = Form("")):
        """Register a new site under the caller's org (super-admins may pick any org
        or mint a new one). Routes end-to-end via the Redis `sites:registry` the
        ingest + validator services also read. Org-scoped admins are pinned to their
        own org server-side regardless of what the form posts (defense in depth)."""
        p = await require(request, admin=True)
        name = name.strip()
        codeword = (codeword or "").strip() or name.upper().replace(" ", "")
        is_super = _full_scope(p) or p.sees_all_orgs
        allowed_orgs = _creatable_orgs(p)
        # Super-admins may create a brand-new org inline; everyone else is confined
        # to an org they already hold (never trust the posted org for scoped admins).
        if is_super and (new_org.strip() or org == "__new__"):
            org = new_org.strip()   # empty => create_site raises "org is required"
        org = (org or "").strip()
        if not is_super:
            if not allowed_orgs:
                raise HTTPException(status_code=403, detail="no org to file a site under")
            if org not in allowed_orgs:
                org = allowed_orgs[0]   # pin to the caller's own org
        try:
            if is_super and org and org not in known_orgs():
                await site_registry.create_org(org, by=p.email)
            rec = await site_registry.create_site(name, codeword, org, by=p.email)
        except (ValueError, RuntimeError) as e:
            await auth.audit.record(actor=p.email, action="site_create_reject",
                                    target=name[:32], detail=str(e), ip=client_ip(request))
            return RedirectResponse(f"/pending?err={quote_plus(str(e))}", status_code=303)
        await auth.audit.record(actor=p.email, action="site_create", target=name[:32],
                                detail=f"codeword={rec['codeword']} org={rec['org']}",
                                ip=client_ip(request))
        log.info("user=%s created site %s (%s / %s)", p.email, name, rec["codeword"], rec["org"])
        return RedirectResponse(
            f"/pending?msg={quote_plus('site created: ' + name + ' → ' + rec['codeword'] + ' (' + rec['org'] + ')')}",
            status_code=303)

    @app.post("/pending/{kid}/approve")
    async def pending_approve(request: Request, kid: str, site: str = Form(...),
                              device_name: str = Form("")):
        p = await require(request)
        if not p.is_admin:
            raise HTTPException(status_code=403, detail="admin only")
        site = site.strip()
        if not site:
            raise HTTPException(status_code=400, detail="site required")
        device_name = device_name.strip()
        await auth.audit.record(actor=p.email, action="enroll_approve", target=kid[:16],
                                detail=f"site={site} name={device_name or 'auto'}",
                                ip=client_ip(request))
        try:
            device_id = await pending_repo.approve(kid, site, device_name=device_name, by=p.email)
        except pending_repo.IncidentNotApprovable as exc:
            raise HTTPException(status_code=400,
                detail="otp_incident is a clone/replay flag — reject only, not approvable") from exc
        log.info("user=%s approved kid=%s -> %s", p.email, kid[:12], device_id)
        return RedirectResponse("/pending", status_code=303)

    @app.post("/pending/approve-bulk")
    async def pending_approve_bulk(request: Request, site: str = Form(...),
                                   kids: list[str] = Form([])):
        """Accept many pending phones to ONE site in a single action (fleet onboarding
        — dozens can arrive at once). Each gets an auto-assigned <CODEWORD>-N id (no
        per-phone name); otp_incident rows can't be selected and are skipped if posted.
        One bad kid never aborts the batch. Site is re-checked against the caller's org
        scope server-side (the dropdown is already scoped, this is defense in depth)."""
        p = await require(request)
        if not p.is_admin:
            raise HTTPException(status_code=403, detail="admin only")
        site = site.strip()
        if not site:
            return RedirectResponse("/pending?err=" + quote_plus("site required"), status_code=303)
        if site not in _scope_sites(p):
            return RedirectResponse("/pending?err=" + quote_plus(f"site outside your scope: {site}"),
                                    status_code=303)
        kids = [k for k in (kids or []) if k]
        if not kids:
            return RedirectResponse("/pending?err=" + quote_plus("no phones selected"), status_code=303)
        ok: list[str] = []
        failed = 0
        for kid in kids:
            try:
                dev = await pending_repo.approve(kid, site, device_name="", by=p.email)
                ok.append(dev)
            except pending_repo.IncidentNotApprovable:
                failed += 1   # clone/replay flag — never bulk-approvable
            except Exception as e:  # noqa: BLE001 — one bad kid must not abort the batch
                log.warning("bulk approve kid=%s failed: %s", kid[:12], e)
                failed += 1
        await auth.audit.record(actor=p.email, action="enroll_approve_bulk", target=site,
                                detail=f"ok={len(ok)} failed={failed} of {len(kids)}",
                                ip=client_ip(request))
        log.info("user=%s bulk-approved %d/%d phones to %s (%d failed)",
                 p.email, len(ok), len(kids), site, failed)
        msg = f"accepted {len(ok)} phone(s) to {site}"
        if failed:
            msg += f"; {failed} skipped (incident/error)"
        key = "err" if (failed and not ok) else "msg"
        return RedirectResponse(f"/pending?{key}={quote_plus(msg)}", status_code=303)

    @app.post("/pending/{kid}/reject")
    async def pending_reject(request: Request, kid: str):
        p = await require(request)
        if not p.is_admin:
            raise HTTPException(status_code=403, detail="admin only")
        await auth.audit.record(actor=p.email, action="enroll_reject", target=kid[:16],
                                detail="", ip=client_ip(request))
        await pending_repo.reject(kid, by=p.email)
        return RedirectResponse("/pending", status_code=303)

    @app.get("/api/detections")
    async def api_detections(request: Request):
        p = await require(request)
        return JSONResponse(filter_by_site(await detections.recent(limit=_rlimit(p), orgs=_query_orgs(p)), p))

    @app.get("/api/devices")
    async def api_devices(request: Request):
        p = await require(request)
        return JSONResponse(filter_by_site(await devices.list_devices(), p))

    # ---- Replay: call GANON on a device's archived audio on demand ---------
    async def _allowed_replay_devices(principal):
        return filter_by_site(await replay.list_devices(), principal)

    @app.get("/replay", response_class=HTMLResponse)
    async def replay_page(request: Request):
        p = await require(request)
        devs = await _allowed_replay_devices(p) if replay.enabled else []
        # Default the picker to the previous full UTC hour (datetime-local format,
        # no zone — the form treats it as UTC and replay_run appends Z).
        _h0 = (datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
               - timedelta(hours=1))
        # Space-separated so the typed field reads as a time rather than an ISO
        # literal; `_z` normalizes it back before parsing.
        default_start = _h0.strftime("%Y-%m-%d %H:%M")
        default_end = (_h0 + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M")
        return templates.TemplateResponse(
            request, "replay.html",
            # no_auto_refresh: /replay is an interactive form (it polls job status via
            # its own JS), so the base meta-refresh must NOT reload it — that reset the
            # device picker back to the first sensor every cycle.
            {"cfg": cfg, "principal": p, "devices": devs, "default_start": default_start,
             "default_end": default_end,
             "no_auto_refresh": True,
             # Production validator thresholds (live cascade_SF v2) — the form defaults.
             "prod_thr": {"stage1": 0.0, "stage2": 0.0, "corr": 0.2},
             "backends": [{"key": k, "label": v["label"]}
                          for k, v in replay.available_backends().items()],
             "replay_enabled": replay.enabled, "max_hours": cfg.replay_max_hours,
             "det_last_hour": (await detections.count_recent()) if _full_scope(p) else None,
             "detections_source": detections.source, "devices_source": devices.source},
        )

    @app.post("/replay/run")
    async def replay_run(request: Request, device: str = Form(...),
                         start_utc: str = Form(...), end_utc: str = Form(""),
                         hours: float = Form(1.0),
                         backend: str = Form("randomforest"),
                         stage1: float | None = Form(None), stage2: float | None = Form(None),
                         corr: float | None = Form(None)):
        p = await require(request)
        if not replay.enabled:
            raise HTTPException(status_code=503, detail="replay not enabled")
        allowed = {d["device_id"] for d in await _allowed_replay_devices(p)}
        if device not in allowed:
            raise HTTPException(status_code=403, detail="device not in your sites")
        # The datetime-local picker yields "YYYY-MM-DDTHH:MM" (no zone, UTC by
        # convention here); ganon_replay.py wants a trailing Z. Tolerate either.
        def _z(v: str) -> str:
            # The field is typed ISO text (browsers render `datetime-local` in
            # their own locale, AM/PM included), so accept the space separator a
            # person naturally types as well as the "T" the form ships with.
            v = (v or "").strip().replace(" ", "T")
            return v + "Z" if v and not v.endswith("Z") and "+" not in v else v

        start, end = _z(start_utc), _z(end_utc)
        try:
            job = await replay.start(device, start, hours, backend,
                                     stage1=stage1, stage2=stage2, corr=corr,
                                     end_utc=end)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        log.info("user=%s replay device=%s start=%s hours=%s backend=%s job=%s",
                 p.email, device, start_utc, hours, backend, job.id)
        await auth.audit.record(actor=p.email, action="replay", target=device,
                                detail=(f"{start_utc}->{end_utc} {backend}" if end_utc
                                        else f"{start_utc} +{hours}h {backend}"),
                                ip=client_ip(request))
        return JSONResponse({"job_id": job.id})

    @app.get("/magnetometer", response_class=HTMLResponse)
    async def magnetometer_page(request: Request):
        p = await require(request)
        return templates.TemplateResponse(request, "magnetometer.html", {
            "cfg": cfg, "principal": p, "no_auto_refresh": True,
            "noise_floor": NOISE_FLOOR_UT,
            # Same tile source the other map pages use — gov cloud blocks public
            # CDNs, so Leaflet is vendored under /static and tiles come from config.
            "map_cfg": {"tile_url": cfg.map_tile_url,
                        "attribution": cfg.map_tile_attribution,
                        "range_m": cfg.mag_range_m}})

    @app.get("/api/mag/devices", response_class=JSONResponse)
    async def mag_devices(request: Request):
        """Only sensors that actually HAVE mag data — the picker must not offer
        the other ~150, none of which will ever have a frame."""
        p = await require(request)
        # A Bench is a MONITOR, never a sensor. Where one maps to a real sensor
        # its frames are read under that sensor (see /api/mag/frames), so it must
        # not appear as a second identity for the same hardware. Where it does
        # NOT map, it is the only handle on that data — kept, but ADMIN-ONLY and
        # labelled, because offering a monitor as a sensor is the bug this fixes.
        b2s = await _bench_to_sensor(getattr(sensors, "_r", None))
        out = []
        for dev in await mag.devices():
            is_bench = dev.upper().startswith("BENCH-")
            # A Bench is never offered. Mapped ones are read under their sensor
            # (see /api/mag/frames); unmapped ones are not shown at all — a
            # monitor is not a place, and offering one as a sensor is the bug.
            if is_bench:
                continue
            site = normalize_site(None, dev, None)
            if not _can_view_site(p, site):
                continue
            out.append({"device_id": dev, "site": site})
        return JSONResponse({"devices": out, "configured": mag.configured,
                             "folded_monitors": sorted(b2s)})

    @app.get("/api/mag/anomalies", response_class=JSONResponse)
    async def mag_anomaly_events(request: Request, device: str = "",
                                 start_ms: int = 0, end_ms: int = 0,
                                 limit: int = 200):
        """`device` is OPTIONAL: omit it to browse every sensor's events."""
        """Anomaly events ingest committed for one sensor, newest first.

        Distinct from the events the page computes live off the raw frames: this
        is what was detected and stored at the time. Where the two disagree, the
        live trace is the evidence.

        Rows are filtered on their OWN stamped site/org rather than on the
        device's, because the doc carries what the writer decided — the same
        normalize_site/org_for the edge and validator paths use.
        """
        p = await require(request)
        if device and not _can_view_site(p, normalize_site(None, device, None)):
            raise HTTPException(status_code=404, detail="unknown device")
        if end_ms <= 0:
            end_ms = int(time.time() * 1000)
        if start_ms <= 0:
            start_ms = end_ms - 86_400_000
        # Docs written under a Bench id before it was paired belong to the sensor
        # and are read under it. This is a READ-side correction only — the stored
        # rows are left exactly as written (explicit decision, 2026-08-17).
        b2s = await _bench_to_sensor(getattr(sensors, "_r", None))
        cap = max(1, min(int(limit or 200), 500))
        if device:
            rows = await mag_anomalies.events(device, start_ms, end_ms, limit=cap)
            for bench, gov in b2s.items():
                if gov == device:
                    rows += await mag_anomalies.events(bench, start_ms, end_ms,
                                                       limit=cap)
        else:
            rows = await mag_anomalies.recent(start_ms, end_ms, limit=cap)

        # The identity rule applies to the LIST as well: a doc written under a
        # Bench is relabelled to the sensor it watches, and one whose Bench maps
        # to nothing is dropped rather than shown as a phantom sensor.
        out_rows = []
        for r in rows:
            dev = str(r.get("device_id") or "")
            if dev.upper().startswith("BENCH-"):
                gov = b2s.get(dev)
                if not gov:
                    continue
                r["monitor_id"] = r.get("monitor_id") or dev
                r["device_id"] = gov
            if _can_view_site(p, normalize_site(r.get("site"))):
                out_rows.append(r)
        rows = sorted(out_rows, key=lambda r: -int(r.get("start_ms") or 0))[:cap]
        return JSONResponse({
            "device": device, "events": rows, "count": len(rows),
            # A list silently cut at the cap reads as "that is all there was".
            "truncated": len(rows) >= cap, "limit": cap,
            "configured": mag_anomalies.configured,
            # Both of these are properties of the physics and have to reach the
            # UI: the bearing is magnetic (no declination model), and a dipole
            # gives an AXIS, so every event carries both ends.
            "north": "magnetic",
            "axis_not_direction": True,
            # Detection quality is NOT yet validated (detector chat owns it from
            # 2026-08-17). Live events peak 1.7-2.2 uT against a 1.5 threshold at
            # the 100 ms floor, versus a quiescent max of 1.2-1.4 — probably
            # noise tails. The page must not present them as confirmed.
            "validated": False,
        })

    @app.get("/api/mag/frames", response_class=JSONResponse)
    async def mag_frames(request: Request, device: str = "", start_ms: int = 0,
                         end_ms: int = 0, threshold: float = NOISE_FLOOR_UT,
                         baseline_s: float = 10.0):
        """Decoded X/Y/Z plus the anomaly bearing for one device over a window.

        Authorization is on the device's SITE. Frames are ~500 ms each, so the
        window is what bounds the work — the repo caps how many are fetched and
        keeps the NEWEST, since a live view wants the latest rather than the
        oldest of a truncated set.
        """
        p = await require(request)
        site = normalize_site(None, device, None)
        if not device or not _can_view_site(p, site):
            raise HTTPException(status_code=404, detail="unknown device")
        if end_ms <= 0:
            end_ms = int(time.time() * 1000)
        if start_ms <= 0:
            start_ms = end_ms - 60_000
        b2s = await _bench_to_sensor(getattr(sensors, "_r", None))
        aliases = [b for b, gov in b2s.items() if gov == device]
        mans = await mag.frames(device, start_ms, end_ms, aliases=aliases)
        xs, ys, zs, t0, rate, dropped, short = [], [], [], None, 50.0, 0, 0
        scale = 0.01
        # Downloaded concurrently: an hour is ~58 FLAC bodies, and fetching them
        # one after another made the hour view take ~14 s, which reads as a page
        # that is not loading rather than one that is slow.
        bodies = await mag.read_frames(mans)
        kept, counts = [], []
        for m, got in zip(mans, bodies):
            if got is None:
                continue
            X, Y, Z = got
            if t0 is None:
                t0 = int(m.get("captured_ms") or 0)
                rate = float(m.get("sample_rate") or 50.0)
                scale = float(m.get("scale") or 0.01)
            xs += [round(v, 3) for v in X]
            ys += [round(v, 3) for v in Y]
            zs += [round(v, 3) for v in Z]
            dropped += int(m.get("dropped_samples") or 0)
            if len(X) < int(m.get("samples") or 0):
                short += 1
            kept.append(m)
            counts.append(len(X))
        # Every sample's time comes from ITS OWN frame. A frame that lost samples
        # in the middle (a late drain: 30000 samples across 1124 s = 26.7 Hz
        # implied against 50 declared) cannot be placed by index, and under a
        # single ramp it would drag every later timestamp minutes out of true.
        segs = mag_segments(kept, counts)
        gapped = sum(1 for s in segs if s["gap"])
        # Heading is solved ONCE per sensor, from the calmest 60 s we have seen.
        # It is not used to rotate the bearing — `anomaly_bearing` is already
        # north-referenced — but its attitude term fixes the rotation SENSE, which
        # a face-down sensor otherwise mirrors east-for-west.
        # Is this a reading at all? A railed or frozen sensor produces a zero
        # residual, which every field-level check reads as "quiet" — the
        # reassuring answer for a dead device. Tested before anything is
        # inferred from the samples.
        health = field_health(xs, ys, zs, scale=scale) if xs else None
        head = (mag.learn_heading(device, xs, ys, zs, rate, scale=scale)
                if xs and (health or {}).get("ok") else None)
        rows = anomaly_bearing(xs, ys, zs, rate_hz=rate, baseline_s=baseline_s,
                               threshold_ut=threshold) if xs else []
        flip = int((head or {}).get("flip", 1))
        if flip == -1:
            for r in rows:
                if r["bearing"] is not None:
                    r["bearing"] = round((-r["bearing"]) % 360.0, 1)
                    r["bearing_alt"] = round((r["bearing"] + 180.0) % 360.0, 1)
        # Bearings are computed at FULL resolution and only then decimated, so a
        # one-second pass inside an hour-long window is still found. Decimating
        # first would look identical and quietly miss it.
        # Events BEFORE decimation: a 0.36 s pass is 18 samples, and the whole
        # thing lands inside one decimated bucket. Listing it is the only way it
        # can be found in an hour-wide plot.
        evs = events(rows, rate_hz=rate, t0_ms=t0 or 0, segs=segs)
        n_raw = len(xs)
        span_s = n_raw / rate if rate else 0.0
        px, py, pz = decimate(xs), decimate(ys), decimate(zs)
        # The residual view. Raw axes autoscale to a 37-105 µT span (measured on
        # nine live sensors) because their DC levels differ by tens of µT, so a
        # 1-2 µT anomaly lands on 3-11 px of a 230 px canvas. Baseline-removed, it
        # fills the scale. `strength` is what the threshold actually tests, so
        # plotting it with the threshold line makes a detection unmissable.
        rx, ry, rz, strength = field_residual(xs, ys, zs, baseline_s=baseline_s,
                                              rate_hz=rate) if xs else ([], [], [], [])
        rows = decimate_bearings(rows)
        return JSONResponse({
            "device": device, "site": site, "t0_ms": t0, "rate_hz": rate,
            "n": len(px), "n_raw": n_raw, "span_s": round(span_s, 2),
            "decimated": len(px) < n_raw, "max_points": MAX_PLOT_POINTS,
            "x": px, "y": py, "z": pz,
            "rx": decimate(list(rx)), "ry": decimate(list(ry)), "rz": decimate(list(rz)),
            "strength": decimate(list(strength)),
            "bearings": rows, "events": evs[:200], "frames": len(mans),
            "dropped_samples": dropped, "short_frames": short,
            # Per-frame time base, so the client can put the cursor on a real
            # wall-clock instant instead of interpolating across the window.
            "segments": [{"i0": s["i0"], "n": s["n"], "ms": s["ms"],
                          "hz": s["hz"], "gap": s["gap"]} for s in segs],
            "gapped_frames": gapped,
            "health": health,
            "threshold": threshold, "baseline_s": baseline_s,
            "heading": head, "heading_window_s": HEADING_WINDOW_S,
            # Everything here is MAGNETIC north — no declination model, and a
            # wrong correction is worse than a labelled raw bearing.
            "north": "magnetic",
            "lat": next((m.get("latitude") for m in mans if m.get("latitude")), None),
            "lon": next((m.get("longitude") for m in mans if m.get("longitude")), None),
        })

    @app.get("/replay/png/{job_id}/{name}")
    async def replay_png(request: Request, job_id: str, name: str):
        """One spectrogram PNG from a replay run.

        The name is validated against the job's OWN recorded file list rather than
        trusted from the URL, so a traversal or a guessed path cannot reach
        anything the run did not produce.
        """
        await require(request)
        path = replay.image_path(job_id, name)
        if path is None:
            raise HTTPException(status_code=404, detail="no such image")
        with open(path, "rb") as fp:
            data = fp.read()
        # Immutable for the life of the job — the bytes never change under a name.
        return Response(content=data, media_type="image/png",
                        headers={"Cache-Control": "private, max-age=3600"})

    @app.get("/replay/status/{job_id}")
    async def replay_status(request: Request, job_id: str):
        p = await require(request)
        job = replay.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="no such job")
        if not _full_scope(p):
            allowed = {d["device_id"] for d in await _allowed_replay_devices(p)}
            if job.device not in allowed:
                raise HTTPException(status_code=403, detail="not your job")
        return JSONResponse(job.public())

    # ---- user administration (admin role only) -------------------------------
    def _sites_from_form(raw: str) -> list[str]:
        raw = (raw or "").strip()
        if raw in ("*", "all"):
            return [ALL_SITES]
        return [s.strip() for s in raw.split(",") if s.strip()]

    @app.get("/users")
    async def users_page_retired(request: Request):
        """RETIRED. The old Users page was Entra-only, org-blind, and its edit form
        silently reset a user's allowed_orgs to all-orgs. Its write routes are gone;
        /user-admin (org-scoped) replaces it. Redirect stale bookmarks there."""
        return RedirectResponse("/user-admin", status_code=308)

    # ---- /user-admin — ORG-SCOPED user administration (any admin) -------------
    # Replaces the retired /users (which was Entra-only + org-blind + org-stripping).
    # Every admin — incl. org-scoped LOCAL admins — may manage users WITHIN their
    # orgs here; a super-admin manages all. All writes re-check _can_manage_user, so
    # the org boundary can't be bypassed by posting a hand-crafted form.
    def _ua_redirect(msg: str, *, err: bool = False):
        return RedirectResponse(f"/user-admin?{'error' if err else 'notice'}={quote_plus(msg)}",
                                status_code=303)

    def _ua_grant_orgs(p) -> list[str]:
        """Concrete orgs the caller may grant a user (the org checkboxes)."""
        if p.sees_all_orgs:
            return sorted(set(known_orgs()) | {AZURE_ORG})
        return sorted(_manageable_orgs(p) or set())

    def _ua_resolve_orgs(p, requested: list[str]) -> list[str] | None:
        """The final allowed_orgs for an upsert, capped to the caller's ceiling.
        None => the caller tried to grant beyond their scope (reject)."""
        req = [o.strip() for o in (requested or []) if o and o.strip()]
        if p.sees_all_orgs:
            if "*" in req:
                return [ALL_ORGS]                      # super may mint a super-admin
            allowed = set(known_orgs()) | {AZURE_ORG}
            return [o for o in req if o in allowed] or [ALL_ORGS]
        mine = _manageable_orgs(p) or set()
        scoped = [o for o in req if o in mine]
        return scoped or None                          # org admin must grant ≥1 own org

    @app.get("/user-admin", response_class=HTMLResponse)
    async def user_admin_page(request: Request, error: str = "", notice: str = ""):
        p = await require(request, admin=True)
        users = [u for u in await auth.store.list() if _can_manage_user(p, u)]
        return templates.TemplateResponse(
            request, "user_admin.html",
            {"cfg": cfg, "principal": p, "users": users,
             "roles": [ROLE_ADMIN, ROLE_VIEWER], "grant_orgs": _ua_grant_orgs(p),
             "is_super": p.sees_all_orgs, "scope_sites": _scope_sites(p),
             "error": error, "notice": notice,
             "detections_source": detections.source, "devices_source": devices.source},
        )

    @app.post("/user-admin/upsert")
    async def user_admin_upsert(request: Request, email: str = Form(...),
                                role: str = Form(ROLE_VIEWER), orgs: list[str] = Form([]),
                                sites: str = Form(""), password: str = Form(""),
                                disabled: str = Form("")):
        p = await require(request, admin=True)
        email = email.lower().strip()
        if not email:
            return _ua_redirect("email required", err=True)
        if role not in (ROLE_ADMIN, ROLE_VIEWER):
            return _ua_redirect("invalid role", err=True)
        final_orgs = _ua_resolve_orgs(p, orgs)
        if final_orgs is None:
            return _ua_redirect("select at least one of your orgs", err=True)
        # Editing an existing account: it must already be within the caller's scope
        # (an org admin can't hijack a super/cross-org user by re-using their email).
        existing = await auth.store.get(email)
        if existing is not None and not _can_manage_user(p, existing):
            return _ua_redirect(f"{email} is outside your orgs", err=True)
        is_disabled = bool(disabled)
        # Self-protection: can't demote/disable/scope-out your own admin session.
        if email == p.email and (is_disabled or role != ROLE_ADMIN):
            return _ua_redirect("cannot demote or disable yourself", err=True)
        # All accounts are LOCAL (no Entra here): a new user needs a password; an
        # edit may leave it blank to keep the current one (upsert_user preserves it).
        pw_hash, must_change = None, False
        if password:
            err = policy_error(password)
            if err:
                return _ua_redirect("password rejected: " + err, err=True)
            from .auth.passwords import hash_password
            pw_hash = hash_password(password)
            must_change = True   # admin-set password is temporary
        elif existing is None:
            return _ua_redirect("password required for a new user", err=True)
        user = User(email=email, role=role,
                    allowed_sites=_sites_from_form(sites) or [ALL_SITES],
                    allowed_orgs=final_orgs, password_hash=pw_hash,
                    disabled=is_disabled, must_change_pw=must_change)
        await auth.upsert_user(user, actor=p.email, ip=client_ip(request))
        return _ua_redirect(f"saved {email} ({', '.join(final_orgs)})")

    @app.post("/user-admin/{email}/password")
    async def user_admin_password(request: Request, email: str, password: str = Form(...)):
        p = await require(request, admin=True)
        target = await auth.store.get(email)
        if target is None:
            return _ua_redirect("no such user", err=True)
        if not _can_manage_user(p, target):
            return _ua_redirect(f"{email} is outside your orgs", err=True)
        err = policy_error(password)
        if err:
            return _ua_redirect("password rejected: " + err, err=True)
        from .auth.passwords import hash_password
        target.password_hash = hash_password(password)
        target.must_change_pw = (email.lower() != p.email)   # force change unless own
        await auth.upsert_user(target, actor=p.email, ip=client_ip(request))
        await auth.audit.record(actor=p.email, action="password_reset", target=email,
                                ip=client_ip(request))
        return _ua_redirect("password reset " + email)

    @app.post("/user-admin/{email}/lock")
    async def user_admin_lock(request: Request, email: str):
        p = await require(request, admin=True)
        if email.lower() == p.email:
            return _ua_redirect("cannot lock yourself", err=True)
        target = await auth.store.get(email)
        if target is None:
            return _ua_redirect("no such user", err=True)
        if not _can_manage_user(p, target):
            return _ua_redirect(f"{email} is outside your orgs", err=True)
        target.disabled = not target.disabled
        await auth.upsert_user(target, actor=p.email, ip=client_ip(request))
        await auth.audit.record(actor=p.email,
                                action="user_lock" if target.disabled else "user_unlock",
                                target=email, ip=client_ip(request))
        return _ua_redirect(("locked " if target.disabled else "unlocked ") + email)

    @app.post("/user-admin/{email}/delete")
    async def user_admin_delete(request: Request, email: str):
        p = await require(request, admin=True)
        if email.lower() == p.email:
            return _ua_redirect("cannot delete yourself", err=True)
        target = await auth.store.get(email)
        if target is None:
            return _ua_redirect("no such user", err=True)
        if not _can_manage_user(p, target):
            return _ua_redirect(f"{email} is outside your orgs", err=True)
        await auth.delete_user(email, actor=p.email, ip=client_ip(request))
        return _ua_redirect("deleted " + email)

    # ---- Flyby Review — known drone flybys (DJI flight tracks); detections come
    #      only from an upload or from Cosmos within the flyby's time+area window.
    from . import flyby as _flyby

    @app.get("/flyby-review", response_class=HTMLResponse)
    async def flyby_review_page(request: Request):
        p = await require(request)
        # Only show flybys that have sensors here — a flyby with no recorded audio at
        # its site (e.g. the April flights, which predate this pipeline) has nothing to
        # compare against, so it's not useful on this page. Embed a light summary
        # (no track/segments — fetched per-flyby on select).
        summ = []
        for fb in _flyby.load_flybys():
            try:
                keep = bool(await flyby_audio.sensors_for(fb))
            except Exception as e:  # noqa: BLE001 — fail open, don't hide on a query error
                log.warning("flyby sensor-availability check failed for %s: %s", fb.get("id"), e)
                keep = True
            if keep:
                summ.append({k: v for k, v in fb.items() if k not in ("track", "segments")})
        return templates.TemplateResponse(request, "flyby_review.html", {
            "cfg": cfg, "principal": p, "no_auto_refresh": True,
            "map_cfg": _map_cfg(), "flybys": summ,
            "detections_source": detections.source, "devices_source": devices.source,
        })

    @app.get("/api/flyby/{fid}", response_class=JSONResponse)
    async def flyby_detail(request: Request, fid: str):
        await require(request)
        e = _flyby.flyby_by_id(fid)
        if e is None:
            raise HTTPException(status_code=404, detail="no such flyby")
        return JSONResponse(e)

    @app.get("/api/flyby/{fid}/csv")
    async def flyby_download(request: Request, fid: str):
        await require(request)
        one = None if fid in ("all", "_all") else fid
        if one and _flyby.flyby_by_id(one) is None:
            raise HTTPException(status_code=404, detail="no such flyby")
        return Response(
            content=_flyby.flyby_csv(one), media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="flyby_{one or "all"}.csv"'})

    @app.post("/api/flyby/upload", response_class=JSONResponse)
    async def flyby_upload(request: Request, file: UploadFile = File(...)):
        p = await require(request)
        raw = await file.read()
        if len(raw) > 5_000_000:
            return JSONResponse({"ok": False, "error": "file too large (> 5 MB)"}, status_code=413)
        result = _flyby.parse_detection_upload(raw, file.filename or "")
        await auth.audit.record(actor=p.email, action="flyby_upload",
                                target=(file.filename or "?")[:48],
                                detail=f"ok={result['ok']} count={result.get('count', 0)}",
                                ip=client_ip(request))
        return JSONResponse(result)

    @app.get("/api/flyby/{fid}/cosmos-detections", response_class=JSONResponse)
    async def flyby_cosmos_dets(request: Request, fid: str):
        """Detections in Cosmos within this flyby's time window AND map area — the
        selectable/disable-able overlay. Empty (available:false) when the detections
        store doesn't reach that window (e.g. the Apr flybys predate the June floor)."""
        await require(request)
        fb = _flyby.flyby_by_id(fid)
        if fb is None:
            raise HTTPException(status_code=404, detail="no such flyby")
        cont = getattr(detections, "_container", None)
        if cont is None:
            return JSONResponse({"available": False, "detections": [], "count": 0,
                                 "note": "Cosmos detections not configured"})
        b, pad = fb["bbox"], 0.03   # ~3 km around the flight box
        q = ("SELECT c.device_id, c.site_norm, c.lat, c.lon, c.captured_ms, "
             "c.audio_label, c.ae_drone_score, c.validator_correlation FROM c "
             "WHERE c.captured_ms >= @s AND c.captured_ms <= @e "
             "AND c.lat >= @minlat AND c.lat <= @maxlat AND c.lon >= @minlon AND c.lon <= @maxlon "
             "AND (NOT IS_DEFINED(c.kind) OR c.kind != 'voice') "
             "AND (NOT IS_DEFINED(c.model_name) OR c.model_name != 'ast')")
        params = [
            {"name": "@s", "value": int(fb["start_ms"]) - 2000},
            {"name": "@e", "value": int(fb["end_ms"]) + 2000},
            {"name": "@minlat", "value": b["minlat"] - pad}, {"name": "@maxlat", "value": b["maxlat"] + pad},
            {"name": "@minlon", "value": b["minlon"] - pad}, {"name": "@maxlon", "value": b["maxlon"] + pad},
        ]
        out = []
        try:
            async for d in cont.query_items(query=q, parameters=params):
                lat, lon = d.get("lat"), d.get("lon")
                if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
                    continue
                out.append({"device_id": d.get("device_id"), "site": d.get("site_norm"),
                            "lat": lat, "lon": lon, "time_ms": d.get("captured_ms"),
                            "label": d.get("audio_label"),
                            "score": d.get("ae_drone_score") or d.get("validator_correlation")})
        except Exception as e:  # noqa: BLE001 — overlay is best-effort, never 500 the page
            log.warning("flyby cosmos-detections query failed: %s", e)
            return JSONResponse({"available": False, "detections": [], "count": 0,
                                 "note": f"query failed: {e}"})
        out.sort(key=lambda x: x.get("time_ms") or 0)
        return JSONResponse({"available": True, "detections": out, "count": len(out),
                             "window": [fb["start_ms"], fb["end_ms"]]})

    @app.get("/api/flyby/{fid}/sensors", response_class=JSONResponse)
    async def flyby_sensors(request: Request, fid: str):
        """Known sensors for the flyby — those that recorded audio during it
        (audio_catalog, site match) plus any that detected in-area. Each carries its
        SOH position TRACK over the window: these are mobile R&D sensors, so the map
        markers move with the replay and 'distance from start' is time-accurate."""
        await require(request)
        fb = _flyby.flyby_by_id(fid)
        if fb is None:
            raise HTTPException(status_code=404, detail="no such flyby")
        recorded = {s["device_id"] for s in await flyby_audio.sensors_for(fb)}
        # Which sensors DETECTED (bbox+window) — for the flag and to catch any not in
        # the audio catalog. Bbox keeps stray same-time OCONUS detectors out.
        detected: set[str] = set()
        cont = getattr(detections, "_container", None)
        if cont is not None:
            b, pad = fb["bbox"], 0.05
            q = ("SELECT DISTINCT c.device_id FROM c WHERE c.captured_ms>=@s AND c.captured_ms<=@e "
                 "AND c.lat>=@minlat AND c.lat<=@maxlat AND c.lon>=@minlon AND c.lon<=@maxlon "
                 "AND (NOT IS_DEFINED(c.kind) OR c.kind!='voice')")
            params = [{"name": "@s", "value": int(fb["start_ms"]) - 2000},
                      {"name": "@e", "value": int(fb["end_ms"]) + 2000},
                      {"name": "@minlat", "value": b["minlat"] - pad}, {"name": "@maxlat", "value": b["maxlat"] + pad},
                      {"name": "@minlon", "value": b["minlon"] - pad}, {"name": "@maxlon", "value": b["maxlon"] + pad}]
            try:
                async for d in cont.query_items(query=q, parameters=params):
                    if d.get("device_id"):
                        detected.add(d["device_id"])
            except Exception as e:  # noqa: BLE001
                log.warning("flyby sensors detected query failed: %s", e)
        devices = sorted(recorded | detected)
        tracks = await flyby_audio.sensor_tracks(devices, int(fb["start_ms"]), int(fb["end_ms"]))
        out = [{"device_id": dd, "recorded": dd in recorded, "detected": dd in detected,
                "track": tracks.get(dd, [])} for dd in devices]
        return JSONResponse({"sensors": out, "count": len(out), "start": [fb["track"][0][1], fb["track"][0][2]]})

    @app.get("/api/flyby/{fid}/audio", response_class=JSONResponse)
    async def flyby_audio_prepare(request: Request, fid: str):
        """The flyby's audio blobs + LIVE tier; kicks a High-priority rehydrate on
        any Archived ones. Called on demand and polled — the re-kick is guarded so
        polling doesn't re-issue it."""
        await require(request)
        fb = _flyby.flyby_by_id(fid)
        if fb is None:
            raise HTTPException(status_code=404, detail="no such flyby")
        if not flyby_audio.configured:
            return JSONResponse({"available": False, "files": [], "count": 0,
                                 "note": "audio store not configured"})
        return JSONResponse(await flyby_audio.prepare(fb))

    async def _export_windows(p, sensor: str, hours: str):
        """Shared front half of the two audio-export routes: authorize the SENSOR,
        resolve the selected cells to catalog windows, and cost the result.

        Authorization is on the device's site, NOT on a blob path. The flyby
        download route validates only that the path looks like `prod/…`, which is
        fine there because the path comes from a flyby the caller could already
        see; here the caller names the sensor, so the site check is the real gate.
        """
        cells = [h for h in (hours or "").split(",") if h.strip()]
        if not cells:
            raise HTTPException(status_code=400, detail="no hours selected")
        if len(cells) > cfg.audio_export_max_hours:
            raise HTTPException(
                status_code=413,
                detail=f"{len(cells)} hours selected; max {cfg.audio_export_max_hours}")
        try:
            opts = await catalog.sensors()
        except Exception as e:  # noqa: BLE001
            log.warning("audio export sensor list failed: %s", e)
            opts = []
        site = next((normalize_site(s.get("site"), s["device_id"], None)
                     for s in opts if s["device_id"] == sensor), None)
        if site is None or not _can_view_site(p, site):
            raise HTTPException(status_code=404, detail="unknown sensor")
        wins = await catalog.windows_for_hours(sensor, cells)
        return cells, site, wins

    @app.get("/api/availability/audio/plan", response_class=JSONResponse)
    async def availability_audio_plan(request: Request, sensor: str = "", hours: str = ""):
        """What a selection would actually download, before committing to it.

        Archive-tier blobs cannot be read at all, so this also KICKS the
        High-priority rehydrate — the operator sees "3 rehydrating, retry shortly"
        instead of a download that silently omits them.
        """
        p = await require(request)
        cells, _site, wins = await _export_windows(p, sensor, hours)
        ready = arch = rehy = 0
        for w in wins:
            tier, status, exists = await flyby_audio.tier_of(w["blob_path"])
            is_arch = (tier or "").lower() == "archive"
            is_rehy = bool(status) and "rehydrate" in str(status).lower()
            if exists and is_arch and not is_rehy:
                is_rehy = await flyby_audio.start_rehydrate(w["blob_path"])
            w["ready"] = bool(exists) and not is_arch and not is_rehy
            ready += 1 if w["ready"] else 0
            arch += 1 if is_arch else 0
            rehy += 1 if is_rehy else 0
        wav_bytes = sum(w["wav_bytes"] for w in wins if w.get("ready"))
        return JSONResponse({
            "sensor": sensor, "hours": len(cells), "windows": len(wins),
            "ready": ready, "archived": arch, "rehydrating": rehy,
            "wav_bytes": wav_bytes, "flac_bytes": sum(w["size_bytes"] for w in wins),
            "seconds": sum(w["duration_s"] for w in wins),
            "max_mb": cfg.audio_export_max_mb,
            "too_big": wav_bytes > cfg.audio_export_max_mb * 1024 * 1024,
        })

    @app.get("/api/availability/audio/export")
    async def availability_audio_export(request: Request, sensor: str = "",
                                        hours: str = "", fmt: str = "wav"):
        """Stream the selected hours as a ZIP, one file per archived window.

        Streamed, not buffered: an hour of 16 kHz mono is ~115 MB of WAV, and this
        runs in a 2 CPU / 4 GiB container. Each window is read, transcoded and
        handed to the client before the next one starts, so peak memory is one
        window regardless of how many were selected.

        Stored (uncompressed) entries — the payload is PCM that came from FLAC, and
        spending CPU to re-compress it in-line would slow the stream for a modest
        saving. Anyone wanting compact audio can pick `fmt=flac` and get the
        archive's own bytes untouched.
        """
        p = await require(request)
        cells, _site, wins = await _export_windows(p, sensor, hours)
        fmt = "flac" if (fmt or "wav").lower() == "flac" else "wav"

        usable = []
        for w in wins:
            if await flyby_audio.blob_ready(w["blob_path"]):
                usable.append(w)
        if not usable:
            raise HTTPException(
                status_code=409,
                detail="nothing online for that selection — Archive-tier audio is "
                       "rehydrating, retry shortly")
        est = sum(w["wav_bytes"] if fmt == "wav" else w["size_bytes"] for w in usable)
        if est > cfg.audio_export_max_mb * 1024 * 1024:
            raise HTTPException(
                status_code=413,
                detail=f"selection is ~{est // (1024*1024)} MB as {fmt}; "
                       f"max {cfg.audio_export_max_mb} MB — select fewer hours")

        class _Sink:
            """Write-only sink for zipfile. Deliberately has NO tell()/seek(): that
            is how ZipFile decides the stream is unseekable and emits data
            descriptors instead of seeking back to patch each local header."""

            def __init__(self):
                self.parts = []

            def write(self, b):
                self.parts.append(bytes(b))
                return len(b)

            def flush(self):
                return None

            def drain(self):
                out = b"".join(self.parts)
                self.parts.clear()
                return out

        async def _chunks():
            import zipfile
            sink = _Sink()
            zf = zipfile.ZipFile(sink, "w", zipfile.ZIP_STORED, allowZip64=True)
            written = 0
            try:
                for w in usable:
                    res = await flyby_audio.read_audio(
                        flyby_audio.blob_name(w["blob_path"]), fmt)
                    if res is None:          # re-tiered between the check and the read
                        log.warning("audio export: %s went offline mid-stream",
                                    w["blob_path"])
                        continue
                    data, _ctype, ext = res
                    stem = w["hour"].replace("/", "-")
                    zf.writestr(f"{sensor}_{stem}.{ext}", data)
                    written += 1
                    yield sink.drain()
                zf.close()
                yield sink.drain()
            finally:
                log.info("audio export %s: %d/%d windows, fmt=%s",
                         sensor, written, len(usable), fmt)

        span = f"{cells[0]}_{cells[-1]}" if len(cells) > 1 else cells[0]
        fname = f"{sensor}_{span}_{len(usable)}win.zip".replace(":", "")
        await auth.audit.record(
            actor=p.email, action="availability_audio_export", target=sensor,
            detail=f"{len(cells)} hours / {len(usable)} windows / {fmt} / ~{est} B",
            ip=client_ip(request))
        return StreamingResponse(
            _chunks(), media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'})

    @app.get("/api/flyby/audio/download")
    async def flyby_audio_download(request: Request, path: str, fmt: str = "wav"):
        """Stream one hourly recording as WAV (default) or FLAC. The read IS a Get
        Blob, which resets the blob's last-access clock so the audio-archive
        lifecycle won't immediately re-tier it — the caller polls /audio then hits
        this the instant a blob is online."""
        p = await require(request)
        if not (path.startswith("prod/") and path.endswith(".flac")):
            raise HTTPException(status_code=400, detail="invalid audio path")
        res = await flyby_audio.read_audio(path, fmt)
        if res is None:
            raise HTTPException(status_code=409, detail="not online yet (rehydrating) — retry shortly")
        data, ctype, ext = res
        await auth.audit.record(actor=p.email, action="flyby_audio_download",
                                target=path[-48:], detail=f"{ext} {len(data)} bytes", ip=client_ip(request))
        fname = path[len("prod/"):].replace("/", "_").rsplit(".", 1)[0] + "." + ext
        return Response(content=data, media_type=ctype,
                        headers={"Content-Disposition": f'attachment; filename="{fname}"'})

    return app
