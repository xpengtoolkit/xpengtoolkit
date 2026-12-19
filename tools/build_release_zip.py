#!/usr/bin/env python3
"""Build the release asset the Home Assistant Marketplace installs.

The Marketplace (and HACS) show a download count only when a release attaches
the ZIP named in ``hacs.json``, and from the moment ``zip_release`` is true
they install the integration *from that asset*:

* the asset name must be exactly the ``filename`` in ``hacs.json`` (``xpeng.zip``);
* the integration's files must sit at the root of the ZIP - the Marketplace
  extracts it into ``custom_components/xpeng/``, so a wrapping folder would end
  up as ``custom_components/xpeng/xpeng/``;
* every release from now on must carry it - a release without the asset fails to
  install once its tag's ``hacs.json`` says ``zip_release: true``;
* the number users see is GitHub's ``download_count`` of that asset for the
  release, not a count of installs, and it starts again at each new release.

    python3 tools/build_release_zip.py                  # version from the manifest
    python3 tools/build_release_zip.py --version 0.7.26  # the tag being released
    python3 tools/build_release_zip.py --out-dir /tmp/xpeng-assets

Packed: everything under ``custom_components/xpeng/`` except credentials and
build junk (``__pycache__``, ``*.pyc``, ``*.pem``/``*.crt``/``*.der``/``*.bks``,
``xpeng_tokens.json``, ``xpeng_tenant.json``, ``.DS_Store``). The archive is
deterministic - sorted members, fixed timestamps - so the same tree builds the
same bytes.

Exit code 1 when the manifest version does not match ``--version``, the asset
would exceed the Marketplace's limits (100 MiB unpacked, 50 000 files), or the
archive cannot be written.
"""
from __future__ import annotations

import argparse
import json
import sys
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PACKAGE_DIR = REPO_ROOT / "custom_components" / "xpeng"
HACS_JSON = REPO_ROOT / "hacs.json"
DEFAULT_OUT_DIR = REPO_ROOT / "dist"

#: The Marketplace checks (marketplace/utils/validate.py) and refuses beyond.
MAX_UNPACKED_BYTES = 100 * 1024 * 1024
MAX_FILES = 50_000

#: ZipInfo's epoch; a fixed timestamp is what makes the build reproducible.
FIXED_TIME = (1980, 1, 1, 0, 0, 0)

#: Never packed even when present in a checkout.
EXCLUDED_NAMES = frozenset(
    {
        "__pycache__",
        ".DS_Store",
        "xpeng_tokens.json",
        "xpeng_tenant.json",
    }
)
EXCLUDED_SUFFIXES = frozenset({".pyc", ".pyo", ".pem", ".crt", ".der", ".bks"})


def is_packaged(relative: Path) -> bool:
    """Whether one file of the integration belongs in the release asset."""
    if any(part in EXCLUDED_NAMES for part in relative.parts):
        return False
    return relative.suffix.lower() not in EXCLUDED_SUFFIXES


def release_files(root: Path = PACKAGE_DIR) -> list[Path]:
    """The files to pack, relative to *root*, sorted and filtered."""
    files: list[Path] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root)
        if is_packaged(relative):
            files.append(relative)
    return files


def manifest_version(root: Path = PACKAGE_DIR) -> str:
    """The version in the integration manifest."""
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    return str(manifest.get("version") or "")


def hacs_asset_name(hacs_path: Path = HACS_JSON) -> str:
    """The asset filename ``hacs.json`` asks the Marketplace to install."""
    hacs = json.loads(hacs_path.read_text(encoding="utf-8"))
    if hacs.get("zip_release") is not True:
        raise ValueError(
            "hacs.json must set zip_release: true for the Marketplace to install the asset"
        )
    name = hacs.get("filename")
    if not isinstance(name, str) or not name.endswith(".zip"):
        raise ValueError("hacs.json must set filename to the .zip asset name")
    if "/" in name or "\\" in name:
        raise ValueError(f"hacs.json filename {name!r} must be a plain file name")
    return name


def build_zip(
    *,
    out_dir: Path = DEFAULT_OUT_DIR,
    version: str | None = None,
    root: Path = PACKAGE_DIR,
    hacs_path: Path = HACS_JSON,
) -> Path:
    """Write the release ZIP and return its path.

    ``version`` is the tag being released; when given it must match the
    manifest, which is what the Marketplace also requires.
    """
    manifest = manifest_version(root)
    if not manifest:
        raise ValueError(f"no manifest version in {root / 'manifest.json'}")
    if version is not None and manifest != version:
        raise ValueError(
            f"manifest version {manifest!r} does not match the release tag {version!r}"
        )
    asset = hacs_asset_name(hacs_path)
    files = release_files(root)
    if Path("manifest.json") not in files:
        raise ValueError("manifest.json is not at the top of the integration folder")
    unpacked = sum((root / relative).stat().st_size for relative in files)
    if len(files) > MAX_FILES:
        raise ValueError(f"{len(files)} files exceeds the Marketplace limit of {MAX_FILES}")
    if unpacked > MAX_UNPACKED_BYTES:
        raise ValueError(
            f"{unpacked} bytes unpacked exceeds the Marketplace limit of "
            f"{MAX_UNPACKED_BYTES}"
        )

    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / asset
    partial = target.with_name(target.name + ".part")
    try:
        with zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED) as archive:
            for relative in files:
                info = zipfile.ZipInfo(relative.as_posix(), FIXED_TIME)
                info.compress_type = zipfile.ZIP_DEFLATED
                # 0644, regular file - independent of the checkout's umask.
                info.external_attr = 0o644 << 16
                archive.writestr(info, (root / relative).read_bytes())
        partial.replace(target)
    finally:
        if partial.exists():
            partial.unlink()
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build the xpeng.zip release asset the Marketplace installs."
    )
    parser.add_argument(
        "--version",
        help="the tag being released; the manifest.json version must match it",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="where to write the asset (default: dist/)",
    )
    args = parser.parse_args(argv)
    try:
        target = build_zip(out_dir=args.out_dir, version=args.version)
    except (OSError, ValueError) as err:
        print(f"build_release_zip: {err}", file=sys.stderr)
        return 1
    print(
        f"{target} ({target.stat().st_size} bytes, version "
        f"{manifest_version()}, {len(release_files())} files)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
