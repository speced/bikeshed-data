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

Each active datafile schema version lives in its own directory (`data/` for legacy v1, `data-v2/` for v2, etc.)
and is driven by a pinned Bikeshed release declared in `channels.kdl`.
The scheduled workflow builds each channel inside an isolated virtualenv and verifies that the generated manifest matches `version` before pushing.

- **Non-breaking Bikeshed releases:** no change needed here.
- **Breaking datafile format change:** bump `DATA_FORMAT_VERSION` in Bikeshed, publish the release, and append a new `channel` node (e.g. `channel "data-v2" manifest="data-v2/manifest.kdl" package="bikeshed==<version>" version=2`) in `channels.kdl`.
- **Sunsetting an old channel:** remove its entry from `channels.kdl` and replace its manifest with a stub carrying `sunset="Please upgrade Bikeshed."` (or delete the directory).

## Running Manually

Normally this project is updated automatically several times a day.
However, if the update process falls over,
it can be run manually.
To do so, install the channel's pinned version of [Bikeshed](https://github.com/speced/bikeshed),
clone this repository,
and run `python update.py --dir <dir> --expected-version <N>` (pass `--no-git` to skip git operations, and `--overlay-source` for the legacy v1 `data` channel).

This will invoke `git` on your system,
so it'll only work if you have commit rights to this project;
contact me if it's necessary for me to grant that to you.
