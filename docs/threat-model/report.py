#!/usr/bin/env python3
"""Emit a Markdown threat register from a Threat Dragon v2 model.
Usage: python3 report.py drone-audio-threat-model.json THREATS.md"""
import json, sys

model = json.load(open(sys.argv[1] if len(sys.argv) > 1 else "drone-audio-threat-model.json"))
out = sys.argv[2] if len(sys.argv) > 2 else "THREATS.md"
cells = model["detail"]["diagrams"][0]["cells"]
els = [c for c in cells if c.get("shape") in ("process", "store", "actor")]

STRIDE = ["Spoofing", "Tampering", "Repudiation", "Information disclosure",
          "Denial of service", "Elevation of privilege"]
ABBR = {s: s[0] for s in STRIDE}
TYPE = {"process": "Process", "store": "Store", "actor": "Actor"}
SEVMARK = {"High": "🔴 High", "Medium": "🟠 Medium", "Low": "⚪ Low"}

def nm(c): return c["data"]["name"].replace("\n", " ")

L = []
L.append(f"# Threat Register — {model['summary']['title']}")
L.append("")
L.append(f"_Generated from `{sys.argv[1] if len(sys.argv)>1 else 'drone-audio-threat-model.json'}` "
         "(`python3 report.py`). This is the threat list that lives behind the diagram — "
         "in Threat Dragon you see it per-element in the side panel; here it is flattened._")
L.append("")

with_threats = [c for c in els if c["data"].get("threats")]
total = sum(len(c["data"]["threats"]) for c in els)
L.append(f"**{total} threats across {len(with_threats)} elements.** Coverage matrix (● = threat of that "
         "STRIDE type on the element):")
L.append("")
L.append("| Element | " + " | ".join(ABBR[s] for s in STRIDE) + " |")
L.append("|" + "---|" * (len(STRIDE) + 1))
for c in with_threats:
    types = {t["type"] for t in c["data"]["threats"]}
    row = " | ".join("●" if s in types else "" for s in STRIDE)
    L.append(f"| {nm(c)} | {row} |")
L.append("")
L.append("<sub>S = Spoofing · T = Tampering · R = Repudiation · I = Information disclosure · "
         "D = Denial of service · E = Elevation of privilege</sub>")
L.append("")
L.append("---")
L.append("")

n = 0
for c in with_threats:
    L.append(f"## {nm(c)}  <sub>({TYPE[c['shape']]})</sub>")
    L.append("")
    L.append("| # | STRIDE | Severity | Threat | Mitigation | Status |")
    L.append("|---|---|---|---|---|---|")
    for t in c["data"]["threats"]:
        n += 1
        L.append(f"| {t.get('number', n)} | {t['type']} | {SEVMARK.get(t['severity'], t['severity'])} "
                 f"| {t['title']} | {t['mitigation']} | {t['status']} |")
    L.append("")

open(out, "w").write("\n".join(L))
print(f"wrote {out}: {total} threats, {len(with_threats)} elements")
