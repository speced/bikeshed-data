#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import bikeshed
from bikeshed.update import manifest as bs_manifest
from bikeshed.update import updateManifest

_DEFAULT_MANIFEST_FILENAME: str = getattr(bs_manifest, "MANIFEST_FILENAME", "manifest.txt")

_SUNSET_RE = re.compile(r"(?:^|\s)sunset=")
_SOURCE_FILES = ("languages.json", "link-defaults.infotree")
_SNAPSHOT_STAMP_FMT = "%Y%m%d-%H%M%SZ"
_MAX_RELEASE_NOTES_CHARS = 120_000
_RELEASES_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    releases(first: 100, after: $cursor, orderBy: {field: CREATED_AT, direction: ASC}) {
      nodes {
        tagName
        createdAt
      }
      pageInfo {
        hasNextPage
        endCursor
      }
    }
  }
}
"""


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
        "--mode",
        choices=("git", "release"),
        default="git",
        help="Delivery mode: commit to git or publish GitHub Releases (default: git).",
    )
    parser.add_argument(
        "--retain-days",
        type=int,
        default=30,
        help="Days to keep timestamped snapshot releases in release mode (default: 30; the first per UTC month is kept).",
    )
    parser.add_argument(
        "--no-git",
        action="store_true",
        help="Skip git pull/commit/push or GitHub Release publishing (for local testing).",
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


def generate_and_validate_manifest(
    repo_root: Path,
    channel_name: str,
    data_path: Path,
    manifest_path: Path,
    *,
    overlay_source: bool,
    expected_version: int | None,
) -> object:
    data_path.mkdir(parents=True, exist_ok=True)
    result = update_data_files(str(data_path))
    if result is None:
        msg = f"Bikeshed update returned no manifest for channel '{channel_name}'."
        raise RuntimeError(msg)

    if overlay_source:
        overlay_source_files(repo_root, data_path)

    generated_manifest_path = data_path / _DEFAULT_MANIFEST_FILENAME
    if manifest_path != generated_manifest_path:
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(generated_manifest_path), str(manifest_path))

    new_manifest = bikeshed.update.Manifest.fromString(manifest_path.read_text(encoding="utf-8"))
    if new_manifest is None:
        msg = f"Generated manifest at {manifest_path} could not be parsed."
        raise RuntimeError(msg)
    if new_manifest.hasError():
        msg = f"Refusing to publish channel '{channel_name}': generated manifest recorded download errors."
        raise RuntimeError(msg)
    if not new_manifest.entries:
        msg = f"Refusing to publish channel '{channel_name}': generated manifest has zero entries."
        raise RuntimeError(msg)
    actual_version = int(new_manifest.version)
    if expected_version is not None and actual_version != expected_version:
        msg = (
            f"Refusing to publish channel '{channel_name}': expected manifest version "
            f"{expected_version}, got {actual_version}."
        )
        raise RuntimeError(msg)
    return new_manifest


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

    new_manifest = generate_and_validate_manifest(
        repo_root,
        rel_dir,
        data_path,
        manifest_path,
        overlay_source=args.overlay_source,
        expected_version=args.expected_version,
    )
    actual_version = int(new_manifest.version)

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


def run_gh(gh_args: list[str], *, cwd: Path | None = None) -> str:
    proc = subprocess.run(["gh", *gh_args], cwd=cwd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit status {proc.returncode}"
        msg = f"gh {' '.join(gh_args[:3])} failed: {detail}"
        raise RuntimeError(msg)
    return proc.stdout


def resolve_github_repo(repo_root: Path) -> str:
    env_repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if env_repo:
        return env_repo
    repo = run_gh(["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"], cwd=repo_root).strip()
    if "/" not in repo:
        msg = f"Could not determine GitHub repository (got {repo!r})."
        raise RuntimeError(msg)
    return repo


def fetch_release_info(repo: str, tag: str) -> dict[str, object] | None:
    proc = subprocess.run(
        ["gh", "api", f"repos/{repo}/releases/tags/{tag}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0:
        data = json.loads(proc.stdout)
        assert isinstance(data, dict)
        return data
    if "HTTP 404" in proc.stderr:
        return None
    detail = proc.stderr.strip() or proc.stdout.strip() or f"exit status {proc.returncode}"
    msg = f"Failed to query release '{tag}' in {repo}: {detail}"
    raise RuntimeError(msg)


def _normalize_archive_path(name: str) -> str:
    if "\x00" in name or "\\" in name or name.startswith("/"):
        msg = f"Unsafe archive entry path: {name!r}"
        raise RuntimeError(msg)
    rel = name
    while rel.startswith("./"):
        rel = rel[2:]
    parts = rel.split("/")
    if any(part in ("", ".", "..") for part in parts):
        msg = f"Unsafe archive entry path: {name!r}"
        raise RuntimeError(msg)
    return rel


def extract_archive_members(archive_path: Path, dest_dir: Path, wanted_paths: set[str]) -> None:
    if not wanted_paths:
        return
    with tarfile.open(archive_path, mode="r:gz") as archive:
        for member in archive.getmembers():
            if not member.isfile():
                continue
            rel = _normalize_archive_path(member.name)
            if rel not in wanted_paths:
                continue
            target = dest_dir.joinpath(*rel.split("/"))
            target.parent.mkdir(parents=True, exist_ok=True)
            src = archive.extractfile(member)
            if src is None:
                continue
            with src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)


def build_channel_archive(
    data_path: Path,
    entry_paths: list[str],
    manifest_name: str,
    archive_path: Path,
    *,
    mtime: int,
) -> None:
    def _reset(info: tarfile.TarInfo) -> tarfile.TarInfo:
        info.uid = 0
        info.gid = 0
        info.uname = ""
        info.gname = ""
        info.mode = 0o644
        info.mtime = mtime
        return info

    all_paths = sorted({*entry_paths, manifest_name})
    with tarfile.open(archive_path, mode="w:gz") as archive:
        for rel in all_paths:
            src = data_path.joinpath(*rel.split("/"))
            archive.add(src, arcname=rel, recursive=False, filter=_reset)


def count_file_lines(path: Path) -> int | None:
    lines = 0
    saw_data = False
    ended_with_newline = False
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            if b"\x00" in chunk:
                return None
            saw_data = True
            lines += chunk.count(b"\n")
            ended_with_newline = chunk.endswith(b"\n")
    if saw_data and not ended_with_newline:
        lines += 1
    return lines


def _link_or_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, dst)
    except OSError:
        shutil.copyfile(src, dst)


def compute_line_stats(
    old_dir: Path | None,
    new_dir: Path,
    diff_data: dict[str, object],
    *,
    scratch_dir: Path,
) -> dict[str, tuple[int, int] | None]:
    stats: dict[str, tuple[int, int] | None] = {}
    added = diff_data["added"]
    removed = diff_data["removed"]
    changed = diff_data["changed"]
    assert isinstance(added, list) and isinstance(removed, list) and isinstance(changed, list)

    for rel in added:
        count = count_file_lines(new_dir.joinpath(*rel.split("/")))
        stats[rel] = None if count is None else (count, 0)

    if old_dir is None:
        return stats

    for rel in removed:
        old_file = old_dir.joinpath(*rel.split("/"))
        if old_file.is_file():
            count = count_file_lines(old_file)
            stats[rel] = None if count is None else (0, count)

    diff_old = scratch_dir / "diff-old"
    diff_new = scratch_dir / "diff-new"
    compared: list[str] = []
    for rel in changed:
        old_file = old_dir.joinpath(*rel.split("/"))
        new_file = new_dir.joinpath(*rel.split("/"))
        if old_file.is_file() and new_file.is_file():
            _link_or_copy(old_file, diff_old.joinpath(*rel.split("/")))
            _link_or_copy(new_file, diff_new.joinpath(*rel.split("/")))
            compared.append(rel)

    if compared:
        proc = subprocess.run(
            ["git", "diff", "--no-index", "--numstat", "--no-renames", "-z", "--", str(diff_old), str(diff_new)],
            capture_output=True,
            check=False,
        )
        if proc.returncode not in (0, 1):
            detail = proc.stderr.decode("utf-8", errors="replace").strip()
            msg = f"git diff --no-index failed (exit {proc.returncode}): {detail}"
            raise RuntimeError(msg)
        tokens = proc.stdout.split(b"\x00")
        idx = 0
        while idx + 2 < len(tokens) and tokens[idx]:
            added_s, removed_s, _ = tokens[idx].decode("ascii").split("\t", 2)
            new_path = os.fsdecode(tokens[idx + 2])
            rel = Path(os.path.relpath(new_path, str(diff_new))).as_posix()
            stats[rel] = None if (added_s == "-" or removed_s == "-") else (int(added_s), int(removed_s))
            idx += 3
        for rel in compared:
            stats.setdefault(rel, (0, 0))

    return stats


def format_release_title(channel_name: str, stamp_display: str, diff_data: dict[str, object], *, is_initial: bool) -> str:
    total = diff_data["total"]
    assert isinstance(total, int)
    noun = "file" if total == 1 else "files"
    if is_initial:
        return f"{channel_name} — {stamp_display} (initial seed, {total} {noun})"
    if total == 0:
        return f"{channel_name} — {stamp_display} (manifest version update)"
    return f"{channel_name} — {stamp_display} ({total} {noun})"


def _format_file_diff(category: str, rel: str, line_stats: dict[str, tuple[int, int] | None]) -> str:
    if rel not in line_stats:
        return "—"
    entry = line_stats[rel]
    if entry is None:
        return "binary"
    added_lines, removed_lines = entry
    if category == "added":
        return f"`+{added_lines:,}`"
    if category == "removed":
        return f"`-{removed_lines:,}`"
    return f"`+{added_lines:,}` / `-{removed_lines:,}`"


def format_release_notes(
    channel_name: str,
    snapshot_tag: str,
    old_manifest: object,
    new_manifest: object,
    diff_data: dict[str, object],
    line_stats: dict[str, tuple[int, int] | None],
    *,
    max_chars: int = _MAX_RELEASE_NOTES_CHARS,
) -> str:
    added = diff_data["added"]
    removed = diff_data["removed"]
    changed = diff_data["changed"]
    total = diff_data["total"]
    assert isinstance(added, list) and isinstance(removed, list) and isinstance(changed, list) and isinstance(total, int)

    total_added = sum(v[0] for v in line_stats.values() if v is not None)
    total_removed = sum(v[1] for v in line_stats.values() if v is not None)
    noun = "file" if total == 1 else "files"
    if old_manifest is None:
        summary = f"Initial seed for `{channel_name}` ({total:,} {noun}, `+{total_added:,}` lines)."
    elif total == 0:
        summary = f"Manifest version for `{channel_name}` updated to `{new_manifest.version}` (no datafile changes)."
    else:
        summary = (
            f"Updated `{channel_name}` ({total:,} {noun}: "
            f"{len(added):,} added, {len(removed):,} removed, {len(changed):,} changed; "
            f"`+{total_added:,}` / `-{total_removed:,}` lines)."
        )

    meta = [f"- Snapshot: `{snapshot_tag}`", f"- Manifest version: `{new_manifest.version}`", f"- Timestamp: `{new_manifest.dt.isoformat()}`"]
    if old_manifest is not None:
        meta.append(f"- Previous timestamp: `{old_manifest.dt.isoformat()}`")
    lines = [summary, "", *meta]

    omission_reserve = 120
    used = sum(len(line) + 1 for line in lines)
    rendered = 0
    truncated = False
    for heading, category, items in (("Added", "added", added), ("Removed", "removed", removed), ("Changed", "changed", changed)):
        if not items or truncated:
            continue
        section_header = ["", f"### {heading} ({len(items):,})", "", "| File | Diff |", "| --- | --- |"]
        header_len = sum(len(line) + 1 for line in section_header)
        first_row = f"| `{items[0]}` | {_format_file_diff(category, items[0], line_stats)} |"
        if used + header_len + len(first_row) + 1 > max_chars - omission_reserve:
            truncated = True
            break
        lines.extend(section_header)
        used += header_len
        for rel in items:
            row = f"| `{rel}` | {_format_file_diff(category, rel, line_stats)} |"
            if used + len(row) + 1 > max_chars - omission_reserve:
                truncated = True
                break
            lines.append(row)
            used += len(row) + 1
            rendered += 1

    if truncated:
        omitted = total - rendered
        omitted_noun = "file" if omitted == 1 else "files"
        lines.extend(["", f"_...and {omitted:,} more {omitted_noun} omitted to fit GitHub's release note limit._"])

    return "\n".join(lines) + "\n"


def parse_snapshot_timestamp(tag: str, channel_name: str) -> datetime | None:
    prefix = f"{channel_name}-"
    if not tag.startswith(prefix):
        return None
    suffix = tag[len(prefix) :]
    try:
        return datetime.strptime(suffix, _SNAPSHOT_STAMP_FMT).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def select_expired_snapshots(
    tags: list[str],
    channel_name: str,
    *,
    retain_days: int,
    now_utc: datetime,
    keep_tag: str,
) -> list[str]:
    cutoff = now_utc - timedelta(days=retain_days)
    parsed: list[tuple[datetime, str]] = []
    for tag in tags:
        tag_dt = parse_snapshot_timestamp(tag, channel_name)
        if tag_dt is not None:
            parsed.append((tag_dt, tag))
    parsed.sort()

    kept_months: set[tuple[int, int]] = set()
    expired: list[str] = []
    for tag_dt, tag in parsed:
        month_key = (tag_dt.year, tag_dt.month)
        if month_key not in kept_months:
            kept_months.add(month_key)
            continue
        if tag == keep_tag:
            continue
        if tag_dt < cutoff:
            expired.append(tag)
    return expired


def prune_old_snapshots(repo: str, channel_name: str, *, retain_days: int, now_utc: datetime, keep_tag: str) -> None:
    owner, name = repo.split("/", 1)
    cutoff = now_utc - timedelta(days=retain_days)
    candidate_tags: list[str] = []
    cursor: str | None = None
    while True:
        gh_args = [
            "api",
            "graphql",
            "-f",
            f"query={_RELEASES_QUERY}",
            "-f",
            f"owner={owner}",
            "-f",
            f"name={name}",
        ]
        if cursor is not None:
            gh_args.extend(["-f", f"cursor={cursor}"])
        payload = json.loads(run_gh(gh_args))
        releases = payload["data"]["repository"]["releases"]
        reached_cutoff = False
        for node in releases["nodes"]:
            if not node:
                continue
            created_at = datetime.fromisoformat(node["createdAt"].replace("Z", "+00:00"))
            if created_at >= cutoff:
                reached_cutoff = True
                break
            candidate_tags.append(node["tagName"])
        page_info = releases["pageInfo"]
        if reached_cutoff or not page_info["hasNextPage"]:
            break
        cursor = page_info["endCursor"]

    expired = select_expired_snapshots(
        candidate_tags,
        channel_name,
        retain_days=retain_days,
        now_utc=now_utc,
        keep_tag=keep_tag,
    )
    for tag in expired:
        run_gh(["release", "delete", tag, "--repo", repo, "--yes", "--cleanup-tag"])
    if expired:
        print(f"Pruned {len(expired)} expired snapshot release(s) for '{channel_name}'.")


def update_and_release(args: argparse.Namespace) -> None:
    if args.retain_days < 0:
        msg = "--retain-days must be >= 0."
        raise RuntimeError(msg)
    channel_name = Path(args.dir).as_posix().rstrip("/")
    if not channel_name or "/" in channel_name:
        msg = f"In release mode, --dir must be a bare channel tag name (got {args.dir!r})."
        raise RuntimeError(msg)
    manifest_name = Path(args.manifest).as_posix() if args.manifest else _DEFAULT_MANIFEST_FILENAME
    if not manifest_name or "/" in manifest_name:
        msg = f"In release mode, --manifest must be a bare asset filename (got {args.manifest!r})."
        raise RuntimeError(msg)
    archive_name = f"{channel_name}.tar.gz"
    repo_root = Path(__file__).resolve().parent
    repo = resolve_github_repo(repo_root)

    with tempfile.TemporaryDirectory(prefix=f"{channel_name}-") as tmp:
        work_dir = Path(tmp)
        prev_dir = work_dir / "prev"
        new_dir = work_dir / "new"
        prev_dir.mkdir()
        manifest_path = new_dir / manifest_name

        release_info = fetch_release_info(repo, channel_name)
        old_manifest = None
        asset_names: set[str] = set()
        if release_info is not None:
            raw_assets = release_info.get("assets", [])
            assert isinstance(raw_assets, list)
            asset_names = {a["name"] for a in raw_assets if isinstance(a, dict) and isinstance(a.get("name"), str)}
            if manifest_name not in asset_names:
                msg = f"Existing release '{channel_name}' is missing asset '{manifest_name}'."
                raise RuntimeError(msg)
            run_gh(
                [
                    "release",
                    "download",
                    channel_name,
                    "--repo",
                    repo,
                    "--pattern",
                    manifest_name,
                    "--dir",
                    str(prev_dir),
                    "--clobber",
                ],
            )
            old_text = (prev_dir / manifest_name).read_text(encoding="utf-8")
            if has_sunset_marker(old_text):
                msg = (
                    f"Refusing to update retired channel '{channel_name}': "
                    f"release '{channel_name}' asset '{manifest_name}' contains a sunset marker."
                )
                raise RuntimeError(msg)
            old_manifest = bikeshed.update.Manifest.fromString(old_text)
            if old_manifest is None:
                msg = f"Existing release '{channel_name}' asset '{manifest_name}' could not be parsed."
                raise RuntimeError(msg)

        new_manifest = generate_and_validate_manifest(
            repo_root,
            channel_name,
            new_dir,
            manifest_path,
            overlay_source=args.overlay_source,
            expected_version=args.expected_version,
        )
        diff_data = diff_manifests(old_manifest, new_manifest)
        version_changed = old_manifest is None or int(old_manifest.version) != int(new_manifest.version)
        if diff_data["total"] == 0 and not version_changed:
            assert old_manifest is not None
            print(f"Channel '{channel_name}' is unchanged since {old_manifest.dt}, nothing to release.")
            return

        old_dir: Path | None = None
        if release_info is not None and archive_name in asset_names:
            removed = diff_data["removed"]
            changed = diff_data["changed"]
            assert isinstance(removed, list) and isinstance(changed, list)
            needed_old = set(removed) | set(changed)
            if needed_old:
                run_gh(
                    [
                        "release",
                        "download",
                        channel_name,
                        "--repo",
                        repo,
                        "--pattern",
                        archive_name,
                        "--dir",
                        str(prev_dir),
                        "--clobber",
                    ],
                )
                old_dir = work_dir / "old"
                old_dir.mkdir()
                extract_archive_members(prev_dir / archive_name, old_dir, needed_old)

        line_stats = compute_line_stats(old_dir, new_dir, diff_data, scratch_dir=work_dir)
        archive_path = work_dir / archive_name
        build_channel_archive(
            new_dir,
            list(new_manifest.entries.keys()),
            manifest_name,
            archive_path,
            mtime=int(new_manifest.dt.timestamp()),
        )

        now_utc = datetime.now(timezone.utc)
        snapshot_tag = f"{channel_name}-{now_utc.strftime(_SNAPSHOT_STAMP_FMT)}"
        stamp_display = now_utc.strftime("%Y-%m-%d %H:%M UTC")
        title = format_release_title(channel_name, stamp_display, diff_data, is_initial=old_manifest is None)
        notes = format_release_notes(channel_name, snapshot_tag, old_manifest, new_manifest, diff_data, line_stats)

        if args.no_git:
            print(title)
            print()
            print(notes, end="")
            return

        notes_path = work_dir / "notes.md"
        notes_path.write_text(notes, encoding="utf-8")
        head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_root, text=True).strip()

        run_gh(
            [
                "release",
                "create",
                snapshot_tag,
                str(archive_path),
                str(manifest_path),
                "--repo",
                repo,
                "--target",
                head_sha,
                "--prerelease",
                "--title",
                title,
                "--notes-file",
                str(notes_path),
            ],
        )
        if release_info is not None:
            # Upload the tarball before replacing manifest.kdl so readers seeing the new manifest fetch matching data.
            run_gh(["release", "upload", channel_name, str(archive_path), "--repo", repo, "--clobber"])
            run_gh(["release", "upload", channel_name, str(manifest_path), "--repo", repo, "--clobber"])
            run_gh(["release", "edit", channel_name, "--repo", repo, "--title", title, "--notes-file", str(notes_path)])
        else:
            run_gh(
                [
                    "release",
                    "create",
                    channel_name,
                    str(archive_path),
                    str(manifest_path),
                    "--repo",
                    repo,
                    "--target",
                    head_sha,
                    "--title",
                    title,
                    "--notes-file",
                    str(notes_path),
                ],
            )
        print(f"Published release '{channel_name}' (snapshot '{snapshot_tag}').")
        prune_old_snapshots(repo, channel_name, retain_days=args.retain_days, now_utc=now_utc, keep_tag=snapshot_tag)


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
        if args.mode == "release":
            update_and_release(args)
        else:
            update_and_commit(args)
    except RuntimeError as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONUTF8", "1")
    raise SystemExit(main())
