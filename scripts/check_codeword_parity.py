#!/usr/bin/env python3
"""Drift guard for the site-normalization + org mapping, duplicated across three
services with no shared import (different Docker build contexts):

  * admin     — admin/src/admin/site.py            (reads/filters detections by org)
  * ingest    — ingest/src/ingest/codewords.py     (stamps the edge "Cask" path)
  * validator — validator/src/validator/site_norm.py (stamps the Phantom/GANON path)

The confirm/upsert paths stamp each detection with a normalized site + owning org
so the admin can filter by org SERVER-SIDE. RBAC is the ONLY isolation on the
shared Cosmos `detections` container (docs/RBAC_ABAC_KEYCLOAK_DESIGN.md §14.3), so
a drift between how a detection is STAMPED and how the admin READS org is a
cross-org leak. This guard asserts all three copies agree — not just on the data
(SITE_CODEWORDS / SITE_ORG / DEFAULT_ORG) but BEHAVIORALLY: a golden vector of
(site, device_id, origin) inputs must produce identical normalize_site + org_for
on every copy. Run in CI (python-check.yml) and locally; exits non-zero on drift.

Each source file is dependency-free (only ``from __future__``), so it's loaded in
isolation via importlib (executes just that file — no package __init__, no service
dependency graph). To add/rename a site or org: edit all three files together and
this guard keeps them honest.
"""
from __future__ import annotations

import ast
import importlib.util
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
SOURCES = {
    "admin": ROOT / "admin" / "src" / "admin" / "site.py",
    "ingest": ROOT / "ingest" / "src" / "ingest" / "codewords.py",
    "validator": ROOT / "validator" / "src" / "validator" / "site_norm.py",
}

# Golden vector: representative real inputs (incl. the messy raw sites detection
# docs actually carry) + edge cases. Doubles as documentation of the mapping.
# (site, device_id, origin) -> exercised through normalize_site on every copy.
VECTOR = [
    ("ARGOS - Shaw AFB / Sumter SC cluster, sensor SH009", "ARGOS-SH009", "argos"),
    ("Shaw", "SH012", "gov"),
    ("Patrick (phone 3)", "PATRICK-003", "device"),
    ("", "PATRICK-009", "device"),
    ("Camp Lejeune", "LEJEUNE-001", "device"),
    ("", "MESO-005", "device"),           # legacy Camp Lejeune codeword
    ("Kuwait", "MV1234", "gov"),
    ("Jordan", "MV2001", "gov"),
    ("Israel", "MV3002", "gov"),
    ("Germany", "MV4003", "gov"),
    ("Saudi Arabia", "MV5004", "gov"),
    ("Palestinian Territories", "MV6005", "gov"),
    ("Iraq", "MV7006", "gov"),            # unmapped OCONUS -> DEFAULT_ORG (both agree)
    ("Honolulu", "HNL01", "gov"),
    ("", "HNL42", "gov"),
    ("Null Island", "MV9007", "gov"),
    ("", "WEBCAM-1", "webcam"),
    ("", "SIM-7", "sim"),
    ("", "BENCH-2", "device"),
    ("", "BLANTONS-002", "sim"),
    (None, None, None),
    ("", "", ""),
]
# Extra bare-site inputs for org_for (as the admin derives org from a normalized
# site string alone, e.g. filter_by_org).
ORG_SITES = ["Shaw", "Camp Lejeune", "Patrick", "Kuwait", "Jordan", "Honolulu",
             "Null Island", "R&D", "—", "Iraq", "", None]


def load(name: str, path: pathlib.Path):
    if not path.exists():
        raise SystemExit(f"missing normalization source: {path}")
    spec = importlib.util.spec_from_file_location(f"_parity_{name}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def ast_dict(path: pathlib.Path, name: str) -> dict:
    """Extract a top-level dict literal ``name`` from a file via AST — without
    importing it (admin/server.py pulls the whole admin dependency graph)."""
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == name for t in node.targets):
            return ast.literal_eval(node.value)
    raise SystemExit(f"{name} not found in {path}")


def main() -> int:
    mods = {name: load(name, p) for name, p in SOURCES.items()}
    names = list(mods)
    ref = names[0]
    errors: list[str] = []

    # 1. Data maps identical across all copies.
    for attr in ("SITE_CODEWORDS", "SITE_ORG", "DEFAULT_ORG"):
        base = getattr(mods[ref], attr)
        for other in names[1:]:
            val = getattr(mods[other], attr, "<missing>")
            if val != base:
                errors.append(f"{attr}: {ref}={base!r} != {other}={val!r}")

    # 2. normalize_site agrees on every vector input.
    for site, dev, origin in VECTOR:
        base = mods[ref].normalize_site(site, dev, origin)
        for other in names[1:]:
            val = mods[other].normalize_site(site, dev, origin)
            if val != base:
                errors.append(
                    f"normalize_site({site!r},{dev!r},{origin!r}): "
                    f"{ref}={base!r} != {other}={val!r}")

    # 3. org_for agrees — both on normalize_site outputs AND bare site strings.
    org_inputs = [mods[ref].normalize_site(s, d, o) for s, d, o in VECTOR] + ORG_SITES
    for site in org_inputs:
        base = mods[ref].org_for(site)
        for other in names[1:]:
            val = mods[other].org_for(site)
            if val != base:
                errors.append(f"org_for({site!r}): {ref}={base!r} != {other}={val!r}")

    # 4. load_site_registry: an admin-created site (Redis `sites:registry`) must
    #    route identically on all three copies — a drift here lands a new site in
    #    the wrong org. Also assert hardcoded-wins and idempotent reset. Run LAST:
    #    it mutates module globals (steps 1-3 test the pristine hardcoded baseline).
    baseline_cw = {n: dict(getattr(mods[n], "SITE_CODEWORDS")) for n in names}
    baseline_org = {n: dict(getattr(mods[n], "SITE_ORG")) for n in names}
    SAMPLE_SITES = {
        "Fort Example": {"codeword": "FTEXAMPLE", "org": "Marine"},
        "Outpost Zulu": {"codeword": "ZULU", "org": "Jackalope"},
        "Patrick": {"codeword": "HACKED", "org": "Jackalope"},  # hardcoded MUST win
    }
    SAMPLE_ORGS = ["Marine", "Jackalope", "NewOrg", ""]
    missing = [n for n in names if not callable(getattr(mods[n], "load_site_registry", None))]
    if missing:
        errors.append(f"load_site_registry missing on: {', '.join(missing)}")
    else:
        for n in names:
            mods[n].load_site_registry(SAMPLE_SITES, SAMPLE_ORGS)
        # 4a. data maps still identical with the registry merged in.
        for attr in ("SITE_CODEWORDS", "SITE_ORG"):
            base = getattr(mods[ref], attr)
            for other in names[1:]:
                val = getattr(mods[other], attr)
                if val != base:
                    errors.append(f"[registry] {attr}: {ref}={base!r} != {other}={val!r}")
        # 4b. new site routes identically through normalize_site + org_for.
        reg_vec = [("Fort Example", "FTEXAMPLE-001", "device"),
                   ("", "ZULU-9", "device"),
                   ("Fort Example", None, None),
                   ("Outpost Zulu", None, None)]
        for site, dev, origin in reg_vec:
            base = mods[ref].normalize_site(site, dev, origin)
            for other in names[1:]:
                val = mods[other].normalize_site(site, dev, origin)
                if val != base:
                    errors.append(
                        f"[registry] normalize_site({site!r},{dev!r},{origin!r}): "
                        f"{ref}={base!r} != {other}={val!r}")
        for site in ("Fort Example", "Outpost Zulu", "Patrick"):
            base = mods[ref].org_for(site)
            for other in names[1:]:
                val = mods[other].org_for(site)
                if val != base:
                    errors.append(f"[registry] org_for({site!r}): {ref}={base!r} != {other}={val!r}")
        # 4c. registry actually took effect (else the test above is vacuous).
        if mods[ref].SITE_CODEWORDS.get("Fort Example") != "FTEXAMPLE":
            errors.append("[registry] Fort Example codeword not applied")
        if mods[ref].org_for("Fort Example") != "Marine":
            errors.append("[registry] Fort Example org not applied")
        # 4d. hardcoded site never overridden by a registry collision.
        if mods[ref].SITE_CODEWORDS.get("Patrick") != baseline_cw[ref].get("Patrick"):
            errors.append("[registry] hardcoded Patrick codeword was overridden")
        if mods[ref].org_for("Patrick") != baseline_org[ref].get("Patrick", mods[ref].DEFAULT_ORG):
            errors.append("[registry] hardcoded Patrick org was overridden")
        # 4e. idempotent reset: an empty reload restores the hardcoded baseline.
        for n in names:
            mods[n].load_site_registry()
        for n in names:
            if getattr(mods[n], "SITE_CODEWORDS") != baseline_cw[n]:
                errors.append(f"[registry] {n}: SITE_CODEWORDS not restored after empty reload")
            if getattr(mods[n], "SITE_ORG") != baseline_org[n]:
                errors.append(f"[registry] {n}: SITE_ORG not restored after empty reload")

    # 5. Known-kit monitor->station map: ingest.soh_history.KNOWN_KIT must mirror the
    #    gov_id column of admin.server._RD_MATCH (bench -> (gov_id, region)). A drift
    #    attributes a Bench/Gauger monitor's SoH to the wrong sensor (or misses it).
    try:
        rd = ast_dict(ROOT / "admin" / "src" / "admin" / "server.py", "_RD_MATCH")
        kit = ast_dict(ROOT / "ingest" / "src" / "ingest" / "soh_history.py", "KNOWN_KIT")
        expect = {bench: gm[0] for bench, gm in rd.items()}
        if kit != expect:
            errors.append(f"KNOWN_KIT != admin _RD_MATCH gov map: ingest={kit} admin={expect}")
    except Exception as e:  # noqa: BLE001
        errors.append(f"known-kit parity check failed: {e}")

    if errors:
        print("DRIFT: site normalization / org / known-kit mapping disagrees across services",
              file=sys.stderr)
        for e in errors[:40]:
            print(f"  {e}", file=sys.stderr)
        if len(errors) > 40:
            print(f"  … and {len(errors) - 40} more", file=sys.stderr)
        return 1

    print(f"OK: site_norm + org + registry + known-kit in sync across {len(SOURCES)} "
          f"services ({len(getattr(mods[ref], 'SITE_CODEWORDS'))} sites, "
          f"{len(VECTOR)} vectors, {len(set(org_inputs))} org inputs)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
