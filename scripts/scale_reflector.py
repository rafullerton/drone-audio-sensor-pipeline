#!/usr/bin/env python3
"""Reflect LIVE Container Apps scale (min/max/replicas) into Redis so the admin
Pipeline Status page can show real scale instead of a hardcoded 2026-06-13 snapshot.

The admin is deliberately Redis-only (no Container Apps read role), so this runs
OFF-box (launchd/cron) using the operator's `az` login and writes a Redis hash the
page reads. If this stops running, the page falls back to its static bounds and
shows the reflection as stale — no worse than before.

    scripts/.venv/bin/python scripts/scale_reflector.py     # (venv needs `redis`)

Redis: hash `pipeline:scale` {short-app-name -> {"min","max","replicas","at"}},
plus `pipeline:scale:at` = last-run epoch ms.
"""
import json
import subprocess
import sys
import time

RG = "BattleLabAFTAC"


def az(args):
    return json.loads(subprocess.check_output(["az"] + args + ["-o", "json"], text=True))


def main():
    ru = subprocess.check_output(
        ["az", "containerapp", "secret", "show", "-g", RG, "-n", "drone-audio-admin",
         "--secret-name", "redis-url", "--query", "value", "-o", "tsv"], text=True).strip()
    import redis
    r = redis.from_url(ru, decode_responses=True)
    apps = az(["containerapp", "list", "-g", RG, "--query",
               "[].{name:name,min:properties.template.scale.minReplicas,max:properties.template.scale.maxReplicas}"])
    now = int(time.time() * 1000)
    mapping = {}
    for a in apps:
        name = a["name"]
        try:
            reps = az(["containerapp", "replica", "list", "-g", RG, "-n", name, "--query", "length(@)"])
        except Exception:  # noqa: BLE001 — best-effort per app
            reps = None
        short = name[len("drone-audio-"):] if name.startswith("drone-audio-") else name
        mapping[short] = json.dumps({"min": a.get("min"), "max": a.get("max"),
                                     "replicas": reps, "at": now})
    r.hset("pipeline:scale", mapping=mapping)
    r.set("pipeline:scale:at", now)
    print(f"reflected {len(mapping)} apps at {now}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # noqa: BLE001
        print(f"ERROR {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(1)
