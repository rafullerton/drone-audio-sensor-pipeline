# Field Phone Fleet — Provisioning, Updates & Human-Touch Cases

**Goal: touch each phone once — or never.** Ship rugged phones to the field; they
configure themselves over WiFi/cellular and stay current with **no cable and no PC**.

---

## Who does what (three layers)

| Layer | Tool | Owns |
|---|---|---|
| **Enroll** | Knox Mobile Enrollment (KME) | Auto-registers the device into the MDM at first power-on |
| **Device + app** | MDM (Knox Manage *or* Intune) | Installs our app, locks kiosk, updates the app, freezes the OS |
| **App runtime** | Device-signed HTTPS ("Barrel Proof") | Per-device config (`/v1/device-config`), signed health (`/v1/soh`), key enroll/rotate |

> One-line model: **MDM owns the device, the signing flow owns the app.** Knox/KME
> only manages Samsung phones; the device-signing endpoints on ingest manage every
> sensor's app runtime.

> **IoT Hub decommissioned (2026-06-20).** There is no IoT Hub, DPS, device twin,
> or C2D anywhere. The app-runtime management plane is now **device-signed HTTPS
> endpoints on ingest** ("Barrel Proof"): the phone generates an ES256 Keystore
> key, enrolls it (`/v1/enrollment/register`), and from then on signs every burst
> (`X-Device-JWS`) and SoH report, and reads config from `/v1/device-config`.
> `kid = base64url(SHA-256(SPKI))`.

> **Device registry (identity + location).** Each sensor's durable record —
> `device_id`, site, lat/lon, origin — lives in the Cosmos `devices` container.
> It's seeded from the fixed rosters (`scripts/seed_device_registry.py`) and kept
> current from the live heartbeat by the **`device_registry_sync`** Job (see
> `device_registry_sync/README.md`). QST reads it as the authoritative source for
> sensor coordinates. Distinct from `device_config` (operational, mutable) and
> `device_slots`/`device_keys` (signing state) — identity/location lives here.

---

## 1. Initial configuration — zero-touch (no human after power-on)

```
 Unbox  ──▶  Power on  ──▶  Join WiFi/cellular  ──▶  [automatic from here]
                                                      │
   KME enrolls into MDM ──▶ MDM installs our app + locks kiosk ──▶
   app starts ──▶ phone generates ES256 key + POSTs /v1/enrollment/register
   (Knox-batch OTP → auto-accept) ──▶ reads /v1/device-config ──▶ sensor live
```

If the OTP is missing/invalid the registration lands in the admin **Pending
Phones** queue (`/pending`) for manual approval instead of going live.

The only human action is **power on + pick a network**. Everything else is pushed.

---

## 2. Updates — all remote, no touch

| What changes | How it's delivered | Human needed? |
|---|---|---|
| **Our sensor app** | MDM pushes the new APK to the fleet | No |
| **Runtime config** (ingest token, settings) | signed `/v1/device-config` (phone polls) | No |
| **Live command** (reboot, wipe, set-state, etc.) | signed `/v1/device-config` command field | No |
| **Phone OS / firmware** | **Knox E-FOTA** — we pin/schedule the version | No (and it **prevents** surprise updates that break kiosk) |

> **Always run Knox E-FOTA.** Without it, a Samsung auto-update can reboot or
> break a kiosk device you never physically touch — the #1 unattended-field
> failure.

---

## 3. Special cases that need a human — and how to avoid them

| Case | Why a human is needed | How to avoid it |
|---|---|---|
| **Device not in the KME console** | KME only auto-enrolls devices it knows | **Buy through a Knox-authorized reseller** that registers devices to our account at purchase. (Fallback: add via the Knox Deployment App — phone-to-phone, still no PC.) |
| **No internet at first boot** | Enrollment can't reach the MDM | Pre-stage a **WiFi profile in the KME config** so it connects automatically; or hand off on cellular. |
| **WiFi needs a captive portal / password** | Setup wizard stalls waiting for input | Use **open/pre-shared networks** or push WiFi credentials via KME/MDM, not manual entry. |
| **Phone OS auto-updated and broke the app/kiosk** | Uncontrolled firmware change | **Knox E-FOTA** to pin the OS version (see above). |
| **User exited kiosk / factory-reset the device** | Manual tampering | **Hard kiosk lockdown** (disable settings, recovery, factory reset). Note: even after a reset, KME **re-enrolls automatically** on next internet connect, so it self-heals. |
| **Rooted / unofficial firmware flashed** | Trips the Knox e-fuse — **permanent**, disables Knox/attestation | Lock the bootloader via policy; never flash custom images. This one is **not recoverable** — the device must be replaced. |
| **Hardware failure** (battery, screen, radio) | Physical | Swap the unit; the replacement self-provisions via KME. |
| **Per-device key rotation** | App-level | Phone rotates its ES256 key via **`/v1/enrollment/rotate`** before the server-set expiry — remote, no touch. (Transport token, where used, still rides signed `/v1/device-config`.) |

---

## Pre-ship checklist (per batch)

- [ ] Devices registered to the **KME console** (reseller or Knox Deployment App)
- [ ] **KME profile** assigns the right MDM + WiFi profile
- [ ] **MDM policy** ready: our app (latest APK) + kiosk lockdown + reset disabled
- [ ] **Knox E-FOTA** campaign pinning the approved OS version
- [ ] **Enrollment OTPs staged** (Knox batch) so phones auto-accept on first register;
      decide who works the **Pending Phones** queue for any that arrive without one
- [ ] Test one unit end-to-end: power on → joins WiFi → app installs → enrolls key → goes live

---

## The short version

- **Initial config:** power on + pick WiFi. The rest is automatic (KME → MDM →
  key enroll → device-config).
- **Updates:** app via MDM, config/commands via signed `/v1/device-config`, OS
  pinned by E-FOTA — all remote.
- **Human touch only for:** unregistered devices, no-network first boot, hardware
  failure, or a rooted device — and the first three are avoidable with the
  pre-ship checklist. A rooted device is the only unrecoverable case.
