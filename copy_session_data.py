#!/usr/bin/env python3
"""
copy_session_data.py

Copies Kilosort outputs and other pipeline directories (events, sniff, TDMS, stimlogs)
from server source directories to a tracking destination directory.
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
    log_file = log_dir / f"copy_session_report_{timestamp}.log"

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
    """Load sessions from CSV."""
    sessions = []
    with open(sessions_path, newline="") as f:
        reader = csv.DictReader(f)
        fields = reader.fieldnames or []
        for row in reader:
            if "session_id" in fields:
                sid = row["session_id"].strip()
            else:
                sid = f"{row['date'].strip()}_{row['animal_name'].strip()}"
            if sid and sid not in sessions:
                sessions.append(sid)
    return sessions


def resolve_source_file(src_dir: Path, src_pattern: str, logger: logging.Logger) -> Optional[Path]:
    """Resolve a filename using glob patterns (wildcards) with parent fallbacks."""
    if "*" not in src_pattern and "?" not in src_pattern:
        path = src_dir / src_pattern
        if path.exists():
            return path
        # Try checking parent directories (for meta files outside ks folder)
        for p in [src_dir.parent, src_dir.parent.parent]:
            path = p / src_pattern
            if path.exists():
                return path
        return None

    try:
        matches = list(src_dir.glob(src_pattern))
        if not matches:
            for p in [src_dir.parent, src_dir.parent.parent]:
                matches = list(p.glob(src_pattern))
                if matches:
                    break
        if not matches:
            return None
        if len(matches) > 1:
            logger.warning(f"           [MULT] Multiple files match '{src_pattern}': {[m.name for m in matches]}. Using first: {matches[0].name}")
        return matches[0]
    except Exception as e:
        logger.error(f"           [ERR]  Glob error for '{src_pattern}': {e}")
        return None


def copy_kilo_files(
    session_id: str,
    src_base: Path,
    dst_base: Path,
    config: dict,
    logger: logging.Logger,
    dry_run: bool = False,
) -> bool:
    """Helper to copy specific Kilosort files."""
    path_template = config.get("src_path_template", "catgt_{session_id}_g0/{session_id}_g0_imec0/imec0_ks25")
    src_rel_path = path_template.format(session_id=session_id)
    src_dir = src_base / src_rel_path
    dst_dir = dst_base / "KILO_data" / session_id

    if not src_dir.exists():
        session_root = src_base / session_id
        if session_root.exists():
            subdirs = list(session_root.glob("**/imec0_ks2_auto"))
            if not subdirs:
                subdirs = list(session_root.glob("**/imec0_ks2"))
            if not subdirs:
                subdirs = list(session_root.glob("**/*ks2*"))
            if subdirs:
                src_dir = subdirs[0]
                logger.info(f"           [AUTO] Found Kilosort folder dynamically at: {src_dir}")

    if not src_dir.exists():
        logger.error(f"  [MISSING KILO] Session root/kilosort folder not found for {session_id}")
        return False

    if not dry_run:
        dst_dir.mkdir(parents=True, exist_ok=True)

    copied, skipped, errors = 0, 0, 0
    files_cfg = config.get("files_to_copy", [])

    for f_cfg in files_cfg:
        src_pattern = f_cfg["src"]
        dst_name = f_cfg["dst"]

        src_file = resolve_source_file(src_dir, src_pattern, logger)
        if src_file and "*" in dst_name:
            dst_file = dst_dir / src_file.name
        else:
            dst_file = dst_dir / dst_name

        if not src_file:
            logger.info(f"           [MISS] Kilo file not found: {src_pattern}")
            skipped += 1
            continue

        do_copy = True
        if dst_file.exists():
            policy = config.get("overwrite_policy", "skip_if_identical")
            if policy == "skip_if_identical":
                try:
                    if get_md5(src_file) == get_md5(dst_file):
                        logger.info(f"           [SAME] Kilo {dst_file.name} - identical, skipping")
                        do_copy = False
                    else:
                        logger.info(f"           [DIFF] Kilo {dst_file.name} - different, will overwrite")
                except Exception as e:
                    logger.error(f"           [ERR]  MD5 check failed: {e}")
            elif policy == "never":
                do_copy = False

        if do_copy:
            try:
                if not dry_run:
                    shutil.copy2(src_file, dst_file)
                    if config.get("integrity_check", True):
                        if get_md5(src_file) != get_md5(dst_file):
                            logger.error(f"           [FAIL] Integrity failed for {dst_file.name}!")
                            errors += 1
                        else:
                            logger.info(f"           [COPY] Kilo {dst_file.name} (verified)")
                    else:
                        logger.info(f"           [COPY] Kilo {dst_file.name}")
                else:
                    logger.info(f"           [DRY-COPY] Kilo {dst_file.name}")
                copied += 1
            except Exception as e:
                logger.error(f"           [ERR]  Failed to copy {dst_file.name}: {e}")
                errors += 1

    logger.info(f"           [KILO] Kilosort copy complete: {copied} copied, {skipped} skipped, {errors} errors")
    return errors == 0


def copy_entire_directory(
    session_id: str,
    data_type: str,
    src_base: Path,
    dst_base_dir: Path,
    logger: logging.Logger,
    dry_run: bool = False,
    fallbacks: List[Path] = None,
) -> bool:
    """Helper to copy all files recursively from a source session folder to destination folder."""
    src_dir = src_base / session_id
    
    if not src_dir.exists() and fallbacks:
        for f_base in fallbacks:
            p = f_base / session_id
            if p.exists():
                src_dir = p
                logger.info(f"           [AUTO] Found {data_type} folder dynamically via fallback: {src_dir}")
                break

    dst_dir = dst_base_dir / data_type / session_id

    if not src_dir.exists():
        logger.warning(f"           [MISS] {data_type} folder not found for {session_id}")
        return False

    logger.info(f"           [COPY] Copying entire {data_type} directory...")
    
    if dry_run:
        files = list(src_dir.rglob("*"))
        logger.info(f"           [DRY-RUN] Would copy {len(files)} items from {src_dir} to {dst_dir}")
        return True

    try:
        dst_dir.mkdir(parents=True, exist_ok=True)
        for item in src_dir.iterdir():
            dst_item = dst_dir / item.name
            if item.is_dir():
                if dst_item.exists():
                    shutil.rmtree(dst_item)
                shutil.copytree(item, dst_item)
            else:
                shutil.copy2(item, dst_item)
        logger.info(f"           [OK]   {data_type} directory copied successfully.")
        return True
    except Exception as e:
        logger.error(f"           [ERR]  Failed to copy {data_type} directory: {e}")
        return False


def copy_session(
    session_id: str,
    config: dict,
    logger: logging.Logger,
    dry_run: bool = False,
) -> bool:
    logger.info(f"============================================================")
    logger.info(f"Processing session: {session_id}")
    
    dst_base = Path(config["dst_base_dir"])
    src_dirs = config.get("src_dirs", {})
    
    success = True
    
    # 1. Copy Kilosort files
    kilo_src_base = Path(src_dirs.get("KILO_data", "/mnt/sysfs01/preprocessed_data/ephys_sorted"))
    kilo_success = copy_kilo_files(session_id, kilo_src_base, dst_base, config, logger, dry_run=dry_run)
    success = success and kilo_success
    
    # 2. Copy events_data
    events_src_base = Path(src_dirs.get("events_data", "/mnt/sysfs01/preprocessed_data/events_extracted"))
    events_fallbacks = [Path("/mnt/sysfs01/users/cagatay/aon_pir_rev/aon_pir_KILO2/events_data")]
    copy_entire_directory(session_id, "events_data", events_src_base, dst_base, logger, dry_run=dry_run, fallbacks=events_fallbacks)
    
    # 3. Copy tdms_data
    tdms_src_base = Path(src_dirs.get("tdms_data", "/mnt/sysfs01/raw_data/TDMS"))
    tdms_fallbacks = [Path("/mnt/sysfs01/users/cagatay/aon_pir_rev/aon_pir_KILO2/tdms_data")]
    copy_entire_directory(session_id, "tdms_data", tdms_src_base, dst_base, logger, dry_run=dry_run, fallbacks=tdms_fallbacks)
    
    # 4. Copy raw_sniff_data
    flir_raw_src = Path(src_dirs.get("raw_sniff_data", "/mnt/sysfs01/raw_data/FLIR"))
    copy_entire_directory(session_id, "raw_sniff_data", flir_raw_src, dst_base, logger, dry_run=dry_run)
    
    # 5. Copy sniff_data (preprocessed FLIR)
    flir_prep_src = Path(src_dirs.get("sniff_data", "/mnt/sysfs01/preprocessed_data/FLIR_sorted"))
    flir_prep_fallbacks = [Path("/mnt/sysfs01/users/cagatay/aon_pir_rev/aon_pir_KILO2/sniff_data")]
    copy_entire_directory(session_id, "sniff_data", flir_prep_src, dst_base, logger, dry_run=dry_run, fallbacks=flir_prep_fallbacks)

    # 6. Copy stimlog_data
    stimlog_src_base = Path(src_dirs.get("stimlog_data", "/mnt/sysfs01/users/cagatay/aon_pir_rev/aon_pir_KILO2/stimlog_data"))
    stimlog_fallbacks = [Path("/mnt/sysfs01/users/cagatay/aon_pir_rev/aon_pir_KILO/stimlog_data")]
    copy_entire_directory(session_id, "stimlog_data", stimlog_src_base, dst_base, logger, dry_run=dry_run, fallbacks=stimlog_fallbacks)

    return success


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Copy all pipeline data types per session.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--config",   default="config.json",  help="Config JSON file")
    parser.add_argument("--sessions", default="sessions.csv", help="Sessions CSV file")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Preview what would be copied without touching any files",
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
                f"{'DRY RUN — ' if args.dry_run else ''}Pipeline File Copy (neucopy)")
    logger.info(f"  Dest Root   : {config['dst_base_dir']}")
    logger.info(f"  Sessions    : {len(sessions)}")
    logger.info("-" * 60)

    n_ok = 0
    for session_id in sessions:
        if copy_session(session_id, config, logger, dry_run=args.dry_run):
            n_ok += 1

    logger.info("-" * 60)
    verb = "would be processed" if args.dry_run else "processed"
    logger.info(f"Done. {n_ok} sessions {verb}.")


if __name__ == "__main__":
    main()
