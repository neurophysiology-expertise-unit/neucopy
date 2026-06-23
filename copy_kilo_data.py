#!/usr/bin/env python3
"""
copy_kilo_data.py

Copies Kilosort output files from a nested server directory to a flat
destination directory, driven by sessions.csv and config.json.

Features:
- Path templates for source directories
- Alternative filenames for missing files
- MD5 integrity checks
- "Skip if identical" logic
- Full logging to file and console

Compatible with Python 3.7+.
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


def get_md5(file_path: Path) -> str:
    """Calculate MD5 hash of a file."""
    hash_md5 = hashlib.md5()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(4096), b""):
            hash_md5.update(chunk)
    return hash_md5.hexdigest()


def setup_logging(log_dir: Path) -> logging.Logger:
    """Setup logging to console and file."""
    log_dir.mkdir(parents=True, exist_ok=True)
    timestamp = time.strftime("%Y%m%d_%H%M%S")
    log_file = log_dir / f"copy_report_{timestamp}.log"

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
    return logger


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
                # Build session_id from date and animal_name
                sid = f"{row['date'].strip()}_{row['animal_name'].strip()}"
            
            if sid and sid not in sessions:
                sessions.append(sid)
    return sessions


def resolve_source_file(src_dir: Path, src_pattern: str, logger: logging.Logger) -> Optional[Path]:
    """Resolve a filename using glob patterns (wildcards)."""
    # If it's a direct path without wildcards, check existence first
    if "*" not in src_pattern and "?" not in src_pattern:
        path = src_dir / src_pattern
        if path.exists():
            return path
        # Try checking parent directories
        for p in [src_dir.parent, src_dir.parent.parent]:
            path = p / src_pattern
            if path.exists():
                return path
        return None

    # Use glob for wildcard matching
    try:
        matches = list(src_dir.glob(src_pattern))
        if not matches:
            # Try parent directories for wildcard matching
            for p in [src_dir.parent, src_dir.parent.parent]:
                matches = list(p.glob(src_pattern))
                if matches:
                    break
        if not matches:
            return None
        
        if len(matches) > 1:
            logger.warning(f"           [MULT] Multiple files match '{src_pattern}': {[m.name for m in matches]}. Using first match: {matches[0].name}")
        
        return matches[0]
    except Exception as e:
        logger.error(f"           [ERR]  Glob error for '{src_pattern}': {e}")
        return None


def copy_session(
    session_id: str,
    config: dict,
    logger: logging.Logger,
    dry_run: bool = False,
    scan: bool = False,
) -> bool:
    src_base = Path(config["src_base_dir"])
    dst_base = Path(config["dst_base_dir"])
    path_template = config.get("src_path_template", "catgt_{session_id}_g0/{session_id}_g0_imec0/imec0_ks25")
    
    src_rel_path = path_template.format(session_id=session_id)
    src_dir = src_base / src_rel_path
    dst_dir = dst_base / session_id

    if not src_dir.exists():
        session_root = src_base / session_id
        if session_root.exists():
            # Search dynamically for kilosort folders under the session directory
            subdirs = list(session_root.glob("**/imec0_ks2_auto"))
            if not subdirs:
                subdirs = list(session_root.glob("**/imec0_ks2"))
            if not subdirs:
                subdirs = list(session_root.glob("**/*ks2*"))
            if subdirs:
                src_dir = subdirs[0]
                logger.info(f"           [AUTO] Found Kilosort folder dynamically at: {src_dir}")

    if not src_dir.exists():
        return False

    logger.info(f"Processing session: {session_id}")
    if not dry_run:
        dst_dir.mkdir(parents=True, exist_ok=True)

    copied, skipped, errors = 0, 0, 0
    files_cfg = config["files_to_copy"]
    
    for f_cfg in files_cfg:
        src_pattern = f_cfg["src"]
        dst_name = f_cfg["dst"]
        
        src_file = resolve_source_file(src_dir, src_pattern, logger)
        if src_file and "*" in dst_name:
            dst_file = dst_dir / src_file.name
        else:
            dst_file = dst_dir / dst_name

        if not src_file:
            logger.error(f"           [MISS] No file found matching: {src_pattern}")
            skipped += 1
            continue

        # Check if destination exists
        do_copy = True
        if dst_file.exists():
            policy = config.get("overwrite_policy", "skip_if_identical")
            if policy == "skip_if_identical":
                try:
                    src_md5 = get_md5(src_file)
                    dst_md5 = get_md5(dst_file)
                    if src_md5 == dst_md5:
                        logger.info(f"           [SAME] {f_cfg['dst']} - identical, skipping")
                        do_copy = False
                    else:
                        logger.info(f"           [DIFF] {f_cfg['dst']} - different, will overwrite")
                except Exception as e:
                    logger.error(f"           [ERR]  Failed to compare MD5 for {f_cfg['dst']}: {e}")
            elif policy == "never":
                logger.info(f"           [SKIP] {f_cfg['dst']} - already exists")
                do_copy = False

        if do_copy:
            try:
                if not dry_run:
                    shutil.copy2(src_file, dst_file)
                    # Verify integrity if requested
                    if config.get("integrity_check", True):
                        src_md5 = get_md5(src_file)
                        dst_md5 = get_md5(dst_file)
                        if src_md5 != dst_md5:
                            logger.error(f"           [FAIL] Integrity check failed for {f_cfg['dst']}!")
                            errors += 1
                        else:
                            logger.info(f"           [COPY] {f_cfg['dst']} (verified)")
                    else:
                        logger.info(f"           [COPY] {f_cfg['dst']}")
                copied += 1
            except Exception as e:
                logger.error(f"           [ERR]  Failed to copy {f_cfg['dst']}: {e}")
                errors += 1

    # Scan mode - only if there are actual missing files or errors
    if scan and (skipped > 0 or errors > 0) and src_dir.exists():
        actual = sorted(src_dir.iterdir())
        logger.info(f"           [SCAN] Contents of {src_dir.name}/:")
        for f in actual:
            logger.info(f"                  {f.name}")

    tag = "[DRY-RUN]" if dry_run else "[OK]"
    logger.info(
        f"  {tag}  {session_id} — "
        f"{copied} copied, {skipped} missing, {errors} errors"
    )
    return True


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Copy Kilosort output files per session.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--config",   default="config.json",  help="Config JSON file")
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
    logger = setup_logging(log_dir)

    logger.info(f"Python {sys.version.split()[0]} — "
                f"{'DRY RUN — ' if args.dry_run else ''}Neuropixels File Copy (neucopy)")
    logger.info(f"  Source Root : {config['src_base_dir']}")
    print(f"  Dest Root   : {config['dst_base_dir']}")
    logger.info(f"  Sessions    : {len(sessions)}")
    logger.info("-" * 60)

    n_ok = 0
    skipped_sessions = []
    for session_id in sessions:
        if copy_session(session_id, config, logger, dry_run=args.dry_run, scan=args.scan):
            n_ok += 1
        else:
            skipped_sessions.append(session_id)

    logger.info("-" * 60)
    verb = "would be processed" if args.dry_run else "processed"
    logger.info(f"Done. {n_ok} sessions {verb}, {len(skipped_sessions)} skipped.")
    
    if skipped_sessions:
        logger.warning("\nSESSIONS TO FIX (Source folder not found):")
        for sid in skipped_sessions:
            logger.warning(f"  - {sid}")


if __name__ == "__main__":
    main()
