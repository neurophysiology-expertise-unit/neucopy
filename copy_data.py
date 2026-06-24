#!/usr/bin/env python3
"""
copy_data.py

A generic utility to copy pipeline session data files from source directories
to a tracking destination directory based on a JSON config file and a sessions CSV list.
Supports glob patterns, parent directory fallbacks, overwrite policies, and integrity checks.
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import sys
import hashlib
import logging
import time
from pathlib import Path
from typing import List, Dict, Optional, Any

# --- provenance manifest: one CSV per run (paired with the log file), recording
#     where each session's files came from. Written on dry-run too, so a dry-run
#     produces a source->dest MAP of what would be copied, without copying. ---
MANIFEST_COLS = ["mode", "session_id", "source_path", "dst_path", "dst_base_dir",
                 "n_copied", "n_skipped", "n_errors", "files"]


def append_manifest(manifest_path: Optional[Path], row: dict) -> None:
    """Append one session record to this run's provenance CSV."""
    if manifest_path is None:
        return
    try:
        new = not manifest_path.exists()
        with open(manifest_path, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=MANIFEST_COLS)
            if new:
                w.writeheader()
            w.writerow({k: row.get(k, "") for k in MANIFEST_COLS})
    except Exception as e:  # never let provenance logging break a copy run
        logging.getLogger("neucopy").warning(f"  [MANIFEST] could not write provenance row: {e}")


def get_md5(file_path: Path) -> str:
    """Calculate MD5 hash of a file."""
    hash_md5 = hashlib.md5()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(4096), b""):
            hash_md5.update(chunk)
    return hash_md5.hexdigest()


def setup_logging(log_dir: Path, config_name: str):
    """Setup logging to console and file."""
    log_dir.mkdir(parents=True, exist_ok=True)
    timestamp = time.strftime("%Y%m%d_%H%M%S")
    log_file = log_dir / f"copy_{config_name}_{timestamp}.log"

    logger = logging.getLogger("neucopy")
    logger.setLevel(logging.INFO)

    # File handler
    fh = logging.FileHandler(log_file)
    fh.setLevel(logging.INFO)
    formatter = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
    fh.setFormatter(formatter)
    logger.addHandler(fh)

    # Console handler
    ch = logging.StreamHandler()
    ch.setLevel(logging.INFO)
    console_formatter = logging.Formatter('%(message)s')
    ch.setFormatter(console_formatter)
    logger.addHandler(ch)

    logger.info(f"Logging to: {log_file}")
    return logger, log_file


def load_config(config_path: Path) -> dict:
    with open(config_path) as f:
        return json.load(f)


def load_sessions(sessions_path: Path) -> List[str]:
    """Load sessions from CSV. Supports 'session_id' or ('date' + 'animal_name')."""
    sessions = []
    with open(sessions_path, newline="") as f:
        reader = csv.DictReader(f)
        fields = reader.fieldnames or []
        
        has_session_id = "session_id" in fields
        has_date_animal = "date" in fields and "animal_name" in fields
        
        if not (has_session_id or has_date_animal):
            sys.exit(
                f"ERROR: '{sessions_path}' must have either 'session_id' or "
                f"both 'date' and 'animal_name' columns. Found: {fields}"
            )
            
        for row in reader:
            if has_session_id:
                sid = row["session_id"].strip()
            else:
                sid = f"{row['date'].strip()}_{row['animal_name'].strip()}"
            
            if sid and sid not in sessions:
                sessions.append(sid)
    return sessions


def resolve_source_files(src_dir: Path, src_pattern: str, logger: logging.Logger) -> List[Path]:
    """Resolve all files matching a pattern, checking parent directories if not found."""
    # If no wildcards, handle as a direct filename or relative path
    if "*" not in src_pattern and "?" not in src_pattern:
        path = src_dir / src_pattern
        if path.exists():
            return [path]
        # Try checking parent directories
        for p in [src_dir.parent, src_dir.parent.parent]:
            path = p / src_pattern
            if path.exists():
                return [path]
        return []

    # Wildcard glob search
    try:
        matches = list(src_dir.glob(src_pattern))
        if not matches:
            # Try parent directories for wildcard matching
            for p in [src_dir.parent, src_dir.parent.parent]:
                matches = list(p.glob(src_pattern))
                if matches:
                    break
        # Sort matches for deterministic order
        return sorted(matches)
    except Exception as e:
        logger.error(f"           [ERR]  Glob error for '{src_pattern}': {e}")
        return []


def copy_session(
    session_id: str,
    config: dict,
    logger: logging.Logger,
    dry_run: bool = False,
    scan: bool = False,
    manifest_path: Optional[Path] = None,
) -> bool:
    src_base = Path(config["src_base_dir"])
    dst_base = Path(config["dst_base_dir"])
    
    # Path template resolution (defaults to session_id if not specified)
    path_template = config.get("src_path_template", "{session_id}")
    src_rel_path = path_template.format(session_id=session_id)
    src_dir = src_base / src_rel_path
    dst_dir = dst_base / session_id

    # Fallback/dynamic search for kilosort folders or session folders with suffixes
    if not src_dir.exists() and ("KILO" in config.get("src_base_dir", "") or "ephys" in config.get("src_base_dir", "") or "ks2" in path_template):
        # Try glob matching the session_id first (e.g. session_id*) to handle folder name suffixes
        matching_dirs = [d for d in src_base.glob(f"{session_id}*") if d.is_dir()]
        if matching_dirs:
            src_dir = matching_dirs[0]
            logger.info(f"           [AUTO] Found session folder dynamically at: {src_dir}")
        else:
            session_root = src_base / session_id
            if session_root.exists():
                # Search dynamically using shallow globs (much faster than recursive **/ glob)
                subdirs = []
                for pattern in ["*/*_auto", "*/imec0_ks2_auto", "*/imec0_ks2", "*/*/imec0_ks2_auto", "*/*/imec0_ks2", "*/*ks2*"]:
                    subdirs = list(session_root.glob(pattern))
                    if subdirs:
                        break
                if not subdirs:
                    # Last resort recursive glob
                    subdirs = list(session_root.glob("**/imec0_ks2_auto"))
                if not subdirs:
                    subdirs = list(session_root.glob("**/imec0_ks2"))
                if subdirs:
                    src_dir = subdirs[0]
                    logger.info(f"           [AUTO] Found Kilosort folder dynamically at: {src_dir}")

    # If the src_dir exists but is just a parent wrapper, resolve to the actual child folder
    if src_dir.exists() and ("ephys" in config.get("src_base_dir", "") or "raw" in config.get("src_base_dir", "")):
        sub_dirs = [d for d in src_dir.iterdir() if d.is_dir() and (d.name.startswith(session_id) or "_g" in d.name)]
        if sub_dirs:
            src_dir = sub_dirs[0]
            logger.info(f"           [AUTO] Resolved to nested session folder: {src_dir}")

    if not src_dir.exists():
        logger.warning(f"  [MISSING] Source folder not found for session {session_id}: {src_dir}")
        append_manifest(manifest_path, {
            "mode": "missing", "session_id": session_id,
            "source_path": str(src_dir), "dst_path": str(dst_dir),
            "dst_base_dir": str(dst_base), "n_copied": 0, "n_skipped": 0,
            "n_errors": 0, "files": "",
        })
        return False

    logger.info(f"Processing session: {session_id}")
    if not dry_run:
        dst_dir.mkdir(parents=True, exist_ok=True)

    copied, skipped, errors = 0, 0, 0
    copied_files: List[str] = []
    files_cfg = config.get("files_to_copy", [])
    
    for f_cfg in files_cfg:
        src_pattern = f_cfg["src"]
        dst_name = f_cfg["dst"]
        
        src_files = resolve_source_files(src_dir, src_pattern, logger)
        if not src_files:
            logger.info(f"           [MISS] No file found matching: {src_pattern}")
            skipped += 1
            continue

        for src_file in src_files:
            # Resolve destination file name
            if "*" in dst_name:
                dst_file = dst_dir / src_file.name
            else:
                # If multiple files match a static destination, they will overwrite each other.
                # In that case, warn and preserve original names if there are indeed multiple matches.
                if len(src_files) > 1:
                    logger.warning(f"           [WARN] Multiple matches for static dst '{dst_name}'. Copying as '{src_file.name}' to avoid overwrite.")
                    dst_file = dst_dir / src_file.name
                else:
                    dst_file = dst_dir / dst_name

            do_copy = True
            if dst_file.exists():
                policy = config.get("overwrite_policy", "skip_if_identical")
                if policy == "skip_if_identical":
                    try:
                        src_md5 = get_md5(src_file)
                        dst_md5 = get_md5(dst_file)
                        if src_md5 == dst_md5:
                            logger.info(f"           [SAME] {dst_file.name} - identical, skipping")
                            do_copy = False
                        else:
                            logger.info(f"           [DIFF] {dst_file.name} - different, will overwrite")
                    except Exception as e:
                        logger.error(f"           [ERR]  Failed to compare MD5 for {dst_file.name}: {e}")
                elif policy == "never":
                    try:
                        if dst_file.stat().st_size == src_file.stat().st_size:
                            logger.info(f"           [SKIP] {dst_file.name} - already exists and size matches")
                            do_copy = False
                        else:
                            logger.info(f"           [SIZE-DIFF] {dst_file.name} - size mismatch ({dst_file.stat().st_size} vs {src_file.stat().st_size}), will overwrite")
                    except Exception as e:
                        logger.error(f"           [ERR]  Failed to compare size for {dst_file.name}: {e}")

            if do_copy:
                try:
                    if not dry_run:
                        shutil.copy2(src_file, dst_file)
                        if config.get("integrity_check", True):
                            src_md5 = get_md5(src_file)
                            dst_md5 = get_md5(dst_file)
                            if src_md5 != dst_md5:
                                logger.error(f"           [FAIL] Integrity check failed for {dst_file.name}!")
                                errors += 1
                            else:
                                logger.info(f"           [COPY] {dst_file.name} (verified)")
                        else:
                            logger.info(f"           [COPY] {dst_file.name}")
                    else:
                        logger.info(f"           [DRY-COPY] {dst_file.name}")
                    copied += 1
                    copied_files.append(dst_file.name)
                except Exception as e:
                    logger.error(f"           [ERR]  Failed to copy {dst_file.name}: {e}")
                    errors += 1

    if scan and (skipped > 0 or errors > 0) and src_dir.exists():
        actual = sorted(src_dir.iterdir())
        logger.info(f"           [SCAN] Contents of {src_dir.name}/:")
        for f in actual:
            logger.info(f"                  {f.name}")

    tag = "[DRY-RUN]" if dry_run else "[OK]"
    logger.info(
        f"  {tag}  {session_id} — "
        f"{copied} copied, {skipped} patterns skipped/missing, {errors} errors"
    )

    # record provenance (source -> dest) so it is readable later without log-parsing.
    # On dry-run, `copied`/`copied_files` are what WOULD be copied -> a pure map.
    append_manifest(manifest_path, {
        "mode": "dry-run" if dry_run else "copy",
        "session_id": session_id,
        "source_path": str(src_dir),
        "dst_path": str(dst_dir),
        "dst_base_dir": str(dst_base),
        "n_copied": copied,
        "n_skipped": skipped,
        "n_errors": errors,
        "files": ";".join(copied_files),
    })
    return True


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Copy session data files based on a JSON config.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--config",   required=True,          help="Config JSON file")
    parser.add_argument("--sessions", default="sessions.csv", help="Sessions CSV file")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Preview what would be copied without touching any files",
    )
    parser.add_argument(
        "--scan", action="store_true",
        help="List actual contents of the source folder on mismatches",
    )
    args = parser.parse_args()

    config_path   = Path(args.config)
    sessions_path = Path(args.sessions)

    for p in (config_path, sessions_path):
        if not p.exists():
            sys.exit(f"ERROR: File not found: {p}")

    config   = load_config(config_path)
    sessions = load_sessions(sessions_path)
    
    # Setup logging
    log_dir = Path(config.get("log_dir", "logs"))
    if not log_dir.is_absolute():
        log_dir = config_path.parent / log_dir
    config_name = config_path.stem
    logger, log_file = setup_logging(log_dir, config_name)
    # one manifest CSV per run, paired with this run's log file
    manifest_path = log_file.with_name("manifest_" + log_file.stem[len("copy_"):] + ".csv")
    logger.info(f"Manifest    : {manifest_path}")

    logger.info(f"Python {sys.version.split()[0]} — "
                f"{'DRY RUN — ' if args.dry_run else ''}File Copy Utility (neucopy)")
    logger.info(f"  Config      : {config_path.name}")
    logger.info(f"  Source Root : {config['src_base_dir']}")
    logger.info(f"  Dest Root   : {config['dst_base_dir']}")
    logger.info(f"  Sessions    : {len(sessions)}")
    logger.info("-" * 60)

    n_ok = 0
    skipped_sessions = []
    for session_id in sessions:
        if copy_session(session_id, config, logger, dry_run=args.dry_run, scan=args.scan, manifest_path=manifest_path):
            n_ok += 1
        else:
            skipped_sessions.append(session_id)

    logger.info("-" * 60)
    verb = "would be processed" if args.dry_run else "processed"
    logger.info(f"Done. {n_ok} sessions {verb}, {len(skipped_sessions)} skipped/not found.")
    
    if skipped_sessions:
        logger.warning("\nSESSIONS SKIPPED (Source folder not found):")
        for sid in skipped_sessions:
            logger.warning(f"  - {sid}")


if __name__ == "__main__":
    main()
