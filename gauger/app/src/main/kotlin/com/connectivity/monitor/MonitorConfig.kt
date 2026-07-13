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
}
