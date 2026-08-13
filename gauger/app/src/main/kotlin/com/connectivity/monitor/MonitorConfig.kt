package com.connectivity.monitor

/**
 * Gauger tunables. Kept OUT of the ported [config.AppConfig] so that stays a
 * verbatim copy of Bonded's. Gauger is a passive health reporter: no capture, no
 * detection — just a slightly-slower-but-richer SoH heartbeat.
 */
object MonitorConfig {
    /** Adaptive SoH cadence. The monitor is nearly silent when the phone is cool
     *  (idle) and automatically bursts to a fast rate when it's heating up — so it
     *  costs almost nothing in steady state but captures the overheating event at
     *  high resolution exactly when it matters. Both intervals are overridable via
     *  the signed device-config (`soh_idle_s` / `soh_hot_s`) with no rebuild. */
    // GG 1.22: idle cadence 5 min -> 1 min. The heartbeat now also carries the
    // magnetometer delivery (one compressed frame per beat), so the interval is the
    // mag frame length too — 5-minute frames would mean holding 15k samples and
    // losing up to 5 minutes of data on a failed delivery.
    const val SOH_INTERVAL_IDLE_MS = 60_000L    // 1 min — cool / healthy
    const val SOH_INTERVAL_HOT_MS = 45_000L     // 45 s — heating up

    /** "Hot" triggers (any one): thermal status past nominal, hot battery, or low
     *  thermal headroom. Deliberately sensitive — the point is to catch the ramp
     *  early, and the fast rate also flushes the throttle log before it can overflow. */
    const val HOT_BATTERY_TEMP_DECIC = 400       // 40.0 °C
    const val HOT_THERMAL_HEADROOM = 0.9         // ≥0.9 → approaching throttle

    /** Store-and-forward: cap the on-disk SoH spool so a long outage can't fill
     *  storage. Oldest entries are dropped past the cap. Each SoH line is ~1–2 KB,
     *  so 5000 lines ≈ a week of offline buffering at the 90 s cadence. */
    const val SPOOL_MAX_LINES = 5000

    /** Bounded in-memory log of thermal-throttle transitions ("phone turning
     *  things off") carried in each SoH so the operator sees the cascade. */
    const val THROTTLE_LOG_MAX = 24

    /** How often to compute a FRESH location fix (the only location work that
     *  costs power). Every heartbeat attaches the free cached last-known + its
     *  fix age; this slow timer refreshes the cache so it doesn't go stale/null on
     *  a fixed monitor that no other app requests location from. Fixed sensors
     *  don't move, so this is deliberately rare. */
    const val LOCATION_REFRESH_MS = 6L * 3_600_000L   // 6 h

    /** Give up a single-shot fix after this long so GPS never stays powered. */
    const val LOCATION_FIX_TIMEOUT_MS = 45_000L

    // ---- Magnetometer (GG 1.22) ----
    /** Capture rate. 50 Hz x 3 axes is a real time series, not telemetry: it ships
     *  as one gzipped int16 frame per heartbeat, NOT as SoH JSON fields. */
    const val MAG_RATE_HZ = 50
    /** Upper bound accepted from the signed config (`mag_rate_hz`). Also sizes the
     *  in-memory ring, so raising it costs memory even at a lower running rate. */
    const val MAG_RATE_HZ_MAX = 100
    /** int16 counts per microtesla: 0.01 uT/LSB -> +/-327 uT, ~30x finer than the
     *  sensor's own noise floor, so the quantisation is lossless in practice. */
    const val MAG_SCALE = 100.0f
    /** Seconds of samples held in RAM. One frame is delivered per heartbeat (60 s),
     *  so this is ~5 failed deliveries of headroom before the oldest samples are
     *  overwritten — and overwrites are COUNTED into `dropped_samples`, never silent.
     *  At the max rate this is 100 Hz * 300 s * 3 axes * 2 B = 180 KB. */
    const val MAG_BUFFER_SECONDS = 300
    /** Delivery interval in seconds; caps the hardware batch window (batching for
     *  longer than we ship adds latency and buys nothing). Keep in step with
     *  [SOH_INTERVAL_IDLE_MS]. */
    const val MAG_DELIVERY_SECONDS = 60
    /** Fraction of the sensor FIFO we are willing to fill before a flush. The FIFO
     *  is shared with other batching apps and an overrun is SILENT loss in hardware,
     *  so only half of the guaranteed reservation is used. */
    const val MAG_FIFO_MARGIN = 0.5

    // ---- Early post-boot locate ----
    // A fixed monitor that just rebooted (e.g. after an OTA) has an empty
    // last-known cache and won't refresh a fix for 6 h, so the admin sees no
    // position for hours. And the steady-state refresh prefers low-power NETWORK,
    // which may never resolve on a bench with no Wi-Fi geolocation. So on startup
    // we make a few GPS-first, timeboxed attempts within the first 5 minutes and
    // push an immediate SoH the moment a fix lands — then the 6 h cadence takes over.
    /** Wait this long after boot before the first early-locate attempt (let
     *  enrollment + the first uplink settle so the fix rides out on a live path). */
    const val EARLY_LOCATE_FIRST_DELAY_MS = 20_000L      // 20 s
    /** Retry the early GPS fix on this cadence until one lands or the window closes. */
    const val EARLY_LOCATE_RETRY_MS = 60_000L            // 1 min
    /** Stop the early-locate attempts after this long — the point is "promptly",
     *  not "forever"; the 6 h refresh owns the long tail. */
    const val EARLY_LOCATE_WINDOW_MS = 5L * 60_000L      // 5 min
}
