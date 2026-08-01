#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# ///
"""dot — a zero-dependency dotfiles symlink manager. Links, done well.

Reads a manifest (dotfiles.json) mapping link targets to sources, computes a
plan, and executes it. `dot status` shows drift; `--dry-run` previews any
mutation; nothing outside the manifest is ever touched.
"""

from __future__ import annotations

__version__ = "2.0.0"

import argparse
import dataclasses
import difflib
import enum
import errno
import filecmp
import json
import os
import pathlib
import re
import secrets
import shutil
import sys

# Optional YAML config support. PyYAML must never be a hard requirement:
# dot.py is zero-dependency and JSON always works.
try:
    import yaml  # type: ignore[import-untyped]
except ImportError:
    yaml = None

EXIT_OK = 0
EXIT_PROBLEMS = 1
EXIT_USAGE = 2

_RED, _YELLOW, _GREEN, _RESET = "\x1b[91m", "\x1b[93m", "\x1b[92m", "\x1b[0m"


class DotError(Exception):
    """Usage or configuration error: report and exit EXIT_USAGE."""


def _paint(text: str, color: str, stream: object) -> str:
    use = getattr(stream, "isatty", lambda: False)() and os.environ.get("NO_COLOR") is None
    return f"{color}{text}{_RESET}" if use else text


def emit(msg: str) -> None:
    print(msg, file=sys.stdout)


def good(msg: str) -> None:
    print(_paint(msg, _GREEN, sys.stdout), file=sys.stdout)


def warn(msg: str) -> None:
    print(_paint(msg, _YELLOW, sys.stderr), file=sys.stderr)


def err(msg: str) -> None:
    print(_paint(msg, _RED, sys.stderr), file=sys.stderr)


class Kind(enum.Enum):
    CREATE = "create"
    OK = "ok"
    REPOINT = "repoint"
    CONFLICT = "conflict"
    BROKEN = "broken"
    MISSING_SOURCE = "missing-source"
    ADOPTABLE = "adoptable"
    REMOVE = "remove"
    KEEP_FOREIGN = "keep-foreign"


@dataclasses.dataclass(frozen=True)
class Action:
    kind: Kind
    target: str
    source: str | None
    detail: str = ""


_UNEXPANDED_VAR_RE = re.compile(r"\$\{?\w+")


def expand_user_vars(path: str) -> str:
    """Expand ~ and $VAR/${VAR} references in `path`.

    Raises DotError naming the variable and the offending path if any
    reference is left unexpanded (i.e. the variable is unset). Never
    calls realpath: symlinks in the expanded path are left exactly as
    written.
    """
    expanded = os.path.expandvars(os.path.expanduser(path))
    leftover = _UNEXPANDED_VAR_RE.search(expanded)
    if leftover:
        name = leftover.group().lstrip("${")
        raise DotError(f"undefined variable {name!r} in path: {path}")
    return expanded


@dataclasses.dataclass(frozen=True)
class Manifest:
    base_dir: str
    links: dict[str, str]
    path: str


def _resolve_manifest_path(config_arg: str | None, cwd: str) -> str:
    if config_arg is not None:
        if not os.path.isfile(config_arg):
            raise DotError(f"no such manifest file: {config_arg}")
        return config_arg

    json_candidate = os.path.join(cwd, "dotfiles.json")
    if os.path.isfile(json_candidate):
        return json_candidate

    if yaml is not None:
        for name in ("dotfiles.yaml", "dotfiles.yml"):
            candidate = os.path.join(cwd, name)
            if os.path.isfile(candidate):
                return candidate
        hint = "dotfiles.json, dotfiles.yaml, or dotfiles.yml"
    else:
        hint = "dotfiles.json"

    raise DotError(f"no manifest found ({hint} in {cwd}); create one, e.g.: dot link TARGET SOURCE")


def _parse_manifest(manifest_path: str) -> object:
    is_yaml = manifest_path.endswith((".yaml", ".yml"))
    if is_yaml and yaml is None:
        raise DotError(
            f"{manifest_path} is a YAML manifest but PyYAML is not installed. "
            "Install it (pip install PyYAML) or use a JSON manifest."
        )
    try:
        with open(manifest_path, "r") as f:
            obj = yaml.safe_load(f) if is_yaml else json.load(f)
    except OSError as e:
        raise DotError(f"failed to read manifest {manifest_path}: {e}") from e
    except json.JSONDecodeError as e:
        raise DotError(f"failed to parse manifest {manifest_path}: {e}") from e
    except Exception as e:
        if is_yaml and yaml is not None and isinstance(e, yaml.YAMLError):
            raise DotError(f"failed to parse manifest {manifest_path}: {e}") from e
        raise
    return {} if obj is None else obj


def load_manifest(config_arg: str | None, cwd: str) -> Manifest:
    """Resolve and strictly validate the dotfiles manifest.

    An explicit `config_arg` must exist as a file. Otherwise looks for
    `dotfiles.json` in `cwd`, then `dotfiles.yaml`/`dotfiles.yml` (only
    when PyYAML is importable). Every validation violation found is
    collected and raised together as a single bulleted DotError.
    """
    manifest_path = _resolve_manifest_path(config_arg, cwd)
    obj = _parse_manifest(manifest_path)

    if not isinstance(obj, dict):
        raise DotError(
            f"manifest {manifest_path}: top-level must be an object, got {type(obj).__name__}"
        )

    violations: list[str] = []

    for key in sorted(set(obj) - {"dotfiles", "links"}):
        violations.append(f"unknown top-level key: {key!r}")

    dotfiles_raw = obj.get("dotfiles")
    if dotfiles_raw is not None and (not isinstance(dotfiles_raw, str) or not dotfiles_raw):
        violations.append("'dotfiles' must be a non-empty string path")
        dotfiles_raw = None

    raw_links = obj.get("links", {})
    if not isinstance(raw_links, dict):
        violations.append("'links' must be an object mapping targets to sources")
        raw_links = {}

    validated_links: dict[str, str] = {}
    seen_normalized: dict[str, str] = {}
    for target, source in raw_links.items():
        if not isinstance(target, str) or target == "":
            violations.append(f"link target must be a non-empty string, got {target!r}")
            continue
        if not isinstance(source, str) or source == "":
            violations.append(
                f"link value for target {target!r} must be a non-empty string, got {source!r}"
            )
            continue
        try:
            expanded_target = expand_user_vars(target)
        except DotError as e:
            violations.append(str(e))
            continue
        normalized = os.path.normpath(expanded_target)
        if normalized in ("/", ""):
            violations.append(
                f"target {target!r} normalizes to {normalized!r}, which is not allowed"
            )
            continue
        if normalized in seen_normalized:
            violations.append(
                f"duplicate target after expansion: {target!r} and "
                f"{seen_normalized[normalized]!r} both resolve to {normalized!r}"
            )
            continue
        seen_normalized[normalized] = target
        validated_links[target] = source

    base_dir = None
    if dotfiles_raw is not None:
        try:
            base_dir = os.path.normpath(expand_user_vars(dotfiles_raw))
        except DotError as e:
            violations.append(str(e))

    if violations:
        bulleted = "\n".join(f"  - {v}" for v in violations)
        raise DotError(f"invalid manifest {manifest_path}:\n{bulleted}")

    if base_dir is None:
        base_dir = os.path.dirname(os.path.abspath(manifest_path))

    return Manifest(base_dir=base_dir, links=validated_links, path=manifest_path)


_GLOB_CHARS_RE = re.compile(r"[*?\[]")


def resolve_pairs(
    manifest: Manifest, for_unlink: bool = False
) -> tuple[list[tuple[str, str]], list[Action]]:
    """Resolve manifest links into absolute (target, source) pairs.

    Relative sources join `manifest.base_dir`; absolute sources pass through.
    Never calls realpath, so symlinked sources are preserved as-is. A source
    containing a glob character (`*?[`) expands via `pathlib.Path.glob`
    (hidden files included); each match links into the target treated as a
    directory. Glob expansion is final-path-segment only: only the last
    `os.sep`-delimited component of `source` may contain glob characters,
    everything before it is used as a literal directory. Problems (empty
    glob, missing plain source) are collected as Actions and do not abort
    the run. Output is sorted by target.

    `for_unlink=True` supports `dot unlink` running after the source repo
    is gone: a missing plain source is kept as a pair instead of reported as
    MISSING_SOURCE (nothing to point at any more, but the target may still
    need removing), and a glob that matches nothing falls back to scanning
    the target directory on disk for symlinks pointing under
    `manifest.base_dir`, emitting each as a (target, readlink(target)) pair.
    """
    pairs: list[tuple[str, str]] = []
    problems: list[Action] = []

    for raw_target, raw_source in manifest.links.items():
        target = os.path.normpath(expand_user_vars(raw_target))
        assert os.path.isabs(target), f"target not absolute after expansion: {target!r}"

        expanded_source = expand_user_vars(raw_source)
        source = (
            expanded_source
            if os.path.isabs(expanded_source)
            else os.path.join(manifest.base_dir, expanded_source)
        )

        if _GLOB_CHARS_RE.search(source):
            base, _, rel_pattern = source.rpartition(os.sep)
            matches = sorted(pathlib.Path(base).glob(rel_pattern))
            if matches:
                for match in matches:
                    pairs.append((os.path.join(target, match.name), str(match)))
            elif for_unlink:
                pairs.extend(_recover_glob_targets_from_disk(target, manifest.base_dir))
            else:
                problems.append(Action(Kind.MISSING_SOURCE, target, source, "glob matched nothing"))
        elif for_unlink or os.path.lexists(source):
            pairs.append((target, source))
        else:
            problems.append(Action(Kind.MISSING_SOURCE, target, source))

    pairs.sort(key=lambda pair: pair[0])
    return pairs, problems


def _recover_glob_targets_from_disk(target: str, base_dir: str) -> list[tuple[str, str]]:
    """Reconstruct (target, source) pairs for a glob whose source tree is gone.

    Scans `target` (the directory the glob would have populated) for
    symlinks pointing under `base_dir`, returning each as a pair with its
    literal `readlink` value as the source. Never touches `base_dir` itself.
    """
    if not os.path.isdir(target):
        return []
    prefix = base_dir + os.sep
    recovered: list[tuple[str, str]] = []
    for entry in sorted(os.listdir(target)):
        full = os.path.join(target, entry)
        if os.path.islink(full):
            dest = os.readlink(full)
            if dest.startswith(prefix):
                recovered.append((full, dest))
    return recovered


def plan_link(pairs: list[tuple[str, str]], problems: list[Action]) -> list[Action]:
    """Compute the forward plan for `dot link`: pure inspection, zero mutation.

    For each (target, source) pair: an absent target is CREATE; a symlink
    already pointing at source is OK; a symlink pointing elsewhere is
    REPOINT (detail carries the old destination) if that destination still
    exists, else BROKEN; a real file/dir at target is CONFLICT when source
    exists, else ADOPTABLE (see `dot adopt`). Incoming `problems`
    (MISSING_SOURCE from resolution) pass through unchanged, upgraded to
    ADOPTABLE when a real (non-symlink) file already occupies the target;
    deduped against `pairs` by target. Output is sorted by target. Never
    touches the filesystem beyond lstat/readlink/lexists.
    """
    actions: list[Action] = []
    seen_targets: set[str] = set()

    for target, source in pairs:
        seen_targets.add(target)
        if not os.path.lexists(target):
            actions.append(Action(Kind.CREATE, target, source))
        elif os.path.islink(target):
            old_dest = os.readlink(target)
            if old_dest == source:
                actions.append(Action(Kind.OK, target, source))
            elif os.path.exists(target):
                actions.append(Action(Kind.REPOINT, target, source, f"was -> {old_dest}"))
            else:
                actions.append(Action(Kind.BROKEN, target, source, f"was -> {old_dest}"))
        elif os.path.lexists(source):
            actions.append(Action(Kind.CONFLICT, target, source))
        else:
            actions.append(Action(Kind.ADOPTABLE, target, source, "run `dot adopt` to absorb it"))

    for problem in problems:
        if problem.target in seen_targets:
            continue
        if (
            problem.kind is Kind.MISSING_SOURCE
            and os.path.lexists(problem.target)
            and not os.path.islink(problem.target)
        ):
            actions.append(
                Action(
                    Kind.ADOPTABLE,
                    problem.target,
                    problem.source,
                    "real file already present; run `dot adopt` to absorb it",
                )
            )
        else:
            actions.append(problem)

    actions.sort(key=lambda a: a.target)
    return actions


def plan_unlink(pairs: list[tuple[str, str]], base_dir: str) -> list[Action]:
    """Compute the reverse plan for `dot unlink`: pure inspection, zero mutation.

    Ownership is decided from the target side only — `source` is never
    stat'd, so this works even after the source repo has been deleted. For
    each (target, source) pair: an absent target is OK; a symlink whose
    `readlink` equals `source` is REMOVE; a DANGLING symlink whose literal
    `readlink` equals `source` or starts with `base_dir + os.sep` is also
    REMOVE (the dangling-cleanup fix — covers links left pointing into a
    repo that no longer exists); any other symlink is KEEP_FOREIGN (detail
    names where it points); a regular file or directory is KEEP_FOREIGN.
    Output is sorted by target. Never touches the filesystem beyond
    lstat/readlink/exists on the target.
    """
    actions: list[Action] = []
    prefix = base_dir + os.sep

    for target, source in pairs:
        if not os.path.lexists(target):
            actions.append(Action(Kind.OK, target, source))
        elif os.path.islink(target):
            dest = os.readlink(target)
            dangling = not os.path.exists(target)
            if dest == source or (dangling and dest.startswith(prefix)):
                actions.append(Action(Kind.REMOVE, target, source))
            else:
                actions.append(Action(Kind.KEEP_FOREIGN, target, source, f"points to {dest}"))
        else:
            actions.append(Action(Kind.KEEP_FOREIGN, target, source))

    actions.sort(key=lambda a: a.target)
    return actions


@dataclasses.dataclass
class Result:
    """Outcome tally from `execute`.

    `acted` counts real mutations; `skipped` counts actions correctly left
    alone (OK, KEEP_FOREIGN, and declined confirmations); `problems` counts
    actions that need `--force` or manual attention.
    """

    acted: int = 0
    skipped: int = 0
    problems: int = 0


def confirm(prompt: str) -> bool:
    """Ask the user to confirm a single mutating action.

    Raises DotError if stdin is not a TTY — there is no default to silently
    fall back to. Reads one line and returns True only for a literal
    `y`/`yes` (case-insensitive); anything else, including empty input, is
    a decline. KeyboardInterrupt propagates to the caller (main() maps it
    to exit code 130).
    """
    if not sys.stdin.isatty():
        raise DotError("refusing to prompt without a terminal; pass --yes")
    answer = input(f"{prompt} [y/N] ")
    return answer.strip().lower() in ("y", "yes")


def _describe(action: Action) -> str:
    if action.kind is Kind.CREATE:
        return f"create {action.target} -> {action.source}"
    if action.kind in (Kind.REPOINT, Kind.BROKEN):
        return f"repoint {action.target} -> {action.source}"
    if action.kind is Kind.CONFLICT:
        return f"replace {action.target} -> {action.source} (backing up old to .dot.bak)"
    return f"remove {action.target}"


def _mutate(action: Action) -> None:
    """Perform the single filesystem mutation for an actionable Action.

    Callers guarantee `action.kind` is one of CREATE/REPOINT/BROKEN/CONFLICT/
    REMOVE, and that `action.source` is not None for every kind but REMOVE
    (the planners never produce those kinds without a source).
    """
    target = action.target
    if action.kind is Kind.REMOVE:
        os.unlink(target)
        return

    assert action.source is not None, f"{action.kind} action missing a source"
    source = action.source

    if action.kind is Kind.CREATE:
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)
        os.symlink(source, target)
    elif action.kind in (Kind.REPOINT, Kind.BROKEN):
        # Atomic repoint: build the new link under a unique temp name in the
        # same directory, then rename over the target. A predictable temp
        # name (the old 1.x `<target>.dot-relink-tmp` scheme) risked
        # clobbering an unrelated file of that name; this can't collide.
        tmp = target + f".dot-{os.getpid()}-{secrets.token_hex(4)}"
        try:
            os.symlink(source, tmp)
            os.rename(tmp, target)
        except OSError:
            if os.path.lexists(tmp):
                os.unlink(tmp)
            raise
    else:  # Kind.CONFLICT
        shutil.move(target, f"{target}.dot.bak")
        os.symlink(source, target)


def execute(actions: list[Action], *, force: bool, dry_run: bool, assume_yes: bool) -> Result:
    """Execute a plan (link or unlink direction) against the filesystem.

    Collect-and-continue: every action is attempted independently and a
    single OSError never aborts the run (caught, reported via `err`, and
    counted as a problem — never a traceback). Per-kind behavior:

    - OK: nothing to do, counted as skipped.
    - KEEP_FOREIGN: correctly refusing to touch a foreign link, warned and
      counted as skipped, not a problem (see the exit-code design note on
      `plan_unlink`/Task 12's README table).
    - MISSING_SOURCE / ADOPTABLE: warned and counted as a problem; never
      acted on here (adoption is `dot adopt`'s job).
    - CREATE: parent directories are created, then the symlink.
    - REPOINT / BROKEN: only with `force`, else warned as a problem.
    - CONFLICT: only with `force`, else warned as a problem. The existing
      target is backed up to `target + ".dot.bak"` and then replaced with
      the symlink. If that backup path already exists, nothing is touched
      and it is warned as a problem (never silently overwritten).
    - REMOVE: `os.unlink`.

    When `dry_run` is True, nothing above is ever mutated: each would-be
    mutation is rendered as a preview line (`DRY-RUN ...`) via `emit`
    instead, and does not count toward `acted`. Otherwise, unless
    `assume_yes`, each mutating action is confirmed via `confirm` first; a
    decline counts as skipped, not a problem.
    """
    result = Result()

    for action in actions:
        kind, target = action.kind, action.target

        if kind is Kind.OK:
            result.skipped += 1
            continue
        if kind is Kind.KEEP_FOREIGN:
            warn(f"{target}: keeping foreign link ({action.detail})")
            result.skipped += 1
            continue
        if kind in (Kind.MISSING_SOURCE, Kind.ADOPTABLE):
            warn(f"{target}: {action.detail or kind.value}")
            result.problems += 1
            continue
        if kind in (Kind.REPOINT, Kind.BROKEN) and not force:
            warn(f"{target}: {action.detail} (use --force to repoint)")
            result.problems += 1
            continue
        if kind is Kind.CONFLICT and not force:
            warn(f"{target}: conflicts with an existing file (use --force to back up)")
            result.problems += 1
            continue
        if kind is Kind.CONFLICT and os.path.lexists(f"{target}.dot.bak"):
            warn(f"{target}: backup {target}.dot.bak already exists, not touching")
            result.problems += 1
            continue

        description = _describe(action)
        if dry_run:
            emit(f"DRY-RUN {description}")
            continue
        if not assume_yes and not confirm(f"{description}?"):
            result.skipped += 1
            continue

        try:
            _mutate(action)
        except OSError as exc:
            err(f"{target}: {exc.strerror or exc}")
            result.problems += 1
            continue

        good(description)
        result.acted += 1

    return result


def render(actions: list[Action], *, dry_run: bool = False) -> None:
    """Print one line per action, in plan order.

    Format: `f"{action.kind.value:>15}  {action.target}"`, with ` -> {source}`
    appended for CREATE/REPOINT/REMOVE and ` ({detail})` appended whenever
    `detail` is set. Each line gets a `DRY-RUN ` prefix when `dry_run` is
    True. Pure output — never touches the filesystem.
    """
    for action in actions:
        line = f"{action.kind.value:>15}  {action.target}"
        if action.kind in (Kind.CREATE, Kind.REPOINT, Kind.REMOVE):
            line += f" -> {action.source}"
        if action.detail:
            line += f" ({action.detail})"
        if dry_run:
            line = f"DRY-RUN {line}"
        emit(line)


def summarize(result: Result) -> None:
    """Print the one-line outcome tally for a `Result`."""
    emit(f"{result.acted} changed, {result.skipped} ok, {result.problems} problem(s)")


def cmd_status(manifest: Manifest) -> int:
    """Show link-direction drift without changing anything on disk.

    Plans exactly as `dot link` would (`resolve_pairs` + `plan_link`),
    renders every action, and returns `EXIT_OK` only if every action is
    already `Kind.OK`; otherwise `EXIT_PROBLEMS`. Never calls `execute`,
    so it can never mutate the filesystem.
    """
    pairs, problems = resolve_pairs(manifest)
    actions = plan_link(pairs, problems)
    render(actions)
    return EXIT_OK if all(action.kind is Kind.OK for action in actions) else EXIT_PROBLEMS


def _fsync_path(path: str) -> None:
    """fsync a single file or directory entry."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_tree(path: str) -> None:
    """fsync `path` (recursively, if a directory) and its parent directory.

    Called after a cross-device copy and before the original is deleted, so
    the copy is durable on disk first.
    """
    if os.path.isdir(path):
        for root, _dirs, files in os.walk(path):
            for name in files:
                _fsync_path(os.path.join(root, name))
            _fsync_path(root)
    else:
        _fsync_path(path)
    parent = os.path.dirname(path)
    if parent:
        _fsync_path(parent)


def _verify_identical(original: str, copy: str) -> None:
    """Raise DotError if `copy` isn't a byte-for-byte match of `original`.

    Called after a cross-device copy and before the original is deleted, so
    a partial or corrupt copy is caught while the original is still intact.
    """
    if os.path.isdir(original):
        for root, _dirs, files in os.walk(original):
            rel_root = os.path.relpath(root, original)
            for name in files:
                orig_file = os.path.join(root, name)
                copy_file = os.path.join(copy, rel_root, name)
                if not filecmp.cmp(orig_file, copy_file, shallow=False):
                    raise DotError(f"adopt: copy verification failed for {orig_file}")
    elif not filecmp.cmp(original, copy, shallow=False):
        raise DotError(f"adopt: copy verification failed for {copy}")


def _adopt_move(target: str, source: str) -> None:
    """Move `target` to `source`, so the file exists somewhere at every instant.

    Tries a same-filesystem `os.rename` first — atomic, no window at all.
    On EXDEV (cross-device), falls back to a full copy (`shutil.copy2` for a
    file, `shutil.copytree` for a directory), fsyncs the copy, verifies it
    byte-for-byte against the original, and only then deletes the original —
    so a crash mid-copy leaves the untouched original plus a partial copy,
    never neither.
    """
    parent = os.path.dirname(source)
    if parent:
        os.makedirs(parent, exist_ok=True)
    try:
        os.rename(target, source)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise

    is_dir = os.path.isdir(target)
    if is_dir:
        shutil.copytree(target, source, symlinks=True)
    else:
        shutil.copy2(target, source)

    _fsync_tree(source)
    _verify_identical(target, source)

    if is_dir:
        shutil.rmtree(target)
    else:
        os.unlink(target)


def cmd_adopt(manifest: Manifest, target: str, *, dry_run: bool, assume_yes: bool) -> int:
    """Absorb a real, existing file/dir at `target` into the manifest's source tree.

    `target` is expanded and normalized exactly as `resolve_pairs` normalizes
    manifest targets, then looked up among the manifest's resolved
    (target, source) pairs — including entries whose source doesn't exist
    yet, which is the whole point of adopt. An unrecognized target raises
    DotError naming the closest manifest targets by name (so a typo doesn't
    just get "not found" with no leads).

    The resolved source must not itself be a glob pattern (`*`, `?`, `[`):
    a glob source describes a whole tree of destinations, not one, so
    there's no single place to move `target` into — raises DotError rather
    than moving the real file/dir to a nonsense literal path containing an
    unexpanded glob character.

    `target` must exist and must not be a symlink (a symlink means something
    already manages it — dot or otherwise — so there's nothing to adopt);
    the manifest source must not already exist (adopt never overwrites the
    repo's copy). The real move (`_adopt_move`) never leaves the file
    existing nowhere. Finally the target is replaced with a symlink to its
    new home, via `execute`, so dry-run/confirm/TTY-guard behavior matches
    `dot link` exactly.

    Any `OSError` from the move phase (e.g. an unwritable repo directory) is
    caught and re-raised as a `DotError` naming the failing source — never a
    raw traceback — so `main()` reports it as a clean, one-line, exit-2 error.

    `--dry-run` previews the move and the link and returns without touching
    the filesystem. Otherwise, unless `assume_yes`, a single `confirm` covers
    the whole adopt (move + link) before anything is mutated.
    """
    normalized_target = os.path.normpath(expand_user_vars(target))
    pairs, problems = resolve_pairs(manifest)
    known: dict[str, str] = dict(pairs)
    for problem in problems:
        if problem.source is not None:
            known.setdefault(problem.target, problem.source)

    if normalized_target not in known:
        near = difflib.get_close_matches(normalized_target, list(known), n=3)
        hint = f"; closest manifest targets: {', '.join(near)}" if near else ""
        raise DotError(f"{normalized_target} is not a manifest target{hint}")

    source = known[normalized_target]

    if _GLOB_CHARS_RE.search(source):
        raise DotError(
            f"{normalized_target}: source {source!r} is a glob pattern, not a single "
            "destination; adopt can't tell where inside it the file belongs"
        )

    if not os.path.lexists(normalized_target):
        raise DotError(f"{normalized_target}: no such file or directory, nothing to adopt")
    if os.path.islink(normalized_target):
        dest = os.readlink(normalized_target)
        raise DotError(f"{normalized_target}: already a symlink -> {dest}, nothing to adopt")
    if os.path.lexists(source):
        raise DotError(
            f"{normalized_target}: source {source} already exists; refusing to overwrite it"
        )

    link_action = Action(Kind.CREATE, normalized_target, source)
    if dry_run:
        emit(f"DRY-RUN move {normalized_target} -> {source}")
        render([link_action], dry_run=True)
        return EXIT_OK

    if not assume_yes and not confirm(f"adopt {normalized_target} into {source}?"):
        warn(f"{normalized_target}: skipped")
        return EXIT_OK

    try:
        _adopt_move(normalized_target, source)
    except OSError as e:
        raise DotError(f"adopt failed: {e.strerror or e}: {source}") from e
    good(f"moved {normalized_target} -> {source}")

    result = execute([link_action], force=False, dry_run=False, assume_yes=True)
    summarize(result)
    return EXIT_OK if result.problems == 0 else EXIT_PROBLEMS


def ensure_supported_platform() -> None:
    """Raise DotError on any non-POSIX platform (i.e. Windows).

    dot relies on `os.symlink`/`os.readlink` semantics that Windows does not
    provide without elevated privileges or developer mode; called first in
    `main()` so the failure is an immediate, clear DotError rather than a
    confusing OSError deep inside a planner.
    """
    if os.name != "posix":
        raise DotError("dot does not support Windows; run under WSL or a POSIX-compatible shell.")


def _looks_like_graphviz(argv: list[str]) -> bool:
    """Best-effort guess that `argv` was meant for Graphviz's `dot`, not us.

    Deliberately minimal — a courtesy, not a feature. Only ever consulted
    from `main()`'s parse-failure branch, after argument parsing has
    already failed, to add a pointer at the real Graphviz binary onto an
    otherwise-confusing usage error. Never consulted on the happy path.
    """
    return any(a.startswith(("-T", "-K")) for a in argv) or any(
        a.endswith((".gv", ".dot")) for a in argv
    )


def _graphviz_dot_hint() -> str:
    """Best-effort path to the real Graphviz `dot`, skipping our own script.

    Walks PATH directory by directory (scoping `shutil.which` to each entry
    in turn) so that when this script is itself installed as `dot` and
    happens to sit earlier on PATH than Graphviz's `dot`, the hint still
    names the one the user almost certainly meant.
    """
    self_path = os.path.abspath(sys.argv[0])
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        found = shutil.which("dot", path=directory)
        if found and os.path.abspath(found) != self_path:
            return found
    return "dot"


_EPILOG = """\
examples:
  dot status                     show drift without changing anything
  dot link --dry-run             preview the manifest-driven plan
  dot link                       apply the manifest (dotfiles.json)
  dot link ~/.bashrc ./bashrc    ad-hoc: link one pair, no manifest involved
  dot unlink --dry-run           preview manifest-driven removal
  dot adopt ~/.bashrc            move an existing file into the repo, then link it
"""


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dot",
        description="dot — a zero-dependency dotfiles symlink manager.",
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"dot {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    link = subparsers.add_parser(
        "link",
        help="create or repair symlinks",
        description="Create or repair symlinks from the manifest, or a single ad-hoc "
        "TARGET SOURCE pair.",
    )
    link.add_argument("pos", nargs="*", metavar="TARGET SOURCE", help="ad-hoc single pair")
    link.add_argument("--dry-run", "-n", action="store_true", help="preview, mutate nothing")
    link.add_argument("--force", action="store_true", help="repoint/replace conflicting paths")
    link.add_argument("--yes", "-y", action="store_true", help="assume yes, never prompt")
    link.add_argument("--config", "-c", metavar="PATH", help="manifest path")
    link.add_argument("--verbose", "-v", action="store_true", help="also show up-to-date rows")

    unlink = subparsers.add_parser(
        "unlink",
        help="remove symlinks dot created",
        description="Remove symlinks the manifest owns, or a single ad-hoc TARGET.",
    )
    unlink.add_argument("pos", nargs="*", metavar="TARGET", help="ad-hoc single target")
    unlink.add_argument("--dry-run", "-n", action="store_true", help="preview, mutate nothing")
    unlink.add_argument("--yes", "-y", action="store_true", help="assume yes, never prompt")
    unlink.add_argument("--config", "-c", metavar="PATH", help="manifest path")
    unlink.add_argument("--verbose", "-v", action="store_true", help="also show up-to-date rows")

    status = subparsers.add_parser(
        "status",
        help="show link drift; changes nothing",
        description="Show link drift without changing anything on disk.",
    )
    status.add_argument("--config", "-c", metavar="PATH", help="manifest path")
    status.add_argument("--verbose", "-v", action="store_true", help="no-op; status shows all")

    adopt = subparsers.add_parser(
        "adopt",
        help="absorb an existing file into the manifest",
        description="Move an existing file/dir into the manifest's source tree, then link it back.",
    )
    adopt.add_argument("target")
    adopt.add_argument("--dry-run", "-n", action="store_true", help="preview, mutate nothing")
    adopt.add_argument("--yes", "-y", action="store_true", help="assume yes, never prompt")
    adopt.add_argument("--config", "-c", metavar="PATH", help="manifest path")

    return parser


def _dry_run_tally(actions: list[Action], *, force: bool) -> Result:
    """Classify a dry-run plan into a Result without printing or mutating.

    `--dry-run` is a pure rendering: the preview line for every action
    comes from `render` alone, so this never calls `execute` (which would
    print its own, differently-formatted preview line and double up the
    output). Mirrors `execute`'s own accounting for the non-actionable
    branches — OK/KEEP_FOREIGN are skipped; MISSING_SOURCE/ADOPTABLE and any
    REPOINT/BROKEN/CONFLICT that needs `--force` (or whose `.dot.bak`
    already exists) are problems — so the summary line stays accurate.
    Actionable kinds that would mutate are previewed by `render` alone and
    left untallied here, matching `execute`'s own dry-run behavior where
    `acted` never increments without a real mutation.
    """
    result = Result()
    for action in actions:
        kind, target = action.kind, action.target
        if kind in (Kind.OK, Kind.KEEP_FOREIGN):
            result.skipped += 1
        elif (
            kind in (Kind.MISSING_SOURCE, Kind.ADOPTABLE)
            or (kind in (Kind.REPOINT, Kind.BROKEN) and not force)
            or (kind is Kind.CONFLICT and not force)
            or (kind is Kind.CONFLICT and os.path.lexists(f"{target}.dot.bak"))
        ):
            result.problems += 1
    return result


def _render_and_execute(
    actions: list[Action], *, dry_run: bool, force: bool, assume_yes: bool, verbose: bool
) -> int:
    visible = actions if verbose else [a for a in actions if a.kind is not Kind.OK]
    render(visible, dry_run=dry_run)
    if dry_run:
        result = _dry_run_tally(actions, force=force)
    else:
        result = execute(actions, force=force, dry_run=False, assume_yes=assume_yes)
    summarize(result)
    return EXIT_PROBLEMS if result.problems else EXIT_OK


def _adhoc_unlink_action(target: str) -> Action:
    """Build the single Action for `dot unlink TARGET` (no manifest).

    Ownership isn't checked against any recorded source — the user named
    TARGET explicitly, so any symlink there is REMOVE; a non-symlink is
    KEEP_FOREIGN; nothing there is OK.
    """
    if not os.path.lexists(target):
        return Action(Kind.OK, target, None)
    if os.path.islink(target):
        return Action(Kind.REMOVE, target, os.readlink(target))
    return Action(Kind.KEEP_FOREIGN, target, None, "not a symlink")


def _run_link(args: argparse.Namespace) -> int:
    if len(args.pos) not in (0, 2):
        raise DotError("dot link takes zero or two positional arguments: TARGET SOURCE")
    if args.pos:
        target_arg, source_arg = args.pos
        target = os.path.abspath(expand_user_vars(target_arg))
        source = os.path.abspath(expand_user_vars(source_arg))
        # Ad-hoc mode is a single literal pair (no glob), so the only check
        # `resolve_pairs` would otherwise perform is `lexists(source)`;
        # mirror it here so a missing source is a MISSING_SOURCE problem
        # (exit 1, nothing created) instead of reaching plan_link's CREATE
        # branch, which never checks source existence on its own.
        if os.path.lexists(source):
            actions = plan_link([(target, source)], [])
        else:
            actions = plan_link([], [Action(Kind.MISSING_SOURCE, target, source)])
    else:
        manifest = load_manifest(args.config, os.getcwd())
        pairs, problems = resolve_pairs(manifest)
        actions = plan_link(pairs, problems)
    return _render_and_execute(
        actions, dry_run=args.dry_run, force=args.force, assume_yes=args.yes, verbose=args.verbose
    )


def _run_unlink(args: argparse.Namespace) -> int:
    if len(args.pos) not in (0, 1):
        raise DotError("dot unlink takes zero or one positional argument: TARGET")
    if args.pos:
        target = os.path.abspath(expand_user_vars(args.pos[0]))
        actions = [_adhoc_unlink_action(target)]
    else:
        manifest = load_manifest(args.config, os.getcwd())
        pairs, _problems = resolve_pairs(manifest, for_unlink=True)
        actions = plan_unlink(pairs, manifest.base_dir)
    return _render_and_execute(
        actions, dry_run=args.dry_run, force=False, assume_yes=args.yes, verbose=args.verbose
    )


def _run_status(args: argparse.Namespace) -> int:
    manifest = load_manifest(args.config, os.getcwd())
    return cmd_status(manifest)


def _run_adopt(args: argparse.Namespace) -> int:
    manifest = load_manifest(args.config, os.getcwd())
    # Parity with _run_link/_run_unlink's ad-hoc positional args: abspath the
    # CLI-supplied target against cwd so a relative argument (e.g. `dot adopt
    # .bashrc` run from $HOME) can match the manifest's absolute target key,
    # instead of failing with a confusing "not a manifest target".
    target = os.path.abspath(expand_user_vars(args.target))
    return cmd_adopt(manifest, target, dry_run=args.dry_run, assume_yes=args.yes)


def main(argv: list[str] | None = None) -> int:
    """Parse `argv` (or `sys.argv[1:]`) and dispatch to a subcommand.

    `ensure_supported_platform` runs before anything else. Argument-parsing
    failures are argparse's own `SystemExit` (2 for usage errors, 0 for
    `--help`/`--version`); intercepted only long enough to add a Graphviz
    courtesy hint when `_looks_like_graphviz(argv)`, then re-raised
    unchanged. `DotError` maps to `EXIT_USAGE`; `KeyboardInterrupt` to 130.
    """
    argv = sys.argv[1:] if argv is None else argv
    try:
        ensure_supported_platform()
        parser = _build_parser()
        try:
            args = parser.parse_args(argv)
        except SystemExit:
            if _looks_like_graphviz(argv):
                err(
                    "note: this looks like a Graphviz invocation, not dot(1) "
                    f"the dotfiles manager; for Graphviz, try: {_graphviz_dot_hint()}"
                )
            raise

        if args.command == "link":
            return _run_link(args)
        if args.command == "unlink":
            return _run_unlink(args)
        if args.command == "status":
            return _run_status(args)
        return _run_adopt(args)
    except DotError as e:
        err(str(e))
        return EXIT_USAGE
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
