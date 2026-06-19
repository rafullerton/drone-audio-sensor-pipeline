# Field Phone Fleet — Provisioning, Updates & Human-Touch Cases

**Goal: touch each phone once — or never.** Ship rugged phones to the field; they
configure themselves over WiFi/cellular and stay current with **no cable and no PC**.

---

## Who does what (three layers)

| Layer | Tool | Owns |
|---|---|---|
| **Enroll** | Knox Mobile Enrollment (KME) | Auto-registers the device into the MDM at first power-on |
| **Device + app** | MDM (Knox Manage *or* Intune) | Installs our app, locks kiosk, updates the app, freezes the OS |
| **App runtime** | Azure IoT Hub | Per-device config (ingest token), health telemetry, live commands |

> One-line model: **MDM owns the device, IoT Hub owns the app.** Knox/KME only
> manages Samsung phones; IoT Hub manages every sensor type.

---

## 1. Initial configuration — zero-touch (no human after power-on)

```
 Unbox  ──▶  Power on  ──▶  Join WiFi/cellular  ──▶  [automatic from here]
                                                      │
   KME enrolls into MDM ──▶ MDM installs our app + locks kiosk ──▶
   app starts ──▶ IoT Hub pushes the per-device ingest token ──▶ sensor live
```

The only human action is **power on + pick a network**. Everything else is pushed.

---

## 2. Updates — all remote, no touch

| What changes | How it's delivered | Human needed? |
|---|---|---|
| **Our sensor app** | MDM pushes the new APK to the fleet | No |
| **Runtime config** (ingest token, settings) | IoT Hub device twin | No |
| **Live command** (reboot, set-state, etc.) | IoT Hub direct method | No |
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
| **Per-device secret rotation** | App-level | Push new token via **IoT Hub twin** — remote, no touch. |

---

## Pre-ship checklist (per batch)

- [ ] Devices registered to the **KME console** (reseller or Knox Deployment App)
- [ ] **KME profile** assigns the right MDM + WiFi profile
- [ ] **MDM policy** ready: our app (latest APK) + kiosk lockdown + reset disabled
- [ ] **Knox E-FOTA** campaign pinning the approved OS version
- [ ] **IoT Hub** device identities created + per-device ingest tokens staged
- [ ] Test one unit end-to-end: power on → joins WiFi → app installs → goes live

---

## The short version

- **Initial config:** power on + pick WiFi. The rest is automatic (KME → MDM → IoT Hub).
- **Updates:** app via MDM, config via IoT Hub, OS pinned by E-FOTA — all remote.
- **Human touch only for:** unregistered devices, no-network first boot, hardware
  failure, or a rooted device — and the first three are avoidable with the
  pre-ship checklist. A rooted device is the only unrecoverable case.
