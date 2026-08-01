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
import collections
import dataclasses
import enum
import errno
import functools
import glob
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
    yaml = None  # type: ignore[assignment]

DEFAULT_CONFIG = "dotfiles.json"
DEBUG = False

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

    raise DotError(
        f"no manifest found ({hint} in {cwd}); "
        "create one, e.g.: dot link TARGET SOURCE"
    )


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
            f"manifest {manifest_path}: top-level must be an object, "
            f"got {type(obj).__name__}"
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
                f"link value for target {target!r} must be a non-empty string, "
                f"got {source!r}"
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
            base_dir = expand_user_vars(dotfiles_raw)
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
    directory. Problems (empty glob, missing plain source) are collected as
    Actions and do not abort the run. Output is sorted by target.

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
                problems.append(
                    Action(Kind.MISSING_SOURCE, target, source, "glob matched nothing")
                )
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
            actions.append(
                Action(Kind.ADOPTABLE, target, source, "run `dot adopt` to absorb it")
            )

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


def confirm2(prompt: str) -> bool:
    """Ask the user to confirm a single mutating action (2.0 primitive).

    Distinct from the legacy `confirm(prompt, default=False)` above (still
    used by 1.x `cmd_link`/`cmd_unlink`): the two signatures and behaviors
    are incompatible, so this one is not named `confirm` to avoid shadowing
    it — see TestConfirm (legacy) vs. TestConfirm2 (this one) in the test
    suite. Raises DotError if stdin is not a TTY. Reads one line and returns
    True only for a literal `y`/`yes` (case-insensitive); anything else,
    including empty input, is a decline. KeyboardInterrupt propagates to the
    caller (main() maps it to exit code 130).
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
    `assume_yes`, each mutating action is confirmed via `confirm2` first; a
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
        if not assume_yes and not confirm2(f"{description}?"):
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


def ensure_supported_platform() -> None:
    """Raise DotError on any non-POSIX platform (i.e. Windows).

    dot relies on `os.symlink`/`os.readlink` semantics that Windows does not
    provide without elevated privileges or developer mode; called first in
    `main()` so the failure is an immediate, clear DotError rather than a
    confusing OSError deep inside a planner.
    """
    if os.name != "posix":
        raise DotError(
            "dot does not support Windows; run under WSL or a POSIX-compatible shell."
        )


# Legacy shims — the 1.1.0 machinery still calls these; all of it
# (and these shims) is removed in one stroke by the CLI rewrite task.
VERSION = __version__
print_info = emit
print_success = good
print_warning = warn


# ANSI color codes
class Colors:
    RED = "\033[91m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    BLUE = "\033[94m"
    BOLD = "\033[1m"
    RESET = "\033[0m"


def _use_color():
    """Check if we should use color output."""
    return sys.stdout.isatty() and os.getenv("NO_COLOR") is None


def print_error(msg, abort=True):
    """Print error message to stderr and optionally exit."""
    if _use_color():
        print(
            "{}{}{}{}".format(Colors.RED, Colors.BOLD, msg, Colors.RESET),
            file=sys.stderr,
        )
    else:
        print("ERROR: {}".format(msg), file=sys.stderr)
    if abort:
        sys.exit(1)




def confirm(prompt, default=False):
    """Ask user for yes/no confirmation."""
    prompt_str = "{} [Y/n] ".format(prompt) if default else "{} [y/N] ".format(prompt)
    valid_yes = {"y", "yes", ""} if default else {"y", "yes"}

    while True:
        try:
            choice = input(prompt_str).lower()
            if choice in valid_yes:
                return True
            elif choice in ({"n", "no", ""} if not default else {"n", "no"}):
                return False
            else:
                print("Please respond with 'yes' or 'no'")
        except (EOFError, KeyboardInterrupt):
            print()
            return False


# Legacy compatibility
_errcho = print_error


def _normalize_path(path, globbing=False, resolve=True):
    funcs = [
        os.path.expandvars,
        os.path.expanduser,
        os.path.realpath if resolve else os.path.abspath,
    ]
    if globbing:
        funcs.append(glob.glob)
    return functools.reduce(lambda x, y: y(x), funcs, path)


def _filetype(path):
    path = _normalize_path(path, resolve=False)
    return filter(
        None,
        [
            os.path.islink(path) and "link",
            os.path.isdir(path) and "dir",
            os.path.isfile(path) and "file",
            os.path.ismount(path) and "mount",
        ],
    )


def load_config(config_path):
    """Load config from a JSON or YAML file.

    YAML configs require PyYAML; JSON configs always work.
    """
    load_errors = (
        (IOError, ValueError) if yaml is None else (IOError, ValueError, yaml.YAMLError)
    )
    try:
        with open(config_path, "r") as f:
            if config_path.endswith((".yaml", ".yml")):
                if yaml is None:
                    print_error(
                        "{} is a YAML config but PyYAML is not installed. "
                        "Install it (pip install PyYAML) or use a JSON config.".format(
                            config_path
                        )
                    )
                    return {}
                return yaml.safe_load(f) or {}
            return json.load(f)
    except load_errors as e:
        print_error("Failed to load config file {}: {}".format(config_path, e))
        return {}


def _config_base_dir(config, config_path):
    """Directory that relative link sources resolve against.

    Precedence: the manifest's `dotfiles` key, then the config file's
    directory, then the process cwd (no config file at all).
    """
    base = config.get("dotfiles")
    if base:
        return _normalize_path(base, globbing=False)
    if config_path and os.path.isfile(config_path):
        return os.path.dirname(_normalize_path(config_path, globbing=False))
    return os.getcwd()


# what happens if --source uses a glob?


def cmd_link(args, config):
    """Create symlinks."""
    use_config = not args.skip_config
    do_confirm = not args.no_confirm
    yes = args.yes
    source = args.source
    target = args.target
    force_relink = args.force_relink

    links = (config.get("links", {}) or {}) if use_config else {}
    if target or source:
        links[target] = source
    links = _resolve_all_links(links, config, args.base_dir)
    if DEBUG:
        print_info("Symlinks to create:")
        print_info(json.dumps(links, indent=2, sort_keys=True))

    for _target, _source in links.items():
        assert os.path.exists(_source)
        target_parent_dir = os.path.dirname(_target)
        # os.symlink will not create intermediate dirs
        if not os.path.isdir(target_parent_dir):
            if do_confirm and not yes:
                if not confirm(
                    "\n\nCreate target parent dir(s) [ {} ] for symlink [ {} ] ?".format(
                        target_parent_dir, _target
                    )
                ):
                    continue
            _mkdir_p(target_parent_dir)
        # create symlinks
        msg = "{} --> {}".format(_target, _source)
        if do_confirm and not yes:
            if not confirm("Create symlink {} ?".format(msg)):
                continue
        try:
            os.symlink(_source, _target)
        except OSError as err:
            # target already exists (probably a symlink)
            if err.errno != errno.EEXIST:
                raise
            target_types = _filetype(_target)
            if "link" not in target_types:
                # Raise the OSError if target is not a symlink
                # In this case, I'm not sure what the user expects
                # Maybe --force could overwrite?
                _errcho(
                    "Target [ {} ] already exists and is not a symlink.".format(_target)
                )
            if _source == _normalize_path(_target, globbing=False, resolve=True):
                if DEBUG:
                    print_info(
                        "Skipping [ {} ]. Symlink exists and points "
                        "to matching source [ {} ]. Skipping.".format(_target, _source)
                    )
                continue
            else:
                old_source = _normalize_path(_target, globbing=False, resolve=True)
                if force_relink:
                    print_warning(
                        "Repointing {}: was -> {}, now -> {}".format(
                            _target, old_source, _source
                        )
                    )
                    # Repoint atomically: build the new link under a temp
                    # name and rename over the target, so an interrupt never
                    # leaves the target missing.
                    _tmp_link = "{}.dot-relink-tmp".format(_target)
                    if os.path.lexists(_tmp_link):
                        os.unlink(_tmp_link)
                    os.symlink(_source, _tmp_link)
                    os.rename(_tmp_link, _target)
                    print_success(
                        "Repointed symlink: {} --> {}".format(_target, _source)
                    )
                else:
                    print_warning(
                        "Symlink {} exists but points to {}, not {}. "
                        "Skipping (use --force-relink to repoint).".format(
                            _target, old_source, _source
                        )
                    )
                continue
        else:
            print_success("Created symlink: {} --> {}".format(_target, _source))


def cmd_unlink(args, config):
    """Remove symlinks."""
    use_config = not args.skip_config
    do_confirm = not args.no_confirm
    yes = args.yes
    target = args.target

    links = (config.get("links", {}) or {}) if use_config else {}
    if target:
        source = _normalize_path(target, globbing=False)
        target = _normalize_path(target, resolve=False, globbing=False)
        links[target] = source
    links = _resolve_all_links(links, config, args.base_dir)
    links = sorted([_l for _l in links.keys() if os.path.exists(_l)], reverse=True)
    if DEBUG:
        print_info("Links found to remove:")
        print_info(json.dumps(links, indent=2, sort_keys=True))
    for _target in links:
        # remove symlinks
        if not os.path.islink(_target):
            print_warning("[ {} ] is not a symlink, skipping".format(_target))
            continue
        msg = "{} (points to {} )".format(_target, _normalize_path(_target))
        if do_confirm and not yes:
            if not confirm("Remove {} ?".format(msg)):
                continue
        print_success("Removing symlink: {}".format(_target))
        os.unlink(_target)


def _resolve_all_links(links, config, base_dir):
    links_expanded = {}
    for target, source in links.items():
        if target and not source:
            _errcho("You specified a target {} but no source".format(target))
        if source:
            source = _resolve_source(source, base_dir)
        if target:
            target = _normalize_path(target, globbing=False, resolve=False).rstrip(
                os.path.sep
            )
        else:
            target = _normalize_path(
                config["home"], globbing=False, resolve=False
            ).rstrip(os.path.sep)
            # special case:
            # we want to write _into_ the home dir, not overwrite it
            source = source if isinstance(source, list) else [source]
        # now we have a single target which might be a dir
        # and one or more sources, which might be a combination of
        # both files and directories
        # all are normalized and absolute
        if isinstance(source, list):
            # write sources into target dir
            # isdir() will resolve a symlink dir; a target that doesn't
            # exist yet is fine here (cmd_link creates it), only a target
            # that exists as a non-directory (e.g. a plain file or dangling symlink) is an error
            if os.path.lexists(target) and not os.path.isdir(target):
                # consider moving this check to the link() or unlink() funcs
                _errcho(
                    "target ( {} ) already exists and is not a directory. "
                    "Cannot write multiple symlinks from the following "
                    "sources into this target: {}".format(target, source)
                )
            for _s in source:
                _, tail = os.path.split(_s)
                # is this right?
                links_expanded[os.path.join(target, tail)] = _s
        else:
            links_expanded[target] = source
    # sort these so that symlinks closer to / get created first
    # e.g. /this -> /source/this
    #      /this/1 -> /source/numbers/1
    #  so that the '1' file ends up in the symlinked dir
    return collections.OrderedDict(sorted(links_expanded.items()))


def _resolve_source(source, base_dir=None):
    expanded = os.path.expandvars(os.path.expanduser(source))
    if base_dir and not os.path.isabs(expanded):
        source = os.path.join(base_dir, expanded)
    abs_sources = _normalize_path(source, globbing=True)
    # at this point we have 1 or more sources
    # source may be a single dir, a single file, or a bunch of files like ones/in/here/*
    if not abs_sources:
        _errcho("Bad symlink source (nothing matched/found): {}".format(source))
    if len(abs_sources) == 1:
        # No globbing occurred, we want to write the source/target explicitly
        # Return a string instead of a list in this case, to indicate this
        if abs_sources[0] == _normalize_path(source, globbing=False):
            return abs_sources[0]
    # otherwise, globbing matches occurred, dump into target dir
    return list(abs_sources)


def _mkdir_p(path):
    try:
        os.makedirs(path)
    except OSError as exc:
        if exc.errno == errno.EEXIST and os.path.isdir(path):
            pass
        else:
            raise


def main():
    """Main entry point for dot CLI."""
    parser = argparse.ArgumentParser(prog="dot", description="Dotfiles symlink manager")
    parser.add_argument("--version", action="version", version="dot {}".format(__version__))
    parser.add_argument(
        "--config",
        "-c",
        default=DEFAULT_CONFIG,
        help="dotfiles config file, JSON or YAML (default: {}, "
        "falling back to dotfiles.yaml; YAML requires PyYAML)".format(DEFAULT_CONFIG),
    )
    parser.add_argument(
        "--debug", action="store_true", default=False, help="enable debug output"
    )
    parser.add_argument(
        "--home-dir",
        default=_normalize_path("~/", globbing=False),
        help="home directory (default: ~)",
    )

    subparsers = parser.add_subparsers(dest="command", help="available commands")

    # link command
    link_parser = subparsers.add_parser("link", help="Create symlinks")
    link_parser.add_argument(
        "-s", "--source", help="Symlink source file/dir to link to"
    )
    link_parser.add_argument("-t", "--target", help="Symlink target file/dir")
    link_parser.add_argument(
        "--skip-config",
        action="store_true",
        default=False,
        help="Do not use config file",
    )
    link_parser.add_argument(
        "--no-confirm",
        action="store_true",
        default=False,
        help="Do not ask for confirmation",
    )
    link_parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        default=False,
        help="Answer yes to all prompts",
    )
    link_parser.add_argument(
        "--force-relink",
        action="store_true",
        default=False,
        help="Repoint existing symlinks that point at a different source "
        "(default: warn and skip them)",
    )

    # unlink command
    unlink_parser = subparsers.add_parser("unlink", help="Remove symlinks")
    unlink_parser.add_argument("-t", "--target", help="Symlink target file/dir")
    unlink_parser.add_argument(
        "--skip-config",
        action="store_true",
        default=False,
        help="Do not use config file",
    )
    unlink_parser.add_argument(
        "--no-confirm",
        action="store_true",
        default=False,
        help="Do not ask for confirmation",
    )
    unlink_parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        default=False,
        help="Answer yes to all prompts",
    )

    args = parser.parse_args()

    # Set global DEBUG
    if args.debug:
        global DEBUG
        DEBUG = True

    # Load config if it exists
    config = {}
    config_path = args.config
    if config_path == DEFAULT_CONFIG and not os.path.isfile(config_path):
        # Fall back to a YAML config when the default JSON one is absent
        for candidate in ("dotfiles.yaml", "dotfiles.yml"):
            if os.path.isfile(candidate):
                config_path = candidate
                break
    if os.path.isfile(config_path):
        config = load_config(config_path)

    # Set home directory in config if not already set
    if not config.get("home"):
        config["home"] = args.home_dir

    # Resolve relative link sources against the manifest, not the cwd
    args.base_dir = _config_base_dir(config, config_path)

    if DEBUG:
        print_info("Config:")
        print_info(json.dumps(config, indent=2, sort_keys=True))

    # Dispatch to command
    if args.command == "link":
        cmd_link(args, config)
    elif args.command == "unlink":
        cmd_unlink(args, config)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
