#!/usr/bin/env python3

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import bikeshed
from bikeshed.update import manifest as bs_manifest
from bikeshed.update import updateManifest

_DEFAULT_MANIFEST_FILENAME: str = getattr(bs_manifest, "MANIFEST_FILENAME", "manifest.txt")

_SUNSET_RE = re.compile(r"(?:^|\s)sunset=")
_SOURCE_FILES = ("languages.json", "link-defaults.infotree")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Update a single pinned Bikeshed data channel.")
    parser.add_argument("--dir", default="data", help="Channel directory relative to repo root (default: data).")
    parser.add_argument(
        "--manifest",
        default=None,
        help=f"Manifest path relative to repo root (default: <dir>/{_DEFAULT_MANIFEST_FILENAME}).",
    )
    parser.add_argument(
        "--expected-version",
        type=int,
        default=None,
        help="Fail without committing if the generated manifest version differs from this integer.",
    )
    parser.add_argument(
        "--overlay-source",
        action="store_true",
        help="Copy canonical files from source/ into the channel directory before regenerating the manifest.",
    )
    parser.add_argument(
        "--no-git",
        action="store_true",
        help="Skip git pull, commit, and push (for local testing).",
    )
    return parser.parse_args(argv)


def has_sunset_marker(text: str) -> bool:
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("//"):
            continue
        return stripped.startswith("manifest") and _SUNSET_RE.search(stripped) is not None
    return False


def format_commit_message(channel_dir: str, diff_data: dict[str, object]) -> str:
    total = diff_data["total"]
    assert isinstance(total, int)
    noun = "file" if total == 1 else "files"
    subject = f"updated {channel_dir} ({total} {noun})"
    parts: list[str] = []
    for category in ("added", "removed", "changed"):
        items = diff_data[category]
        assert isinstance(items, list)
        if items:
            parts.append(f"{category}: {', '.join(items)}")
    if not parts:
        return subject
    inline = f"{subject} - {'; '.join(parts)}"
    if total <= 5 and len(inline) <= 120:
        return inline
    return f"{subject}\n\n" + "\n".join(parts)


def overlay_source_files(repo_root: Path, data_path: Path) -> None:
    source_dir = repo_root / "source"
    copied = False
    for filename in _SOURCE_FILES:
        src = source_dir / filename
        if not src.is_file():
            msg = f"Expected canonical source file missing: {src}"
            raise RuntimeError(msg)
        shutil.copyfile(src, data_path / filename)
        copied = True
    if copied:
        updateManifest.createManifest(path=str(data_path), dryRun=False)


def update_and_commit(args: argparse.Namespace) -> None:
    repo_root = Path(__file__).resolve().parent
    rel_dir = Path(args.dir).as_posix().rstrip("/")
    rel_manifest = Path(args.manifest).as_posix() if args.manifest else f"{rel_dir}/{_DEFAULT_MANIFEST_FILENAME}"
    data_path = repo_root / rel_dir
    manifest_path = repo_root / rel_manifest

    if not args.no_git:
        subprocess.run(["git", "pull", "--ff-only"], cwd=repo_root, check=True)

    old_manifest = None
    if manifest_path.is_file():
        old_text = manifest_path.read_text(encoding="utf-8")
        if has_sunset_marker(old_text):
            msg = f"Refusing to update retired channel '{rel_dir}': {rel_manifest} contains a sunset marker."
            raise RuntimeError(msg)
        old_manifest = bikeshed.update.Manifest.fromString(old_text)

    data_path.mkdir(parents=True, exist_ok=True)
    result = update_data_files(str(data_path))
    if result is None:
        msg = f"Bikeshed update returned no manifest for channel '{rel_dir}'."
        raise RuntimeError(msg)

    if args.overlay_source:
        overlay_source_files(repo_root, data_path)

    generated_manifest_path = data_path / _DEFAULT_MANIFEST_FILENAME
    if manifest_path != generated_manifest_path:
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(generated_manifest_path), str(manifest_path))

    new_manifest = bikeshed.update.Manifest.fromString(manifest_path.read_text(encoding="utf-8"))
    if new_manifest is None:
        msg = f"Generated manifest at {rel_manifest} could not be parsed."
        raise RuntimeError(msg)
    if new_manifest.hasError():
        msg = f"Refusing to publish channel '{rel_dir}': generated manifest recorded download errors."
        raise RuntimeError(msg)
    if not new_manifest.entries:
        msg = f"Refusing to publish channel '{rel_dir}': generated manifest has zero entries."
        raise RuntimeError(msg)
    actual_version = int(new_manifest.version)
    if args.expected_version is not None and actual_version != args.expected_version:
        msg = (
            f"Refusing to publish channel '{rel_dir}': expected manifest version "
            f"{args.expected_version}, got {actual_version}."
        )
        raise RuntimeError(msg)

    diff_data = diff_manifests(old_manifest, new_manifest)
    version_changed = old_manifest is None or int(old_manifest.version) != actual_version
    if diff_data["total"] == 0 and not version_changed:
        assert old_manifest is not None
        print(f"Channel '{rel_dir}' is unchanged since {old_manifest.dt}, nothing to commit.")
        if not args.no_git:
            subprocess.run(["git", "checkout", "--", rel_manifest], cwd=repo_root, check=True)
        return

    if args.no_git:
        print(format_commit_message(rel_dir, diff_data))
        return

    stage_paths = sorted({rel_dir, rel_manifest})
    subprocess.run(["git", "add", "-A", "--", *stage_paths], cwd=repo_root, check=True)
    staged_check = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=repo_root, check=False)
    if staged_check.returncode == 0:
        print(f"Channel '{rel_dir}' produced no staged git changes.")
        return

    message = format_commit_message(rel_dir, diff_data)
    subprocess.run(["git", "commit", "-m", message], cwd=repo_root, check=True)
    subprocess.run(["git", "push"], cwd=repo_root, check=True)


def update_data_files(path: str) -> object:
    bikeshed.constants.quiet = 0
    mode = bikeshed.update.UpdateMode.MANUAL | bikeshed.update.UpdateMode.FORCE
    return bikeshed.update.update(
        path=path,
        updateMode=mode,
        anchors=True,
        backrefs=True,
        biblio=True,
        boilerplate=True,
        caniuse=True,
        linkDefaults=True,
        mdn=True,
        languages=True,
        wpt=True,
    )


def diff_manifests(old: object, new: object) -> dict[str, object]:
    old_entries = {} if old is None else old.entries
    new_entries = new.entries
    old_paths = set(old_entries.keys())
    new_paths = set(new_entries.keys())

    removed_paths = old_paths - new_paths
    added_paths = new_paths - old_paths
    persisting_paths = old_paths & new_paths
    changed_paths = {p for p in persisting_paths if old_entries[p] != new_entries[p]}
    return {
        "added": sorted(added_paths),
        "removed": sorted(removed_paths),
        "changed": sorted(changed_paths),
        "total": len(added_paths) + len(removed_paths) + len(changed_paths),
    }


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        update_and_commit(args)
    except RuntimeError as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONUTF8", "1")
    raise SystemExit(main())
