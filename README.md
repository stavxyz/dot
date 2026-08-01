# dot

[![CI](https://github.com/stavxyz/dot/actions/workflows/ci.yml/badge.svg)](https://github.com/stavxyz/dot/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://github.com/stavxyz/dot/blob/main/LICENSE)

Links, done well.

`dot` manages the symlinks for your dotfiles. You write a small JSON (or YAML)
manifest mapping each link target to its source; `dot` computes a plan —
create, repoint, remove, or leave alone — and either shows it to you
(`--dry-run`, `status`) or carries it out. One file, no runtime dependencies,
nothing else in scope.

## Install

```bash
pip install dot
```

```bash
uv tool install dot
```

```bash
pipx install dot
```

Or skip installing anything — `dot.py` is a single file with no dependencies:

```bash
curl -O https://raw.githubusercontent.com/stavxyz/dot/main/dot.py
uv run dot.py --help          # or: python3 dot.py --help
```

Optional YAML manifests (`dotfiles.yaml`/`.yml`) need PyYAML: `pip install
'dot[yaml]'`. JSON manifests always work with no extra install.

### `dot` vs `dotl`

Installing puts both `dot` and `dotl` on your `PATH` — same program, two
names. If you also have [Graphviz](https://graphviz.org/) installed, its
`dot` binary is a different, much older program that renders `.gv`/`.dot`
graph files. A normal `pip install`/`uv tool install`/`pipx install` puts
this `dot` in your Python environment's own bin directory, so it shadows
Graphviz's `dot` *by PATH order* rather than overwriting it — nothing is
deleted, whichever bin directory comes first on `PATH` wins for the bare
name `dot`. The exception is installing both into the same shared prefix
(e.g. `sudo pip install` alongside a Graphviz install in `/usr/local`),
which can overwrite the file. If you use Graphviz, either install this tool
with `pipx`/`uv tool` (isolated bin dir, no prefix collision) or just use
`dotl`, which is guaranteed to never collide. As a courtesy, if you run
`dot` with arguments that look like a Graphviz invocation (`-Tpng`, a
`.gv`/`.dot` file) and they don't parse as a valid `dot` command, the error
message points you at the real Graphviz binary on your `PATH`. That's a
best-effort hint, not a guarantee — when in doubt, use `dotl`.

## 60-second usage

Write a manifest — `dotfiles.json` in the directory you'll run `dot` from:

```json
{
  "links": {
    "~/.bashrc": "bash/bashrc",
    "~/.vimrc": "vim/vimrc",
    "~/.config/nvim": "config/nvim"
  }
}
```

Each entry in `links` is `target: source` — **the link AT the key points TO
the value**. So `"~/.bashrc": "bash/bashrc"` means: create a symlink at
`~/.bashrc` (relative to your home directory) that points at `bash/bashrc`
(relative to the manifest's own directory, unless a `dotfiles` key says
otherwise).

See what would happen, then do it:

```bash
dot status              # read-only: shows drift, changes nothing
dot link --dry-run      # preview the exact plan
dot link --yes          # create/repair the symlinks
```

Take them back down:

```bash
dot unlink --yes
```

Link or unlink a single path without a manifest at all:

```bash
dot link ~/.bashrc ./bashrc
dot unlink ~/.bashrc
```

## Commands

| Command | Does |
| --- | --- |
| `dot link` | Create or repair symlinks from the manifest (or a single ad-hoc `TARGET SOURCE` pair) |
| `dot unlink` | Remove symlinks the manifest owns (or a single ad-hoc `TARGET`) |
| `dot status` | Read-only drift report — never mutates anything |
| `dot adopt TARGET` | Move a real, existing file/dir at `TARGET` into the manifest's source tree, then link it |

Common flags across the mutating commands:

| Flag | Meaning |
| --- | --- |
| `--dry-run`, `-n` | Print the exact plan; guaranteed not to mutate anything |
| `--yes`, `-y` | Assume yes; never prompt |
| `--config PATH`, `-c PATH` | Use this manifest file instead of the default search |
| `--verbose`, `-v` | Also print already-up-to-date rows (`link`/`unlink` only) |
| `--force` | (`link` only) repoint a symlink that points elsewhere, or back up and replace a conflicting regular file/dir |

Ad-hoc mode (`dot link TARGET SOURCE`, `dot unlink TARGET`) never reads or
writes the manifest — it's a single explicit pair, useful for one-offs and
scripting.

### Exit codes

| Code | Meaning |
| --- | --- |
| `0` | Success — everything is as it should be |
| `1` | Completed, but something needs attention (conflict, failure, missing source) |
| `2` | Usage or configuration error — nothing was attempted |

One deliberate wrinkle: `unlink` refusing to remove a symlink it doesn't own
(`KEEP_FOREIGN` — the link points somewhere the manifest didn't put it) is
*correct behavior*, not a problem. It exits `0`, same as everything already
being clean.

## Safety contract

`dot` will never…

| | |
| --- | --- |
| …delete or overwrite a regular file or directory (without `--force`, which backs up first and never overwrites a backup) | <!-- contract: never-delete-file --> |
| …lose data during `adopt` — the repo-side destination must not already exist, and the move completes before the link is created | <!-- contract: adopt-never-loses-data --> |
| …follow a symlink and modify what it points through | <!-- contract: never-follow-symlink --> |
| …touch any path not named in the manifest (or given as ad-hoc arguments) | <!-- contract: never-touch-outside-manifest --> |
| …mutate anything under `--dry-run` | <!-- contract: never-mutate-dry-run --> |
| …prompt for confirmation without a TTY on stdin | <!-- contract: never-prompt-without-tty --> |
| …exit `0` when something went wrong | <!-- contract: never-exit-zero-on-problem --> |

Every row above has a matching, named test in `tests/test_dot.py`
(`TestContract`); a test asserts the correspondence itself, so this table
can never silently drift out of sync with what's actually enforced.

## Philosophy

`dot` manages symlinks from a manifest. That's the whole job. It
deliberately does **not**:

- template files
- manage secrets
- support plugins
- execute shell hooks
- wrap git
- sync application preferences
- fold or merge directories

If you need any of those, `dot` isn't trying to be that tool — pair it with
one that is. Links, done well.

## Migrating from 1.x

2.0 is a breaking release — there are no compatibility shims. If you have a
1.x manifest or scripts:

- **Manifest schema:** the top-level `home` key is gone, along with the
  empty-target-links-into-home behavior it enabled. Every target is now an
  explicit path (`~/...` or an absolute path).
- **Subcommands replace flags:** `dot link -s SOURCE -t TARGET` is now
  `dot link TARGET SOURCE` (positional, ad-hoc mode); `dot unlink -t TARGET`
  is now `dot unlink TARGET`.
- **`--force-relink` → `--force`:** one flag now covers both repointing a
  stray symlink and backing up-and-replacing a conflicting regular file.
- **Removed with no replacement:** `--no-confirm` (use `--yes`),
  `--skip-config` (use ad-hoc mode instead of a manifest), `--debug` (use
  `-v/--verbose`), `--home-dir` (targets are explicit now, so there's no
  implicit home to override).
- **New in 2.0:** `dot status`, `dot adopt`, `--dry-run` on every mutating
  command, and strict manifest validation with precise, file-and-key error
  messages instead of tracebacks.

## Development

```bash
git clone https://github.com/stavxyz/dot.git
cd dot
python3 -m venv .venv && source .venv/bin/activate
pip install -e .[yaml] pytest mypy ruff

pytest -q
mypy
ruff check . && ruff format --check .
```

## License

MIT — see [LICENSE](https://github.com/stavxyz/dot/blob/main/LICENSE).

## Author

Sam Stavinoha ([@stavxyz](https://github.com/stavxyz))
