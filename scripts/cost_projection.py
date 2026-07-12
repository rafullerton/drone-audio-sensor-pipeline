#!/usr/bin/env python3
"""Single source of truth for the Azure-Gov cost model + the Cost_Projection
chart. Recalculated 2026-07-03; revalidated 2026-07-12 — idle baseline 10.0 -> 10.25
vCPU (+gov-worker/quarantine-watch/tracker, net of detector-8k going min=0; the
detector-owa 2.0 / detector-8k 1.5 MEMORY bumps are min=0, so they don't change the
idle baseline). Rates, the per-sensor slope, the platform fit, and the archive terms
are UNCHANGED here — revalidating those needs an Azure-Gov SKU re-price (live
pricing not fetched). GOV uplift here is 1.25; the admin status-page model uses 1.3
(reconcile).

Correction vs the 2026-06-13 model (8.0 vCPU / 16 GiB): the live drone-audio
footprint is now 10.0 vCPU / 20 GiB — the FreeTAKServer pair (-1.75) and
shaw-bridge (-0.5) are gone; the Specter 16k branch (+1.5: detector-16k +
validator-specter), gov-receiver (+0.5), and admin min 0->1 (+2.0) were added
(read via `az containerapp list` 2026-07-03). That is ~+$65/mo Gov FLAT at
every fleet size vs the 8.0 model. Backing services, the per-sensor compute
slope, and the archive term are unchanged (SKUs reconfirmed).

Run with a matplotlib venv, e.g.:
  ../yamnet-drone-detector/.venv/bin/python scripts/cost_projection.py
Writes artifacts/Cost_Projection_Azure.{svg,png} and prints the day/month/year table.
"""
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

GOV = 1.25  # Government uplift over commercial Consumption rates

# --- compute: baseline idle (flat) + measured per-sensor slope -------------
# Container Apps idle (warm min-replica) rates: $0.000008/vCPU-s, $0.000001/GiB-s
_IDLE_V = 0.000008 * 86400 * 30
_IDLE_M = 0.000001 * 86400 * 30
BASELINE_VCPU, BASELINE_GIB = 10.25, 20.5         # live drone-audio 2026-07-12 idle = sum(cpu x min-replicas), qst co-tenant excluded
BASE_IDLE_GOV = (BASELINE_VCPU * _IDLE_V + BASELINE_GIB * _IDLE_M) * GOV   # ~$259
PER_SENSOR_COMPUTE = 2.03                          # $/sensor/mo Gov (measured; unchanged)


def compute(s):
    """Flat-in-time monthly compute (Gov): idle baseline + per-sensor active."""
    return BASE_IDLE_GOV + PER_SENSOR_COMPUTE * s


# --- platform: Redis + Cosmos + ACR + Log Analytics (IoT Hub decommissioned 2026-06-20) (grows w/ fleet)
PLAT_INT, PLAT_SLOPE = 181.6, 1.343                # $/mo Gov (fit to live SKUs)


def platform(s):
    return PLAT_INT + PLAT_SLOPE * s


# --- archive: prod kept forever, Hot->Cool->Archive (grows w/ time) --------
# (@12mo, @36mo) $/mo Gov per fleet — unchanged from the validated model.
ARCH = {10: (20, 45), 100: (185, 435), 300: (550, 1310),
        500: (915, 2180), 1000: (1830, 4355)}


def archive(s, month):
    a12, a36 = ARCH[s]
    if month <= 12:
        return a12 * (month / 12.0)
    return a12 + (a36 - a12) * ((month - 12) / 24.0)


def total(s, month):
    return compute(s) + platform(s) + archive(s, month)


# --- UNTESTED scenario: pre-allocated (reserved-VM) compute at >=300 sensors -
# Assumption (NOT yet validated): above PREALLOC_THRESHOLD we stop horizontal
# Container Apps autoscale and run the whole compute footprint on a pre-allocated
# (reserved) VM pool billed FLAT 24/7. Rate anchored to docs/LLM_CONTEXT.md's 500-sensor
# crossover (~$8.3k/yr reserved at ~14.75 vCPU => ~$47/vCPU/mo Gov, ~1-yr
# reserved incl. mem/overhead). Provision vCPU = baseline + 0.02/sensor (peak
# hot-path); HA/peak headroom (~+20%) and the orchestration layer (AKS/VMSS) are
# NOT in the headline. Platform + archive are unchanged. 3-yr reservations
# (~$29/vCPU/mo Gov) would cut the compute term ~40%.
PREALLOC_THRESHOLD = 300
RESERVED_RATE = 47.0          # $/vCPU/mo Gov


def vcpu_provisioned(s):
    return BASELINE_VCPU + 0.02 * s


def compute_reserved(s):
    return vcpu_provisioned(s) * RESERVED_RATE


def total_prealloc(s, month):
    return compute_reserved(s) + platform(s) + archive(s, month)


def total_blended(s, month):
    """Consumption below the threshold, pre-allocated at/above it."""
    return total_prealloc(s, month) if s >= PREALLOC_THRESHOLD else total(s, month)


# --- day / month / year table (year-1 run-rate, archive at ~12 mo) ---------
def print_table():
    print(f"baseline idle ({BASELINE_VCPU} vCPU / {BASELINE_GIB:.0f} GiB) = ${BASE_IDLE_GOV:.0f}/mo Gov\n")
    print(f"{'Sensors':>8} {'Day':>8} {'Month':>9} {'Year':>9}   (Gov, year-1 run-rate)")
    for s in (10, 100, 300, 500, 1000):
        m = total(s, 12)            # ~steady within year 1
        print(f"{s:>8} {m/30:>7.0f}  {m:>8.0f}  {m*12/1000:>7.1f}k")
    print("\nGov = commercial x1.25. Year = 12x month (run-rate); actual year-1 is "
          "~5-10% lower at large fleets because archive ramps from $0, and the "
          "3-year run-rate is higher as prod archive accumulates.")

    print(f"\n--- BLENDED: consumption <{PREALLOC_THRESHOLD}, PRE-ALLOCATED VMs "
          f">={PREALLOC_THRESHOLD} (UNTESTED, ${RESERVED_RATE:.0f}/vCPU/mo Gov) ---")
    print(f"{'Sensors':>8} {'Day':>8} {'Month':>9} {'Year':>9} {'mode':>13} {'vs consum.':>11}")
    for s in (10, 100, 300, 500, 1000):
        m = total_blended(s, 12)
        mode = "pre-alloc" if s >= PREALLOC_THRESHOLD else "consumption"
        delta = total_blended(s, 12) - total(s, 12)
        d = f"{delta:+.0f}/mo" if s >= PREALLOC_THRESHOLD else "—"
        print(f"{s:>8} {m/30:>7.0f}  {m:>8.0f}  {m*12/1000:>7.1f}k {mode:>13} {d:>11}")


# --- chart: one panel per fleet, Compute / Archive / Total vs months --------
def make_chart():
    fleets = [10, 100, 300, 500, 1000]
    months = np.arange(0, 37)
    fig, axes = plt.subplots(1, 5, figsize=(18, 4.2), sharex=True)
    C_COMPUTE, C_ARCH, C_TOTAL = "#1A73E8", "#E8710A", "#188038"
    for ax, f in zip(axes, fleets):
        comp = np.full_like(months, compute(f), dtype=float)
        arch = np.array([archive(f, m) for m in months])
        tot = np.array([total(f, m) for m in months])
        ax.plot(months, tot, color=C_TOTAL, lw=2.4, label="Total")
        ax.plot(months, comp, color=C_COMPUTE, lw=1.8, ls="--", label="Compute (flat)")
        ax.plot(months, arch, color=C_ARCH, lw=1.8, label="Archive")
        ax.fill_between(months, 0, arch, color=C_ARCH, alpha=0.08)
        ax.set_title(f"{f:,} sensors", fontsize=12, fontweight="bold")
        ax.set_xlabel("months in operation", fontsize=9)
        ax.set_xlim(0, 36); ax.set_ylim(bottom=0)
        ax.grid(alpha=0.25)
        y12 = total(f, 12)
        ax.annotate(f"${y12:,.0f}/mo\n(yr-1)", xy=(12, y12), xytext=(13, y12 * 0.62),
                    fontsize=8, color=C_TOTAL,
                    arrowprops=dict(arrowstyle="->", color=C_TOTAL, lw=0.8))
        if f == fleets[0]:
            ax.set_ylabel("USD / month (Azure Gov)", fontsize=9)
            ax.legend(fontsize=8, loc="upper left")
    fig.suptitle("Drone-Audio Sensor — Azure Government monthly cost vs fleet size & time "
                 f"({BASELINE_VCPU} vCPU baseline, revalidated 2026-07-12)", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.95])
    fig.savefig("artifacts/Cost_Projection_Azure.svg")
    fig.savefig("artifacts/Cost_Projection_Azure.png", dpi=130)
    print("\nwrote artifacts/Cost_Projection_Azure.svg + .png")


def make_chart_prealloc():
    """Separate chart for the UNTESTED pre-allocated (reserved-VM) scenario,
    fleets at/above the threshold. Consumption Total shown as a faint reference."""
    fleets = [300, 500, 1000]
    months = np.arange(0, 37)
    fig, axes = plt.subplots(1, 3, figsize=(12, 4.4), sharex=True)
    C_COMPUTE, C_ARCH, C_TOTAL, C_REF = "#9334E6", "#E8710A", "#188038", "#9AA0A6"
    for ax, f in zip(axes, fleets):
        comp = np.full_like(months, compute_reserved(f), dtype=float)
        arch = np.array([archive(f, m) for m in months])
        tot = np.array([total_prealloc(f, m) for m in months])
        ref = np.array([total(f, m) for m in months])     # consumption, for reference
        ax.plot(months, ref, color=C_REF, lw=1.4, ls=":", label="Total — consumption (ref)")
        ax.plot(months, tot, color=C_TOTAL, lw=2.4, label="Total — pre-allocated")
        ax.plot(months, comp, color=C_COMPUTE, lw=1.8, ls="--",
                label=f"Compute (reserved VMs, {vcpu_provisioned(f):.0f} vCPU)")
        ax.plot(months, arch, color=C_ARCH, lw=1.8, label="Archive")
        ax.fill_between(months, 0, arch, color=C_ARCH, alpha=0.08)
        ax.set_title(f"{f:,} sensors", fontsize=12, fontweight="bold")
        ax.set_xlabel("months in operation", fontsize=9)
        ax.set_xlim(0, 36); ax.set_ylim(bottom=0); ax.grid(alpha=0.25)
        y12 = total_prealloc(f, 12); save = total(f, 12) - y12
        ax.annotate(f"${y12:,.0f}/mo\n(saves ${save:,.0f}/mo)", xy=(12, y12),
                    xytext=(13, y12 * 0.55), fontsize=8, color=C_TOTAL,
                    arrowprops=dict(arrowstyle="->", color=C_TOTAL, lw=0.8))
        if f == fleets[0]:
            ax.set_ylabel("USD / month (Azure Gov)", fontsize=9)
            ax.legend(fontsize=7.5, loc="upper left")
    fig.suptitle("UNTESTED scenario — pre-allocated reserved-VM compute at >=300 sensors "
                 f"(${RESERVED_RATE:.0f}/vCPU/mo Gov, 1-yr reserved)", fontsize=12, fontweight="bold")
    fig.tight_layout(rect=[0, 0, 1, 0.94])
    fig.savefig("artifacts/Cost_Projection_Azure_PreAllocated.svg")
    fig.savefig("artifacts/Cost_Projection_Azure_PreAllocated.png", dpi=130)
    print("wrote artifacts/Cost_Projection_Azure_PreAllocated.svg + .png")


if __name__ == "__main__":
    print_table()
    make_chart()
    make_chart_prealloc()
