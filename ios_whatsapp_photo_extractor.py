#!/usr/bin/env python3
"""
iOS WhatsApp Photo Extractor
===========================

This module provides a refactored and extended version of the original
WhatsApp Appliance tool (now renamed **iOS WhatsApp Photo Extractor**) for extracting and organising media from iOS
backups.  It retains backwards compatibility with the v1 workflow but
introduces several key improvements.  The new version supports
**encrypted and unencrypted** iTunes backups: if no passphrase is
supplied, the tool reads the manifest and copies hashed files from
an unencrypted backup directly.  Key improvements include:

* **Minimal Extraction:** When working with an encrypted iPhone backup,
  v1 always extracted the entire WhatsApp domain before organising
  attachments for a single contact.  This new version allows callers to
  specify a single contact (JID or phone number) up front.  Only the
  SQLite database and that contact's media directory are pulled from
  the backup.  This greatly reduces the amount of data that needs to
  be decrypted and copied.

* **Optional Camera Roll:** A new option allows extraction of the
  device's camera roll from the same encrypted backup.  Camera roll
  photos and videos live under the ``CameraRollDomain`` in the backup
  manifest.  When enabled, these files are extracted alongside
  WhatsApp data and placed into a dedicated ``Camera Roll`` folder in
  the organised output.

* **Architecture:** The extraction logic has been factored into a
  general-purpose function ``extract_domains_from_backup()`` which can
  handle multiple domains and optional prefix filters.  This makes it
  easier to extend the tool to support other domains in the future.

* **Production Stability & Speed:** Error handling and progress
  reporting have been standardised.  Minimal extraction cuts down on
  unnecessary work, making the tool faster when the user only cares
  about a specific WhatsApp conversation.  The organiser retains the
  same copy semantics and verification options as v1.

The GUI has been lightly updated to support the optional camera roll
extraction.  When running in backup mode, enabling the "All contacts"
option will still extract the entire WhatsApp domain.  Disabling it
and entering a single phone/JID triggers the minimal extraction

* **Unencrypted Backup Support:** v1 could only operate on encrypted
  backups via the ``iphone_backup_decrypt`` library.  v2 now
  automatically detects when no passphrase is provided and extracts
  files directly from an unencrypted iTunes backup by copying hashed
  filenames based on the ``Manifest.db`` index.
behaviour.

If you are only interested in running the CLI logic programmatically,
the key functions exposed are:

* ``extract_domains_from_backup`` – decrypt and extract specific
  domains from an iOS backup using optional filters.
* ``copy_one_contact`` – organise media for a single WhatsApp JID
  folder into an output directory.
* ``copy_camera_roll`` – organise media from an extracted camera roll
  directory into an output directory.
"""

import argparse
import csv
import os
import queue
import re
import shutil
import sqlite3
import sys
import threading
import time
import unicodedata
import plistlib
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Optional, List, Tuple, Dict

# ----------------- Optional dependency (only needed for encrypted backups) -----------------
try:
    from iphone_backup_decrypt import EncryptedBackup
except Exception:
    # When the decrypt library is missing the GUI will warn the user.  In CLI
    # mode, functions that require it will raise appropriate errors.
    EncryptedBackup = None  # handled in GUI

# ---------- Windows-friendly output ----------
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
except Exception:
    pass

# WhatsApp domain name in iPhone backup manifest
WA_DOMAIN = "AppDomainGroup-group.net.whatsapp.WhatsApp.shared"

# Camera roll domain for iOS backups.  Photos and videos taken with the
# device live under this domain, primarily in the ``Media/DCIM`` and
# ``Media/PhotoData/Mutations/DCIM`` subdirectories.  See
# https://pypi.org/project/iOSbackup/ for details on iOS backup domains.
CAMERA_ROLL_DOMAIN = "CameraRollDomain"
CAMERA_ROLL_PREFIXES = ["Media/DCIM/", "Media/PhotoData/Mutations/DCIM/"]

JID_RE = re.compile(r"^(\+?\d+)@s\.whatsapp\.net$", re.IGNORECASE)
ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1F]')

# Supported media file extensions.  WebP is intentionally excluded as
# native WhatsApp attachments never use that format.
PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".heic", ".gif"}
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".avi"}

JUNK_EXTS = {".db", ".sqlite", ".plist", ".json", ".tmp", ".log", ".txt", ".ini"}
JUNK_NAMES = {".ds_store", "thumbs.db"}

DEFAULT_PROGRESS_EVERY = 250


# ----------------- helpers -----------------

def normalize_display_name(s: str) -> str:
    """Normalise and remove accents from a display name for use on disk."""
    s = unicodedata.normalize("NFKC", s or "")
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    return s.strip()

def win_safe_component(s: str) -> str:
    """Convert a string into a Windows-friendly filesystem component."""
    s = normalize_display_name(s)
    s = ILLEGAL.sub("_", s).strip(" .")
    # avoid reserved device names
    if re.fullmatch(r"(?i)con|prn|aux|nul|com[1-9]|lpt[1-9]", s or ""):
        s = "_" + s
    return s if s else "_"

def win_safe_path(base: str, *parts) -> str:
    """Build a path under ``base`` from additional components, cleaning
    each component for Windows compatibility."""
    p = Path(base)
    for part in parts:
        if part is None:
            continue
        s = str(part)
        if not s:
            continue
        for comp in s.replace("\\", "/").split("/"):
            if comp:
                p = p / win_safe_component(comp)
    return str(p)

def normalize_phone(s: str) -> str:
    """Strip non-digit characters from a phone number while preserving an optional leading '+'."""
    s = (s or "").strip()
    plus = "+" if s.startswith("+") else ""
    digits = re.sub(r"\D", "", s)
    return plus + digits if digits else s

# -----------------------------------------------------------------------------
# Helper: candidate_jid_variants
#
# When a user provides a phone number or JID, they may include or omit the
# leading '+' sign on the country code.  WhatsApp uses the '+' variant in
# media folder names, but allowing both makes the tool more forgiving.  This
# helper generates plausible JID variants from a raw input.  For a raw phone
# number like '3581234567' it returns both '3581234567@s.whatsapp.net' and
# '+3581234567@s.whatsapp.net'.  If a full JID is provided, it returns the
# original JID and a variant with or without '+' where appropriate.
def candidate_jid_variants(raw: str) -> List[str]:
    """
    Given a user-supplied phone number or JID string, return a list of
    plausible JID variants.  Order is preserved and duplicates are removed.

    Parameters
    ----------
    raw: str
        The phone number or JID supplied by the user.  It may include
        non-digit characters and may or may not already include the
        '@s.whatsapp.net' suffix.

    Returns
    -------
    List[str]
        A list of JID strings with and without a leading '+' as appropriate.
    """
    raw = (raw or "").strip()
    variants: List[str] = []
    # If the input looks like a complete JID, extract the numeric part
    m = JID_RE.match(raw)
    if m:
        variants.append(raw)
        num = m.group(1)
        # Build variant without '+'
        digits = num.lstrip("+")
        if digits and digits != num:
            variants.append(f"{digits}@s.whatsapp.net")
        # Build variant with '+' if missing
        if not num.startswith("+") and digits:
            variants.append(f"+{digits}@s.whatsapp.net")
    else:
        # Not a full JID; treat as phone number
        digits = re.sub(r"\D", "", raw)
        if digits:
            variants.append(f"{digits}@s.whatsapp.net")
            variants.append(f"+{digits}@s.whatsapp.net")
    # Deduplicate while preserving order
    seen = set()
    result: List[str] = []
    for jid in variants:
        if jid not in seen:
            seen.add(jid)
            result.append(jid)
    return result

def extract_number_from_jid(jid: str) -> Optional[str]:
    """Extract the numeric phone part from a WhatsApp JID (e.g. '+1234@s.whatsapp.net')."""
    m = JID_RE.match(jid.strip())
    return normalize_phone(m.group(1)) if m else None

def ensure_dir(p: Path):
    """Ensure that a directory exists, creating any parent directories as needed."""
    p.mkdir(parents=True, exist_ok=True)

def best_dt_from_mtime(p: Path) -> datetime:
    """Return a datetime object for the file's modification time."""
    return datetime.fromtimestamp(p.stat().st_mtime)

def fmt_dt(dt: datetime) -> str:
    """Format a datetime for use in filenames: YYYY-MM-DD_HHMMSS."""
    return dt.strftime("%Y-%m-%d_%H%M%S")

def is_photo(ext: str) -> bool:
    return ext.lower() in PHOTO_EXTS

def is_video(ext: str) -> bool:
    return ext.lower() in VIDEO_EXTS

def is_junk_name_or_ext(p: Path) -> bool:
    n = p.name.lower()
    return (n in JUNK_NAMES) or (p.suffix.lower() in JUNK_EXTS) or n.startswith("._")

def contact_folder_name(display: str, phone: str) -> str:
    """Compose a safe folder name for a contact.  If a display name is
    present it is used, otherwise the phone number alone is used."""
    phone = phone or "Unknown"
    if display:
        return win_safe_component(f"{display} ({phone})")
    return win_safe_component(f"{phone}")

def _open_sqlite_ro(db_path: Path) -> sqlite3.Connection:
    """Open a SQLite database in read-only mode via the URI syntax."""
    db_uri = db_path.resolve().as_uri()
    return sqlite3.connect(f"{db_uri}?mode=ro", uri=True)

def verify_size(src: Path, dst: Path) -> bool:
    """Verify that two files have the same size.  When copying in
    ``verify`` mode this is used to check integrity of the copy."""
    try:
        return src.stat().st_size == dst.stat().st_size
    except Exception:
        return False


# ----------------- DB name mapping -----------------

def try_read_name_mappings(chat_db: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Extract contact names from the WhatsApp ChatStorage.sqlite database.

    Returns two dictionaries: one mapping JIDs to names and another
    mapping normalised phone numbers to names.  When multiple names are
    available for the same key the longest (most descriptive) name is
    retained.
    """
    jid_to_name: dict[str, str] = {}
    phone_to_name: dict[str, str] = {}

    def add_phone(num: str, name: str):
        digits = re.sub(r"\D", "", str(num))
        name = normalize_display_name(str(name))
        if not digits or not name:
            return
        for key in (digits, "+" + digits):
            if key not in phone_to_name or len(name) > len(phone_to_name[key]):
                phone_to_name[key] = name

    def add_jid(jid: str, name: str):
        jid = (jid or "").strip()
        name = normalize_display_name(str(name))
        if not jid or not name:
            return
        if jid not in jid_to_name or len(name) > len(jid_to_name[jid]):
            jid_to_name[jid] = name
        m = JID_RE.match(jid)
        if m:
            add_phone(m.group(1), name)

    con = _open_sqlite_ro(chat_db)
    cur = con.cursor()
    tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    if "ZWAPROFILEPUSHNAME" in tables:
        try:
            for jid, pushname in cur.execute(
                "SELECT ZJID, ZPUSHNAME FROM ZWAPROFILEPUSHNAME "
                "WHERE ZJID IS NOT NULL AND ZPUSHNAME IS NOT NULL"
            ):
                add_jid(str(jid), str(pushname))
        except sqlite3.Error:
            pass

    if "ZWACHATSESSION" in tables:
        try:
            for jid, partner in cur.execute(
                "SELECT ZCONTACTJID, ZPARTNERNAME FROM ZWACHATSESSION "
                "WHERE ZCONTACTJID IS NOT NULL AND ZPARTNERNAME IS NOT NULL"
            ):
                add_jid(str(jid), str(partner))
        except sqlite3.Error:
            pass

        try:
            for ident, partner in cur.execute(
                "SELECT ZCONTACTIDENTIFIER, ZPARTNERNAME FROM ZWACHATSESSION "
                "WHERE ZCONTACTIDENTIFIER IS NOT NULL AND ZPARTNERNAME IS NOT NULL"
            ):
                add_phone(str(ident), str(partner))
        except sqlite3.Error:
            pass

    if "ZWAGROUPMEMBER" in tables:
        try:
            for member_jid, contact_name, first_name in cur.execute(
                "SELECT ZMEMBERJID, ZCONTACTNAME, ZFIRSTNAME FROM ZWAGROUPMEMBER "
                "WHERE ZMEMBERJID IS NOT NULL"
            ):
                name = contact_name or first_name
                if name:
                    add_jid(str(member_jid), str(name))
        except sqlite3.Error:
            pass

    con.close()
    return jid_to_name, phone_to_name


# ----------------- cleanup -----------------

def clean_output_only(out_root: Path, apply: bool) -> int:
    """Remove any files in the output directory that are not supported media.

    Returns the number of files removed.  ``apply`` controls whether
    deletion actually occurs (``False`` means this is a dry run).
    """
    removed = 0
    for p in out_root.rglob("*"):
        if not p.is_file():
            continue
        ext = p.suffix.lower()

        if ext == ".webp":
            if apply:
                p.unlink(missing_ok=True)
            removed += 1
            continue

        if is_junk_name_or_ext(p):
            if apply:
                p.unlink(missing_ok=True)
            removed += 1
            continue

        if ext in PHOTO_EXTS:
            continue

        if ext in VIDEO_EXTS and p.parent.name.lower() == "videos":
            continue

        if apply:
            p.unlink(missing_ok=True)
        removed += 1

    return removed


# ----------------- manifest/log -----------------

def open_run_files(out_base: Path) -> tuple[Path, Path]:
    """Create uniquely named log and manifest files for a run.

    The files are named with a timestamp to avoid collisions.  The
    output directory is created if necessary.
    """
    ensure_dir(out_base)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = out_base / f"_run_log_{ts}.txt"
    manifest_path = out_base / f"_run_manifest_{ts}.csv"
    return log_path, manifest_path

def write_manifest_header(writer: csv.writer):
    writer.writerow([
        "when", "mode", "jid", "contact_folder", "kind",
        "src", "dst", "src_size", "dst_size", "verify", "status", "note"
    ])


# ----------------- core copy -----------------

@dataclass
class Summary:
    """Track copy statistics across a run.  This class is used by both
    WhatsApp contact copies and camera roll copies."""
    considered: int = 0
    eligible: int = 0
    copied: int = 0
    skipped: int = 0
    errors: int = 0
    photos: int = 0
    videos: int = 0
    verified_ok: int = 0
    verified_fail: int = 0

def gather_eligible_files(jid_folder: Path) -> List[Path]:
    """Return a sorted list of files under ``jid_folder`` that are photos or videos."""
    out: List[Path] = []
    for p in jid_folder.rglob("*"):
        if not p.is_file():
            continue
        ext = p.suffix.lower()
        if ext == ".webp":
            continue
        if is_junk_name_or_ext(p):
            continue
        if is_photo(ext) or is_video(ext):
            out.append(p)
    out.sort(key=lambda p: str(p).lower())
    return out

def resolve_display_name(jid: str, jid_to_name: dict[str, str], phone_to_name: dict[str, str]) -> tuple[str, str]:
    """Resolve a WhatsApp JID into a human friendly display name and phone.

    If the JID is not recognised in ``jid_to_name`` then the phone part
    itself is used.  Returns (display, phone).
    """
    phone = extract_number_from_jid(jid) or jid
    digits = re.sub(r"\D", "", phone)
    display = (
        jid_to_name.get(jid)
        or phone_to_name.get(digits)
        or phone_to_name.get("+" + digits)
        or ""
    )
    return display, phone

def copy_one_contact(
    jid_folder: Path,
    jid: str,
    out_base: Path,
    jid_to_name: dict[str, str],
    phone_to_name: dict[str, str],
    apply: bool,
    clean_output: bool,
    verify: bool,
    progress_every: int,
    limit: int,
    log_path: Path,
    manifest_path: Path,
    stop_cb=None,
    progress_cb=None,
) -> Summary:
    """Copy media files for a single WhatsApp contact from ``jid_folder`` to
    ``out_base``.

    This function closely mirrors the original v1 implementation but
    accepts additional callbacks for stopping and progress reporting.
    """
    display, phone = resolve_display_name(jid, jid_to_name, phone_to_name)
    mother = out_base / contact_folder_name(display, phone)
    videos_dir = mother / "Videos"
    ensure_dir(mother)
    ensure_dir(videos_dir)

    mode_label = "APPLY" if apply else "DRYRUN"

    files_all = [p for p in jid_folder.rglob("*") if p.is_file()]
    files = gather_eligible_files(jid_folder)
    if limit and limit > 0:
        files = files[:limit]

    summary = Summary(considered=len(files_all), eligible=len(files))

    with log_path.open("a", encoding="utf-8", errors="backslashreplace") as log_fp, \
         manifest_path.open("a", newline="", encoding="utf-8", errors="backslashreplace") as man_fp:

        writer = csv.writer(man_fp)
        if man_fp.tell() == 0:
            write_manifest_header(writer)

        if clean_output:
            removed = clean_output_only(mother, apply)
            log_fp.write(f"{mode_label} clean-output removed={removed} for {mother}\n")

        per_second_counter: dict[str, int] = {}
        t0 = time.time()

        for idx, src in enumerate(files, start=1):
            if stop_cb and stop_cb():
                log_fp.write(f"{mode_label} STOP requested during {jid}\n")
                break

            ext = src.suffix.lower()
            kind = "photo" if is_photo(ext) else "video"

            dt = best_dt_from_mtime(src)
            stamp = fmt_dt(dt)
            n = per_second_counter.get(stamp, 0) + 1
            per_second_counter[stamp] = n
            dst_name = win_safe_component(f"{stamp}_{n:04d}{ext}")

            dst_dir = videos_dir if kind == "video" else mother
            dst = dst_dir / dst_name

            # Avoid clobbering existing files by appending a suffix
            if dst.exists():
                base = dst.stem
                ext2 = dst.suffix
                i = 2
                while True:
                    cand = dst.with_name(f"{base}__{i}{ext2}")
                    if not cand.exists():
                        dst = cand
                        break
                    i += 1

            status = "PLANNED"
            note = ""
            vflag = "none"

            try:
                if apply:
                    ensure_dir(dst_dir)
                    shutil.copy2(src, dst)
                    status = "COPIED"
                    if verify:
                        vflag = "size"
                        if verify_size(src, dst):
                            summary.verified_ok += 1
                        else:
                            summary.verified_fail += 1
                            status = "VERIFY_FAIL"
                            summary.errors += 1
                else:
                    status = "PLANNED"

                summary.copied += 1
                if kind == "photo":
                    summary.photos += 1
                else:
                    summary.videos += 1

            except Exception as e:
                status = "ERROR"
                note = str(e)
                summary.errors += 1

            when = datetime.now().isoformat(timespec="seconds")
            try:
                src_size = src.stat().st_size
            except Exception:
                src_size = ""
            try:
                dst_size = dst.stat().st_size if (apply and dst.exists()) else ""
            except Exception:
                dst_size = ""

            writer.writerow([
                when, mode_label, jid, str(mother), kind,
                str(src), str(dst), src_size, dst_size, vflag, status, note
            ])

            if progress_cb and (idx <= 5 or (progress_every and idx % progress_every == 0) or idx == len(files)):
                elapsed = max(time.time() - t0, 0.001)
                rate = idx / elapsed
                progress_cb({
                    "jid": jid,
                    "display": display,
                    "phone": phone,
                    "file_index": idx,
                    "file_total": len(files),
                    "rate": rate,
                    "copied": summary.copied,
                    "errors": summary.errors,
                })

        log_fp.write(
            f"{mode_label} {jid} -> {mother} | eligible={summary.eligible} photos={summary.photos} videos={summary.videos} errors={summary.errors}\n"
        )

    return summary


def copy_camera_roll(
    camera_root: Path,
    out_base: Path,
    apply: bool,
    clean_output: bool,
    verify: bool,
    progress_every: int,
    limit: int,
    log_path: Path,
    manifest_path: Path,
    stop_cb=None,
    progress_cb=None,
) -> Summary:
    """Copy photos and videos from an extracted camera roll directory.

    The files are written into ``out_base/Camera Roll`` and
    ``out_base/Camera Roll/Videos`` similar to WhatsApp contact
    organisation.  Returns a ``Summary`` of the operation.
    """
    # Use a fixed name for the camera roll folder.  Do not include a
    # phone number in parentheses as for normal contacts.
    mother = out_base / win_safe_component("Camera Roll")
    videos_dir = mother / "Videos"
    ensure_dir(mother)
    ensure_dir(videos_dir)

    mode_label = "APPLY" if apply else "DRYRUN"

    files_all = [p for p in camera_root.rglob("*") if p.is_file()]
    files = gather_eligible_files(camera_root)
    if limit and limit > 0:
        files = files[:limit]

    summary = Summary(considered=len(files_all), eligible=len(files))

    with log_path.open("a", encoding="utf-8", errors="backslashreplace") as log_fp, \
         manifest_path.open("a", newline="", encoding="utf-8", errors="backslashreplace") as man_fp:

        writer = csv.writer(man_fp)
        if man_fp.tell() == 0:
            write_manifest_header(writer)

        if clean_output:
            removed = clean_output_only(mother, apply)
            log_fp.write(f"{mode_label} clean-output removed={removed} for {mother}\n")

        per_second_counter: Dict[str, int] = {}
        t0 = time.time()

        for idx, src in enumerate(files, start=1):
            if stop_cb and stop_cb():
                log_fp.write(f"{mode_label} STOP requested during camera roll\n")
                break

            ext = src.suffix.lower()
            kind = "photo" if is_photo(ext) else "video"

            dt = best_dt_from_mtime(src)
            stamp = fmt_dt(dt)
            n = per_second_counter.get(stamp, 0) + 1
            per_second_counter[stamp] = n
            dst_name = win_safe_component(f"{stamp}_{n:04d}{ext}")

            dst_dir = videos_dir if kind == "video" else mother
            dst = dst_dir / dst_name

            if dst.exists():
                base = dst.stem
                ext2 = dst.suffix
                i = 2
                while True:
                    cand = dst.with_name(f"{base}__{i}{ext2}")
                    if not cand.exists():
                        dst = cand
                        break
                    i += 1

            status = "PLANNED"
            note = ""
            vflag = "none"

            try:
                if apply:
                    ensure_dir(dst_dir)
                    shutil.copy2(src, dst)
                    status = "COPIED"
                    if verify:
                        vflag = "size"
                        if verify_size(src, dst):
                            summary.verified_ok += 1
                        else:
                            summary.verified_fail += 1
                            status = "VERIFY_FAIL"
                            summary.errors += 1
                else:
                    status = "PLANNED"

                summary.copied += 1
                if kind == "photo":
                    summary.photos += 1
                else:
                    summary.videos += 1

            except Exception as e:
                status = "ERROR"
                note = str(e)
                summary.errors += 1

            when = datetime.now().isoformat(timespec="seconds")
            try:
                src_size = src.stat().st_size
            except Exception:
                src_size = ""
            try:
                dst_size = dst.stat().st_size if (apply and dst.exists()) else ""
            except Exception:
                dst_size = ""

            writer.writerow([
                when, mode_label, "camera_roll", str(mother), kind,
                str(src), str(dst), src_size, dst_size, vflag, status, note
            ])

            if progress_cb and (idx <= 5 or (progress_every and idx % progress_every == 0) or idx == len(files)):
                elapsed = max(time.time() - t0, 0.001)
                rate = idx / elapsed
                progress_cb({
                    "jid": "camera_roll",
                    "display": "Camera Roll",
                    "phone": "",
                    "file_index": idx,
                    "file_total": len(files),
                    "rate": rate,
                    "copied": summary.copied,
                    "errors": summary.errors,
                })

        log_fp.write(
            f"{mode_label} camera_roll -> {mother} | eligible={summary.eligible} photos={summary.photos} videos={summary.videos} errors={summary.errors}\n"
        )

    return summary


# ----------------- Backup extraction (generalised) -----------------

def extract_domains_from_backup(
    backup_path: Path,
    output_extract_root: Path,
    passphrase: str,
    domains: List[str],
    filters: Optional[Dict[str, List[str]]] = None,
    progress_cb=None,
    stop_cb=None,
) -> Dict[str, Path]:
    """Extract one or more domains from an iOS backup.

    This function primarily supports encrypted backups by delegating
    extraction to the ``iphone_backup_decrypt`` library.  When no
    passphrase is provided (and no ``DUMP_IPHONE_BACKUP_PASSPHRASE``
    environment variable is set) it automatically falls back to
    ``extract_domains_from_unencrypted_backup`` which reads the
    ``Manifest.db`` directly and copies hashed files from the backup
    directory.

    Parameters
    ----------
    backup_path: Path
        Path to the iTunes backup directory (encrypted or unencrypted).
        On macOS this is typically under
        ``~/Library/Application Support/MobileSync/Backup/`` and on
        Windows under ``%AppData%\\Apple Computer\\MobileSync\\Backup``.
    output_extract_root: Path
        Working directory where extracted files will be written.  Each
        domain is created as a subfolder under this directory.
    passphrase: str
        The backup decryption password.  If empty, the
        ``DUMP_IPHONE_BACKUP_PASSPHRASE`` environment variable is used.
    domains: List[str]
        A list of backup domain identifiers to extract (e.g. ``WA_DOMAIN``
        or ``CAMERA_ROLL_DOMAIN``).
    filters: Optional[Dict[str, List[str]]]
        Optional mapping of domain -> list of relative path prefixes to
        extract.  If omitted or empty for a domain, all files under
        that domain are extracted.  For the WhatsApp domain you should
        include ``ChatStorage.sqlite`` implicitly in the prefixes.
    progress_cb: callable
        Callback function receiving progress dicts.  Keys include
        ``phase``, ``message``, ``done`` and ``total`` similar to the
        original v1 implementation.
    stop_cb: callable
        Callback returning ``True`` to abort the extraction.

    Returns
    -------
    Dict[str, Path]
        A mapping from each domain to the path where it was extracted
        (``output_extract_root/domain``).
    """
    # Determine whether the backup is encrypted or not.  If the caller
    # provided an explicit passphrase (or one exists via environment
    # variable), we assume encryption and use ``iphone_backup_decrypt``.
    # Otherwise we fall back to extracting files directly from an
    # unencrypted backup by copying hashed files from the backup folder
    # based on entries in ``Manifest.db``.
    # Normalise passphrase: allow environment variable fallback.  Empty
    # string means no encryption.
    resolved_pass = passphrase or os.environ.get("DUMP_IPHONE_BACKUP_PASSPHRASE", "")

    # If no passphrase is available, attempt to detect whether the backup is encrypted
    # by inspecting the Manifest.plist.  Unencrypted backups can be extracted
    # without a key.  Encrypted backups require a passphrase; without it we
    # cannot proceed and should alert the caller.
    if not resolved_pass:
        # Default assumption: unencrypted
        is_encrypted = False
        manifest_plist_path = backup_path / "Manifest.plist"
        try:
            if manifest_plist_path.exists():
                with open(manifest_plist_path, "rb") as fp:
                    plist_data = plistlib.load(fp)
                    # Apple uses boolean or integer flag for encryption
                    is_encrypted = bool(plist_data.get("IsEncrypted", False))
        except Exception:
            # If plist cannot be read, assume unencrypted
            is_encrypted = False
        if is_encrypted:
            raise RuntimeError(
                "Backup appears to be encrypted. Please provide the backup passphrase."
            )
        # Proceed with unencrypted extraction
        return extract_domains_from_unencrypted_backup(
            backup_path=backup_path,
            output_extract_root=output_extract_root,
            domains=domains,
            filters=filters,
            progress_cb=progress_cb,
            stop_cb=stop_cb,
        )

    # We expect the ``iphone_backup_decrypt`` package to be present for
    # encrypted backups.  Without it, we cannot decrypt and extract files.
    if EncryptedBackup is None:
        raise RuntimeError(
            "iphone_backup_decrypt is not available. Install it (pip) before building/running."
        )

    ensure_dir(output_extract_root)
    # Pre-create domain directories
    domain_roots: Dict[str, Path] = {}
    for domain in domains:
        droot = output_extract_root / domain
        ensure_dir(droot)
        domain_roots[domain] = droot
    # If we are performing minimal extraction for WhatsApp (filter prefixes
    # provided), ensure that the ``Message/Media`` path and any
    # contact-specific folder exist up front.  This avoids errors in
    # ``detect_whatsapp_paths`` when no attachments exist for the
    # selected contact(s).
    wa_filters = filters.get(WA_DOMAIN) if filters else None
    if wa_filters:
        wa_root = domain_roots.get(WA_DOMAIN)
        if wa_root:
            # Always create the Media root
            ensure_dir(wa_root / "Message" / "Media")
            for prefix in wa_filters:
                # Remove trailing slash if present
                p = prefix.rstrip("/")
                # Only create directories for prefixes under Message/Media
                if p.startswith("Message/Media/"):
                    # Compute contact folder path
                    rel_dir = Path(p)
                    ensure_dir(wa_root / rel_dir)

    # Initialise the encrypted backup
    backup = EncryptedBackup(backup_directory=str(backup_path), passphrase=resolved_pass)

    # Extract the manifest database once.  This contains the index of all
    # files in the backup and is much faster to query than scanning the
    # filesystem directly.
    manifest_path = output_extract_root / "Manifest.db"
    backup.save_manifest_file(output_filename=str(manifest_path))

    if progress_cb:
        progress_cb({"phase": "extract", "message": f"Manifest saved: {manifest_path.name}"})

    # Open the manifest and prepare counts per domain
    with closing(sqlite3.connect(str(manifest_path))) as con:
        cur = con.cursor()

        # Build placeholders for the SELECT IN clause
        placeholders = ",".join(["?" for _ in domains])

        # Estimate the total number of files to extract.  We respect the
        # provided filters so that progress percentages are meaningful.
        total = 0
        for domain in domains:
            dom_filters = filters.get(domain) if filters else None
            if not dom_filters:
                # Count all files for this domain
                try:
                    c = cur.execute(
                        "SELECT COUNT(*) FROM Files WHERE flags = 1 AND domain = ?",
                        (domain,),
                    ).fetchone()[0]
                except Exception:
                    c = 0
                total += c
            else:
                # Build OR conditions for each prefix
                conds = []
                params: List[str] = []
                for prefix in dom_filters:
                    conds.append("relativePath LIKE ?")
                    params.append(prefix + "%")
                # Always include ChatStorage.sqlite for WhatsApp
                if domain == WA_DOMAIN and "ChatStorage.sqlite" not in dom_filters:
                    conds.append("relativePath = ?")
                    params.append("ChatStorage.sqlite")
                where = " OR ".join(conds)
                try:
                    c = cur.execute(
                        f"SELECT COUNT(*) FROM Files WHERE flags = 1 AND domain = ? AND ( {where} )",
                        (domain, *params),
                    ).fetchone()[0]
                except Exception:
                    c = 0
                total += c

        # Initialise progress reporting
        if progress_cb:
            progress_cb({"phase": "extract_init", "total": max(int(total), 1), "message": "Extracting selected domains…"})

        # Iterate over each file in the manifest matching our domains
        i = 0
        for domain, relativePath, flags in cur.execute(
            f"SELECT domain, relativePath, flags FROM Files WHERE flags = 1 AND domain IN ({placeholders})",
            tuple(domains),
        ):
            if stop_cb and stop_cb():
                if progress_cb:
                    progress_cb({"phase": "extract", "message": "Stop requested during extraction."})
                break

            # Apply filters if provided
            dom_filters = filters.get(domain) if filters else None
            extract_file = True
            if dom_filters:
                extract_file = False
                # Always extract ChatStorage.sqlite for WhatsApp
                if domain == WA_DOMAIN and relativePath == "ChatStorage.sqlite":
                    extract_file = True
                else:
                    for prefix in dom_filters:
                        if relativePath.startswith(prefix):
                            extract_file = True
                            break
            # Skip files that don't match the filters
            if not extract_file:
                continue

            # Compute the output filename under the domain root
            rel_parts = PurePosixPath(relativePath).parts
            out_file = win_safe_path(str(output_extract_root), domain, *rel_parts)
            os.makedirs(os.path.dirname(out_file), exist_ok=True)
            # Extract the file from the backup
            backup.extract_file(relative_path=relativePath, output_filename=out_file)
            i += 1
            # Progress callback after some files
            if progress_cb and (i <= 5 or i % 250 == 0):
                progress_cb({
                    "phase": "extract_progress",
                    "done": i,
                    "total": max(int(total), 1),
                    "message": f"Extracted {i}/{total}"
                })

        if progress_cb:
            progress_cb({
                "phase": "extract_done",
                "done": i,
                "total": max(int(total), 1),
                "message": f"Extraction done: {', '.join(domains)}"
            })

    return domain_roots


def extract_domains_from_unencrypted_backup(
    backup_path: Path,
    output_extract_root: Path,
    domains: List[str],
    filters: Optional[Dict[str, List[str]]] = None,
    progress_cb=None,
    stop_cb=None,
) -> Dict[str, Path]:
    """Extract one or more domains from an unencrypted iOS backup.

    This function reads the ``Manifest.db`` directly from an unencrypted
    backup directory and copies the corresponding hashed files to the
    requested output directories.  Unlike encrypted backups, unencrypted
    backups do not require a passphrase and the files are stored as
    SHA-1 hashes of ``domain`` and ``relativePath``.  Files are
    arranged into subdirectories based on the first two characters of
    the hash for modern backups (version ≥ 3.2) but may be stored
    flat in older backups.  This function handles both cases by
    attempting to locate the hashed file in a two-level directory
    first and falling back to the root of the backup.

    Parameters
    ----------
    backup_path: Path
        Path to the unencrypted iTunes backup folder.  This is the
        directory containing many 40-character files and various
        plist/db metadata files.
    output_extract_root: Path
        Working directory where extracted files will be written.  Each
        domain is created as a subfolder under this directory.
    domains: List[str]
        A list of backup domain identifiers to extract (e.g. ``WA_DOMAIN``).
    filters: Optional[Dict[str, List[str]]]
        Optional mapping of domain -> list of relative path prefixes to
        extract.  If omitted or empty for a domain, all files under
        that domain are extracted.  For the WhatsApp domain you should
        include ``ChatStorage.sqlite`` implicitly in the prefixes.
    progress_cb: callable
        Callback function receiving progress dicts.  Keys include
        ``phase``, ``message``, ``done`` and ``total`` similar to
        the encrypted extraction implementation.
    stop_cb: callable
        Callback returning ``True`` to abort the extraction.

    Returns
    -------
    Dict[str, Path]
        A mapping from each domain to the path where it was extracted
        (``output_extract_root/domain``).
    """
    ensure_dir(output_extract_root)
    # Pre-create domain directories
    domain_roots: Dict[str, Path] = {}
    for domain in domains:
        droot = output_extract_root / domain
        ensure_dir(droot)
        domain_roots[domain] = droot

    # For minimal WhatsApp extraction, pre-create the Media and contact
    # directories.  This mirrors the behaviour in the encrypted
    # extraction path so that downstream code can locate the media root
    # even if no attachments are extracted.
    wa_filters = filters.get(WA_DOMAIN) if filters else None
    if wa_filters:
        wa_root = domain_roots.get(WA_DOMAIN)
        if wa_root:
            ensure_dir(wa_root / "Message" / "Media")
            for prefix in wa_filters:
                p = prefix.rstrip("/")
                if p.startswith("Message/Media/"):
                    ensure_dir(wa_root / Path(p))

    # Path to the manifest within the unencrypted backup
    manifest_path = backup_path / "Manifest.db"
    if not manifest_path.exists():
        raise FileNotFoundError(f"Manifest.db not found at: {manifest_path}")

    with closing(sqlite3.connect(str(manifest_path))) as con:
        cur = con.cursor()
        placeholders = ",".join(["?" for _ in domains])
        total = 0
        # Estimate total number of files to extract for progress reporting
        for domain in domains:
            dom_filters = filters.get(domain) if filters else None
            if not dom_filters:
                try:
                    c = cur.execute(
                        "SELECT COUNT(*) FROM Files WHERE flags = 1 AND domain = ?",
                        (domain,),
                    ).fetchone()[0]
                except Exception:
                    c = 0
                total += c
            else:
                conds = []
                params: List[str] = []
                for prefix in dom_filters:
                    conds.append("relativePath LIKE ?")
                    params.append(prefix + "%")
                if domain == WA_DOMAIN and "ChatStorage.sqlite" not in dom_filters:
                    conds.append("relativePath = ?")
                    params.append("ChatStorage.sqlite")
                where = " OR ".join(conds)
                try:
                    c = cur.execute(
                        f"SELECT COUNT(*) FROM Files WHERE flags = 1 AND domain = ? AND ( {where} )",
                        (domain, *params),
                    ).fetchone()[0]
                except Exception:
                    c = 0
                total += c

        if progress_cb:
            progress_cb({"phase": "extract_init", "total": max(int(total), 1), "message": "Extracting selected domains…"})

        i = 0
        # Iterate over matching files in the manifest and copy hashed files
        query = f"SELECT fileID, domain, relativePath, flags FROM Files WHERE flags = 1 AND domain IN ({placeholders})"
        for fileID, domain, relativePath, flags in cur.execute(query, tuple(domains)):
            if stop_cb and stop_cb():
                if progress_cb:
                    progress_cb({"phase": "extract", "message": "Stop requested during extraction."})
                break
            dom_filters = filters.get(domain) if filters else None
            extract_file = True
            if dom_filters:
                extract_file = False
                if domain == WA_DOMAIN and relativePath == "ChatStorage.sqlite":
                    extract_file = True
                else:
                    for prefix in dom_filters:
                        if relativePath.startswith(prefix):
                            extract_file = True
                            break
            if not extract_file:
                continue
            # Determine the source hashed file path.  Modern backups (v3.2)
            # split files into subfolders based on the first two characters of
            # the hash.  Older backups keep all files in the root.
            hashed_name = fileID
            if not hashed_name:
                continue
            # Path with subdirectory
            src_path = backup_path / hashed_name[:2] / hashed_name
            if not src_path.exists():
                src_path = backup_path / hashed_name
            if not src_path.exists():
                # Skip missing files silently; some manifest entries refer to
                # files that were never backed up.
                continue
            # Compute destination path
            rel_parts = PurePosixPath(relativePath).parts
            out_file = win_safe_path(str(output_extract_root), domain, *rel_parts)
            os.makedirs(os.path.dirname(out_file), exist_ok=True)
            # Copy file with metadata
            try:
                shutil.copy2(src_path, out_file)
            except Exception:
                # Fallback to simple copy if metadata fails
                shutil.copy(src_path, out_file)
            i += 1
            if progress_cb and (i <= 5 or i % 250 == 0):
                progress_cb({
                    "phase": "extract_progress",
                    "done": i,
                    "total": max(int(total), 1),
                    "message": f"Extracted {i}/{total}"
                })
        if progress_cb:
            progress_cb({
                "phase": "extract_done",
                "done": i,
                "total": max(int(total), 1),
                "message": f"Extraction done: {', '.join(domains)}"
            })
    return domain_roots


# Backwards compatible wrapper for WhatsApp-only extraction
def extract_whatsapp_domain_from_backup(
    backup_path: Path,
    output_extract_root: Path,
    passphrase: str,
    progress_cb=None,
    stop_cb=None,
    contact_jid: Optional[str] = None,
) -> Path:
    """Extract the WhatsApp domain from an encrypted backup, optionally for a single contact.

    ``contact_jid`` should be a full WhatsApp JID (``12345@s.whatsapp.net``).  When
    provided, only ``ChatStorage.sqlite`` and the ``Message/Media/<jid>``
    folder are extracted.  Otherwise the entire domain is extracted.  This
    function returns the path to the extracted WhatsApp domain.
    """
    # Build filter for the WhatsApp domain if a contact is specified
    filters: Dict[str, List[str]] = {}
    if contact_jid:
        # Generate possible JID variants (with and without '+') for minimal
        # extraction.  This ensures that a plain phone number or a full JID
        # extracts the correct folder regardless of how the user entered it.
        variants = candidate_jid_variants(contact_jid)
        filters[WA_DOMAIN] = [f"Message/Media/{jid}/" for jid in variants]
    else:
        filters[WA_DOMAIN] = []  # Empty list means extract all

    roots = extract_domains_from_backup(
        backup_path=backup_path,
        output_extract_root=output_extract_root,
        passphrase=passphrase,
        domains=[WA_DOMAIN],
        filters=filters,
        progress_cb=progress_cb,
        stop_cb=stop_cb,
    )
    return roots[WA_DOMAIN]


# ----------------- Path auto-detection -----------------

def detect_whatsapp_paths(wa_domain_root: Path) -> tuple[Path, Path]:
    """Given extracted WA domain root, locate the ChatStorage.sqlite and media root.

    Returns (chat_db_path, media_root_path).  Raises FileNotFoundError if
    either component is missing.
    """
    chat_db = wa_domain_root / "ChatStorage.sqlite"
    media_root = wa_domain_root / "Message" / "Media"
    if not chat_db.exists():
        raise FileNotFoundError(f"ChatStorage.sqlite not found at: {chat_db}")
    if not media_root.exists():
        raise FileNotFoundError(f"Media root not found at: {media_root}")
    return chat_db, media_root

def detect_camera_paths(camera_domain_root: Path) -> Path:
    """Given extracted camera roll domain root, locate the DCIM folder.

    Returns the path to the camera media root (``Media/DCIM``).  Raises
    FileNotFoundError if the folder does not exist.
    """
    dcim_root = camera_domain_root / "Media" / "DCIM"
    if not dcim_root.exists():
        raise FileNotFoundError(f"Camera roll media root not found at: {dcim_root}")
    return dcim_root


# ----------------- GUI -----------------

def run_gui():
    """Launch the Tkinter-based GUI for interactive use.

    The GUI layout is mostly unchanged from v1 but now includes an
    option to include the camera roll when working directly with an
    encrypted backup.  Minimal extraction is triggered by disabling
    "All contacts" and providing a single phone/JID.
    """
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox

    q: "queue.Queue[dict]" = queue.Queue()
    stop_flag = {"stop": False}

    root = tk.Tk()
    # Indicate that both encrypted and unencrypted backups are supported
    root.title("iOS WhatsApp Photo Extractor (Encrypted/Unencrypted Backup → Extract → Organise)")
    root.geometry("880x680")
    root.resizable(True, True)

    frm = ttk.Frame(root)
    frm.pack(fill="both", expand=True, padx=10, pady=10)
    frm.columnconfigure(1, weight=1)

    # --- Mode ---
    mode_var = tk.StringVar(value="backup")  # backup | extracted

    # --- Backup fields ---
    backup_path_var = tk.StringVar()
    passphrase_var = tk.StringVar()
    extract_root_var = tk.StringVar()

    # --- Extracted WA root fields ---
    wa_root_var = tk.StringVar()

    # --- Organizer fields ---
    out_var = tk.StringVar()
    jid_var = tk.StringVar()
    all_var = tk.BooleanVar(value=True)

    apply_var = tk.BooleanVar(value=False)
    yes_var = tk.BooleanVar(value=False)
    clean_var = tk.BooleanVar(value=True)
    verify_var = tk.BooleanVar(value=True)

    limit_var = tk.StringVar(value="0")
    progress_every_var = tk.StringVar(value=str(DEFAULT_PROGRESS_EVERY))

    # New: Camera roll option (only for backup mode)
    camera_var = tk.BooleanVar(value=False)

    # progress + status
    status_var = tk.StringVar(value="Ready.")
    substatus_var = tk.StringVar(value="")
    overall_var = tk.StringVar(value="")

    pb_phase = ttk.Progressbar(frm, orient="horizontal", mode="determinate", length=820)
    pb_contact = ttk.Progressbar(frm, orient="horizontal", mode="determinate", length=820)

    def pick_dir(var: tk.StringVar, title: str):
        p = filedialog.askdirectory(title=title)
        if p:
            var.set(p)

    def set_running(running: bool):
        btn_run["state"] = "disabled" if running else "normal"
        btn_stop["state"] = "normal" if running else "disabled"

    def stop_cb() -> bool:
        return bool(stop_flag["stop"])

    def validate_inputs() -> Optional[str]:
        """Validate user inputs prior to running extraction.

        In backup mode the user may supply a passphrase (for encrypted
        backups) or leave it blank (for unencrypted backups).  A
        passphrase or `DUMP_IPHONE_BACKUP_PASSPHRASE` environment
        variable requires the ``iphone_backup_decrypt`` package; if no
        passphrase is provided we assume an unencrypted backup and allow
        extraction without that dependency.
        """
        if mode_var.get() == "backup":
            # Backup folder and extract root are always required
            if not backup_path_var.get().strip():
                return "Select the iPhone backup folder."
            if not extract_root_var.get().strip():
                return "Select a working extract folder (where selected domains will be extracted)."
            # Determine if a passphrase is provided or from env
            has_pass = bool(passphrase_var.get().strip() or os.environ.get("DUMP_IPHONE_BACKUP_PASSPHRASE"))
            # If user provided a passphrase, ensure the decrypt library is available
            if has_pass and EncryptedBackup is None:
                return "iphone_backup_decrypt is missing. Install it (pip) before building/running."
        else:
            # Extracted mode requires a WhatsApp root
            if not wa_root_var.get().strip():
                return "Select extracted WhatsApp domain folder (…\\AppDomainGroup-group.net.whatsapp.WhatsApp.shared)."

        # Output folder must always be specified
        if not out_var.get().strip():
            return "Select output folder (organised media output)."
        # Require a JID when All contacts is disabled unless the user is
        # extracting only the camera roll (no WhatsApp).  If neither a
        # contact nor the camera roll is selected, prompt the user.
        if not all_var.get() and not jid_var.get().strip() and not camera_var.get():
            return "Enter a phone/JID OR enable 'All contacts', or select 'Include camera roll' for camera-only."
        # Confirm APPLY action
        if apply_var.get() and not yes_var.get():
            return "If APPLY is enabled, you must also tick YES to confirm."
        return None

    def push(msg: dict):
        q.put(msg)

    def worker_run():
        try:
            stop_flag["stop"] = False
            push({"type": "status", "text": "Starting..."})

            # Determine WA domain root (and camera roll root if needed)
            if mode_var.get() == "backup":
                backup_path = Path(backup_path_var.get().strip())
                extract_root = Path(extract_root_var.get().strip())
                passphrase = passphrase_var.get().strip() or os.environ.get("DUMP_IPHONE_BACKUP_PASSPHRASE", "")

                if not backup_path.exists():
                    raise FileNotFoundError(f"Backup folder not found: {backup_path}")

                # Build filters based on user choice.  If a single contact is
                # provided (and All contacts is disabled), generate a list
                # of plausible JID variants using candidate_jid_variants.
                # When no contact is provided and the camera roll is not
                # selected, we will extract all WhatsApp data.  When only
                # the camera roll is requested, jid_filters will remain empty
                # and we will skip WhatsApp extraction entirely later.
                jid_filters: List[str] = []
                if not all_var.get() and jid_var.get().strip():
                    raw = jid_var.get().strip()
                    jid_filters = candidate_jid_variants(raw)

                def extract_progress_cb(d: dict):
                    phase = d.get("phase", "")
                    msg = d.get("message", "")
                    if phase in ("extract_init",):
                        total = int(d.get("total", 1))
                        push({"type": "phase_init", "total": max(total, 1), "label": "Extracting domains…"})
                        if msg:
                            push({"type": "status", "text": msg})
                    elif phase in ("extract_progress",):
                        done = int(d.get("done", 0))
                        push({"type": "phase_progress", "done": done})
                        if msg:
                            push({"type": "status", "text": msg})
                    else:
                        if msg:
                            push({"type": "status", "text": msg})

                # Determine which domains to extract.  Only include the
                # WhatsApp domain when All contacts is selected, a specific
                # contact is provided, or no camera roll was requested.  This
                # allows the user to extract only the camera roll without
                # pulling WhatsApp.
                domains: List[str] = []
                filters: Dict[str, List[str]] = {}
                include_camera = bool(camera_var.get())
                if all_var.get() or jid_filters or not include_camera:
                    domains.append(WA_DOMAIN)
                    if jid_filters:
                        filters[WA_DOMAIN] = [f"Message/Media/{jid}/" for jid in jid_filters]
                    else:
                        filters[WA_DOMAIN] = []
                if include_camera:
                    domains.append(CAMERA_ROLL_DOMAIN)
                    filters[CAMERA_ROLL_DOMAIN] = CAMERA_ROLL_PREFIXES.copy()

                roots = extract_domains_from_backup(
                    backup_path=backup_path,
                    output_extract_root=extract_root,
                    passphrase=passphrase,
                    domains=domains,
                    filters=filters,
                    progress_cb=extract_progress_cb,
                    stop_cb=stop_cb,
                )

                if stop_cb():
                    push({"type": "status", "text": "Stopped."})
                    push({"type": "done_early"})
                    return

                wa_root = roots[WA_DOMAIN]
                camera_root = roots.get(CAMERA_ROLL_DOMAIN)

            else:
                wa_root = Path(wa_root_var.get().strip())
                camera_root = None  # Camera roll not supported in extracted mode unless added manually

            # Auto-detect DB and Media root
            chat_db, media_root = detect_whatsapp_paths(wa_root)
            push({"type": "status", "text": "Loading names from ChatStorage.sqlite…"})
            jid_to_name, phone_to_name = try_read_name_mappings(chat_db)

            # Parse ints for limit and progress interval
            try:
                limit = int(limit_var.get().strip() or "0")
            except ValueError:
                limit = 0
            try:
                progress_every = int(progress_every_var.get().strip() or str(DEFAULT_PROGRESS_EVERY))
            except ValueError:
                progress_every = DEFAULT_PROGRESS_EVERY

            out_base = Path(out_var.get().strip())
            ensure_dir(out_base)

            log_path, manifest_path = open_run_files(out_base)
            push({"type": "info", "text": f"Log: {log_path}\nManifest: {manifest_path}"})

            # collect jids
            def collect_jids(media_root_: Path) -> List[str]:
                if all_var.get():
                    jids_: List[str] = []
                    for p in media_root_.iterdir():
                        if p.is_dir() and JID_RE.match(p.name.strip()):
                            jids_.append(p.name)
                    jids_.sort(key=lambda s: s.lower())
                    return jids_
                # Use the normalised JID from earlier if we performed minimal extraction
                # Generate candidate JIDs from the user input.  Allow phone
                # numbers with or without '+' by generating multiple variants.
                # Only use folders that actually exist; if none exist, return
                # all candidates so that copy_one_contact will yield a
                # 'missing' message rather than silently doing nothing.
                raw = jid_var.get().strip()
                candidates = candidate_jid_variants(raw)
                existing: List[str] = []
                for c in candidates:
                    folder = media_root_ / c
                    if folder.exists():
                        try:
                            if gather_eligible_files(folder):
                                existing.append(c)
                        except Exception:
                            pass
                return existing if existing else candidates

            jids = collect_jids(media_root)
            if not jids:
                raise RuntimeError("No JID folders found under Media root.")

            # Precompute totals for overall progress
            overall_total = 0
            contact_meta: List[Tuple[str, Path, int, str]] = []
            for jid in jids:
                if stop_cb():
                    push({"type": "status", "text": "Stopped."})
                    push({"type": "done_early"})
                    return
                jid_folder = media_root / jid
                if not jid_folder.exists():
                    contact_meta.append((jid, jid_folder, 0, "MISSING"))
                    continue
                eligible_files = gather_eligible_files(jid_folder)
                if limit and limit > 0:
                    eligible_files = eligible_files[:limit]
                overall_total += len(eligible_files)
                contact_meta.append((jid, jid_folder, len(eligible_files), "OK"))

            # Include camera roll in overall progress if applicable
            camera_meta: Optional[Tuple[Path, int]] = None
            if camera_root:
                try:
                    cam_media_root = detect_camera_paths(camera_root)
                    eligible_cam = gather_eligible_files(cam_media_root)
                    if limit and limit > 0:
                        eligible_cam = eligible_cam[:limit]
                    overall_total += len(eligible_cam)
                    camera_meta = (cam_media_root, len(eligible_cam))
                except Exception:
                    camera_meta = None

            push({"type": "phase_init", "total": max(overall_total, 1), "label": "Organising media…"})
            push({"type": "contact_init", "total": 1})
            overall_done = 0
            totals = Summary()

            apply = bool(apply_var.get())
            clean_output = bool(clean_var.get())
            verify = bool(verify_var.get())

            # Iterate over contacts
            for ci, (jid, jid_folder, contact_total, state) in enumerate(contact_meta, start=1):
                if stop_cb():
                    push({"type": "status", "text": "Stopped."})
                    push({"type": "done_early"})
                    return

                if state != "OK":
                    push({"type": "status", "text": f"Skipping missing: {jid_folder}"})
                    continue

                display, phone = resolve_display_name(jid, jid_to_name, phone_to_name)
                push({"type": "status", "text": f"Contact {ci}/{len(contact_meta)}: {display} ({phone})"})
                push({"type": "contact_init", "total": max(contact_total, 1), "label": f"{display} ({phone})"})

                def progress_cb(d: dict):
                    push({
                        "type": "contact_progress",
                        "done": int(d.get("file_index", 0)),
                        "total": int(d.get("file_total", 1)),
                        "label": f"{d.get('display','')} ({d.get('phone','')})  —  {d.get('file_index',0)}/{d.get('file_total',1)}  |  copied={d.get('copied',0)}  errors={d.get('errors',0)}  |  {float(d.get('rate',0.0)):.1f} files/s"
                    })

                s = copy_one_contact(
                    jid_folder=jid_folder,
                    jid=jid,
                    out_base=out_base,
                    jid_to_name=jid_to_name,
                    phone_to_name=phone_to_name,
                    apply=apply,
                    clean_output=clean_output,
                    verify=verify,
                    progress_every=progress_every,
                    limit=limit,
                    log_path=log_path,
                    manifest_path=manifest_path,
                    stop_cb=stop_cb,
                    progress_cb=progress_cb,
                )

                overall_done += s.eligible
                push({"type": "phase_progress", "done": overall_done})

                totals.considered += s.considered
                totals.eligible += s.eligible
                totals.copied += s.copied
                totals.skipped += s.skipped
                totals.errors += s.errors
                totals.photos += s.photos
                totals.videos += s.videos
                totals.verified_ok += s.verified_ok
                totals.verified_fail += s.verified_fail

            # Copy camera roll if requested
            if camera_meta:
                cam_folder, cam_total = camera_meta
                if stop_cb():
                    push({"type": "status", "text": "Stopped."})
                    push({"type": "done_early"})
                    return
                push({"type": "status", "text": "Camera Roll"})
                push({"type": "contact_init", "total": max(cam_total, 1), "label": "Camera Roll"})

                def cam_progress_cb(d: dict):
                    push({
                        "type": "contact_progress",
                        "done": int(d.get("file_index", 0)),
                        "total": int(d.get("file_total", 1)),
                        "label": f"Camera Roll  —  {d.get('file_index',0)}/{d.get('file_total',1)}  |  copied={d.get('copied',0)}  errors={d.get('errors',0)}  |  {float(d.get('rate',0.0)):.1f} files/s"
                    })

                s = copy_camera_roll(
                    camera_root=cam_folder,
                    out_base=out_base,
                    apply=apply,
                    clean_output=clean_output,
                    verify=verify,
                    progress_every=progress_every,
                    limit=limit,
                    log_path=log_path,
                    manifest_path=manifest_path,
                    stop_cb=stop_cb,
                    progress_cb=cam_progress_cb,
                )

                overall_done += s.eligible
                push({"type": "phase_progress", "done": overall_done})
                # Merge stats into totals
                totals.considered += s.considered
                totals.eligible += s.eligible
                totals.copied += s.copied
                totals.skipped += s.skipped
                totals.errors += s.errors
                totals.photos += s.photos
                totals.videos += s.videos
                totals.verified_ok += s.verified_ok
                totals.verified_fail += s.verified_fail

            # All contacts (and camera roll) finished
            push({"type": "finished", "totals": totals.__dict__, "log": str(log_path), "manifest": str(manifest_path)})
            # Clean up the temporary extraction directory for backup mode.  In
            # extracted mode we don't touch the user‑supplied folder.  This
            # ensures that the working directory used for decrypting or
            # copying files does not linger on disk.
            if mode_var.get() == "backup":
                try:
                    if extract_root and extract_root.exists():
                        shutil.rmtree(extract_root)
                        push({"type": "status", "text": f"Deleted temporary extraction folder: {extract_root}"})
                except Exception as e:
                    push({"type": "status", "text": f"Could not remove temporary extraction folder {extract_root}: {e}"})

        except Exception as e:
            push({"type": "error", "text": str(e)})

    def on_run():
        err = validate_inputs()
        if err:
            messagebox.showerror("Missing / Invalid", err)
            return
        set_running(True)
        status_var.set("Running…")
        substatus_var.set("")
        overall_var.set("")
        pb_phase["value"] = 0
        pb_contact["value"] = 0
        threading.Thread(target=worker_run, daemon=True).start()

    def on_stop():
        stop_flag["stop"] = True
        status_var.set("Stopping…")
        btn_stop["state"] = "disabled"

    def pump_queue():
        try:
            while True:
                msg = q.get_nowait()
                t = msg.get("type")

                if t == "status":
                    status_var.set(msg.get("text", ""))

                elif t == "info":
                    overall_var.set(msg.get("text", ""))

                elif t == "phase_init":
                    total = int(msg.get("total", 1))
                    pb_phase["maximum"] = max(total, 1)
                    pb_phase["value"] = 0
                    substatus_var.set(msg.get("label", ""))

                elif t == "phase_progress":
                    pb_phase["value"] = int(msg.get("done", 0))

                elif t == "contact_init":
                    total = int(msg.get("total", 1))
                    pb_contact["maximum"] = max(total, 1)
                    pb_contact["value"] = 0
                    label = msg.get("label", "")
                    if label:
                        substatus_var.set(label)

                elif t == "contact_progress":
                    pb_contact["value"] = int(msg.get("done", 0))
                    substatus_var.set(msg.get("label", ""))

                elif t == "done_early":
                    set_running(False)

                elif t == "finished":
                    set_running(False)
                    totals = msg.get("totals", {})
                    status_var.set("Finished.")
                    substatus_var.set(
                        f"eligible={totals.get('eligible')} photos={totals.get('photos')} videos={totals.get('videos')} errors={totals.get('errors')}"
                    )
                    overall_var.set(f"Log: {msg.get('log')}  |  Manifest: {msg.get('manifest')}")
                    pb_phase["value"] = pb_phase["maximum"]
                    pb_contact["value"] = pb_contact["maximum"]

                elif t == "error":
                    set_running(False)
                    status_var.set("Error.")
                    substatus_var.set(msg.get("text", ""))
                    messagebox.showerror("Error", msg.get("text", ""))

        except queue.Empty:
            pass
        root.after(100, pump_queue)

    # ----------------- Layout -----------------
    r = 0

    ttk.Label(frm, text="Mode:").grid(row=r, column=0, sticky="w")
    mode_row = ttk.Frame(frm)
    mode_row.grid(row=r, column=1, columnspan=2, sticky="w")
    ttk.Radiobutton(mode_row, text="iPhone backup (enc/unencrypted) → extract → organise", value="backup", variable=mode_var).grid(row=0, column=0, sticky="w")
    ttk.Radiobutton(mode_row, text="Already extracted WhatsApp folder → organise", value="extracted", variable=mode_var).grid(row=1, column=0, sticky="w")
    r += 1

    ttk.Separator(frm).grid(row=r, column=0, columnspan=3, sticky="ew", pady=10)
    r += 1

    # Backup mode inputs
    ttk.Label(frm, text="Encrypted backup folder:").grid(row=r, column=0, sticky="w")
    ttk.Entry(frm, textvariable=backup_path_var).grid(row=r, column=1, sticky="ew")
    ttk.Button(frm, text="Browse", command=lambda: pick_dir(backup_path_var, "Select iPhone Backup folder")).grid(row=r, column=2, padx=5)
    r += 1

    ttk.Label(frm, text="Passphrase (leave blank for unencrypted backup or set env DUMP_IPHONE_BACKUP_PASSPHRASE):").grid(row=r, column=0, sticky="w")
    pass_entry = ttk.Entry(frm, textvariable=passphrase_var, show="*")
    pass_entry.grid(row=r, column=1, sticky="ew")
    ttk.Label(frm, text="").grid(row=r, column=2)
    r += 1

    ttk.Label(frm, text="Working extract folder (will create domain folders inside):").grid(row=r, column=0, sticky="w")
    ttk.Entry(frm, textvariable=extract_root_var).grid(row=r, column=1, sticky="ew")
    ttk.Button(frm, text="Browse", command=lambda: pick_dir(extract_root_var, "Select working extract folder")).grid(row=r, column=2, padx=5)
    r += 1

    # New camera roll option (only visible in backup mode)
    camera_chk_frame = ttk.Frame(frm)
    camera_chk_frame.grid(row=r, column=0, columnspan=3, sticky="w", pady=(5,0))
    ttk.Checkbutton(camera_chk_frame, text="Include camera roll", variable=camera_var).grid(row=0, column=0, sticky="w")
    r += 1

    ttk.Separator(frm).grid(row=r, column=0, columnspan=3, sticky="ew", pady=10)
    r += 1

    # Extracted mode input
    ttk.Label(frm, text="Extracted WhatsApp domain folder:").grid(row=r, column=0, sticky="w")
    ttk.Entry(frm, textvariable=wa_root_var).grid(row=r, column=1, sticky="ew")
    ttk.Button(frm, text="Browse", command=lambda: pick_dir(wa_root_var, "Select extracted WhatsApp domain folder")).grid(row=r, column=2, padx=5)
    r += 1

    ttk.Separator(frm).grid(row=r, column=0, columnspan=3, sticky="ew", pady=10)
    r += 1

    # Organizer outputs
    ttk.Label(frm, text="Organised output folder:").grid(row=r, column=0, sticky="w")
    ttk.Entry(frm, textvariable=out_var).grid(row=r, column=1, sticky="ew")
    ttk.Button(frm, text="Browse", command=lambda: pick_dir(out_var, "Select output folder")).grid(row=r, column=2, padx=5)
    r += 1

    ttk.Label(frm, text="Single phone/JID (e.g. +3581234567890 or 12345@s.whatsapp.net):").grid(row=r, column=0, sticky="w")
    jid_row = ttk.Frame(frm)
    jid_row.grid(row=r, column=1, columnspan=2, sticky="ew")
    ttk.Entry(jid_row, textvariable=jid_var, width=28).grid(row=0, column=0, sticky="w")
    ttk.Checkbutton(jid_row, text="All contacts", variable=all_var).grid(row=0, column=1, sticky="w", padx=15)
    r += 1

    opts = ttk.Frame(frm)
    opts.grid(row=r, column=0, columnspan=3, sticky="w", pady=8)
    ttk.Checkbutton(opts, text="Clean output (recommended)", variable=clean_var).grid(row=0, column=0, sticky="w", padx=(0, 20))
    ttk.Checkbutton(opts, text="Verify copy by size (fast)", variable=verify_var).grid(row=0, column=1, sticky="w")
    ttk.Checkbutton(opts, text="APPLY (do real copying)", variable=apply_var).grid(row=1, column=0, sticky="w", padx=(0, 20))
    ttk.Checkbutton(opts, text="YES (confirm APPLY)", variable=yes_var).grid(row=1, column=1, sticky="w")
    r += 1

    adv = ttk.Frame(frm)
    adv.grid(row=r, column=0, columnspan=3, sticky="w", pady=8)
    ttk.Label(adv, text="Limit per contact (0=no limit):").grid(row=0, column=0, sticky="w")
    ttk.Entry(adv, textvariable=limit_var, width=10).grid(row=0, column=1, sticky="w", padx=5)
    ttk.Label(adv, text="Progress update every N files:").grid(row=0, column=2, sticky="w", padx=(20, 0))
    ttk.Entry(adv, textvariable=progress_every_var, width=10).grid(row=0, column=3, sticky="w", padx=5)
    r += 1

    ttk.Separator(frm).grid(row=r, column=0, columnspan=3, sticky="ew", pady=10)
    r += 1

    ttk.Label(frm, text="Phase progress (extract + organise):").grid(row=r, column=0, columnspan=3, sticky="w")
    r += 1
    pb_phase.grid(row=r, column=0, columnspan=3, sticky="w")
    r += 1

    ttk.Label(frm, text="Current contact progress:").grid(row=r, column=0, columnspan=3, sticky="w", pady=(10, 0))
    r += 1
    pb_contact.grid(row=r, column=0, columnspan=3, sticky="w")
    r += 1

    ttk.Label(frm, textvariable=status_var).grid(row=r, column=0, columnspan=3, sticky="w", pady=(10, 0))
    r += 1
    ttk.Label(frm, textvariable=substatus_var).grid(row=r, column=0, columnspan=3, sticky="w")
    r += 1
    ttk.Label(frm, textvariable=overall_var).grid(row=r, column=0, columnspan=3, sticky="w", pady=(6, 0))
    r += 1

    btns = ttk.Frame(frm)
    btns.grid(row=r, column=0, columnspan=3, sticky="e", pady=(10, 0))
    btn_run = ttk.Button(btns, text="Run", command=on_run)
    btn_stop = ttk.Button(btns, text="Stop", command=on_stop)
    btn_run.grid(row=0, column=0, padx=5)
    btn_stop.grid(row=0, column=1, padx=5)
    btn_stop["state"] = "disabled"

    set_running(False)
    root.after(100, pump_queue)
    root.mainloop()


# ----------------- main -----------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--gui", action="store_true", help="Run GUI (default if no args).")
    # CLI options for minimal extraction and camera roll
    ap.add_argument("--backup", type=str, help="Path to iTunes backup folder (encrypted or unencrypted)")
    ap.add_argument("--passphrase", type=str, help="Backup passphrase.  Leave empty for unencrypted backups (can also use DUMP_IPHONE_BACKUP_PASSPHRASE)")
    ap.add_argument("--extract", type=str, help="Working directory where selected domains will be extracted")
    ap.add_argument("--out", type=str, help="Directory where organised media will be copied")
    ap.add_argument("--jid", type=str, default=None,
                    help="Single phone/JID (e.g. +3581234567890 or 12345@s.whatsapp.net). If provided, only this contact is extracted and organised.")
    ap.add_argument("--all", action="store_true", help="Process all contacts (default if --jid is not set)")
    ap.add_argument("--camera", action="store_true", help="Include camera roll when extracting from backup")
    ap.add_argument("--limit", type=int, default=0, help="Limit number of files per contact (0=no limit)")
    ap.add_argument("--verify", action="store_true", help="Verify copied files by size")
    ap.add_argument("--clean", action="store_true", help="Clean output directories before organising (recommended)")
    ap.add_argument("--apply", action="store_true", help="Perform the copy operations (omit for dry run)")
    args = ap.parse_args()

    # Default behaviour: show GUI if no CLI parameters were provided
    if args.gui or (len(sys.argv) == 1):
        run_gui()
        return

    # Validate CLI inputs
    if args.backup:
        backup_path = Path(args.backup)
        extract_root = Path(args.extract or (backup_path / "_extracted"))
        # Determine passphrase; empty means unencrypted
        passphrase = args.passphrase or os.environ.get("DUMP_IPHONE_BACKUP_PASSPHRASE", "")
        # If a passphrase was supplied then we need the decrypt library
        if passphrase and EncryptedBackup is None:
            print("iphone_backup_decrypt is missing. Install it (pip) before running.", file=sys.stderr)
            raise SystemExit(2)
        out_base = Path(args.out or (Path.cwd() / "output"))
        ensure_dir(out_base)

        # Build domain list and filters.  Include the WhatsApp domain only if
        # explicitly requested via --jid or --all or if no camera flag was
        # provided.  This allows the user to extract just the camera roll
        # without pulling WhatsApp.
        domains: List[str] = []
        filters: Dict[str, List[str]] = {}

        # Include WhatsApp domain when processing all contacts, a specific
        # contact, or when not extracting only the camera roll
        if args.all or args.jid or not args.camera:
            domains.append(WA_DOMAIN)
            if args.jid:
                # Generate candidate JID variants for prefix filters
                cid_list = candidate_jid_variants(args.jid)
                filters[WA_DOMAIN] = [f"Message/Media/{jid}/" for jid in cid_list]
            else:
                # An empty list means extract all WhatsApp files
                filters[WA_DOMAIN] = []
        # Include camera roll domain if requested
        if args.camera:
            domains.append(CAMERA_ROLL_DOMAIN)
            filters[CAMERA_ROLL_DOMAIN] = CAMERA_ROLL_PREFIXES.copy()

        # Perform extraction
        print(f"[*] Extracting domains: {domains} from backup…")
        roots = extract_domains_from_backup(
            backup_path=backup_path,
            output_extract_root=extract_root,
            passphrase=passphrase,
            domains=domains,
            filters=filters,
            progress_cb=lambda d: print(f"[extract] {d.get('message','')} ({d.get('done','')}/{d.get('total','')})"),
            stop_cb=lambda: False,
        )
        wa_root = roots.get(WA_DOMAIN)
        cam_root = roots.get(CAMERA_ROLL_DOMAIN)

        # If WhatsApp was extracted, locate the database and media root; otherwise skip
        media_root: Optional[Path] = None
        jid_to_name: Dict[str, str] = {}
        phone_to_name: Dict[str, str] = {}
        if wa_root is not None and Path(wa_root).exists():
            chat_db, media_root = detect_whatsapp_paths(wa_root)
            jid_to_name, phone_to_name = try_read_name_mappings(chat_db)

        # Collect jids
        def collect_jids(media_root_: Path) -> List[str]:
            if args.all or not args.jid:
                jids_: List[str] = []
                for p in media_root_.iterdir():
                    if p.is_dir() and JID_RE.match(p.name.strip()):
                        jids_.append(p.name)
                jids_.sort(key=lambda s: s.lower())
                return jids_
            # Generate candidate JIDs for the provided phone number or JID.
            raw = args.jid.strip()
            candidates = candidate_jid_variants(raw)
            # Return only those candidate folders that actually exist; if none
            # exist, return the full candidate list so that copy_one_contact
            # will produce a 'missing' message rather than silently doing nothing.
            existing: List[str] = []
            for c in candidates:
                folder = media_root_ / c
                if folder.exists():
                    # Only consider folders that actually contain at least one
                    # eligible photo or video.  This avoids creating empty
                    # output directories for JID variants with no files.
                    try:
                        if gather_eligible_files(folder):
                            existing.append(c)
                    except Exception:
                        pass
            return existing if existing else candidates

        # Collect JIDs if WhatsApp media was extracted.  If no JIDs exist
        # and no camera roll is selected, abort.
        jids: List[str] = []
        if media_root is not None:
            jids = collect_jids(media_root)
            if not jids and cam_root is None:
                print("No JID folders found under Media root.", file=sys.stderr)
                raise SystemExit(1)

        # Set up log and manifest files
        log_path, manifest_path = open_run_files(out_base)
        print(f"[*] Log: {log_path}")
        print(f"[*] Manifest: {manifest_path}")

        totals = Summary()
        limit = args.limit or 0
        progress_every = DEFAULT_PROGRESS_EVERY
        verify = bool(args.verify)
        clean_output = bool(args.clean)
        apply = bool(args.apply)

        # Process each WhatsApp contact if any were extracted
        if media_root is not None:
            for jid in jids:
                jid_folder = media_root / jid
                if not jid_folder.exists():
                    print(f"[!] Missing JID folder: {jid_folder}")
                    continue
                display, phone = resolve_display_name(jid, jid_to_name, phone_to_name)
                print(f"[*] Organising {display} ({phone})…")
                s = copy_one_contact(
                    jid_folder=jid_folder,
                    jid=jid,
                    out_base=out_base,
                    jid_to_name=jid_to_name,
                    phone_to_name=phone_to_name,
                    apply=apply,
                    clean_output=clean_output,
                    verify=verify,
                    progress_every=progress_every,
                    limit=limit,
                    log_path=log_path,
                    manifest_path=manifest_path,
                )
                totals.considered += s.considered
                totals.eligible += s.eligible
                totals.copied += s.copied
                totals.skipped += s.skipped
                totals.errors += s.errors
                totals.photos += s.photos
                totals.videos += s.videos
                totals.verified_ok += s.verified_ok
                totals.verified_fail += s.verified_fail

        # Process camera roll if requested
        if cam_root:
            try:
                cam_media_root = detect_camera_paths(cam_root)
                print("[*] Organising camera roll…")
                s = copy_camera_roll(
                    camera_root=cam_media_root,
                    out_base=out_base,
                    apply=apply,
                    clean_output=clean_output,
                    verify=verify,
                    progress_every=progress_every,
                    limit=limit,
                    log_path=log_path,
                    manifest_path=manifest_path,
                )
                totals.considered += s.considered
                totals.eligible += s.eligible
                totals.copied += s.copied
                totals.skipped += s.skipped
                totals.errors += s.errors
                totals.photos += s.photos
                totals.videos += s.videos
                totals.verified_ok += s.verified_ok
                totals.verified_fail += s.verified_fail
            except Exception as e:
                print(f"[!] Failed to organise camera roll: {e}")

        print("[*] Finished.")
        print(f"    Eligible files: {totals.eligible}")
        print(f"    Photos: {totals.photos}")
        print(f"    Videos: {totals.videos}")
        print(f"    Errors: {totals.errors}")
        print(f"    Log: {log_path}")
        print(f"    Manifest: {manifest_path}")
        # Delete the extraction root directory now that organising is done.  This
        # cleans up temporary data from encrypted or unencrypted backup
        # extraction.  If extraction root does not exist (e.g. because we
        # ran in extracted mode) nothing will happen.
        try:
            if extract_root.exists():
                shutil.rmtree(extract_root)
                print(f"[*] Deleted temporary extraction folder: {extract_root}")
        except Exception as e:
            print(f"[!] Could not remove temporary extraction folder {extract_root}: {e}")
    else:
        print("This tool is intended to be run in GUI mode for convenience.")
        raise SystemExit(2)


if __name__ == "__main__":
    main()