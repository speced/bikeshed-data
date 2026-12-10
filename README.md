# bikeshed-data

The [Bikeshed](https://github.com/tabatkins/bikeshed) document processor
relies on information from several external services
for several of its features —
autolinking, bibliographies, etc.

This project fetches all the information Bikeshed needs
and digests it directly into the format Bikeshed wants to work with,
so that Bikeshed's update process can run as quickly and smoothly as possible,
while also limiting the stress on the databases that source the data.

You probably don't want to file a bug on this project;
most likely, you want to file it on [Bikeshed](https://github.com/tabatkins/bikeshed/issues/).
However, if this project stops updating for some reason
(it typically receives a new commit at least twice an hour),
feel free to file an issue,
as the updater process may have fallen over
and be in need of manual restarting.

If you need to clone this repository, use a shallow checkout (e.g. `git clone --depth=1 https://github.com/speced/bikeshed-data.git`) to avoid pulling in years of frequent automated updates.

## My Spec Is Missing From Bikeshed?

Bikeshed draws most of its data from [Browser Specs](https://github.com/w3c/browser-specs),
which should capture all the specs (W3C and otherwise)
that are relevant for web browsers.
If your spec isn't on [the list](https://github.com/speced/bikeshed-data/blob/main/data/specs.json) but you think it fits that bill,
[file an issue on Browser Specs](https://github.com/w3c/browser-specs/issues/new).

## Canonical Source Files (`source/`)

Hand-maintained `languages.json` (used for Bikeshed's `Translation` metadata)
and `link-defaults.infotree` (curated cross-spec autolink defaults) live under `source/`.
Submit PRs modifying either file there rather than inside the generated channel directories.

## Versioned Channels (`channels.kdl`)

Each active datafile schema version is declared in `channels.kdl` and driven by a pinned Bikeshed release:
legacy v1 (`data/`) is still committed to `main` (`mode="git"`, the default), while v2+ channels (`data-v2`, etc.) use `mode="release"` to publish `manifest.kdl` and `<channel>.tar.gz` as GitHub Releases without growing git history.
For release channels, each change publishes an immutable prerelease snapshot (`<channel>-YYYYMMDD-HHMMSSZ`) with per-file `+/-` line counts in the release notes, updates the rolling `<channel>` release assets (uploading the tarball before `manifest.kdl`), and prunes snapshots older than `retainDays` (default `30`), always keeping the earliest snapshot of each UTC month.
The scheduled workflow builds each channel inside an isolated virtualenv and verifies that the generated manifest matches `version` before publishing.

- **Non-breaking Bikeshed releases:** no change needed here.
- **Breaking datafile format change:** bump `DATA_FORMAT_VERSION` in Bikeshed, publish the release, and append a new `channel` node (e.g. `channel "data-v2" manifest="manifest.kdl" package="bikeshed==<version>" version=2 mode="release" retainDays=30`) in `channels.kdl`.
- **Reverting a release channel:** download `<channel>.tar.gz` and `manifest.kdl` from an earlier snapshot release and re-upload them (tarball first) via `gh release upload <channel> ... --clobber` (pause the workflow or fix the upstream issue so the next run does not overwrite it).
- **Sunsetting an old channel:** remove its entry from `channels.kdl` and replace its manifest (file on `main` for git channels, or the rolling release's `manifest.kdl` asset for release channels) with a stub carrying `sunset="Please upgrade Bikeshed."` (or delete the directory/release).

## Running Manually

Normally this project is updated automatically several times a day.
However, if the update process falls over,
it can be run manually.
To do so, install the channel's pinned version of [Bikeshed](https://github.com/speced/bikeshed),
clone this repository,
and run `python update.py --dir <channel> --expected-version <N> --mode <git|release>` (pass `--no-git` to skip publishing, and `--overlay-source` for the legacy v1 `data` channel).

This will invoke `git` (or `gh` in release mode) on your system,
so it'll only work if you have write rights to this project;
contact me if it's necessary for me to grant that to you.
