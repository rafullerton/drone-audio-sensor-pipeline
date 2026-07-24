#!/usr/bin/env python3
"""Render a Threat Dragon v2 model to a standalone SVG (DFD shapes + flows + boundaries
+ per-element threat-count badges). Usage: python3 render.py model.json out.svg"""
import json, sys, html

model = json.load(open(sys.argv[1] if len(sys.argv) > 1 else "drone-audio-threat-model.json"))
out = sys.argv[2] if len(sys.argv) > 2 else "diagram.svg"
cells = model["detail"]["diagrams"][0]["cells"]
nodes = {c["id"]: c for c in cells if c.get("shape") in ("process", "store", "actor")}
flows = [c for c in cells if c.get("shape") == "flow"]
bounds = [c for c in cells if c.get("shape") == "trust-boundary-curve"]

# canvas extents
xs, ys = [], []
for c in nodes.values():
    xs += [c["position"]["x"], c["position"]["x"] + c["size"]["width"]]
    ys += [c["position"]["y"], c["position"]["y"] + c["size"]["height"]]
for b in bounds:
    for p in [b["source"], b["target"], *b["vertices"]]:
        xs.append(p["x"]); ys.append(p["y"])
PAD = 60
minx, miny, maxx, maxy = min(xs) - PAD, min(ys) - PAD, max(xs) + PAD, max(ys) + PAD
W, H = maxx - minx, maxy - miny

def esc(s): return html.escape(str(s))
def center(c): p, s = c["position"], c["size"]; return (p["x"] + s["width"] / 2, p["y"] + s["height"] / 2)

def box_edge(c, tx, ty):
    """point where the line from node center toward (tx,ty) leaves the node box."""
    cx, cy = center(c); w, h = c["size"]["width"] / 2 + 4, c["size"]["height"] / 2 + 4
    dx, dy = tx - cx, ty - cy
    if dx == 0 and dy == 0: return cx, cy
    sx = w / abs(dx) if dx else 1e9
    sy = h / abs(dy) if dy else 1e9
    s = min(sx, sy)
    return cx + dx * s, cy + dy * s

SEV = {"High": "#c0392b", "Medium": "#e67e22", "Low": "#7f8c8d"}
ABBR_T = {"Spoofing": "S", "Tampering": "T", "Repudiation": "R",
          "Information disclosure": "I", "Denial of service": "D", "Elevation of privilege": "E"}
def badge_color(threats):
    for sev in ("High", "Medium", "Low"):
        if any(t["severity"] == sev for t in threats): return SEV[sev]
    return "#7f8c8d"

P = []
P.append(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{minx} {miny} {W} {H}" '
         f'font-family="system-ui,Segoe UI,Helvetica,Arial,sans-serif">')
P.append('<defs><marker id="ah" markerWidth="10" markerHeight="10" refX="8" refY="3" orient="auto">'
         '<path d="M0,0 L8,3 L0,6 z" fill="#5f6368"/></marker></defs>')
P.append(f'<rect x="{minx}" y="{miny}" width="{W}" height="{H}" fill="#ffffff"/>')
P.append(f'<text x="{minx+24}" y="{miny+34}" font-size="22" font-weight="700" fill="#202124">'
         f'{esc(model["summary"]["title"])} — STRIDE data flow</text>')
P.append(f'<text x="{minx+24}" y="{miny+54}" font-size="12" fill="#5f6368">OWASP Threat Dragon model · '
         f'{len(nodes)} elements · {len(flows)} flows · {len(bounds)} trust boundaries · '
         f'numbered chips = individual threats (see THREATS.md), colored by severity · rendered from the .json</text>')

# trust boundaries (dashed red curves)
for b in bounds:
    pts = [b["source"], *b["vertices"], b["target"]]
    d = "M " + " L ".join(f'{p["x"]},{p["y"]}' for p in pts)
    P.append(f'<path d="{d}" fill="none" stroke="#c0392b" stroke-width="2" stroke-dasharray="10 6" opacity="0.8"/>')
    mid = pts[len(pts) // 2]
    P.append(f'<text x="{mid["x"]+6}" y="{mid["y"]}" font-size="12" font-style="italic" fill="#c0392b" '
             f'font-weight="600">{esc(b["data"]["name"])}</text>')

# flows
for f in flows:
    s = nodes.get(f["source"]["cell"]); t = nodes.get(f["target"]["cell"])
    if not s or not t: continue
    scx, scy = center(s); tcx, tcy = center(t)
    x1, y1 = box_edge(s, tcx, tcy); x2, y2 = box_edge(t, scx, scy)
    P.append(f'<line x1="{x1:.0f}" y1="{y1:.0f}" x2="{x2:.0f}" y2="{y2:.0f}" stroke="#5f6368" '
             f'stroke-width="1.3" marker-end="url(#ah)" opacity="0.75"/>')
    lbl = f["data"]["name"]
    if lbl:
        mx, my = (x1 + x2) / 2, (y1 + y2) / 2
        w = 6.0 * len(lbl)
        P.append(f'<rect x="{mx-w/2:.0f}" y="{my-8:.0f}" width="{w:.0f}" height="14" rx="3" '
                 f'fill="#ffffff" opacity="0.82"/>')
        P.append(f'<text x="{mx:.0f}" y="{my+2:.0f}" font-size="9" fill="#3c4043" '
                 f'text-anchor="middle">{esc(lbl)}</text>')

FILL = {"process": "#e8f0fe", "store": "#fef7e0", "actor": "#eceff1"}
STROKE = {"process": "#1a73e8", "store": "#f29900", "actor": "#5f6368"}
# nodes
for c in nodes.values():
    p, sz = c["position"], c["size"]; x, y, w, h = p["x"], p["y"], sz["width"], sz["height"]
    cx, cy = center(c); typ = c["shape"]
    if typ == "process":       # ellipse
        P.append(f'<ellipse cx="{cx}" cy="{cy}" rx="{w/2}" ry="{h/2}" fill="{FILL[typ]}" '
                 f'stroke="{STROKE[typ]}" stroke-width="1.6"/>')
    elif typ == "store":       # open box (top+bottom rules)
        P.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" fill="{FILL[typ]}" stroke="none"/>')
        P.append(f'<line x1="{x}" y1="{y}" x2="{x+w}" y2="{y}" stroke="{STROKE[typ]}" stroke-width="2"/>')
        P.append(f'<line x1="{x}" y1="{y+h}" x2="{x+w}" y2="{y+h}" stroke="{STROKE[typ]}" stroke-width="2"/>')
    else:                      # actor rectangle
        P.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="3" fill="{FILL[typ]}" '
                 f'stroke="{STROKE[typ]}" stroke-width="1.6"/>')
    lines = c["data"]["name"].split("\n")
    ty0 = cy - (len(lines) - 1) * 6.5
    for i, ln in enumerate(lines):
        P.append(f'<text x="{cx}" y="{ty0 + i*13:.0f}" font-size="11" font-weight="600" '
                 f'fill="#202124" text-anchor="middle" dominant-baseline="middle">{esc(ln)}</text>')
    th = c["data"].get("threats") or []
    if th:
        bx, by = x + w, y
        P.append(f'<circle cx="{bx}" cy="{by}" r="11" fill="{badge_color(th)}" stroke="#fff" stroke-width="1.5"/>')
        P.append(f'<text x="{bx}" y="{by+1}" font-size="11" font-weight="700" fill="#fff" '
                 f'text-anchor="middle" dominant-baseline="middle">{len(th)}</text>')
        # numbered severity chips beneath the element — each maps to THREATS.md by number
        cw = len(th) * 21; sx = cx - cw / 2 + 10.5; chy = y + h + 13
        for k, t in enumerate(th):
            dx = sx + k * 21
            P.append(f'<circle cx="{dx:.0f}" cy="{chy}" r="8.5" fill="{SEV[t["severity"]]}" '
                     f'stroke="#fff" stroke-width="1"/>')
            P.append(f'<text x="{dx:.0f}" y="{chy+1}" font-size="9" font-weight="700" fill="#fff" '
                     f'text-anchor="middle" dominant-baseline="middle">{t.get("number","")}</text>')
            P.append(f'<text x="{dx+11:.0f}" y="{chy+1}" font-size="7.5" fill="#3c4043" '
                     f'dominant-baseline="middle">{ABBR_T[t["type"]]}</text>')

# legend
lx, ly = minx + 24, maxy - 44
items = [("Process", "#e8f0fe", "#1a73e8", "ellipse"), ("Data store", "#fef7e0", "#f29900", "store"),
         ("External actor", "#eceff1", "#5f6368", "rect"), ("Trust boundary", None, "#c0392b", "dash")]
P.append(f'<text x="{lx}" y="{ly-10}" font-size="11" font-weight="700" fill="#3c4043">Legend</text>')
ox = lx
for name, fill, stroke, kind in items:
    if kind == "ellipse": P.append(f'<ellipse cx="{ox+10}" cy="{ly+6}" rx="12" ry="8" fill="{fill}" stroke="{stroke}" stroke-width="1.5"/>')
    elif kind == "store":
        P.append(f'<rect x="{ox-2}" y="{ly-2}" width="24" height="16" fill="{fill}"/>')
        P.append(f'<line x1="{ox-2}" y1="{ly-2}" x2="{ox+22}" y2="{ly-2}" stroke="{stroke}" stroke-width="2"/>')
        P.append(f'<line x1="{ox-2}" y1="{ly+14}" x2="{ox+22}" y2="{ly+14}" stroke="{stroke}" stroke-width="2"/>')
    elif kind == "rect": P.append(f'<rect x="{ox-2}" y="{ly-2}" width="24" height="16" rx="2" fill="{fill}" stroke="{stroke}" stroke-width="1.5"/>')
    else: P.append(f'<line x1="{ox-2}" y1="{ly+6}" x2="{ox+22}" y2="{ly+6}" stroke="{stroke}" stroke-width="2" stroke-dasharray="8 5"/>')
    P.append(f'<text x="{ox+30}" y="{ly+10}" font-size="11" fill="#3c4043">{name}</text>')
    ox += 40 + 7.2 * len(name)
P.append(f'<circle cx="{ox+8}" cy="{ly+6}" r="9" fill="#c0392b"/><text x="{ox+8}" y="{ly+7}" font-size="10" '
         f'font-weight="700" fill="#fff" text-anchor="middle" dominant-baseline="middle">N</text>')
P.append(f'<text x="{ox+22}" y="{ly+10}" font-size="11" fill="#3c4043">threat count (color = max severity)</text>')

P.append('</svg>')
open(out, "w").write("\n".join(P))
print(f"wrote {out}  ({W}x{H})")
