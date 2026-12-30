#!/usr/bin/env python3
"""Sync shared scripts & runtime assets from sibling long-video-headless into fine-edit vendor/
and verify PACKAGE.json integrity so rough-cut fixes never leave fine-edit behind.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path, PurePosixPath
import sys
import tempfile

FE_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ROUGH_ROOT = FE_ROOT.parent / 'long-video-headless'
VENDOR_SUBDIR = Path('vendor/long-video-resolve')
MANIFEST_PATH = FE_ROOT / 'VENDOR_SYNC.json'
PACKAGE_PATH = FE_ROOT / 'PACKAGE.json'
FONT_PAYLOAD_PREFIX = 'vendor/long-video-resolve-fine-edit/assets/fonts/payload/'
FONT_PAYLOAD_EXTENSIONS = {'.ttf', '.ttc', '.otf'}

TEXT_EXTENSIONS = {'.py', '.md', '.json', '.txt', '.srt', '.csv', '.yaml', '.yml', '.sh'}

# Files that exist in both skills and must stay byte-identical (LF-normalized) to long-video-headless.
# Vendor-only legacy helpers (e.g., shared_base_timing.py, shared_picture_review.py, shared_timing.py)
# and upstream-reference docs (SKILL.md, PACKAGE.json, references/) are intentionally excluded.
DEFAULT_TRACKED_RELPATHS = [
    'assets/language-rates.json',
    'scripts/content_contract.py',
    'scripts/speech_units.py',
    'scripts/frame_rates.py',
    'scripts/category_router.py',
    'scripts/workspace_guard.py',
]


def is_font_payload(rel_path: str) -> bool:
    norm = rel_path.replace('\\', '/')
    return norm.startswith(FONT_PAYLOAD_PREFIX) and PurePosixPath(norm).suffix.lower() in FONT_PAYLOAD_EXTENSIONS


def normalized_bytes(raw: bytes, rel_path: str) -> bytes:
    if Path(rel_path).suffix.lower() in TEXT_EXTENSIONS:
        return raw.replace(b'\r\n', b'\n')
    return raw


def normalized_sha256(path: Path, rel_path: str | None = None) -> str:
    rel = rel_path or path.name
    return sha256(normalized_bytes(path.read_bytes(), rel)).hexdigest()


def raw_sha256(path: Path) -> str:
    return sha256(path.read_bytes()).hexdigest()


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('wb', dir=path.parent, delete=False) as tmp:
        tmp.write(data)
        tmp_name = tmp.name
    os.replace(tmp_name, path)


def atomic_write_json(path: Path, obj: dict) -> None:
    text = json.dumps(obj, ensure_ascii=False, indent=2) + '\n'
    atomic_write_bytes(path, text.encode('utf-8'))


def discover_shared_relpaths(rough_root: Path) -> list[str]:
    vendor_root = FE_ROOT / VENDOR_SUBDIR
    tracked = set(DEFAULT_TRACKED_RELPATHS)
    tracked.update(str(p.relative_to(rough_root).as_posix()) for p in (rough_root / 'assets/profiles').glob('*/*.json'))
    for py in sorted((vendor_root / 'scripts').glob('*.py')):
        rel = f'scripts/{py.name}'
        if (rough_root / rel).is_file():
            tracked.add(rel)
    return sorted(tracked)


def load_manifest(rough_root: Path | None = None) -> dict:
    if MANIFEST_PATH.is_file():
        return json.loads(MANIFEST_PATH.read_text(encoding='utf-8'))
    src = rough_root or DEFAULT_ROUGH_ROOT
    tracked = discover_shared_relpaths(src) if src.is_dir() else list(DEFAULT_TRACKED_RELPATHS)
    return {
        'schema': 1,
        'source_skill': '../long-video-headless',
        'vendor_subdir': str(VENDOR_SUBDIR.as_posix()),
        'files': {rel: '' for rel in tracked},
    }


def refresh_package_manifest(*, include_new_paths: list[str] | None = None) -> dict:
    pkg = json.loads(PACKAGE_PATH.read_text(encoding='utf-8'))
    files = dict(pkg.get('files') or {})
    updated = []
    removed = []
    added = []
    preserved_missing_fonts = []
    for rel in list(files):
        target = FE_ROOT / rel
        if not target.is_file():
            if is_font_payload(rel):
                preserved_missing_fonts.append(rel)
                continue
            removed.append(rel)
            files.pop(rel, None)
            continue
        actual = raw_sha256(target)
        if files[rel] != actual:
            files[rel] = actual
            updated.append(rel)
    for rel in include_new_paths or []:
        target = FE_ROOT / rel
        if target.is_file():
            actual = raw_sha256(target)
            if rel not in files:
                files[rel] = actual
                added.append(rel)
            elif files[rel] != actual:
                files[rel] = actual
                updated.append(rel)
    pkg['files'] = dict(sorted(files.items()))
    atomic_write_json(PACKAGE_PATH, pkg)
    return {
        'updated': sorted(updated),
        'added': sorted(added),
        'removed': sorted(removed),
        'preserved_missing_fonts': sorted(preserved_missing_fonts),
        'total': len(files),
    }


def check_package_manifest() -> dict:
    pkg = json.loads(PACKAGE_PATH.read_text(encoding='utf-8'))
    files = pkg.get('files') or {}
    missing = []
    missing_fonts = []
    drifted = []
    for rel, expected in sorted(files.items()):
        target = FE_ROOT / rel
        if not target.is_file():
            if is_font_payload(rel):
                missing_fonts.append(rel)
            else:
                missing.append(rel)
            continue
        actual = raw_sha256(target)
        if actual != expected:
            drifted.append({'path': rel, 'expected_sha256': expected, 'actual_sha256': actual})
    return {
        'ok': not (missing or drifted),
        'total': len(files),
        'missing': missing,
        'missing_fonts': missing_fonts,
        'font_payload_bundled': not missing_fonts,
        'drifted': drifted,
    }


def check_sync(rough_root: Path | None = None) -> dict:
    src = (rough_root or DEFAULT_ROUGH_ROOT).resolve()
    manifest = load_manifest(src)
    tracked = manifest.get('files') or {}
    vendor_root = FE_ROOT / VENDOR_SUBDIR
    sibling_available = src.is_dir()

    missing_vendor = []
    missing_source = []
    vendor_vs_source_drift = []
    vendor_vs_manifest_drift = []
    in_sync_count = 0

    for rel, pinned_sha in sorted(tracked.items()):
        vpath = vendor_root / rel
        if not vpath.is_file():
            missing_vendor.append(rel)
            continue
        vsha = normalized_sha256(vpath, rel)
        if pinned_sha and vsha != pinned_sha:
            vendor_vs_manifest_drift.append({
                'path': rel,
                'manifest_sha256': pinned_sha,
                'vendor_sha256': vsha,
            })
        if sibling_available:
            spath = src / rel
            if not spath.is_file():
                missing_source.append(rel)
                continue
            ssha = normalized_sha256(spath, rel)
            if vsha != ssha:
                vendor_vs_source_drift.append({
                    'path': rel,
                    'vendor_sha256': vsha,
                    'rough_cut_sha256': ssha,
                })
                continue
        if not (pinned_sha and vsha != pinned_sha):
            in_sync_count += 1

    pkg_report = check_package_manifest()
    ok = (
        not missing_vendor
        and not missing_source
        and not vendor_vs_source_drift
        and not vendor_vs_manifest_drift
        and pkg_report['ok']
    )
    return {
        'ok': ok,
        'sibling_rough_cut_available': sibling_available,
        'rough_cut_root': str(src),
        'tracked_count': len(tracked),
        'in_sync_count': in_sync_count,
        'missing_vendor': missing_vendor,
        'missing_source': missing_source,
        'vendor_vs_source_drift': vendor_vs_source_drift,
        'vendor_vs_manifest_drift': vendor_vs_manifest_drift,
        'package_integrity': pkg_report,
        'fix_command': (
            'python3 long-video-fine-edit-headless/scripts/sync_vendor.py --apply'
            if not ok else None
        ),
    }


def apply_sync(rough_root: Path | None = None) -> dict:
    src = (rough_root or DEFAULT_ROUGH_ROOT).resolve()
    if not src.is_dir():
        raise FileNotFoundError(f'Sibling rough-cut skill directory not found: {src}')
    tracked = discover_shared_relpaths(src)
    vendor_root = FE_ROOT / VENDOR_SUBDIR
    copied = []
    unchanged = []
    manifest_files = {}
    for rel in tracked:
        spath = src / rel
        vpath = vendor_root / rel
        src_bytes = normalized_bytes(spath.read_bytes(), rel)
        src_sha = sha256(src_bytes).hexdigest()
        manifest_files[rel] = src_sha
        if vpath.is_file() and normalized_bytes(vpath.read_bytes(), rel) == src_bytes:
            unchanged.append(rel)
        else:
            atomic_write_bytes(vpath, src_bytes)
            copied.append(rel)
    manifest = {
        'schema': 1,
        'source_skill': '../long-video-headless',
        'vendor_subdir': str(VENDOR_SUBDIR.as_posix()),
        'synced_at': datetime.now(timezone.utc).isoformat(),
        'files': manifest_files,
    }
    atomic_write_json(MANIFEST_PATH, manifest)
    pkg_delta = refresh_package_manifest(include_new_paths=[
        'VENDOR_SYNC.json',
        *(f'scripts/{p.name}' for p in sorted((FE_ROOT / 'scripts').glob('*.py'))),
        *(f'{VENDOR_SUBDIR.as_posix()}/{rel}' for rel in tracked),
    ])
    verify = check_sync(src)
    return {
        'ok': verify['ok'],
        'copied_count': len(copied),
        'unchanged_count': len(unchanged),
        'copied': copied,
        'package_refresh': pkg_delta,
        'verify': verify,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--rough-root', type=Path, default=DEFAULT_ROUGH_ROOT,
                        help='Path to sibling long-video-headless skill directory')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--check', action='store_true', default=False,
                      help='Verify vendor sync and PACKAGE.json integrity without writing')
    mode.add_argument('--apply', action='store_true', default=False,
                      help='Sync shared files from long-video-headless and refresh VENDOR_SYNC.json + PACKAGE.json')
    mode.add_argument('--refresh-package-only', action='store_true', default=False,
                      help='Refresh fine-edit PACKAGE.json hashes without modifying vendor files')
    args = parser.parse_args(argv)

    if args.apply:
        report = apply_sync(args.rough_root)
    elif args.refresh_package_only:
        delta = refresh_package_manifest(include_new_paths=['VENDOR_SYNC.json', 'scripts/sync_vendor.py'])
        report = {'ok': check_package_manifest()['ok'], 'package_refresh': delta}
    else:
        report = check_sync(args.rough_root)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get('ok') else 1


if __name__ == '__main__':
    sys.exit(main())
