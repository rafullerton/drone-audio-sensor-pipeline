package com.connectivity.monitor

/**
 * Gauger tunables. Kept OUT of the ported [config.AppConfig] so that stays a
 * verbatim copy of Bonded's. Gauger is a passive health reporter: no capture, no
 * detection — just a slightly-slower-but-richer SoH heartbeat.
 */
object MonitorConfig {
    /** SoH cadence. Slower than the streaming phones (they report every 60 s) —
     *  richer payload, less often, so the monitor stays light. */
    const val SOH_INTERVAL_MS = 90_000L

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
}
