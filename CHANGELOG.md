# Changelog

All notable changes to dot are documented here.

## [2.0.0] - unreleased

Bombproof rewrite. Breaking release — no compatibility shims. The sole
consumer of 1.x was the author; 2.0.0 is the first release meant for anyone
else, and semver governs from here on.

### Breaking changes

- **Manifest schema:** the top-level `home` key is removed, along with the
  empty-target-links-into-home behavior it enabled. Targets are always
  explicit paths now.
- **CLI:** `-s`/`-t` flags are replaced by positional arguments — ad-hoc
  mode is now `dot link TARGET SOURCE` / `dot unlink TARGET`, invoked as
  distinct subcommands (`dot link`, `dot unlink`, `dot status`, `dot adopt`)
  rather than flags on a single entry point.
- **`--force-relink` → `--force`:** one flag now covers both repointing a
  stray symlink and backing up-and-replacing a conflicting regular file or
  directory.
- **Removed, no replacement:** `--no-confirm` (redundant with `--yes`),
  `--skip-config` (ad-hoc mode replaces it), `--debug` (replaced by
  `-v`/`--verbose`), `--home-dir` (there's no implicit home to override —
  targets are explicit).

### Added

- `dot status` — read-only drift report; never mutates the filesystem.
- `dot adopt TARGET` — absorb a real, existing file/dir at a manifest
  target whose source doesn't exist yet: moves it into the repo (atomic
  rename, or copy-fsync-verify-then-delete across devices) and links it
  back, so the file exists somewhere at every instant of the operation.
- `--dry-run`/`-n` on every mutating command: a hard, tested no-mutation
  guarantee, not just a preview convention.
- Strict manifest validation before any filesystem action, with precise,
  file-and-key error messages: unknown top-level keys, non-string/empty
  targets or sources, duplicate targets after `~`/`$VAR` expansion, a
  target normalizing to `/` or empty, and undefined `$VAR` references are
  all rejected up front instead of failing midway or silently doing the
  wrong thing.
- Plan-then-execute architecture: `link` and `unlink` each compute a full
  plan (`create`/`ok`/`repoint`/`conflict`/`broken`/`missing-source`/
  `adoptable`/`remove`/`keep-foreign`) before touching disk; `status` and
  `--dry-run` are pure renderings of that same plan.
- Collect-and-continue execution: a problem with one link never aborts the
  run; results stream per-item with a summary at the end. Exit codes: `0`
  success, `1` completed with problems, `2` usage/config error (nothing
  attempted). `unlink`'s correct refusal to touch a foreign link exits `0`
  — it is not a problem.
- Ownership-aware `unlink`: a target is only removed if it's a symlink
  pointing at the manifest's source, or a dangling symlink whose literal
  destination points into the manifest's source tree. Works even after the
  source repo has been deleted.
- Hidden files are now included in glob source matches; an empty glob
  match is a per-item problem, not a run-aborting error.
- `dot`/`dotl` console scripts (same entry point); a best-effort,
  parse-failure-only courtesy hint points Graphviz users at the real
  Graphviz `dot` binary.
- `dot --version`; polished `--help` with worked examples on every
  subcommand.
- Published to PyPI as `dot`; installable via `pip`, `uv tool`, or `pipx`,
  or run directly with no install (`uv run dot.py`).

### Fixed

- The predictable relink temp-file name (`<target>.dot-relink-tmp`) that
  could collide with and clobber an unrelated file is replaced by a
  per-process, per-call unique name plus atomic rename.
- Sources are no longer blanket-`realpath`'d; a symlinked source is
  preserved exactly as written (fixes source-flattening and non-idempotent
  repeat runs against glob sources).
- Every `OSError` during execution is caught and rendered as a one-line
  actionable error (permissions, read-only filesystem, parent-is-a-file) —
  never a traceback.
- Prompting with no TTY on stdin is a loud `exit 2` error telling you to
  pass `--yes`, never a silent skip-everything.
- Non-POSIX platforms (Windows) get an immediate, clear error instead of a
  confusing failure deep inside the planner.

## [1.1.0] - 2026-07-07

Final release developed inside stavxyz/dotfiles (full history preserved in this repo):
manifest-relative source resolution, `--force-relink`, glob-target fixes.
