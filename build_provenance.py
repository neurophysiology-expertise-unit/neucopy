#!/usr/bin/env python3
"""build_provenance.py  — reconstruct a dest<-source manifest from neucopy logs.

neucopy itself writes no manifest; the source location is only in the config
JSONs and the per-session log lines. This parses logs/*.log and emits
neucopy_provenance.csv so you can check later exactly where each session's
files came from on the server.
"""
import csv, glob, json, os, re
from datetime import datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
LOGDIR = os.path.join(ROOT, "logs")
OUT = os.path.join(ROOT, "neucopy_provenance.csv")

# config name -> (src_base_dir, dst_base_dir) from the config_*.json files
cfg_dst = {}
for cj in glob.glob(os.path.join(ROOT, "config_*.json")):
    name = re.sub(r"^config_|\.json$", "", os.path.basename(cj))
    try:
        d = json.load(open(cj))
        entries = d if isinstance(d, list) else [d]
        cfg_dst[name] = entries[0]
    except Exception:
        pass

re_resolved = re.compile(r"\[AUTO\] (?:Resolved to nested session folder|Found session folder dynamically at): (.+?)\s*$")
re_proc     = re.compile(r"Processing session: (.+?)\s*$")
re_copy     = re.compile(r"\[COPY\]\s+(.+?)\s*$")
re_ok       = re.compile(r"\[OK\]\s+(\S+) — (\d+) copied, (\d+) patterns skipped/missing, (\d+) errors")

rows = []
for lf in sorted(glob.glob(os.path.join(LOGDIR, "*.log"))):
    base = os.path.basename(lf)
    m = re.match(r"copy_config_(.+?)_(\d{8}_\d{6})\.log", base)
    cfg = m.group(1) if m else "?"
    when = m.group(2) if m else ""
    dst_base = cfg_dst.get(cfg, {}).get("dst_base_dir", "")
    cur_src, cur_sess, files = None, None, []
    for line in open(lf, errors="ignore"):
        r = re_resolved.search(line)
        if r: cur_src = r.group(1); continue
        p = re_proc.search(line)
        if p: cur_sess = p.group(1); files = []; continue
        c = re_copy.search(line)
        if c: files.append(c.group(1)); continue
        o = re_ok.search(line)
        if o:
            sess = o.group(1)
            rows.append({
                "log_date": when, "config": cfg, "session_id": sess,
                "source_path": cur_src or "",
                "dst_base_dir": dst_base,
                "dst_path": os.path.join(dst_base, sess) if dst_base else "",
                "n_copied": o.group(2), "n_skipped": o.group(3), "n_errors": o.group(4),
                "files": ";".join(files), "log_file": base,
            })
            cur_src, cur_sess, files = None, None, []

rows.sort(key=lambda r: (r["session_id"], r["config"], r["log_date"]))
cols = ["session_id","config","source_path","dst_path","dst_base_dir",
        "n_copied","n_skipped","n_errors","files","log_date","log_file"]
with open(OUT, "w", newline="") as f:
    w = csv.DictWriter(f, fieldnames=cols); w.writeheader()
    for r in rows: w.writerow(r)

print(f"Wrote {OUT}  ({len(rows)} session-copy records from {len(glob.glob(os.path.join(LOGDIR,'*.log')))} logs)")
# quick summary: unique source roots
roots = sorted({os.path.dirname(os.path.dirname(r['source_path'])) for r in rows if r['source_path']})
print("Source roots seen:")
for rt in roots: print("  ", rt)
