#!/usr/bin/env python3
"""Reusable Obsidian Excalidraw incremental editing, layout, preview, and verification helper.

Drives a running Obsidian app via the official `obsidian` CLI and the
`obsidian-excalidraw-plugin` (2.30.0+ native CLI + in-plugin ExcalidrawLib/EA).
Zero third-party dependencies beyond Python 3 stdlib (optional Pillow for
compositing transparent PNGs onto light/dark preview backgrounds).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

MARKER_START = "<<<EXCALIDRAW_HELPER_JSON>>>"
MARKER_END = "<<<END_EXCALIDRAW_HELPER_JSON>>>"

PALETTE: dict[str, dict[str, str]] = {
    "green": {"bg": "#c3e8c8", "stroke": "#3b8c52", "leaf": "#4ea065"},
    "slate": {"bg": "#dee2eb", "stroke": "#5c6678", "leaf": "#5c6678"},
    "blue": {"bg": "#bddcff", "stroke": "#3375b8", "leaf": "#4d8ac9"},
    "purple": {"bg": "#d8cbfc", "stroke": "#6e52b8", "leaf": "#846ac9"},
    "amber": {"bg": "#fae6a7", "stroke": "#b88228", "leaf": "#c79238"},
    "coral": {"bg": "#f7cec5", "stroke": "#b85648", "leaf": "#c96a5d"},
    "teal": {"bg": "#b8e6e8", "stroke": "#2d868c", "leaf": "#43999e"},
}


def run_obsidian(vault: str, args: list[str], timeout: int = 45) -> str:
    cmd = ["obsidian", f"vault={vault}", *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        raise RuntimeError(f"obsidian command failed ({proc.returncode}): {' '.join(cmd[:4])}: {err}")
    return proc.stdout


def run_native_cli(vault: str, subcmd: str, params: dict[str, Any]) -> dict[str, Any]:
    argv = [f"obsidian-excalidraw-plugin:{subcmd}"]
    for k, v in params.items():
        if v is None:
            continue
        if isinstance(v, bool):
            argv.append(f"{k}={'true' if v else 'false'}")
        elif isinstance(v, (dict, list)):
            argv.append(f"{k}={json.dumps(v, ensure_ascii=False, separators=(',', ':'))}")
        else:
            argv.append(f"{k}={v}")
    out = run_obsidian(vault, argv)
    # Find last JSON object in stdout (skip any non-JSON notices)
    raw = out.strip()
    idx = raw.find("{")
    if idx < 0:
        raise RuntimeError(f"Unexpected native CLI output for :{subcmd}: {raw[:300]}")
    return json.loads(raw[idx:])


def run_eval_js(vault: str, js_code: str, timeout: int = 45) -> dict[str, Any]:
    wrapped = (
        "(async () => {\n"
        "  try {\n"
        "    return await (\n"
        + js_code.strip().rstrip(";")
        + "\n    );\n"
        "  } catch (err) {\n"
        f"    return {json.dumps(MARKER_START)} + JSON.stringify({{ok: false, error: String(err && err.stack ? err.stack : err)}}) + {json.dumps(MARKER_END)};\n"
        "  }\n"
        "})()"
    )
    fd, tmp_path = tempfile.mkstemp(prefix="exc_helper_", suffix=".js")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(wrapped)
        runner = f"eval(require('fs').readFileSync({json.dumps(tmp_path)}, 'utf8'))"
        out = run_obsidian(vault, ["eval", f"code={runner}"], timeout=timeout)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
    m_start = out.find(MARKER_START)
    m_end = out.find(MARKER_END)
    if m_start < 0 or m_end < 0 or m_end <= m_start:
        raise RuntimeError(f"eval did not return structured JSON. Output:\n{out[:1000]}")
    payload = out[m_start + len(MARKER_START) : m_end].strip()
    data = json.loads(payload)
    if isinstance(data, dict) and data.get("ok") is False and "error" in data:
        raise RuntimeError(f"In-plugin JS error:\n{data['error']}")
    return data


def get_vault_path(vault: str) -> Path:
    out = run_obsidian(vault, ["vault", "info=path"]).strip()
    # Handle possible multi-line output; pick existing path line
    for line in reversed(out.splitlines()):
        p = Path(line.strip())
        if p.exists():
            return p
    return Path(out.splitlines()[-1].strip())


def ensure_open_live(vault: str, path: str, view_id: str | None = None) -> tuple[str, str]:
    """Ensure drawing is open in a live Excalidraw view and return fresh (viewId, revision)."""
    res = run_native_cli(vault, "read", {
        "path": path,
        "view": view_id,
        "source": "auto",
        "detail": "summary",
    })
    if res.get("ok") and res.get("data", {}).get("source") == "live":
        d = res["data"]
        return d["viewId"], d["revision"]

    opened = run_native_cli(vault, "open", {"path": path, "view": view_id})
    if not opened.get("ok"):
        raise RuntimeError(f"Failed to open drawing {path}: {json.dumps(opened, ensure_ascii=False)}")
    vid = opened["data"]["viewId"]
    # Wait briefly for initial view hydration so revision stabilizes
    time.sleep(0.45)
    fresh = run_native_cli(vault, "read", {
        "path": path,
        "view": vid,
        "source": "live",
        "detail": "summary",
    })
    if not fresh.get("ok"):
        raise RuntimeError(f"Failed to read live view after open: {json.dumps(fresh, ensure_ascii=False)}")
    return fresh["data"]["viewId"], fresh["data"]["revision"]


def load_json_arg(inline: str | None, file_path: str | None) -> Any:
    if file_path:
        return json.loads(Path(file_path).read_text(encoding="utf-8"))
    if inline:
        return json.loads(inline)
    if not sys.stdin.isatty():
        return json.loads(sys.stdin.read())
    raise SystemExit("Provide JSON via --ops/--spec, --ops-file/--spec-file, or stdin.")


def resolve_theme_colors(theme: str | None, role: str = "leaf") -> dict[str, str]:
    if not theme:
        return {}
    entry = PALETTE.get(theme)
    if not entry:
        raise ValueError(f"Unknown theme '{theme}'. Valid: {', '.join(PALETTE)}")
    if role == "root":
        return {"backgroundColor": entry["bg"], "strokeColor": entry["stroke"], "strokeWidth": 1.8}
    return {"backgroundColor": "transparent", "strokeColor": entry["leaf"], "strokeWidth": 1.5}


# ---------------------------------------------------------------------------
# Subcommand: summary
# ---------------------------------------------------------------------------
def cmd_summary(args: argparse.Namespace) -> None:
    cfg = {
        "path": args.path,
        "zone": args.zone,
        "selectedOnly": args.selected_only,
    }
    js = f"""
(async () => {{
  const CFG = {json.dumps(cfg, ensure_ascii=False)};
  const leaves = app.workspace.getLeavesOfType("excalidraw").filter(l => l.view?.file?.path === CFG.path);
  let elements = [];
  let source = "disk";
  let dirty = false;
  let viewBg = null;
  let selectedIds = new Set();

  if (leaves.length > 0) {{
    source = "live";
    const view = leaves[0].view;
    dirty = !!view.dirty;
    const api = view.excalidrawAPI;
    elements = api.getSceneElements().filter(e => !e.isDeleted);
    const st = api.getAppState();
    viewBg = st.viewBackgroundColor;
    if (st.selectedElementIds) {{
      for (const [k, v] of Object.entries(st.selectedElementIds)) if (v) selectedIds.add(k);
    }}
  }} else {{
    const f = app.vault.getAbstractFileByPath(CFG.path);
    const fs = require("fs");
    const nodePath = require("path");
    const raw = f ? await app.vault.read(f) : fs.readFileSync(nodePath.join(app.vault.adapter.basePath, CFG.path), "utf8");
    const mComp = raw.match(/```compressed-json\\r?\\n([\\s\\S]*?)\\r?\\n```/);
    const mPlain = raw.match(/```json\\r?\\n([\\s\\S]*?)\\r?\\n```/);
    let scene;
    if (mComp) {{
      const ea = window.ExcalidrawAutomate;
      scene = JSON.parse(ea.decompressFromBase64(mComp[1].replace(/\\s/g, "")));
    }} else if (mPlain) {{
      scene = JSON.parse(mPlain[1]);
    }} else {{
      throw new Error("No Drawing JSON block found in " + CFG.path);
    }}
    elements = (scene.elements || []).filter(e => !e.isDeleted);
    viewBg = scene.appState?.viewBackgroundColor ?? null;
  }}

  const byId = new Map(elements.map(e => [e.id, e]));
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
  const zones = {{}};
  for (const e of elements) {{
    const x1 = e.x, y1 = e.y;
    let x2 = e.x + (e.width || 0), y2 = e.y + (e.height || 0);
    if (Array.isArray(e.points) && e.points.length) {{
      let px1 = Infinity, py1 = Infinity, px2 = -Infinity, py2 = -Infinity;
      for (const pt of e.points) {{
        px1 = Math.min(px1, e.x + pt[0]); py1 = Math.min(py1, e.y + pt[1]);
        px2 = Math.max(px2, e.x + pt[0]); py2 = Math.max(py2, e.y + pt[1]);
      }}
      minX = Math.min(minX, px1); minY = Math.min(minY, py1);
      maxX = Math.max(maxX, px2); maxY = Math.max(maxY, py2);
    }} else {{
      minX = Math.min(minX, x1); minY = Math.min(minY, y1);
      maxX = Math.max(maxX, x2); maxY = Math.max(maxY, y2);
    }}
    const z = e.customData?.excalidrawSkill?.zone;
    if (z) {{
      if (!zones[z]) zones[z] = {{ count: 0, minX: Infinity, minY: Infinity, maxX: -Infinity, maxY: -Infinity, hasSpec: false }};
      zones[z].count++;
      zones[z].minX = Math.min(zones[z].minX, x1);
      zones[z].minY = Math.min(zones[z].minY, y1);
      zones[z].maxX = Math.max(zones[z].maxX, x2);
      zones[z].maxY = Math.max(zones[z].maxY, y2);
      if (e.customData?.excalidrawSkill?.zoneSpec) zones[z].hasSpec = true;
    }}
  }}
  const bbox = elements.length ? {{
    x: Math.round(minX), y: Math.round(minY),
    width: Math.round(maxX - minX), height: Math.round(maxY - minY),
    right: Math.round(maxX), bottom: Math.round(maxY),
  }} : {{ x: 0, y: 0, width: 0, height: 0, right: 0, bottom: 0 }};

  const filtered = elements.filter(e => {{
    if (CFG.selectedOnly && !selectedIds.has(e.id)) return false;
    if (CFG.zone && e.customData?.excalidrawSkill?.zone !== CFG.zone) return false;
    return true;
  }});
  const boundTextIds = new Set();
  for (const e of filtered) {{
    if (e.type === "text" && e.containerId && byId.has(e.containerId)) boundTextIds.add(e.id);
  }}

  const shapes = [];
  const arrows = [];
  const texts = [];
  const others = [];
  for (const e of filtered) {{
    if (boundTextIds.has(e.id)) continue;
    const z = e.customData?.excalidrawSkill?.zone || null;
    const key = e.customData?.excalidrawSkill?.key || null;
    if (["rectangle", "ellipse", "diamond", "frame"].includes(e.type)) {{
      const bTxtRef = (e.boundElements || []).find(b => b.type === "text");
      const bTxt = bTxtRef ? byId.get(bTxtRef.id) : null;
      shapes.push({{
        id: e.id, type: e.type,
        x: Math.round(e.x), y: Math.round(e.y), w: Math.round(e.width), h: Math.round(e.height),
        bg: e.backgroundColor, stroke: e.strokeColor,
        textId: bTxt ? bTxt.id : null,
        text: bTxt ? bTxt.text : null,
        link: e.link || null, locked: !!e.locked, zone: z, key,
      }});
    }} else if (e.type === "arrow" || e.type === "line") {{
      const bTxtRef = (e.boundElements || []).find(b => b.type === "text");
      const bTxt = bTxtRef ? byId.get(bTxtRef.id) : null;
      arrows.push({{
        id: e.id, type: e.type,
        from: e.startBinding?.elementId || null,
        to: e.endBinding?.elementId || null,
        labelId: bTxt ? bTxt.id : null,
        label: bTxt ? bTxt.text : null,
        stroke: e.strokeColor, locked: !!e.locked, zone: z,
      }});
    }} else if (e.type === "text") {{
      texts.push({{
        id: e.id, x: Math.round(e.x), y: Math.round(e.y), w: Math.round(e.width), h: Math.round(e.height),
        text: e.text, fontSize: e.fontSize, link: e.link || null, locked: !!e.locked, zone: z,
      }});
    }} else {{
      others.push({{
        id: e.id, type: e.type,
        x: Math.round(e.x), y: Math.round(e.y), w: Math.round(e.width || 0), h: Math.round(e.height || 0),
        locked: !!e.locked, zone: z,
      }});
    }}
  }}

  const out = {{
    ok: true, path: CFG.path, source, dirty, viewBg,
    totalElements: elements.length,
    bbox,
    freeSpace: {{
      right: {{ x: bbox.right + 100, y: bbox.y }},
      bottom: {{ x: bbox.x, y: bbox.bottom + 90 }},
    }},
    zones,
    shapes, arrows, texts, others,
  }};
  return {json.dumps(MARKER_START)} + JSON.stringify(out) + {json.dumps(MARKER_END)};
}})();
"""
    data = run_eval_js(args.vault, js)
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return

    bb = data["bbox"]
    fs = data["freeSpace"]
    print(f"Canvas: {data['path']} | source={data['source']} | dirty={data['dirty']} | bg={data['viewBg']} | total={data['totalElements']}")
    print(f"BBox: ({bb['x']},{bb['y']}) {bb['width']}x{bb['height']} [right={bb['right']}, bottom={bb['bottom']}]")
    print(f"Free space suggestions: right=({fs['right']['x']},{fs['right']['y']}), bottom=({fs['bottom']['x']},{fs['bottom']['y']})")
    if data["zones"]:
        zline = ", ".join(
            f"{zk}({zv['count']} els, {round(zv['minX'])},{round(zv['minY'])}..{round(zv['maxX'])},{round(zv['maxY'])})"
            for zk, zv in data["zones"].items()
        )
        print(f"Managed zones: {zline}")

    if data["shapes"]:
        print(f"\nShapes ({len(data['shapes'])}):")
        for s in data["shapes"]:
            lbl = (s["text"] or "").replace("\n", " / ")
            meta = []
            if s["textId"]:
                meta.append(f"txt:{s['textId']}")
            if s["zone"]:
                meta.append(f"zone:{s['zone']}")
            if s["key"]:
                meta.append(f"key:{s['key']}")
            if s["locked"]:
                meta.append("LOCKED")
            if s["link"]:
                meta.append(f"link:{s['link']}")
            mstr = f" ({', '.join(meta)})" if meta else ""
            print(f"  [{s['id']}] {s['type']} ({s['x']},{s['y']} {s['w']}x{s['h']}) bg={s['bg']} st={s['stroke']} \"{lbl}\"{mstr}")

    if data["arrows"]:
        print(f"\nArrows ({len(data['arrows'])}):")
        for a in data["arrows"]:
            lbl = f" \"{(a['label'] or '').replace(chr(10), ' / ')}\" (txt:{a['labelId']})" if a["label"] else ""
            zstr = f" [zone:{a['zone']}]" if a["zone"] else ""
            print(f"  [{a['id']}] {a['from'] or '?'} -> {a['to'] or '?'}{lbl}{zstr}")

    if data["texts"]:
        print(f"\nFree texts ({len(data['texts'])}):")
        for t in data["texts"]:
            txt = (t["text"] or "").replace("\n", " / ")
            print(f"  [{t['id']}] ({t['x']},{t['y']} {t['w']}x{t['h']}) fs={t['fontSize']} \"{txt}\"")

    if data["others"]:
        print(f"\nOther elements ({len(data['others'])}):")
        for o in data["others"]:
            print(f"  [{o['id']}] {o['type']} ({o['x']},{o['y']} {o['w']}x{o['h']})")


# ---------------------------------------------------------------------------
# Subcommand: patch  (native CLI 2.30.0 atomic patch with real text measure)
# ---------------------------------------------------------------------------
def cmd_patch(args: argparse.Namespace) -> None:
    ops = load_json_arg(args.ops, args.ops_file)
    if isinstance(ops, dict) and "operations" in ops:
        ops = ops["operations"]
    if not isinstance(ops, list) or not ops:
        raise SystemExit("Patch input must be a non-empty JSON array of operations.")

    view_id, rev = ensure_open_live(args.vault, args.path, args.view)

    # Step 1: Read current live scene metrics & measure any text changes via plugin ExcalidrawLib
    prep_payload = {"path": args.path, "ops": ops, "palette": PALETTE, "allowLocked": args.allow_locked}
    prep_js = f"""
(() => {{
  const CFG = {json.dumps(prep_payload, ensure_ascii=False)};
  const leaves = app.workspace.getLeavesOfType("excalidraw").filter(l => l.view?.file?.path === CFG.path);
  if (!leaves.length) throw new Error("View not open for " + CFG.path);
  const view = leaves[0].view;
  if (view.dirty) throw new Error("View has unsaved changes (dirty=true); save or inspect before patching.");
  const els = view.excalidrawAPI.getSceneElements().filter(e => !e.isDeleted);
  const byId = new Map(els.map(e => [e.id, e]));

  function measure(text, fontSize = 16, fontFamily = 2, lineHeight = 1.25) {{
    const fontStr = ExcalidrawLib.getFontString({{ fontSize, fontFamily }});
    const m = ExcalidrawLib.measureText(text, fontStr, lineHeight);
    return {{ w: Math.ceil(m.width), h: Math.ceil(m.height) }};
  }}

  const nativeOps = [];
  const addBatch = [];
  const deferredConnects = [];
  const virtualBoxes = new Map();
  const touchedBBoxes = [];
  const skippedLocked = [];
  const collisionWarnings = [];
  const textColorFixNodes = [];

  function boxOf(idOrKey) {{
    if (virtualBoxes.has(idOrKey)) return virtualBoxes.get(idOrKey);
    const e = byId.get(idOrKey);
    if (!e) return null;
    return {{ x: e.x, y: e.y, width: e.width, height: e.height }};
  }}

  function flushAddBatch() {{
    if (addBatch.length) {{
      nativeOps.push({{ op: "add", elements: addBatch.splice(0, addBatch.length) }});
    }}
  }}

  for (const op of CFG.ops) {{
    if (op.op === "updateText") {{
      flushAddBatch();
      const target = byId.get(op.id);
      if (!target) throw new Error("updateText: element not found: " + op.id);
      let rect = null, txt = null;
      if (target.type === "text") {{
        txt = target;
        rect = target.containerId ? byId.get(target.containerId) : null;
      }} else {{
        rect = target;
        const ref = (target.boundElements || []).find(b => b.type === "text");
        txt = ref ? byId.get(ref.id) : null;
      }}
      if (!txt) throw new Error("updateText: no text element bound to " + op.id);
      if ((txt.locked || (rect && rect.locked)) && !CFG.allowLocked) {{
        skippedLocked.push(op.id);
        continue;
      }}
      const newText = String(op.text);
      const fs = op.fontSize || txt.fontSize || 16;
      const ff = op.fontFamily || txt.fontFamily || 2;
      const lh = txt.lineHeight || 1.25;
      const m = measure(newText, fs, ff, lh);
      const setTxt = {{ text: newText }};
      if (op.fontSize) setTxt.fontSize = op.fontSize;
      nativeOps.push({{ op: "update", id: txt.id, set: setTxt }});
      if (rect && op.resize !== false) {{
        const padX = op.padX ?? 22;
        const padY = op.padY ?? 12;
        const newW = Math.max(op.minWidth ?? 60, m.w + padX * 2);
        const newH = Math.max(op.minHeight ?? 36, m.h + padY * 2);
        const rectSet = {{}};
        if (Math.abs(newW - rect.width) > 2) rectSet.width = newW;
        if (Math.abs(newH - rect.height) > 2) rectSet.height = newH;
        const dw = (rectSet.width ?? rect.width) - rect.width;
        if (dw > 2 && op.anchor === "right") {{
          rectSet.x = Math.round(rect.x - dw);
        }} else if (dw > 2 && op.anchor === "center") {{
          rectSet.x = Math.round(rect.x - dw / 2);
        }}
        if (Object.keys(rectSet).length) {{
          nativeOps.push({{ op: "update", id: rect.id, set: rectSet }});
        }}
        // Detect if expanding right collides with any nearby neighbor on the right
        const newRight = (rectSet.x ?? rect.x) + (rectSet.width ?? rect.width);
        const newLeft = rectSet.x ?? rect.x;
        const newTop = rect.y, newBot = rect.y + (rectSet.height ?? rect.height);
        if (dw > 2 && op.anchor !== "right") {{
          const hitRight = els.filter(o =>
            o.id !== rect.id && o.type === "rectangle" && o.strokeStyle !== "dashed" &&
            o.x >= rect.x + rect.width - 2 && o.x < newRight + 24 &&
            o.y < newBot + 24 && (o.y + o.height) > newTop - 24
          );
          if (hitRight.length) {{
            if (op.shiftRight) {{
              // Shift colliding right-hand siblings (and their bound text) cleanly
              const shiftX = Math.round(dw + 16);
              const shiftSet = new Set();
              const queue = hitRight.map(h => h.id);
              while (queue.length) {{
                const cid = queue.shift();
                if (shiftSet.has(cid)) continue;
                shiftSet.add(cid);
                const ce = byId.get(cid);
                if (!ce || ce.locked) continue;
                nativeOps.push({{ op: "update", id: ce.id, set: {{ x: Math.round(ce.x + shiftX) }} }});
                for (const b of (ce.boundElements || [])) {{
                  if (b.type === "text") {{
                    const bt = byId.get(b.id);
                    if (bt) nativeOps.push({{ op: "update", id: bt.id, set: {{ x: Math.round(bt.x + shiftX) }} }});
                  }}
                }}
              }}
            }} else {{
              collisionWarnings.push({{
                id: rect.id, deltaW: Math.round(dw),
                collidingRightIds: hitRight.map(h => h.id),
                hint: "Re-run with shiftRight:true or anchor:'right' if space is on the left",
              }});
            }}
          }}
        }}
        touchedBBoxes.push({{ x: newLeft, y: rect.y, w: Math.max(rect.width, newW) + (op.shiftRight ? Math.max(0, dw) + 120 : 0), h: Math.max(rect.height, newH) }});
      }} else {{
        touchedBBoxes.push({{ x: txt.x, y: txt.y, w: Math.max(txt.width, m.w), h: Math.max(txt.height, m.h) }});
      }}
    }} else if (op.op === "addNode") {{
      const key = op.key || op.id || ("n" + Math.random().toString(36).slice(2, 7));
      const text = String(op.text || "");
      const fs = op.fontSize || 16;
      const ff = op.fontFamily || 2;
      const padX = op.padX ?? (op.compact ? 16 : 22);
      const padY = op.padY ?? (op.compact ? 9 : 12);
      const m = text ? measure(text, fs, ff, 1.25) : {{ w: 80, h: 20 }};
      const w = op.width || Math.max(op.minWidth ?? 64, m.w + padX * 2);
      const h = op.height || Math.max(op.minHeight ?? 38, m.h + padY * 2);
      let x = op.x, y = op.y;
      if (op.near) {{
        const ref = boxOf(op.near.id);
        if (!ref) throw new Error("addNode near target not found: " + op.near.id);
        const gap = op.near.gap ?? 44;
        const side = op.near.side || "right";
        const offsetX = op.near.offsetX ?? 0;
        const offsetY = op.near.offsetY ?? 0;
        if (side === "right") {{ x = ref.x + ref.width + gap + offsetX; y = ref.y + (ref.height - h) / 2 + offsetY; }}
        else if (side === "left") {{ x = ref.x - w - gap + offsetX; y = ref.y + (ref.height - h) / 2 + offsetY; }}
        else if (side === "bottom") {{ x = ref.x + (ref.width - w) / 2 + offsetX; y = ref.y + ref.height + gap + offsetY; }}
        else if (side === "top") {{ x = ref.x + (ref.width - w) / 2 + offsetX; y = ref.y - h - gap + offsetY; }}
      }}
      if (typeof x !== "number" || typeof y !== "number") {{
        throw new Error("addNode requires x/y or near: " + key);
      }}
      x = Math.round(x); y = Math.round(y);
      const role = op.role || "leaf";
      const pal = op.theme ? CFG.palette[op.theme] : null;
      const bg = op.backgroundColor ?? (pal ? (role === "root" ? pal.bg : "transparent") : "transparent");
      const stroke = op.strokeColor ?? (pal ? (role === "root" ? pal.stroke : pal.leaf) : "#5c6678");
      const sw = op.strokeWidth ?? (role === "root" ? 1.8 : 1.5);
      const skel = {{
        id: key,
        type: op.type || "rectangle",
        x, y, width: Math.round(w), height: Math.round(h),
        strokeColor: stroke,
        backgroundColor: bg,
        fillStyle: "solid",
        strokeWidth: sw,
        strokeStyle: op.strokeStyle || "solid",
        roughness: op.roughness ?? 0,
        roundness: op.roundness === undefined ? {{ type: 3 }} : op.roundness,
      }};
      if (op.link) skel.link = op.link;
      if (text) {{
        skel.label = {{ text, fontSize: fs, fontFamily: ff }};
        textColorFixNodes.push({{ key, color: op.textColor || "#1e1e1e" }});
      }}
      addBatch.push(skel);
      virtualBoxes.set(key, {{ x, y, width: skel.width, height: skel.height }});
      touchedBBoxes.push({{ x, y, w: skel.width, h: skel.height }});
    }} else if (op.op === "addEdge") {{
      const src = boxOf(op.from);
      const dst = boxOf(op.to);
      if (!src) throw new Error("addEdge from not found: " + op.from);
      if (!dst) throw new Error("addEdge to not found: " + op.to);
      const key = op.key || op.id || ("e" + Math.random().toString(36).slice(2, 7));
      const scx = src.x + src.width / 2, scy = src.y + src.height / 2;
      const dcx = dst.x + dst.width / 2, dcy = dst.y + dst.height / 2;
      const dx = dcx - scx, dy = dcy - scy;
      let sx, sy, ex, ey, fromSide, toSide;
      if (Math.abs(dx) >= Math.abs(dy)) {{
        if (dx >= 0) {{ sx = src.x + src.width + 2; sy = scy; ex = dst.x - 2; ey = dcy; fromSide = "right"; toSide = "left"; }}
        else {{ sx = src.x - 2; sy = scy; ex = dst.x + dst.width + 2; ey = dcy; fromSide = "left"; toSide = "right"; }}
      }} else {{
        if (dy >= 0) {{ sx = scx; sy = src.y + src.height + 2; ex = dcx; ey = dst.y - 2; fromSide = "bottom"; toSide = "top"; }}
        else {{ sx = scx; sy = src.y - 2; ex = dcx; ey = dst.y + dst.height + 2; fromSide = "top"; toSide = "bottom"; }}
      }}
      const pal = op.theme ? CFG.palette[op.theme] : null;
      const stroke = op.strokeColor ?? (pal ? pal.leaf : "#5c6678");
      const bothNew = virtualBoxes.has(op.from) && virtualBoxes.has(op.to);
      if (bothNew) {{
        const rdx = Math.round(ex - sx), rdy = Math.round(ey - sy);
        const curved = !!op.curved;
        const pts = curved
          ? [[0, 0], [Math.round(rdx * 0.5), Math.round(rdy * 0.5 + (op.curveOffset ?? -24))], [rdx, rdy]]
          : [[0, 0], [rdx, rdy]];
        const skel = {{
          id: key,
          type: "arrow",
          x: Math.round(sx), y: Math.round(sy),
          points: pts,
          strokeColor: stroke,
          strokeWidth: op.strokeWidth ?? 1.5,
          strokeStyle: op.strokeStyle || "solid",
          roughness: op.roughness ?? 0,
          roundness: curved ? {{ type: 2 }} : null,
          startArrowhead: op.startArrowhead ?? null,
          endArrowhead: op.endArrowhead === undefined ? "triangle" : op.endArrowhead,
          start: {{ id: op.from }},
          end: {{ id: op.to }},
        }};
        if (op.label) {{
          skel.label = {{ text: String(op.label), fontSize: op.fontSize || 13, fontFamily: 2 }};
          textColorFixNodes.push({{ key, color: op.textColor || "#1e1e1e" }});
        }}
        addBatch.push(skel);
      }} else {{
        deferredConnects.push({{
          key, from: op.from, to: op.to,
          fromSide: op.fromSide || fromSide,
          toSide: op.toSide || toSide,
          strokeColor: stroke,
          strokeWidth: op.strokeWidth ?? 1.5,
          strokeStyle: op.strokeStyle || "solid",
          roughness: op.roughness ?? 0,
          endArrowhead: op.endArrowhead === undefined ? "triangle" : op.endArrowhead,
          startArrowhead: op.startArrowhead ?? null,
        }});
      }}
      touchedBBoxes.push({{
        x: Math.min(sx, ex), y: Math.min(sy, ey),
        w: Math.max(20, Math.abs(ex - sx)), h: Math.max(20, Math.abs(ey - sy)),
      }});
    }} else if (op.op === "update") {{
      flushAddBatch();
      const target = byId.get(op.id);
      if (target && target.locked && !CFG.allowLocked) {{
        skippedLocked.push(op.id);
        continue;
      }}
      const setObj = {{ ...(op.set || {{}}) }};
      if (op.theme) {{
        const pal = CFG.palette[op.theme];
        if (!pal) throw new Error("Unknown theme: " + op.theme);
        const role = op.role || "leaf";
        setObj.strokeColor = setObj.strokeColor ?? (role === "root" ? pal.stroke : pal.leaf);
        setObj.backgroundColor = setObj.backgroundColor ?? (role === "root" ? pal.bg : "transparent");
      }}
      nativeOps.push({{ op: "update", id: op.id, set: setObj }});
      if (target) {{
        touchedBBoxes.push({{ x: target.x, y: target.y, w: target.width || 40, h: target.height || 40 }});
      }}
    }} else {{
      flushAddBatch();
      nativeOps.push(op);
    }}
  }}
  flushAddBatch();

  let unionBBox = null;
  if (touchedBBoxes.length) {{
    let x1 = Infinity, y1 = Infinity, x2 = -Infinity, y2 = -Infinity;
    for (const b of touchedBBoxes) {{
      x1 = Math.min(x1, b.x); y1 = Math.min(y1, b.y);
      x2 = Math.max(x2, b.x + b.w); y2 = Math.max(y2, b.y + b.h);
    }}
    unionBBox = {{
      x: Math.round(x1 - 50), y: Math.round(y1 - 50),
      width: Math.round((x2 - x1) + 100), height: Math.round((y2 - y1) + 100),
    }};
  }}

  return {json.dumps(MARKER_START)} + JSON.stringify({{
    nativeOps, deferredConnects, textColorFixNodes, unionBBox, skippedLocked, collisionWarnings,
  }}) + {json.dumps(MARKER_END)};
}})();
"""
    prep = run_eval_js(args.vault, prep_js)
    native_ops = prep["nativeOps"]
    if not native_ops:
        print(json.dumps({"ok": True, "applied": 0, "skippedLocked": prep["skippedLocked"]}, ensure_ascii=False))
        return

    req_id = f"patch-{uuid.uuid4().hex[:10]}"
    apply_res = run_native_cli(args.vault, "apply", {
        "requestId": req_id,
        "path": args.path,
        "view": view_id,
        "expectedRevision": rev,
        "operations": native_ops,
    })
    if not apply_res.get("ok") and apply_res.get("error", {}).get("code") == "STALE_REVISION":
        view_id, rev = ensure_open_live(args.vault, args.path, view_id)
        req_id = f"patch-{uuid.uuid4().hex[:10]}"
        apply_res = run_native_cli(args.vault, "apply", {
            "requestId": req_id,
            "path": args.path,
            "view": view_id,
            "expectedRevision": rev,
            "operations": native_ops,
        })
    if not apply_res.get("ok"):
        raise RuntimeError(f"Native apply failed: {json.dumps(apply_res, ensure_ascii=False)}")

    id_map = dict(apply_res.get("data", {}).get("idMap", {}))
    created_ids = list(apply_res.get("data", {}).get("createdIds", []))
    final_rev = apply_res.get("revision")

    # Step 2a: Run deferred connect ops (edges linking existing elements to new/existing elements)
    deferred = prep.get("deferredConnects") or []
    connect_style_fixes = []
    if deferred:
        conn_ops = []
        for c in deferred:
            conn_ops.append({
                "op": "connect",
                "id": c["key"],
                "from": id_map.get(c["from"], c["from"]),
                "to": id_map.get(c["to"], c["to"]),
                "fromSide": c["fromSide"],
                "toSide": c["toSide"],
            })
        _, fresh_rev = ensure_open_live(args.vault, args.path, view_id)
        conn_res = run_native_cli(args.vault, "apply", {
            "requestId": f"patch-conn-{uuid.uuid4().hex[:8]}",
            "path": args.path,
            "view": view_id,
            "expectedRevision": fresh_rev,
            "operations": conn_ops,
        })
        if not conn_res.get("ok"):
            raise RuntimeError(f"Native connect failed: {json.dumps(conn_res, ensure_ascii=False)}")
        conn_map = conn_res.get("data", {}).get("idMap", {})
        id_map.update(conn_map)
        created_ids.extend(conn_res.get("data", {}).get("createdIds", []))
        final_rev = conn_res.get("revision")
        for c in deferred:
            actual_arr = conn_map.get(c["key"])
            if actual_arr:
                connect_style_fixes.append({
                    "op": "update",
                    "id": actual_arr,
                    "set": {
                        "strokeColor": c["strokeColor"],
                        "strokeWidth": c["strokeWidth"],
                        "strokeStyle": c["strokeStyle"],
                        "roughness": c["roughness"],
                    },
                })

    # Step 2b: Restore high-contrast #1e1e1e label strokeColor + apply style fixes to connected arrows
    fix_nodes = prep.get("textColorFixNodes") or []
    color_fix_count = 0
    fix_ops = list(connect_style_fixes)
    if fix_nodes and id_map:
        created_actual = {id_map[item["key"]]: item["color"] for item in fix_nodes if item["key"] in id_map}
        if created_actual:
            read_els = run_native_cli(args.vault, "read", {
                "path": args.path,
                "view": view_id,
                "source": "live",
                "detail": "elements",
                "ids": list(created_actual.keys()),
            })
            if read_els.get("ok"):
                for el in read_els.get("data", {}).get("elements", []):
                    want_color = created_actual.get(el["id"], "#1e1e1e")
                    for b in el.get("boundElements") or []:
                        if b.get("type") == "text":
                            fix_ops.append({"op": "update", "id": b["id"], "set": {"strokeColor": want_color}})
    if fix_ops:
        _, rev2 = ensure_open_live(args.vault, args.path, view_id)
        fix_res = run_native_cli(args.vault, "apply", {
            "requestId": f"patch-style-{uuid.uuid4().hex[:8]}",
            "path": args.path,
            "view": view_id,
            "expectedRevision": rev2,
            "operations": fix_ops,
        })
        if fix_res.get("ok"):
            color_fix_count = len(fix_ops)
            final_rev = fix_res.get("revision")

    # Step 2c: Ensure triangle arrowheads on connected arrows (native :connect uses 'arrow' default)
    arrowhead_fixes = {}
    for c in deferred:
        actual_arr = id_map.get(c["key"])
        if actual_arr and c.get("endArrowhead") != "arrow":
            arrowhead_fixes[actual_arr] = {
                "endArrowhead": c.get("endArrowhead", "triangle"),
                "startArrowhead": c.get("startArrowhead"),
            }
    if arrowhead_fixes:
        ah_js = f"""
(async () => {{
  const l = app.workspace.getLeavesOfType("excalidraw").find(lv => lv.view?.file?.path === {json.dumps(args.path)});
  if (!l) return {json.dumps(MARKER_START)} + JSON.stringify({{ok: true, fixed: 0}}) + {json.dumps(MARKER_END)};
  const fixes = {json.dumps(arrowhead_fixes)};
  let fixed = 0;
  const next = l.view.excalidrawAPI.getSceneElements().map(e => {{
    const f = fixes[e.id];
    if (!f) return e;
    fixed++;
    return {{ ...e, endArrowhead: f.endArrowhead, startArrowhead: f.startArrowhead, elbowed: false, version: (e.version || 1) + 1, updated: Date.now() }};
  }});
  if (fixed) {{
    await l.view.updateScene({{ elements: next, captureUpdate: ExcalidrawLib.CaptureUpdateAction.IMMEDIATELY }});
    await l.view.forceSave(true);
  }}
  return {json.dumps(MARKER_START)} + JSON.stringify({{ ok: true, fixed }}) + {json.dumps(MARKER_END)};
}})();
"""
        run_eval_js(args.vault, ah_js)

    result = {
        "ok": True,
        "path": args.path,
        "viewId": view_id,
        "revision": final_rev,
        "persistence": apply_res.get("persistence"),
        "idMap": id_map,
        "createdIds": created_ids,
        "textColorFixed": color_fix_count,
        "arrowheadsFixed": len(arrowhead_fixes),
        "skippedLocked": prep.get("skippedLocked", []),
        "collisionWarnings": prep.get("collisionWarnings", []),
        "changedArea": prep.get("unionBBox"),
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))


# ---------------------------------------------------------------------------
# Subcommand: upsert-zone (declarative zone layout + manual-edit preservation)
# ---------------------------------------------------------------------------
def cmd_upsert_zone(args: argparse.Namespace) -> None:
    spec = load_json_arg(args.spec, args.spec_file)
    if not isinstance(spec, dict) or not spec.get("zone"):
        raise SystemExit("Spec JSON must be an object with a non-empty 'zone' string.")

    # Ensure view is open so ExcalidrawLib & live scene are immediately accessible
    view_id, _ = ensure_open_live(args.vault, args.path, args.view)

    cfg = {
        "path": args.path,
        "spec": spec,
        "palette": PALETTE,
        "forceLayout": bool(args.force_layout),
        "dryRun": bool(args.dry_run),
    }

    js = f"""
(async () => {{
  const CFG = {json.dumps(cfg, ensure_ascii=False)};
  const SPEC = CFG.spec;
  const PAL = CFG.palette;
  const ZONE = String(SPEC.zone);
  const crypto = require("crypto");

  const leaves = app.workspace.getLeavesOfType("excalidraw").filter(l => l.view?.file?.path === CFG.path);
  if (!leaves.length) throw new Error("Excalidraw view not open: " + CFG.path);
  const view = leaves[0].view;
  if (view.dirty) throw new Error("View has unsaved changes (dirty=true); save before upsert-zone.");
  const api = view.excalidrawAPI;
  const existing = api.getSceneElements().filter(e => !e.isDeleted);

  const FONT_FAMILY = SPEC.fontFamily ?? 2;
  const LINE_HEIGHT = SPEC.lineHeight ?? 1.25;
  const TEXT_COLOR = SPEC.textColor || "#1e1e1e";
  const SUB_COLOR = "#5c6678";
  const NOW = Date.now();

  // Separate untouched elements vs elements previously owned by this zone
  const outside = [];
  const prevZoneByKey = new Map();
  const prevZoneEls = [];
  const existingIds = new Set();

  for (const e of existing) {{
    const meta = e.customData?.excalidrawSkill;
    if (meta && meta.zone === ZONE) {{
      prevZoneEls.push(e);
      if (meta.key && meta.kind) prevZoneByKey.set(meta.key + "::" + meta.kind, e);
    }} else {{
      outside.push(e);
      existingIds.add(e.id);
    }}
  }}

  // Deterministic 8-char ID strictly matching ^[A-Za-z0-9-]{{8}}$ (no underscore for Obsidian block-id safety)
  const ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789";
  const usedIds = new Set(existingIds);
  function stableId(key, kind) {{
    const prev = prevZoneByKey.get(key + "::" + kind);
    if (prev && /^[A-Za-z0-9-]{{8}}$/.test(prev.id) && !usedIds.has(prev.id)) {{
      usedIds.add(prev.id);
      return prev.id;
    }}
    for (let salt = 0; salt < 100; salt++) {{
      const h = crypto.createHash("sha256").update(ZONE + "|" + key + "|" + kind + "|" + salt).digest();
      let id = "";
      for (let i = 0; i < 8; i++) id += ALPHABET[h[i] % ALPHABET.length];
      if (!usedIds.has(id)) {{
        usedIds.add(id);
        return id;
      }}
    }}
    throw new Error("Could not allocate unique 8-char ID for " + key);
  }}

  function stableSeed(id) {{
    const h = crypto.createHash("sha256").update("seed:" + id).digest();
    return (h.readUInt32BE(0) % 2000000000) + 1;
  }}

  function measure(text, fontSize) {{
    const fontStr = ExcalidrawLib.getFontString({{ fontSize, fontFamily: FONT_FAMILY }});
    const m = ExcalidrawLib.measureText(text, fontStr, LINE_HEIGHT);
    return {{ w: Math.ceil(m.width), h: Math.ceil(m.height) }};
  }}

  function geomSig(el) {{
    return [
      Math.round(el.x), Math.round(el.y),
      Math.round(el.width || 0), Math.round(el.height || 0),
      el.strokeColor || "", el.backgroundColor || "",
    ].join("|");
  }}

  function wasManuallyEdited(prev) {{
    if (!prev) return false;
    if (prev.locked) return true;
    const savedSig = prev.customData?.excalidrawSkill?.sig;
    if (!savedSig) return false;
    const parts = savedSig.split("|");
    if (parts.length < 6) return false;
    const dx = Math.abs(Math.round(prev.x) - Number(parts[0]));
    const dy = Math.abs(Math.round(prev.y) - Number(parts[1]));
    const colorChanged = (prev.strokeColor || "") !== parts[4] || (prev.backgroundColor || "") !== parts[5];
    return dx > 4 || dy > 4 || colorChanged;
  }}

  // Determine anchor origin (preserve previous zone origin if updating same zone and anchor not forced)
  function bboxOf(list) {{
    if (!list.length) return {{ minX: 0, minY: 0, maxX: 0, maxY: 0 }};
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    for (const e of list) {{
      if (Array.isArray(e.points) && e.points.length) {{
        for (const pt of e.points) {{
          minX = Math.min(minX, e.x + pt[0]); minY = Math.min(minY, e.y + pt[1]);
          maxX = Math.max(maxX, e.x + pt[0]); maxY = Math.max(maxY, e.y + pt[1]);
        }}
      }} else {{
        minX = Math.min(minX, e.x); minY = Math.min(minY, e.y);
        maxX = Math.max(maxX, e.x + (e.width || 0)); maxY = Math.max(maxY, e.y + (e.height || 0));
      }}
    }}
    return {{ minX, minY, maxX, maxY }};
  }}

  const outBB = bboxOf(outside);
  const prevBB = prevZoneEls.length ? bboxOf(prevZoneEls) : null;
  const anchor = SPEC.anchor || {{ side: "right", gap: 100 }};
  let originX = 0, originY = 0;
  if (typeof anchor.x === "number" && typeof anchor.y === "number") {{
    originX = anchor.x; originY = anchor.y;
  }} else if (prevBB && !anchor.recompute) {{
    originX = Math.round(prevBB.minX);
    originY = Math.round(prevBB.minY);
  }} else if (outside.length === 0) {{
    originX = 80; originY = 80;
  }} else if (anchor.side === "bottom") {{
    originX = Math.round(outBB.minX);
    originY = Math.round(outBB.maxY + (anchor.gap ?? 90));
  }} else if (anchor.side === "left") {{
    originX = Math.round(outBB.minX - (anchor.gap ?? 100) - 500);
    originY = Math.round(outBB.minY);
  }} else {{
    originX = Math.round(outBB.maxX + (anchor.gap ?? 100));
    originY = Math.round(outBB.minY);
  }}

  const hasFrame = SPEC.frame !== false && !!SPEC.title;
  const framePadX = hasFrame ? 32 : 0;
  const framePadTop = hasFrame ? (SPEC.subtitle ? 74 : 52) : 0;
  const framePadBottom = hasFrame ? 28 : 0;
  const contentX = originX + framePadX;
  const contentY = originY + framePadTop;

  const newEls = [];
  const textEntries = []; // {{ id, text }}
  const linkEntries = []; // {{ id, link }}
  const preservedManual = [];

  function makeBase(id, type, x, y, width, height, extra = {{}}) {{
    const prev = prevZoneEls.find(p => p.id === id);
    return {{
      id, type,
      x: Math.round(x), y: Math.round(y),
      width: Math.round(width), height: Math.round(height),
      angle: 0,
      strokeColor: TEXT_COLOR,
      backgroundColor: "transparent",
      fillStyle: "solid",
      strokeWidth: 1.5,
      strokeStyle: "solid",
      roughness: 0,
      opacity: 100,
      groupIds: [],
      frameId: null,
      index: null,
      roundness: null,
      seed: stableSeed(id),
      version: prev ? (prev.version || 1) + 1 : 1,
      versionNonce: stableSeed(id + ":" + NOW),
      isDeleted: false,
      boundElements: [],
      updated: NOW,
      link: null,
      locked: false,
      ...extra,
    }};
  }}

  function resolveStyle(node) {{
    const role = node.role || "leaf";
    const pal = node.theme ? PAL[node.theme] : PAL.slate;
    return {{
      bg: node.backgroundColor ?? (role === "root" ? pal.bg : "transparent"),
      stroke: node.strokeColor ?? (role === "root" ? pal.stroke : pal.leaf),
      sw: node.strokeWidth ?? (role === "root" ? 1.8 : 1.5),
    }};
  }}

  const placedNodes = new Map(); // key -> {{ rectEl, txtEl, specNode }}

  function createBox(nodeSpec, x, y, forcedW = null, forcedH = null) {{
    const key = String(nodeSpec.key);
    const fs = nodeSpec.fontSize ?? SPEC.fontSize ?? 16;
    const padX = nodeSpec.padX ?? (SPEC.compact ? 16 : 22);
    const padY = nodeSpec.padY ?? (SPEC.compact ? 9 : 12);
    const text = String(nodeSpec.text || key);
    const m = measure(text, fs);
    const w = forcedW ? Math.max(forcedW, m.w + padX * 2) : Math.max(nodeSpec.minWidth ?? 64, m.w + padX * 2);
    const h = forcedH ? Math.max(forcedH, m.h + padY * 2) : Math.max(nodeSpec.minHeight ?? 38, m.h + padY * 2);

    const rectId = stableId(key, "rect");
    const txtId = stableId(key, "text");
    const style = resolveStyle(nodeSpec);

    const prevRect = prevZoneByKey.get(key + "::rect");
    let finalX = Math.round(x), finalY = Math.round(y);
    let finalBg = style.bg, finalStroke = style.stroke, finalLocked = !!nodeSpec.locked;
    if (prevRect && !CFG.forceLayout && wasManuallyEdited(prevRect)) {{
      finalX = Math.round(prevRect.x);
      finalY = Math.round(prevRect.y);
      finalBg = prevRect.backgroundColor;
      finalStroke = prevRect.strokeColor;
      finalLocked = !!prevRect.locked;
      preservedManual.push({{ key, id: rectId, reason: prevRect.locked ? "locked" : "manual-drag-or-color" }});
    }}

    const rectEl = makeBase(rectId, nodeSpec.shape || "rectangle", finalX, finalY, w, h, {{
      strokeColor: finalStroke,
      backgroundColor: finalBg,
      strokeWidth: style.sw,
      strokeStyle: nodeSpec.strokeStyle || "solid",
      roundness: nodeSpec.roundness === undefined ? {{ type: 3 }} : nodeSpec.roundness,
      link: nodeSpec.link || null,
      locked: finalLocked,
      boundElements: [{{ id: txtId, type: "text" }}],
    }});
    rectEl.customData = {{
      excalidrawSkill: {{ zone: ZONE, key, kind: "rect", sig: geomSig(rectEl) }},
    }};

    const tx = Math.round(finalX + (w - m.w) / 2);
    const ty = Math.round(finalY + (h - m.h) / 2);
    const txtEl = makeBase(txtId, "text", tx, ty, m.w, m.h, {{
      strokeColor: nodeSpec.textColor || TEXT_COLOR,
      strokeWidth: 1,
      text,
      originalText: text,
      fontSize: fs,
      fontFamily: FONT_FAMILY,
      textAlign: "center",
      verticalAlign: "middle",
      containerId: rectId,
      autoResize: true,
      lineHeight: LINE_HEIGHT,
      boundElements: null,
      locked: finalLocked,
    }});
    txtEl.customData = {{
      excalidrawSkill: {{ zone: ZONE, key, kind: "text", sig: geomSig(txtEl) }},
    }};

    newEls.push(rectEl, txtEl);
    textEntries.push({{ id: txtId, text }});
    if (rectEl.link) linkEntries.push({{ id: rectId, link: rectEl.link }});
    placedNodes.set(key, {{ rectEl, txtEl, specNode: nodeSpec }});
    return rectEl;
  }}

  const layoutMode = SPEC.layout || "flow";
  const allEdges = Array.isArray(SPEC.edges) ? [...SPEC.edges] : [];

  if (layoutMode === "matrix" || layoutMode === "rows") {{
    const cols = SPEC.columns || [];
    const rows = SPEC.rows || [];
    const colGap = SPEC.colGap ?? 44;
    const rowGap = SPEC.rowGap ?? 18;
    const fs = SPEC.fontSize ?? 15;
    const padX = SPEC.compact ? 16 : 20;
    const padY = SPEC.compact ? 9 : 11;

    // Measure column widths across headers + all rows
    const numCols = Math.max(cols.length, ...rows.map(r => (r.cells || []).length), 1);
    const colMaxW = new Array(numCols).fill(64);
    if (cols.length) {{
      cols.forEach((c, ci) => {{
        const lbl = typeof c === "string" ? c : c.text;
        colMaxW[ci] = Math.max(colMaxW[ci], measure(lbl, 13).w + 24);
      }});
    }}
    const rowDims = rows.map(r => {{
      const cells = r.cells || [];
      let maxH = 38;
      const cellSizes = cells.map((c, ci) => {{
        const text = typeof c === "string" ? c : c.text;
        const cfs = (typeof c === "object" && c.fontSize) ? c.fontSize : fs;
        const m = measure(text, cfs);
        const cw = Math.max(64, m.w + padX * 2);
        const ch = Math.max(38, m.h + padY * 2);
        colMaxW[ci] = Math.max(colMaxW[ci], cw);
        maxH = Math.max(maxH, ch);
        return {{ w: cw, h: ch }};
      }});
      return {{ maxH, cellSizes }};
    }});

    const colX = [];
    let cx = contentX;
    for (let ci = 0; ci < numCols; ci++) {{
      colX.push(cx);
      cx += colMaxW[ci] + colGap;
    }}

    let cy = contentY;
    if (cols.length) {{
      cols.forEach((c, ci) => {{
        const lbl = typeof c === "string" ? c : c.text;
        const m = measure(lbl, 13);
        const tid = stableId("colhdr-" + ci, "ftext");
        const el = makeBase(tid, "text", colX[ci] + 4, cy, m.w + 4, m.h + 2, {{
          strokeColor: SUB_COLOR, strokeWidth: 1, text: lbl, originalText: lbl,
          fontSize: 13, fontFamily: FONT_FAMILY, textAlign: "left", verticalAlign: "top",
          containerId: null, autoResize: true, lineHeight: LINE_HEIGHT, boundElements: null,
        }});
        el.customData = {{ excalidrawSkill: {{ zone: ZONE, key: "colhdr-" + ci, kind: "ftext", sig: geomSig(el) }} }};
        newEls.push(el);
        textEntries.push({{ id: tid, text: lbl }});
      }});
      cy += 28;
    }}

    rows.forEach((r, ri) => {{
      const cells = r.cells || [];
      const rh = rowDims[ri].maxH;
      let prevKey = null;
      cells.forEach((c, ci) => {{
        const cellObj = typeof c === "string" ? {{ text: c }} : {{ ...c }};
        const key = cellObj.key || `r${{ri}}c${{ci}}`;
        cellObj.key = key;
        cellObj.theme = cellObj.theme || r.theme || "slate";
        cellObj.role = cellObj.role || (ci === 0 ? "root" : "leaf");
        const cw = rowDims[ri].cellSizes[ci].w;
        const ch = rowDims[ri].cellSizes[ci].h;
        const boxX = colX[ci];
        const boxY = cy + Math.round((rh - ch) / 2);
        createBox(cellObj, boxX, boxY, cw, ch);
        if (SPEC.connectRow !== false && prevKey && ci > 0) {{
          allEdges.push({{ from: prevKey, to: key, theme: cellObj.theme }});
        }}
        prevKey = key;
      }});
      cy += rh + rowGap;
    }});
  }} else {{
    // layout: "flow" or "branch" — layered DAG auto-layout (LR or TB)
    const dir = (SPEC.direction || "LR").toUpperCase();
    const nodes = SPEC.nodes || [];
    const nodeMap = new Map(nodes.map(n => [String(n.key), n]));
    const inDeg = new Map(nodes.map(n => [String(n.key), 0]));
    const adj = new Map(nodes.map(n => [String(n.key), []]));
    const revAdj = new Map(nodes.map(n => [String(n.key), []]));
    for (const e of allEdges) {{
      const u = String(e.from), v = String(e.to);
      if (nodeMap.has(u) && nodeMap.has(v)) {{
        adj.get(u).push(v);
        revAdj.get(v).push(u);
        inDeg.set(v, (inDeg.get(v) || 0) + 1);
      }}
    }}

    // Longest-path layering (Kahn topological order; handles cycles safely)
    const rank = new Map();
    const q = [];
    for (const n of nodes) {{
      const k = String(n.key);
      if ((inDeg.get(k) || 0) === 0) {{ q.push(k); rank.set(k, 0); }}
    }}
    const degCopy = new Map(inDeg);
    let head = 0;
    while (head < q.length) {{
      const u = q[head++];
      const ru = rank.get(u) || 0;
      for (const v of adj.get(u) || []) {{
        rank.set(v, Math.max(rank.get(v) || 0, ru + 1));
        degCopy.set(v, degCopy.get(v) - 1);
        if (degCopy.get(v) === 0) q.push(v);
      }}
    }}
    for (const n of nodes) {{
      const k = String(n.key);
      if (!rank.has(k)) rank.set(k, 0);
      if (typeof n.layer === "number") rank.set(k, n.layer);
    }}

    const maxRank = Math.max(0, ...Array.from(rank.values()));
    const layers = Array.from({{ length: maxRank + 1 }}, () => []);
    for (const n of nodes) layers[rank.get(String(n.key))].push(String(n.key));

    // Order within each layer by average parent order (barycenter) to minimize edge crossings
    for (let r = 1; r <= maxRank; r++) {{
      const prevOrder = new Map(layers[r - 1].map((k, idx) => [k, idx]));
      const origOrder = new Map(layers[r].map((k, idx) => [k, idx]));
      layers[r].sort((a, b) => {{
        const pa = (revAdj.get(a) || []).map(p => prevOrder.get(p)).filter(v => v !== undefined);
        const pb = (revAdj.get(b) || []).map(p => prevOrder.get(p)).filter(v => v !== undefined);
        const ba = pa.length ? pa.reduce((s, v) => s + v, 0) / pa.length : origOrder.get(a);
        const bb = pb.length ? pb.reduce((s, v) => s + v, 0) / pb.length : origOrder.get(b);
        return ba - bb || origOrder.get(a) - origOrder.get(b);
      }});
    }}

    // Measure every node
    const dims = new Map();
    const padX = SPEC.compact ? 16 : 22;
    const padY = SPEC.compact ? 9 : 12;
    const defaultFS = SPEC.fontSize ?? 16;
    for (const n of nodes) {{
      const k = String(n.key);
      const m = measure(String(n.text || k), n.fontSize ?? defaultFS);
      dims.set(k, {{
        w: Math.max(n.minWidth ?? 64, m.w + (n.padX ?? padX) * 2),
        h: Math.max(n.minHeight ?? 38, m.h + (n.padY ?? padY) * 2),
      }});
    }}

    const mainGap = SPEC.rankGap ?? (dir === "LR" ? 64 : 52);
    const crossGap = SPEC.nodeGap ?? (dir === "LR" ? 26 : 36);

    if (dir === "LR") {{
      const layerW = layers.map(L => Math.max(64, ...L.map(k => dims.get(k).w)));
      const layerTotalH = layers.map(L => L.reduce((s, k) => s + dims.get(k).h, 0) + Math.max(0, L.length - 1) * crossGap);
      const maxCrossH = Math.max(40, ...layerTotalH);
      let cx = contentX;
      for (let r = 0; r <= maxRank; r++) {{
        let cy = contentY + Math.round((maxCrossH - layerTotalH[r]) / 2);
        for (const k of layers[r]) {{
          const d = dims.get(k);
          const nx = cx + Math.round((layerW[r] - d.w) / 2);
          createBox(nodeMap.get(k), nx, cy, d.w, d.h);
          cy += d.h + crossGap;
        }}
        cx += layerW[r] + mainGap;
      }}
    }} else {{
      const layerH = layers.map(L => Math.max(38, ...L.map(k => dims.get(k).h)));
      const layerTotalW = layers.map(L => L.reduce((s, k) => s + dims.get(k).w, 0) + Math.max(0, L.length - 1) * crossGap);
      const maxCrossW = Math.max(80, ...layerTotalW);
      let cy = contentY;
      for (let r = 0; r <= maxRank; r++) {{
        let cx = contentX + Math.round((maxCrossW - layerTotalW[r]) / 2);
        for (const k of layers[r]) {{
          const d = dims.get(k);
          const ny = cy + Math.round((layerH[r] - d.h) / 2);
          createBox(nodeMap.get(k), cx, ny, d.w, d.h);
          cx += d.w + crossGap;
        }}
        cy += layerH[r] + mainGap;
      }}
    }}
  }}

  // Build arrows with staggered multi-branch anchor offsets & obstacle avoidance
  const outByFrom = new Map();
  const inByTo = new Map();
  allEdges.forEach((e, idx) => {{
    const fk = String(e.from), tk = String(e.to);
    if (!outByFrom.has(fk)) outByFrom.set(fk, []);
    outByFrom.get(fk).push(idx);
    if (!inByTo.has(tk)) inByTo.set(tk, []);
    inByTo.get(tk).push(idx);
  }});

  function resolveRect(ref) {{
    if (placedNodes.has(ref)) return placedNodes.get(ref).rectEl;
    return outside.find(e => e.id === ref) || null;
  }}

  function segHitsBox(ax, ay, bx, by, box, margin = 8) {{
    const x1 = box.x - margin, y1 = box.y - margin, x2 = box.x + box.width + margin, y2 = box.y + box.height + margin;
    // Sample 15 points along segment
    for (let i = 1; i < 15; i++) {{
      const t = i / 15;
      const px = ax + (bx - ax) * t, py = ay + (by - ay) * t;
      if (px >= x1 && px <= x2 && py >= y1 && py <= y2) return true;
    }}
    return false;
  }}

  const placedRects = Array.from(placedNodes.values()).map(p => p.rectEl);
  const allBoxesBB = bboxOf(placedRects);

  allEdges.forEach((edge, idx) => {{
    const fk = String(edge.from), tk = String(edge.to);
    const src = resolveRect(fk), dst = resolveRect(tk);
    if (!src || !dst) return;

    const ekey = edge.key || (fk + "->" + tk + "#" + idx);
    const arrId = stableId(ekey, "arrow");
    const scx = src.x + src.width / 2, scy = src.y + src.height / 2;
    const dcx = dst.x + dst.width / 2, dcy = dst.y + dst.height / 2;
    const dx = dcx - scx, dy = dcy - scy;

    const outSibs = outByFrom.get(fk) || [idx];
    const inSibs = inByTo.get(tk) || [idx];
    // Sort siblings by target/source opposite coordinate so anchors never cross
    outSibs.sort((a, b) => {{
      const ra = resolveRect(String(allEdges[a].to)), rb = resolveRect(String(allEdges[b].to));
      if (!ra || !rb) return a - b;
      return Math.abs(dx) >= Math.abs(dy) ? (ra.y - rb.y) : (ra.x - rb.x);
    }});
    inSibs.sort((a, b) => {{
      const ra = resolveRect(String(allEdges[a].from)), rb = resolveRect(String(allEdges[b].from));
      if (!ra || !rb) return a - b;
      return Math.abs(dx) >= Math.abs(dy) ? (ra.y - rb.y) : (ra.x - rb.x);
    }});
    const outIdx = outSibs.indexOf(idx), outN = outSibs.length;
    const inIdx = inSibs.indexOf(idx), inN = inSibs.length;
    const outFrac = outN === 1 ? 0.5 : (0.24 + (0.52 * outIdx) / (outN - 1));
    const inFrac = inN === 1 ? 0.5 : (0.24 + (0.52 * inIdx) / (inN - 1));

    let sx, sy, ex, ey, startFP, endFP;
    const horiz = Math.abs(dx) >= Math.abs(dy);
    if (horiz) {{
      if (dx >= 0) {{
        sx = src.x + src.width + 2; sy = src.y + src.height * outFrac;
        ex = dst.x - 2; ey = dst.y + dst.height * inFrac;
        startFP = [1, Number(outFrac.toFixed(3))]; endFP = [0, Number(inFrac.toFixed(3))];
      }} else {{
        sx = src.x - 2; sy = src.y + src.height * outFrac;
        ex = dst.x + dst.width + 2; ey = dst.y + dst.height * inFrac;
        startFP = [0, Number(outFrac.toFixed(3))]; endFP = [1, Number(inFrac.toFixed(3))];
      }}
    }} else {{
      if (dy >= 0) {{
        sx = src.x + src.width * outFrac; sy = src.y + src.height + 2;
        ex = dst.x + dst.width * inFrac; ey = dst.y - 2;
        startFP = [Number(outFrac.toFixed(3)), 1]; endFP = [Number(inFrac.toFixed(3)), 0];
      }} else {{
        sx = src.x + src.width * outFrac; sy = src.y - 2;
        ex = dst.x + dst.width * inFrac; ey = dst.y + dst.height + 2;
        startFP = [Number(outFrac.toFixed(3)), 0]; endFP = [Number(inFrac.toFixed(3)), 1];
      }}
    }}

    // Check if straight segment hits any unrelated placed box
    const blockers = placedRects.filter(b => b.id !== src.id && b.id !== dst.id && segHitsBox(sx, sy, ex, ey, b));
    let pts;
    let roundness = null;
    const rdx = Math.round(ex - sx), rdy = Math.round(ey - sy);
    if (blockers.length > 0) {{
      roundness = {{ type: 2 }};
      if (horiz) {{
        // Route smoothly below or above all boxes with true midpoint clearance (quadratic Bezier mid = 0.5*ctrl + 0.5*avgEnd)
        const avgEndY = (sy + ey) / 2;
        const distTop = Math.abs(avgEndY - allBoxesBB.minY);
        const distBot = Math.abs(allBoxesBB.maxY - avgEndY);
        const targetMidY = distBot <= distTop ? (allBoxesBB.maxY + 34) : (allBoxesBB.minY - 34);
        const ctrlY = Math.round(2 * targetMidY - avgEndY);
        pts = [[0, 0], [Math.round(rdx * 0.5), Math.round(ctrlY - sy)], [rdx, rdy]];
      }} else {{
        const avgEndX = (sx + ex) / 2;
        const distLeft = Math.abs(avgEndX - allBoxesBB.minX);
        const distRight = Math.abs(allBoxesBB.maxX - avgEndX);
        const targetMidX = distRight <= distLeft ? (allBoxesBB.maxX + 36) : (allBoxesBB.minX - 36);
        const ctrlX = Math.round(2 * targetMidX - avgEndX);
        pts = [[0, 0], [Math.round(ctrlX - sx), Math.round(rdy * 0.5)], [rdx, rdy]];
      }}
    }} else if (edge.curved || (outN > 1 && Math.abs(horiz ? rdy : rdx) > 12)) {{
      roundness = {{ type: 2 }};
      const midX = Math.round(rdx * 0.5);
      const midY = Math.round(rdy * 0.5);
      pts = [[0, 0], [midX, midY], [rdx, rdy]];
    }} else {{
      pts = [[0, 0], [rdx, rdy]];
    }}

    const xs = pts.map(p => p[0]), ys = pts.map(p => p[1]);
    const aw = Math.max(1, Math.max(...xs) - Math.min(...xs));
    const ah = Math.max(1, Math.max(...ys) - Math.min(...ys));
    const pal = edge.theme ? PAL[edge.theme] : (placedNodes.get(tk)?.specNode?.theme ? PAL[placedNodes.get(tk).specNode.theme] : PAL.slate);
    const stroke = edge.strokeColor || pal.leaf;

    const arrEl = makeBase(arrId, "arrow", sx, sy, aw, ah, {{
      strokeColor: stroke,
      strokeWidth: edge.strokeWidth ?? 1.5,
      strokeStyle: edge.strokeStyle || "solid",
      roughness: 0,
      roundness,
      points: pts,
      elbowed: false,
      startArrowhead: edge.startArrowhead ?? null,
      endArrowhead: edge.endArrowhead === undefined ? "triangle" : edge.endArrowhead,
      startBinding: {{ elementId: src.id, focus: 0, gap: 4, fixedPoint: startFP }},
      endBinding: {{ elementId: dst.id, focus: 0, gap: 4, fixedPoint: endFP }},
      boundElements: [],
    }});
    arrEl.customData = {{ excalidrawSkill: {{ zone: ZONE, key: ekey, kind: "arrow", sig: geomSig(arrEl) }} }};

    src.boundElements = Array.isArray(src.boundElements) ? [...src.boundElements, {{ id: arrId, type: "arrow" }}] : [{{ id: arrId, type: "arrow" }}];
    dst.boundElements = Array.isArray(dst.boundElements) ? [...dst.boundElements, {{ id: arrId, type: "arrow" }}] : [{{ id: arrId, type: "arrow" }}];

    newEls.push(arrEl);

    if (edge.label) {{
      const lbl = String(edge.label);
      const lfs = edge.fontSize ?? 13;
      const lm = measure(lbl, lfs);
      const lId = stableId(ekey, "albl");
      const midPt = pts.length === 3 ? pts[1] : [rdx / 2, rdy / 2];
      const lx = Math.round(sx + midPt[0] - lm.w / 2);
      const ly = Math.round(sy + midPt[1] - lm.h / 2);
      const lblEl = makeBase(lId, "text", lx, ly, lm.w, lm.h, {{
        strokeColor: edge.textColor || TEXT_COLOR,
        strokeWidth: 1,
        text: lbl, originalText: lbl,
        fontSize: lfs, fontFamily: FONT_FAMILY,
        textAlign: "center", verticalAlign: "middle",
        containerId: arrId, autoResize: true, lineHeight: LINE_HEIGHT,
        boundElements: null,
      }});
      lblEl.customData = {{ excalidrawSkill: {{ zone: ZONE, key: ekey, kind: "albl", sig: geomSig(lblEl) }} }};
      arrEl.boundElements.push({{ id: lId, type: "text" }});
      newEls.push(lblEl);
      textEntries.push({{ id: lId, text: lbl }});
    }}
  }});

  // Add optional zone container frame & title behind all zone elements
  const contentBB = bboxOf(newEls);
  const frameEls = [];
  if (hasFrame) {{
    const fx = Math.round(Math.min(originX, contentBB.minX - framePadX));
    const fy = Math.round(Math.min(originY, contentBB.minY - framePadTop));
    const fw = Math.round(Math.max(contentBB.maxX + framePadX - fx, measure(SPEC.title, 18).w + 64));
    const fh = Math.round(contentBB.maxY + framePadBottom - fy);
    const frameId = stableId("__frame__", "frame");
    const framePal = SPEC.frameTheme ? PAL[SPEC.frameTheme] : PAL.slate;
    const frameEl = makeBase(frameId, "rectangle", fx, fy, fw, fh, {{
      strokeColor: framePal.leaf,
      backgroundColor: "transparent",
      strokeWidth: 1.2,
      strokeStyle: "dashed",
      roundness: SPEC.frameRoundness === undefined ? null : SPEC.frameRoundness,
      opacity: 85,
      boundElements: [],
    }});
    frameEl.customData = {{
      excalidrawSkill: {{ zone: ZONE, key: "__frame__", kind: "frame", sig: geomSig(frameEl), zoneSpec: SPEC }},
    }};
    frameEls.push(frameEl);

    const tm = measure(SPEC.title, 18);
    const titleId = stableId("__title__", "ftext");
    const titleEl = makeBase(titleId, "text", fx + 20, fy + 14, tm.w + 4, tm.h + 2, {{
      strokeColor: framePal.stroke, strokeWidth: 1, text: SPEC.title, originalText: SPEC.title,
      fontSize: 18, fontFamily: FONT_FAMILY, textAlign: "left", verticalAlign: "top",
      containerId: null, autoResize: true, lineHeight: LINE_HEIGHT, boundElements: null,
    }});
    titleEl.customData = {{ excalidrawSkill: {{ zone: ZONE, key: "__title__", kind: "ftext", sig: geomSig(titleEl) }} }};
    frameEls.push(titleEl);
    textEntries.push({{ id: titleId, text: SPEC.title }});

    if (SPEC.subtitle) {{
      const sm = measure(SPEC.subtitle, 13);
      const subId = stableId("__subtitle__", "ftext");
      const subEl = makeBase(subId, "text", fx + 20, fy + 40, sm.w + 4, sm.h + 2, {{
        strokeColor: SUB_COLOR, strokeWidth: 1, text: SPEC.subtitle, originalText: SPEC.subtitle,
        fontSize: 13, fontFamily: FONT_FAMILY, textAlign: "left", verticalAlign: "top",
        containerId: null, autoResize: true, lineHeight: LINE_HEIGHT, boundElements: null,
      }});
      subEl.customData = {{ excalidrawSkill: {{ zone: ZONE, key: "__subtitle__", kind: "ftext", sig: geomSig(subEl) }} }};
      frameEls.push(subEl);
      textEntries.push({{ id: subId, text: SPEC.subtitle }});
    }}
  }} else if (newEls.length > 0) {{
    newEls[0].customData.excalidrawSkill.zoneSpec = SPEC;
  }}

  const zoneAll = [...frameEls, ...newEls];
  const zoneBB = bboxOf(zoneAll);
  const finalElements = [...outside, ...zoneAll];

  // Validate IDs & bindings before touching live scene
  const idSet = new Set(finalElements.map(e => e.id));
  const errs = [];
  for (const e of zoneAll) {{
    if (!/^[A-Za-z0-9-]{{8}}$/.test(e.id)) errs.push("Bad ID: " + e.id);
    if (e.containerId && !idSet.has(e.containerId)) errs.push("Missing containerId for " + e.id);
    if (e.startBinding && !idSet.has(e.startBinding.elementId)) errs.push("Missing startBinding for " + e.id);
    if (e.endBinding && !idSet.has(e.endBinding.elementId)) errs.push("Missing endBinding for " + e.id);
  }}
  if (errs.length) throw new Error("Validation failed: " + errs.join("; "));

  if (!CFG.dryRun) {{
    // Clean old zone keys from textElements & elementLinks, then insert new zone entries
    const prevIds = new Set(prevZoneEls.map(e => e.id));
    if (view.excalidrawData?.textElements) {{
      for (const pid of prevIds) view.excalidrawData.textElements.delete(pid);
      for (const te of textEntries) {{
        view.excalidrawData.textElements.set(te.id, {{ raw: te.text, parsed: te.text }});
      }}
    }}
    if (view.excalidrawData?.elementLinks) {{
      for (const pid of prevIds) view.excalidrawData.elementLinks.delete(pid);
      for (const le of linkEntries) {{
        view.excalidrawData.elementLinks.set(le.id, le.link);
      }}
    }}

    // Commit with IMMEDIATELY so user undo stack preserves this whole edit as one clean step (NO history.clear()!)
    await view.updateScene({{
      elements: finalElements,
      captureUpdate: ExcalidrawLib.CaptureUpdateAction.IMMEDIATELY,
    }});
    await view.forceSave(true);
  }}

  const result = {{
    ok: true,
    dryRun: CFG.dryRun,
    zone: ZONE,
    outsideCount: outside.length,
    zoneElementCount: zoneAll.length,
    totalElements: finalElements.length,
    preservedManualEdits: preservedManual,
    zoneArea: {{
      x: Math.round(zoneBB.minX - 30),
      y: Math.round(zoneBB.minY - 30),
      width: Math.round((zoneBB.maxX - zoneBB.minX) + 60),
      height: Math.round((zoneBB.maxY - zoneBB.minY) + 60),
    }},
    nodeIds: Object.fromEntries(Array.from(placedNodes.entries()).map(([k, v]) => [k, v.rectEl.id])),
  }};
  return {json.dumps(MARKER_START)} + JSON.stringify(result) + {json.dumps(MARKER_END)};
}})();
"""
    res = run_eval_js(args.vault, js)
    print(json.dumps(res, ensure_ascii=False, indent=2))


# ---------------------------------------------------------------------------
# Subcommand: preview (partial or full export + optional light/dark composite)
# ---------------------------------------------------------------------------
def composite_bg(png_path: Path, hex_color: str) -> bool:
    try:
        from PIL import Image
    except ImportError:
        return False
    h = hex_color.lstrip("#")
    rgb = (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
    with Image.open(png_path) as im:
        rgba = im.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (*rgb, 255))
        bg.alpha_composite(rgba)
        bg.convert("RGB").save(png_path)
    return True


def cmd_preview(args: argparse.Namespace) -> None:
    vault_root = get_vault_path(args.vault)
    out_dir = Path(args.out_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    view_id, _ = ensure_open_live(args.vault, args.path, args.view)

    area_obj = None
    if args.area:
        parts = [float(p.strip()) for p in args.area.split(",")]
        if len(parts) != 4:
            raise SystemExit("--area must be 'x,y,width,height'")
        area_obj = {"x": parts[0], "y": parts[1], "width": parts[2], "height": parts[3]}
    elif args.zone:
        # Lookup zone bbox
        js = f"""
(() => {{
  const leaves = app.workspace.getLeavesOfType("excalidraw").filter(l => l.view?.file?.path === {json.dumps(args.path)});
  const els = leaves[0].view.excalidrawAPI.getSceneElements().filter(e => !e.isDeleted && e.customData?.excalidrawSkill?.zone === {json.dumps(args.zone)});
  if (!els.length) throw new Error("Zone not found: " + {json.dumps(args.zone)});
  let x1 = Infinity, y1 = Infinity, x2 = -Infinity, y2 = -Infinity;
  for (const e of els) {{
    x1 = Math.min(x1, e.x); y1 = Math.min(y1, e.y);
    x2 = Math.max(x2, e.x + (e.width || 0)); y2 = Math.max(y2, e.y + (e.height || 0));
  }}
  return {json.dumps(MARKER_START)} + JSON.stringify({{ x: Math.round(x1 - 30), y: Math.round(y1 - 30), width: Math.round(x2 - x1 + 60), height: Math.round(y2 - y1 + 60) }}) + {json.dumps(MARKER_END)};
}})();
"""
        area_obj = run_eval_js(args.vault, js)

    modes = ["light", "dark"] if args.modes == "both" else [args.modes]
    bg_map = {"light": args.light_bg, "dark": args.dark_bg}
    outputs: dict[str, str] = {}
    token = uuid.uuid4().hex[:8]
    parent_rel = str(Path(args.path).parent)
    prefix = args.prefix or ("zone_" + args.zone if args.zone else ("crop" if area_obj else "full"))

    for mode in modes:
        tmp_rel = f"{parent_rel}/__exc_preview_{token}_{mode}__.png" if parent_rel != "." else f"__exc_preview_{token}_{mode}__.png"
        tmp_abs = vault_root / tmp_rel
        try:
            exp = run_native_cli(args.vault, "export", {
                "requestId": f"prev-{token}-{mode}",
                "path": args.path,
                "view": view_id,
                "source": "live",
                "out": tmp_rel,
                "overwrite": True,
                "theme": mode,
                "padding": args.padding,
                "scale": args.scale,
                "area": area_obj,
            })
            if not exp.get("ok"):
                raise RuntimeError(f"Export failed ({mode}): {json.dumps(exp, ensure_ascii=False)}")
            dst = out_dir / f"{prefix}_{mode}.png"
            shutil.move(str(tmp_abs), str(dst))
            if not args.no_composite and bg_map.get(mode):
                composite_bg(dst, bg_map[mode])
            outputs[mode] = str(dst)
        finally:
            if tmp_abs.exists():
                tmp_abs.unlink(missing_ok=True)

    print(json.dumps({"ok": True, "area": area_obj, "files": outputs}, ensure_ascii=False, indent=2))


# ---------------------------------------------------------------------------
# Subcommand: verify (hard invariants: IDs, bindings, links, overlaps, disk)
# ---------------------------------------------------------------------------
def cmd_verify(args: argparse.Namespace) -> None:
    cfg = {"path": args.path, "zone": args.zone}
    js = f"""
(async () => {{
  const CFG = {json.dumps(cfg, ensure_ascii=False)};
  const f = app.vault.getAbstractFileByPath(CFG.path);
  if (!f) throw new Error("File not found: " + CFG.path);
  const raw = await app.vault.read(f);

  const hasFrontmatter = /^---\\r?\\n[\\s\\S]*?\\r?\\n---/.test(raw);
  const hasDrawing = /```(?:compressed-json|json)\\r?\\n[\\s\\S]*?\\r?\\n```/.test(raw);
  const teMatch = raw.match(/## Text Elements\\r?\\n([\\s\\S]*?)(?:\\r?\\n## |$)/);
  const elMatch = raw.match(/## Element Links\\r?\\n([\\s\\S]*?)(?:\\r?\\n## |$)/);
  const diskTextIds = teMatch ? Array.from(teMatch[1].matchAll(/\\s\\^(.{{8}})(?:\\r?\\n|$)/g)).map(m => m[1]) : [];
  const diskLinkIds = elMatch ? Array.from(elMatch[1].matchAll(/^(.{{8}}):\\s*(.+)$/gm)).map(m => m[1]) : [];

  const leaves = app.workspace.getLeavesOfType("excalidraw").filter(l => l.view?.file?.path === CFG.path);
  const open = leaves.length > 0;
  const dirty = open ? !!leaves[0].view.dirty : false;
  let els = [];
  if (open) {{
    els = leaves[0].view.excalidrawAPI.getSceneElements().filter(e => !e.isDeleted);
  }} else {{
    const mComp = raw.match(/```compressed-json\\r?\\n([\\s\\S]*?)\\r?\\n```/);
    const mPlain = raw.match(/```json\\r?\\n([\\s\\S]*?)\\r?\\n```/);
    const scene = mComp
      ? JSON.parse(window.ExcalidrawAutomate.decompressFromBase64(mComp[1].replace(/\\s/g, "")))
      : JSON.parse(mPlain[1]);
    els = (scene.elements || []).filter(e => !e.isDeleted);
  }}

  const idSet = new Set(els.map(e => e.id));
  const badLenIds = [];
  const underscoreIds = [];
  const brokenBindings = [];
  const unresolvedLinks = [];
  const textOverflows = [];
  const overlaps = [];

  const byId = new Map(els.map(e => [e.id, e]));
  const checkEls = CFG.zone ? els.filter(e => e.customData?.excalidrawSkill?.zone === CFG.zone) : els;

  for (const e of checkEls) {{
    if (e.id.length !== 8) badLenIds.push(e.id);
    if (e.id.includes("_")) underscoreIds.push(e.id);
    if (e.containerId && !idSet.has(e.containerId)) brokenBindings.push({{ id: e.id, issue: "missing containerId " + e.containerId }});
    if (e.startBinding && !idSet.has(e.startBinding.elementId)) brokenBindings.push({{ id: e.id, issue: "missing startBinding" }});
    if (e.endBinding && !idSet.has(e.endBinding.elementId)) brokenBindings.push({{ id: e.id, issue: "missing endBinding" }});
    for (const b of (e.boundElements || [])) {{
      if (!idSet.has(b.id)) brokenBindings.push({{ id: e.id, issue: "missing boundElement " + b.id }});
    }}
    if (e.type === "text" && e.containerId) {{
      const box = byId.get(e.containerId);
      if (box && ["rectangle", "ellipse", "diamond"].includes(box.type)) {{
        if (e.width > box.width - 4 || e.height > box.height - 2) {{
          textOverflows.push({{ id: e.id, containerId: box.id, text: (e.text || "").slice(0, 24), tw: Math.round(e.width), bw: Math.round(box.width), th: Math.round(e.height), bh: Math.round(box.height) }});
        }}
      }}
    }}
    if (e.link && e.link.startsWith("[[") && e.link.endsWith("]]")) {{
      const inner = e.link.slice(2, -2).split("|")[0];
      const [filePart, hashPart] = inner.split("#");
      const dest = app.metadataCache.getFirstLinkpathDest(filePart, CFG.path);
      if (!dest) {{
        unresolvedLinks.push({{ id: e.id, link: e.link, reason: "file-not-found" }});
      }} else if (hashPart && hashPart.startsWith("^")) {{
        const blk = hashPart.slice(1);
        const cache = app.metadataCache.getFileCache(dest);
        if (!cache?.blocks || !cache.blocks[blk]) {{
          unresolvedLinks.push({{ id: e.id, link: e.link, reason: "block-not-found:" + blk }});
        }}
      }}
    }}
  }}

  // Check pairwise rectangle overlaps (skip containers/dashed frames that fully enclose another box)
  const rects = checkEls.filter(e => e.type === "rectangle" && e.strokeStyle !== "dashed");
  for (let i = 0; i < rects.length; i++) {{
    for (let j = i + 1; j < rects.length; j++) {{
      const a = rects[i], b = rects[j];
      const ox = Math.min(a.x + a.width, b.x + b.width) - Math.max(a.x, b.x);
      const oy = Math.min(a.y + a.height, b.y + b.height) - Math.max(a.y, b.y);
      if (ox > 4 && oy > 4) {{
        const aContainsB = a.x <= b.x && a.y <= b.y && a.x + a.width >= b.x + b.width && a.y + a.height >= b.y + b.height;
        const bContainsA = b.x <= a.x && b.y <= a.y && b.x + b.width >= a.x + a.width && b.y + b.height >= a.y + a.height;
        if (!aContainsB && !bContainsA) {{
          overlaps.push({{ a: a.id, b: b.id, ox: Math.round(ox), oy: Math.round(oy) }});
        }}
      }}
    }}
  }}

  const ok = hasFrontmatter && hasDrawing && !dirty && !badLenIds.length && !brokenBindings.length && !unresolvedLinks.length && !textOverflows.length && !overlaps.length;
  return {json.dumps(MARKER_START)} + JSON.stringify({{
    ok, open, dirty,
    elementCount: els.length,
    checkedCount: checkEls.length,
    diskTextCount: diskTextIds.length,
    diskLinkCount: diskLinkIds.length,
    hasFrontmatter, hasDrawing,
    badLenIds, underscoreIds, brokenBindings, unresolvedLinks, textOverflows, overlaps,
  }}, null, 2) + {json.dumps(MARKER_END)};
}})();
"""
    res = run_eval_js(args.vault, js)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if not res.get("ok"):
        sys.exit(1)


def cmd_get_spec(args: argparse.Namespace) -> None:
    js = f"""
(() => {{
  const leaves = app.workspace.getLeavesOfType("excalidraw").filter(l => l.view?.file?.path === {json.dumps(args.path)});
  let els = [];
  if (leaves.length) {{
    els = leaves[0].view.excalidrawAPI.getSceneElements().filter(e => !e.isDeleted);
  }} else {{
    throw new Error("Open drawing first or pass a live view to read zone spec.");
  }}
  const found = {{}};
  for (const e of els) {{
    const m = e.customData?.excalidrawSkill;
    if (m && m.zone && m.zoneSpec) {{
      if (!{json.dumps(args.zone)} || m.zone === {json.dumps(args.zone)}) {{
        found[m.zone] = m.zoneSpec;
      }}
    }}
  }}
  return {json.dumps(MARKER_START)} + JSON.stringify({{ ok: true, zones: found }}) + {json.dumps(MARKER_END)};
}})();
"""
    data = run_eval_js(args.vault, js)
    if args.zone:
        spec = data["zones"].get(args.zone)
        if spec is None:
            raise SystemExit(f"Zone spec not found: {args.zone}")
        print(json.dumps(spec, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(data, ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Obsidian Excalidraw incremental editing & verification CLI")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add_common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--vault", required=True, help="Obsidian vault name")
        sp.add_argument("--path", required=True, help="Vault-relative .excalidraw.md path")
        sp.add_argument("--view", default=None, help="Optional Excalidraw view ID")

    sp_sum = sub.add_parser("summary", help="Compact AI-readable scene summary (zero Base64)")
    add_common(sp_sum)
    sp_sum.add_argument("--zone", default=None, help="Filter to one managed zone")
    sp_sum.add_argument("--selected-only", action="store_true", help="Only selected elements")
    sp_sum.add_argument("--json", action="store_true", help="Emit JSON instead of compact text")
    sp_sum.set_defaults(func=cmd_summary)

    sp_patch = sub.add_parser("patch", help="Atomic element-level patch via native plugin CLI")
    add_common(sp_patch)
    sp_patch.add_argument("--ops", default=None, help="Inline JSON array of patch operations")
    sp_patch.add_argument("--ops-file", default=None, help="Path to JSON file of patch operations")
    sp_patch.add_argument("--allow-locked", action="store_true", help="Allow modifying locked elements")
    sp_patch.set_defaults(func=cmd_patch)

    sp_zone = sub.add_parser("upsert-zone", help="Create or update a declarative zone with auto-layout & manual-edit preservation")
    add_common(sp_zone)
    sp_zone.add_argument("--spec", default=None, help="Inline JSON zone spec")
    sp_zone.add_argument("--spec-file", default=None, help="Path to JSON zone spec file")
    sp_zone.add_argument("--force-layout", action="store_true", help="Re-layout even manually dragged nodes in this zone")
    sp_zone.add_argument("--dry-run", action="store_true", help="Validate and compute layout without saving")
    sp_zone.set_defaults(func=cmd_upsert_zone)

    sp_prev = sub.add_parser("preview", help="Export partial/full PNG and composite onto light/dark backgrounds")
    add_common(sp_prev)
    sp_prev.add_argument("--out-dir", required=True, help="Directory outside Vault to save preview PNGs")
    sp_prev.add_argument("--area", default=None, help="Crop area 'x,y,width,height'")
    sp_prev.add_argument("--zone", default=None, help="Auto-crop to managed zone bounds")
    sp_prev.add_argument("--modes", choices=["light", "dark", "both"], default="both")
    sp_prev.add_argument("--light-bg", default="#faf4ed", help="Light background hex for transparent composite")
    sp_prev.add_argument("--dark-bg", default="#1f1f28", help="Dark background hex for transparent composite")
    sp_prev.add_argument("--no-composite", action="store_true", help="Keep transparent PNG as-is")
    sp_prev.add_argument("--padding", type=int, default=20)
    sp_prev.add_argument("--scale", type=float, default=1.0)
    sp_prev.add_argument("--prefix", default=None)
    sp_prev.set_defaults(func=cmd_preview)

    sp_ver = sub.add_parser("verify", help="Verify 8-char IDs, bindings, metadataCache links, overlaps, and disk save state")
    add_common(sp_ver)
    sp_ver.add_argument("--zone", default=None, help="Scope checks to one managed zone")
    sp_ver.set_defaults(func=cmd_verify)

    sp_gs = sub.add_parser("get-spec", help="Extract saved declarative spec JSON for managed zone(s) from the canvas")
    add_common(sp_gs)
    sp_gs.add_argument("--zone", default=None, help="Specific zone name to print spec for")
    sp_gs.set_defaults(func=cmd_get_spec)

    return p


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
