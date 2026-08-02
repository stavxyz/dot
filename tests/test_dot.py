"""
Tests for dot.py - Verifies behavior of zero-dependency refactored version.
"""

import dataclasses
import errno
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

# Add parent directory to path so we can import dot
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import dot


class TestOutput:
    def test_warn_and_err_go_to_stderr(self, capsys):
        dot.warn("careful")
        dot.err("bad")
        out, errout = capsys.readouterr()
        assert out == ""
        assert "careful" in errout and "bad" in errout

    def test_emit_goes_to_stdout(self, capsys):
        dot.emit("hello")
        out, errout = capsys.readouterr()
        assert "hello" in out and errout == ""

    def test_no_color_env_strips_ansi(self, capsys, monkeypatch):
        monkeypatch.setenv("NO_COLOR", "1")
        dot.warn("plain")
        assert "\x1b[" not in capsys.readouterr().err


class TestAction:
    def test_action_is_frozen(self):
        a = dot.Action(dot.Kind.CREATE, target="/t", source="/s")
        with pytest.raises(dataclasses.FrozenInstanceError):
            a.kind = dot.Kind.OK  # type: ignore[misc]

    def test_all_kinds_exist(self):
        names = {k.name for k in dot.Kind}
        assert names == {
            "CREATE",
            "OK",
            "REPOINT",
            "CONFLICT",
            "BROKEN",
            "MISSING_SOURCE",
            "ADOPTABLE",
            "REMOVE",
            "KEEP_FOREIGN",
        }


class TestManifest:
    def _write(self, tmp_path, obj):
        p = tmp_path / "dotfiles.json"
        p.write_text(json.dumps(obj))
        return str(p)

    def test_loads_minimal_manifest(self, tmp_path):
        p = self._write(tmp_path, {"links": {"~/.x": "x"}})
        m = dot.load_manifest(p, str(tmp_path))
        assert m.links == {"~/.x": "x"}
        assert m.base_dir == str(tmp_path)

    def test_dotfiles_key_expanded_not_realpathed(self, tmp_path, monkeypatch):
        real = tmp_path / "real"
        real.mkdir()
        linkdir = tmp_path / "linkdir"
        linkdir.symlink_to(real)
        p = self._write(tmp_path, {"dotfiles": str(linkdir), "links": {"~/.x": "x"}})
        m = dot.load_manifest(p, str(tmp_path))
        assert m.base_dir == str(linkdir)  # NOT resolved to `real`

    def test_dotfiles_key_trailing_slash_normalized(self, tmp_path):
        # A trailing slash on the `dotfiles` key must not survive into
        # base_dir: plan_unlink/_recover_glob_targets_from_disk compare
        # against `base_dir + os.sep`, and a double separator there would
        # silently break dangling-glob-link recovery after a repo deletion.
        repo = tmp_path / "repo"
        repo.mkdir()
        p = self._write(tmp_path, {"dotfiles": str(repo) + "/", "links": {"~/.x": "x"}})
        m = dot.load_manifest(p, str(tmp_path))
        assert m.base_dir == str(repo)
        assert not m.base_dir.endswith("/")

    def test_explicit_missing_config_is_hard_error(self, tmp_path):
        with pytest.raises(dot.DotError, match="no such"):
            dot.load_manifest(str(tmp_path / "nope.json"), str(tmp_path))

    def test_no_manifest_anywhere_is_hard_error_with_hint(self, tmp_path):
        with pytest.raises(dot.DotError, match="dot link TARGET SOURCE"):
            dot.load_manifest(None, str(tmp_path))

    def test_unknown_top_level_key_rejected(self, tmp_path):
        p = self._write(tmp_path, {"links": {}, "home": "~"})
        with pytest.raises(dot.DotError, match="home"):
            dot.load_manifest(p, str(tmp_path))

    def test_non_object_top_level_rejected(self, tmp_path):
        p = tmp_path / "dotfiles.json"
        p.write_text("[]")
        with pytest.raises(dot.DotError, match="object"):
            dot.load_manifest(str(p), str(tmp_path))

    def test_non_string_link_value_rejected(self, tmp_path):
        p = self._write(tmp_path, {"links": {"~/.x": 1}})
        with pytest.raises(dot.DotError, match="~/.x"):
            dot.load_manifest(p, str(tmp_path))

    def test_empty_link_value_rejected(self, tmp_path):
        p = self._write(tmp_path, {"links": {"~/.x": ""}})
        with pytest.raises(dot.DotError, match="~/.x"):
            dot.load_manifest(p, str(tmp_path))

    def test_duplicate_targets_after_normalization_rejected(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", "/home/u")
        p = self._write(tmp_path, {"links": {"~/x": "a", "$HOME/x": "b"}})
        with pytest.raises(dot.DotError, match="duplicate"):
            dot.load_manifest(p, str(tmp_path))

    def test_undefined_env_var_rejected(self, tmp_path, monkeypatch):
        monkeypatch.delenv("NOPE_VAR", raising=False)
        p = self._write(tmp_path, {"links": {"$NOPE_VAR/x": "a"}})
        with pytest.raises(dot.DotError, match="NOPE_VAR"):
            dot.load_manifest(p, str(tmp_path))

    def test_root_target_rejected(self, tmp_path):
        p = self._write(tmp_path, {"links": {"/": "a"}})
        with pytest.raises(dot.DotError, match="/"):
            dot.load_manifest(p, str(tmp_path))

    def test_all_violations_reported_together(self, tmp_path):
        p = self._write(tmp_path, {"links": {"~/.x": 1, "/": "a"}, "bogus": True})
        with pytest.raises(dot.DotError) as ei:
            dot.load_manifest(p, str(tmp_path))
        s = str(ei.value)
        assert "bogus" in s and "~/.x" in s and "/" in s

    def test_yaml_fallback_only_when_importable(self, tmp_path, monkeypatch):
        (tmp_path / "dotfiles.yaml").write_text("links:\n  ~/.x: x\n")
        if dot.yaml is None:
            with pytest.raises(dot.DotError):
                dot.load_manifest(None, str(tmp_path))
        else:
            m = dot.load_manifest(None, str(tmp_path))
            assert m.links == {"~/.x": "x"}
            monkeypatch.setattr(dot, "yaml", None)
            with pytest.raises(dot.DotError):
                dot.load_manifest(None, str(tmp_path))


class TestResolvePairs:
    def _mani(self, tmp_path, links, base=None):
        obj = {"links": links} | ({"dotfiles": base} if base else {})
        p = tmp_path / "dotfiles.json"
        p.write_text(json.dumps(obj))
        return dot.load_manifest(str(p), str(tmp_path))

    def test_relative_source_joins_base_dir(self, tmp_path):
        (tmp_path / "bashrc").write_text("x")
        m = self._mani(tmp_path, {str(tmp_path / "home" / ".bashrc"): "bashrc"})
        pairs, problems = dot.resolve_pairs(m)
        assert pairs == [(str(tmp_path / "home" / ".bashrc"), str(tmp_path / "bashrc"))]
        assert problems == []

    def test_symlinked_source_not_flattened(self, tmp_path):
        real = tmp_path / "real"
        real.write_text("x")
        alias = tmp_path / "alias"
        alias.symlink_to(real)
        m = self._mani(tmp_path, {str(tmp_path / "t"): "alias"})
        pairs, _ = dot.resolve_pairs(m)
        assert pairs[0][1] == str(alias)

    def test_glob_includes_hidden_files(self, tmp_path):
        d = tmp_path / "payload"
        d.mkdir()
        (d / ".hidden").write_text("h")
        (d / "visible").write_text("v")
        m = self._mani(tmp_path, {str(tmp_path / "into"): "payload/*"})
        pairs, problems = dot.resolve_pairs(m)
        names = sorted(os.path.basename(t) for t, _ in pairs)
        assert names == [".hidden", "visible"] and problems == []

    def test_empty_glob_is_problem_not_abort(self, tmp_path):
        (tmp_path / "empty").mkdir()
        (tmp_path / "f").write_text("x")
        m = self._mani(
            tmp_path,
            {
                str(tmp_path / "into"): "empty/*",
                str(tmp_path / "t2"): "f",
            },
        )
        pairs, problems = dot.resolve_pairs(m)
        assert len(pairs) == 1  # the good entry survives
        assert [p.kind for p in problems] == [dot.Kind.MISSING_SOURCE]

    def test_missing_plain_source_is_problem_not_abort(self, tmp_path):
        m = self._mani(tmp_path, {str(tmp_path / "t"): "nope"})
        pairs, problems = dot.resolve_pairs(m)
        assert pairs == [] and problems[0].kind == dot.Kind.MISSING_SOURCE


class TestPlanLink:
    def test_absent_target_is_create(self, tmp_path):
        src = tmp_path / "s"
        src.write_text("x")
        acts = dot.plan_link([(str(tmp_path / "t"), str(src))], [])
        assert [a.kind for a in acts] == [dot.Kind.CREATE]

    def test_correct_symlink_is_ok(self, tmp_path):
        src = tmp_path / "s"
        src.write_text("x")
        t = tmp_path / "t"
        t.symlink_to(src)
        acts = dot.plan_link([(str(t), str(src))], [])
        assert [a.kind for a in acts] == [dot.Kind.OK]

    def test_wrong_symlink_is_repoint_with_old_dest_detail(self, tmp_path):
        src = tmp_path / "s"
        src.write_text("x")
        other = tmp_path / "o"
        other.write_text("y")
        t = tmp_path / "t"
        t.symlink_to(other)
        (a,) = dot.plan_link([(str(t), str(src))], [])
        assert a.kind == dot.Kind.REPOINT and str(other) in a.detail

    def test_dangling_symlink_is_broken(self, tmp_path):
        src = tmp_path / "s"
        src.write_text("x")
        t = tmp_path / "t"
        t.symlink_to(tmp_path / "gone")
        (a,) = dot.plan_link([(str(t), str(src))], [])
        assert a.kind == dot.Kind.BROKEN

    def test_regular_file_is_conflict(self, tmp_path):
        src = tmp_path / "s"
        src.write_text("x")
        t = tmp_path / "t"
        t.write_text("mine")
        (a,) = dot.plan_link([(str(t), str(src))], [])
        assert a.kind == dot.Kind.CONFLICT

    def test_real_file_with_missing_source_is_adoptable(self, tmp_path):
        t = tmp_path / "t"
        t.write_text("mine")
        acts = dot.plan_link(
            [], [dot.Action(dot.Kind.MISSING_SOURCE, str(t), str(tmp_path / "gone"))]
        )
        assert acts[0].kind == dot.Kind.ADOPTABLE and "adopt" in acts[0].detail

    def test_plan_never_mutates(self, tmp_path):
        src = tmp_path / "s"
        src.write_text("x")
        before = sorted(os.listdir(tmp_path))
        dot.plan_link([(str(tmp_path / "t"), str(src))], [])
        assert sorted(os.listdir(tmp_path)) == before


class TestPlanUnlink:
    def test_owned_link_is_remove(self, tmp_path):
        src = tmp_path / "repo" / "s"
        src.parent.mkdir()
        src.write_text("x")
        t = tmp_path / "t"
        t.symlink_to(src)
        (a,) = dot.plan_unlink([(str(t), str(src))], str(tmp_path / "repo"))
        assert a.kind == dot.Kind.REMOVE

    def test_dangling_owned_link_is_remove(self, tmp_path):
        gone = tmp_path / "repo" / "gone"
        t = tmp_path / "t"
        t.symlink_to(gone)  # dangling
        (a,) = dot.plan_unlink([(str(t), str(gone))], str(tmp_path / "repo"))
        assert a.kind == dot.Kind.REMOVE

    def test_foreign_link_is_kept(self, tmp_path):
        src = tmp_path / "repo" / "s"
        src.parent.mkdir()
        src.write_text("x")
        elsewhere = tmp_path / "elsewhere"
        elsewhere.write_text("y")
        t = tmp_path / "t"
        t.symlink_to(elsewhere)
        (a,) = dot.plan_unlink([(str(t), str(src))], str(tmp_path / "repo"))
        assert a.kind == dot.Kind.KEEP_FOREIGN and str(elsewhere) in a.detail

    def test_regular_file_is_kept(self, tmp_path):
        src = tmp_path / "repo" / "s"
        t = tmp_path / "t"
        t.write_text("mine")
        (a,) = dot.plan_unlink([(str(t), str(src))], str(tmp_path / "repo"))
        assert a.kind == dot.Kind.KEEP_FOREIGN

    def test_absent_target_is_ok(self, tmp_path):
        (a,) = dot.plan_unlink([(str(tmp_path / "t"), str(tmp_path / "s"))], str(tmp_path))
        assert a.kind == dot.Kind.OK

    def test_unlink_planning_survives_deleted_repo(self, tmp_path):
        # repo dir entirely gone; links on disk point into it
        repo = tmp_path / "repo"
        t = tmp_path / "t"
        t.symlink_to(repo / "s")
        (a,) = dot.plan_unlink([(str(t), str(repo / "s"))], str(repo))
        assert a.kind == dot.Kind.REMOVE

    def test_resolve_pairs_for_unlink_keeps_missing_sources(self, tmp_path):
        p = tmp_path / "dotfiles.json"
        p.write_text(json.dumps({"links": {str(tmp_path / "t"): "gone"}}))
        m = dot.load_manifest(str(p), str(tmp_path))
        pairs, problems = dot.resolve_pairs(m, for_unlink=True)
        assert pairs == [(str(tmp_path / "t"), str(tmp_path / "gone"))]
        assert problems == []

    def test_resolve_pairs_for_unlink_recovers_glob_targets_from_disk(self, tmp_path):
        repo = tmp_path / "repo"  # never created — deleted-repo scenario
        into = tmp_path / "into"
        into.mkdir()
        (into / "a").symlink_to(repo / "payload" / "a")
        (into / "keepme").symlink_to(tmp_path / "other")
        p = tmp_path / "dotfiles.json"
        p.write_text(json.dumps({"dotfiles": str(repo), "links": {str(into): "payload/*"}}))
        m = dot.load_manifest(str(p), str(tmp_path))
        pairs, _ = dot.resolve_pairs(m, for_unlink=True)
        assert (str(into / "a"), str(repo / "payload" / "a")) in pairs
        assert all(t != str(into / "keepme") for t, _ in pairs)

    def test_planners_emit_only_declared_kinds(self, tmp_path):
        src = tmp_path / "s"
        src.write_text("x")
        t = tmp_path / "t"
        t.write_text("conflict")
        pairs = [(str(t), str(src)), (str(tmp_path / "new"), str(src))]
        link_kinds = {a.kind for a in dot.plan_link(pairs, [])}
        unlink_kinds = {a.kind for a in dot.plan_unlink(pairs, str(tmp_path))}
        assert link_kinds <= set(dot.Kind) and unlink_kinds <= set(dot.Kind)
        assert unlink_kinds <= {dot.Kind.OK, dot.Kind.REMOVE, dot.Kind.KEEP_FOREIGN}


def _run(actions, **kw):
    kw.setdefault("force", False)
    kw.setdefault("dry_run", False)
    kw.setdefault("assume_yes", True)
    return dot.execute(actions, **kw)


class TestExecute:
    def test_create_makes_parents_and_link(self, tmp_path):
        src = tmp_path / "s"
        src.write_text("x")
        t = tmp_path / "deep" / "t"
        r = _run([dot.Action(dot.Kind.CREATE, str(t), str(src))])
        assert r.acted == 1 and os.readlink(t) == str(src)

    def test_repoint_requires_force(self, tmp_path):
        src = tmp_path / "s"
        src.write_text("x")
        other = tmp_path / "o"
        other.write_text("y")
        t = tmp_path / "t"
        t.symlink_to(other)
        a = dot.Action(dot.Kind.REPOINT, str(t), str(src))
        r = _run([a])
        assert r.problems == 1 and os.readlink(t) == str(other)
        r = _run([a], force=True)
        assert r.acted == 1 and os.readlink(t) == str(src)

    def test_repoint_never_leaves_target_missing_nor_eats_files(self, tmp_path):
        src = tmp_path / "s"
        src.write_text("x")
        other = tmp_path / "o"
        other.write_text("y")
        t = tmp_path / "t"
        t.symlink_to(other)
        # user file with the OLD 1.x predictable temp name must survive
        decoy = tmp_path / "t.dot-relink-tmp"
        decoy.write_text("precious")
        _run([dot.Action(dot.Kind.REPOINT, str(t), str(src))], force=True)
        assert decoy.read_text() == "precious" and os.readlink(t) == str(src)

    def test_conflict_without_force_is_problem(self, tmp_path):
        src = tmp_path / "s"
        src.write_text("new")
        t = tmp_path / "t"
        t.write_text("old")
        r = _run([dot.Action(dot.Kind.CONFLICT, str(t), str(src))])
        assert r.problems == 1 and t.read_text() == "old"

    def test_conflict_backs_up_with_force(self, tmp_path):
        src = tmp_path / "s"
        src.write_text("new")
        t = tmp_path / "t"
        t.write_text("old")
        r = _run([dot.Action(dot.Kind.CONFLICT, str(t), str(src))], force=True)
        assert r.acted == 1
        assert (tmp_path / "t.dot.bak").read_text() == "old"
        assert os.readlink(t) == str(src)

    def test_conflict_never_overwrites_existing_backup(self, tmp_path):
        src = tmp_path / "s"
        src.write_text("new")
        t = tmp_path / "t"
        t.write_text("old")
        bak = tmp_path / "t.dot.bak"
        bak.write_text("older")
        r = _run([dot.Action(dot.Kind.CONFLICT, str(t), str(src))], force=True)
        assert r.problems == 1 and bak.read_text() == "older" and t.read_text() == "old"

    def test_dry_run_mutates_nothing(self, tmp_path, capsys):
        src = tmp_path / "s"
        src.write_text("x")
        t = tmp_path / "t"
        r = _run([dot.Action(dot.Kind.CREATE, str(t), str(src))], dry_run=True)
        assert not os.path.lexists(t) and r.acted == 0
        assert "DRY-RUN" in capsys.readouterr().out

    def test_oserror_becomes_clean_problem(self, tmp_path):
        src = tmp_path / "s"
        src.write_text("x")
        ro = tmp_path / "ro"
        ro.mkdir()
        os.chmod(ro, 0o555)
        try:
            r = _run([dot.Action(dot.Kind.CREATE, str(ro / "t"), str(src))])
            assert r.problems == 1  # no exception escaped
        finally:
            os.chmod(ro, 0o755)

    def test_execute_ok_action_counts_skipped(self, tmp_path):
        src = tmp_path / "s"
        src.write_text("x")
        t = tmp_path / "t"
        t.symlink_to(src)
        before = sorted(os.listdir(tmp_path))
        r = _run([dot.Action(dot.Kind.OK, str(t), str(src))])
        assert r.skipped == 1 and r.acted == 0 and r.problems == 0
        assert sorted(os.listdir(tmp_path)) == before

    def test_remove_and_keep_foreign(self, tmp_path):
        src = tmp_path / "repo" / "s"
        t = tmp_path / "t"
        t.symlink_to(src)
        r = _run([dot.Action(dot.Kind.REMOVE, str(t), str(src))])
        assert r.acted == 1 and not os.path.lexists(t)
        r = _run([dot.Action(dot.Kind.KEEP_FOREIGN, str(t), str(src), "points elsewhere")])
        assert r.skipped == 1 and r.problems == 0

    def test_keep_foreign_only_run_counts_as_skip(self, tmp_path):
        src = tmp_path / "repo" / "s"
        t = tmp_path / "t"
        t.symlink_to(tmp_path / "elsewhere")
        r = _run([dot.Action(dot.Kind.KEEP_FOREIGN, str(t), str(src), "foreign")])
        assert r.problems == 0 and r.skipped == 1

    def test_prompt_without_tty_is_usage_error(self, tmp_path, monkeypatch):
        monkeypatch.setattr(dot.sys.stdin, "isatty", lambda: False)
        src = tmp_path / "s"
        src.write_text("x")
        with pytest.raises(dot.DotError, match="--yes"):
            dot.execute(
                [dot.Action(dot.Kind.CREATE, str(tmp_path / "t"), str(src))],
                force=False,
                dry_run=False,
                assume_yes=False,
            )

    def test_missing_source_and_adoptable_are_problems(self, tmp_path):
        src = tmp_path / "gone"
        r = _run([dot.Action(dot.Kind.MISSING_SOURCE, str(tmp_path / "t"), str(src))])
        assert r.problems == 1 and r.acted == 0
        r = _run([dot.Action(dot.Kind.ADOPTABLE, str(tmp_path / "t2"), str(src), "hint")])
        assert r.problems == 1 and r.acted == 0

    def test_decline_confirm_counts_as_skip(self, tmp_path, monkeypatch):
        monkeypatch.setattr(dot.sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr("builtins.input", lambda prompt="": "n")
        src = tmp_path / "s"
        src.write_text("x")
        t = tmp_path / "t"
        r = dot.execute(
            [dot.Action(dot.Kind.CREATE, str(t), str(src))],
            force=False,
            dry_run=False,
            assume_yes=False,
        )
        assert r.skipped == 1 and r.acted == 0 and not os.path.lexists(t)


class TestConfirm:
    """dot.py 2.0's TTY-guarded confirm() primitive.

    Raises DotError without a TTY (no re-prompt loop, no EOF-swallowing —
    see TestExecute.test_prompt_without_tty_is_usage_error).
    """

    def test_confirm_yes_and_no(self, monkeypatch):
        monkeypatch.setattr(dot.sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr("builtins.input", lambda prompt="": "y")
        assert dot.confirm("do it?") is True
        monkeypatch.setattr("builtins.input", lambda prompt="": "n")
        assert dot.confirm("do it?") is False


class TestStatus:
    def _mani(self, tmp_path, links):
        p = tmp_path / "dotfiles.json"
        p.write_text(json.dumps({"links": links}))
        return dot.load_manifest(str(p), str(tmp_path))

    def test_clean_status_exits_zero(self, tmp_path, capsys):
        src = tmp_path / "s"
        src.write_text("x")
        t = tmp_path / "t"
        t.symlink_to(src)
        m = self._mani(tmp_path, {str(t): "s"})
        assert dot.cmd_status(m) == dot.EXIT_OK
        assert "ok" in capsys.readouterr().out

    def test_drift_exits_one_and_names_it(self, tmp_path, capsys):
        src = tmp_path / "s"
        src.write_text("x")
        m = self._mani(tmp_path, {str(tmp_path / "missing"): "s"})
        assert dot.cmd_status(m) == dot.EXIT_PROBLEMS
        assert "create" in capsys.readouterr().out

    def test_status_is_read_only(self, tmp_path):
        src = tmp_path / "s"
        src.write_text("x")
        m = self._mani(tmp_path, {str(tmp_path / "t"): "s"})
        dot.cmd_status(m)
        assert not os.path.lexists(tmp_path / "t")


class TestAdopt:
    def _mani(self, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        p = tmp_path / "dotfiles.json"
        p.write_text(json.dumps({"dotfiles": str(repo), "links": {str(tmp_path / ".rc"): "rc"}}))
        return dot.load_manifest(str(p), str(tmp_path))

    def test_adopt_moves_and_links(self, tmp_path):
        m = self._mani(tmp_path)
        t = tmp_path / ".rc"
        t.write_text("precious")
        assert dot.cmd_adopt(m, str(t), dry_run=False, assume_yes=True) == dot.EXIT_OK
        assert (tmp_path / "repo" / "rc").read_text() == "precious"
        assert os.readlink(t) == str(tmp_path / "repo" / "rc")

    def test_adopt_refuses_existing_source(self, tmp_path):
        m = self._mani(tmp_path)
        (tmp_path / "repo" / "rc").write_text("already")
        t = tmp_path / ".rc"
        t.write_text("precious")
        with pytest.raises(dot.DotError, match="refusing"):
            dot.cmd_adopt(m, str(t), dry_run=False, assume_yes=True)
        assert t.read_text() == "precious"

    def test_adopt_refuses_non_manifest_target(self, tmp_path):
        m = self._mani(tmp_path)
        t = tmp_path / ".other"
        t.write_text("x")
        with pytest.raises(dot.DotError, match="manifest"):
            dot.cmd_adopt(m, str(t), dry_run=False, assume_yes=True)

    def test_adopt_refuses_symlink_target(self, tmp_path):
        m = self._mani(tmp_path)
        real = tmp_path / "real"
        real.write_text("x")
        t = tmp_path / ".rc"
        t.symlink_to(real)
        with pytest.raises(dot.DotError):
            dot.cmd_adopt(m, str(t), dry_run=False, assume_yes=True)

    def test_adopt_dry_run_mutates_nothing(self, tmp_path, capsys):
        m = self._mani(tmp_path)
        t = tmp_path / ".rc"
        t.write_text("precious")
        dot.cmd_adopt(m, str(t), dry_run=True, assume_yes=True)
        assert t.read_text() == "precious"
        assert not (tmp_path / "repo" / "rc").exists()
        assert "DRY-RUN" in capsys.readouterr().out

    def test_adopt_refuses_glob_source(self, tmp_path):
        # A manifest entry whose glob source matches nothing on disk (e.g.
        # the repo tree hasn't been populated yet) still resolves to a
        # "source" string carrying the unexpanded glob. If a real dir/file
        # already sits at the target, plan_link promotes it to ADOPTABLE and
        # hints "run `dot adopt`" — adopt must refuse rather than moving the
        # real target to a literal path containing `*`.
        repo = tmp_path / "repo"
        repo.mkdir()
        p = tmp_path / "dotfiles.json"
        p.write_text(
            json.dumps(
                {
                    "dotfiles": str(repo),
                    "links": {str(tmp_path / "into"): "config/*.conf"},
                }
            )
        )
        m = dot.load_manifest(str(p), str(tmp_path))
        target_dir = tmp_path / "into"
        target_dir.mkdir()
        (target_dir / "somefile").write_text("real content")
        with pytest.raises(dot.DotError, match="glob"):
            dot.cmd_adopt(m, str(target_dir), dry_run=False, assume_yes=True)
        assert (target_dir / "somefile").read_text() == "real content"
        assert not (repo / "config").exists()

    def test_adopt_cross_device_move(self, tmp_path, monkeypatch):
        m = self._mani(tmp_path)
        t = tmp_path / ".rc"
        t.write_text("precious")

        def fake_rename(*_a, **_kw):
            raise OSError(errno.EXDEV, "cross-device link")

        monkeypatch.setattr(dot.os, "rename", fake_rename)
        assert dot.cmd_adopt(m, str(t), dry_run=False, assume_yes=True) == dot.EXIT_OK
        assert (tmp_path / "repo" / "rc").read_text() == "precious"
        assert os.path.islink(t)
        assert os.readlink(t) == str(tmp_path / "repo" / "rc")

    def test_adopt_cross_device_verify_failure_keeps_original(self, tmp_path, monkeypatch):
        # The load-bearing never-lose-data property: if the copy can't be
        # verified byte-for-byte, the original must survive untouched — no
        # deletion happens until after a successful verify.
        m = self._mani(tmp_path)
        t = tmp_path / ".rc"
        t.write_text("precious")

        def fake_rename(*_a, **_kw):
            raise OSError(errno.EXDEV, "cross-device link")

        def fake_verify(*_a, **_kw):
            raise dot.DotError("adopt: copy verification failed")

        monkeypatch.setattr(dot.os, "rename", fake_rename)
        monkeypatch.setattr(dot, "_verify_identical", fake_verify)
        with pytest.raises(dot.DotError, match="verification"):
            dot.cmd_adopt(m, str(t), dry_run=False, assume_yes=True)
        assert t.read_text() == "precious"
        assert not os.path.islink(t)

    def test_adopt_decline_confirm(self, tmp_path, monkeypatch):
        monkeypatch.setattr(dot.sys.stdin, "isatty", lambda: True)
        monkeypatch.setattr("builtins.input", lambda prompt="": "n")
        m = self._mani(tmp_path)
        t = tmp_path / ".rc"
        t.write_text("precious")
        assert dot.cmd_adopt(m, str(t), dry_run=False, assume_yes=False) == dot.EXIT_OK
        assert t.read_text() == "precious"
        assert not os.path.islink(t)
        assert not (tmp_path / "repo" / "rc").exists()


class TestPlatformGuard:
    def test_non_posix_rejected(self, monkeypatch):
        monkeypatch.setattr(dot.os, "name", "nt")
        with pytest.raises(dot.DotError, match="Windows"):
            dot.ensure_supported_platform()


def run_dot(*argv, cwd, env=None, stdin=""):
    e = dict(os.environ, **(env or {}))
    return subprocess.run(
        [sys.executable, os.path.join(os.path.dirname(__file__), "..", "dot.py"), *argv],
        cwd=str(cwd),
        env=e,
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
    )


class TestCli:
    def _manifest(self, tmp_path, links):
        (tmp_path / "dotfiles.json").write_text(json.dumps({"links": links}))

    def test_version(self, tmp_path):
        r = run_dot("--version", cwd=tmp_path)
        assert r.returncode == 0 and "2.0.0" in r.stdout

    def test_link_yes_creates_and_exits_zero(self, tmp_path):
        (tmp_path / "src").write_text("x")
        self._manifest(tmp_path, {str(tmp_path / "t"): "src"})
        r = run_dot("link", "--yes", cwd=tmp_path)
        assert r.returncode == 0 and os.readlink(tmp_path / "t") == str(tmp_path / "src")

    def test_link_problems_exit_one(self, tmp_path):
        self._manifest(tmp_path, {str(tmp_path / "t"): "missing"})
        r = run_dot("link", "--yes", cwd=tmp_path)
        assert r.returncode == 1
        assert "missing" in r.stderr

    def test_config_typo_is_exit_two_nothing_attempted(self, tmp_path):
        r = run_dot("link", "--yes", "--config", "typo.jsno", cwd=tmp_path)
        assert r.returncode == 2 and "typo.jsno" in r.stderr

    def test_adhoc_link_never_reads_manifest(self, tmp_path):
        (tmp_path / "src").write_text("x")
        (tmp_path / "other").write_text("y")
        self._manifest(tmp_path, {str(tmp_path / "SHOULD_NOT_EXIST"): "other"})
        r = run_dot("link", str(tmp_path / "t"), str(tmp_path / "src"), "--yes", cwd=tmp_path)
        assert r.returncode == 0
        assert os.readlink(tmp_path / "t") == str(tmp_path / "src")
        assert not os.path.lexists(tmp_path / "SHOULD_NOT_EXIST")

    def test_adhoc_link_missing_source_is_problem(self, tmp_path):
        target = tmp_path / "t"
        missing_source = tmp_path / "missing-src"
        r = run_dot("link", str(target), str(missing_source), "--yes", cwd=tmp_path)
        assert r.returncode == 1
        assert not os.path.lexists(target)
        assert "missing" in r.stderr

    def test_unlink_removes_owned_and_keeps_foreign(self, tmp_path):
        (tmp_path / "src").write_text("x")
        t = tmp_path / "t"
        t.symlink_to(tmp_path / "src")
        foreign_dest = tmp_path / "elsewhere"
        foreign_dest.write_text("z")
        f = tmp_path / "f"
        f.symlink_to(foreign_dest)
        self._manifest(tmp_path, {str(t): "src", str(f): "src2"})
        (tmp_path / "src2").write_text("w")
        r = run_dot("unlink", "--yes", cwd=tmp_path)
        assert not os.path.lexists(t)
        assert os.path.lexists(f)  # foreign link untouched
        assert r.returncode == 0  # KEEP_FOREIGN is correct behavior, not a problem
        assert "keep-foreign" in (r.stdout + r.stderr)

    def test_dry_run_whole_command_mutates_nothing(self, tmp_path):
        (tmp_path / "src").write_text("x")
        self._manifest(tmp_path, {str(tmp_path / "t"): "src"})
        r = run_dot("link", "--dry-run", cwd=tmp_path)
        assert r.returncode in (0, 1) and not os.path.lexists(tmp_path / "t")
        assert "DRY-RUN" in r.stdout

    def test_prompt_without_tty_is_loud_exit_two(self, tmp_path):
        (tmp_path / "src").write_text("x")
        self._manifest(tmp_path, {str(tmp_path / "t"): "src"})
        r = run_dot("link", cwd=tmp_path)  # no --yes, stdin is a pipe
        assert r.returncode == 2 and "--yes" in r.stderr
        assert not os.path.lexists(tmp_path / "t")

    def test_status_subcommand_wired(self, tmp_path):
        (tmp_path / "src").write_text("x")
        self._manifest(tmp_path, {str(tmp_path / "t"): "src"})
        r = run_dot("status", cwd=tmp_path)
        assert r.returncode == 1 and "create" in r.stdout

    def test_adopt_cli_subcommand(self, tmp_path):
        self._manifest(tmp_path, {str(tmp_path / ".rc"): "rc"})
        t = tmp_path / ".rc"
        t.write_text("precious")
        r = run_dot("adopt", str(t), "--yes", cwd=tmp_path)
        assert r.returncode == 0, r.stderr
        assert (tmp_path / "rc").read_text() == "precious"
        assert os.readlink(t) == str(tmp_path / "rc")

    def test_adopt_relative_target_resolves(self, tmp_path):
        # dot adopt .bashrc (relative) run from the manifest dir must resolve
        # against cwd and match the manifest's absolute target key, exactly
        # as the ad-hoc positional args of `dot link`/`dot unlink` do.
        self._manifest(tmp_path, {str(tmp_path / ".rc"): "rc"})
        t = tmp_path / ".rc"
        t.write_text("precious")
        r = run_dot("adopt", ".rc", "--yes", cwd=tmp_path)
        assert r.returncode == 0, r.stderr
        assert (tmp_path / "rc").read_text() == "precious"
        assert os.readlink(t) == str(tmp_path / "rc")

    def test_adopt_oserror_is_clean_not_traceback(self, tmp_path):
        # A move-phase OSError (e.g. an unwritable repo dir) must never
        # surface as a raw Python traceback: main() only catches DotError,
        # so cmd_adopt must translate the OSError itself.
        repo = tmp_path / "repo"
        repo.mkdir()
        (tmp_path / "dotfiles.json").write_text(
            json.dumps({"dotfiles": str(repo), "links": {str(tmp_path / ".rc"): "rc"}})
        )
        t = tmp_path / ".rc"
        t.write_text("precious")
        os.chmod(repo, 0o555)
        try:
            r = run_dot("adopt", str(t), "--yes", cwd=tmp_path)
            assert r.returncode == 2
            assert "Traceback" not in r.stderr
            assert t.read_text() == "precious"
            assert not os.path.islink(t)
        finally:
            os.chmod(repo, 0o755)


class TestGraphvizCourtesy:
    def test_graphviz_style_invocation_gets_hint(self, tmp_path):
        r = run_dot("-Tpng", "graph.gv", "-o", "out.png", cwd=tmp_path)
        assert r.returncode == 2
        assert "graphviz" in r.stderr.lower()

    def test_predicate_unit(self):
        assert dot._looks_like_graphviz(["-Tpng", "x.gv"])
        assert dot._looks_like_graphviz(["render", "diagram.dot"])
        assert not dot._looks_like_graphviz(["link", "--yes"])
        assert not dot._looks_like_graphviz(["status"])

    def test_valid_dot_commands_never_consult_predicate(self, tmp_path):
        (tmp_path / "dotfiles.json").write_text(json.dumps({"links": {}}))
        r = run_dot("status", cwd=tmp_path)
        assert "graphviz" not in (r.stdout + r.stderr).lower()


class TestContract:
    """Explicit, end-to-end re-assertions of the safety-contract table.

    Most of this behavior is already covered elsewhere in this file; these
    tests exist as thin, stable anchors so `test_contract_table_rows_all_
    have_tests` can check every README contract slug against a real test.
    """

    def test_contract_never_delete_file(self, tmp_path):
        (tmp_path / "dotfiles.json").write_text(json.dumps({"links": {str(tmp_path / "t"): "src"}}))
        (tmp_path / "src").write_text("x")
        t = tmp_path / "t"
        t.write_text("mine")
        r = run_dot("link", "--yes", cwd=tmp_path)  # no --force
        assert t.read_text() == "mine" and r.returncode == 1

    def test_contract_never_mutate_dry_run(self, tmp_path):
        (tmp_path / "dotfiles.json").write_text(json.dumps({"links": {str(tmp_path / "t"): "src"}}))
        (tmp_path / "src").write_text("x")
        snap = sorted(os.listdir(tmp_path))
        run_dot("link", "--dry-run", "--force", cwd=tmp_path)
        run_dot("unlink", "--dry-run", cwd=tmp_path)
        assert sorted(os.listdir(tmp_path)) == snap

    def test_contract_never_prompt_without_tty(self, tmp_path):
        (tmp_path / "dotfiles.json").write_text(json.dumps({"links": {str(tmp_path / "t"): "src"}}))
        (tmp_path / "src").write_text("x")
        r = run_dot("link", cwd=tmp_path)
        assert r.returncode == 2 and not os.path.lexists(tmp_path / "t")

    def test_contract_never_exit_zero_on_problem(self, tmp_path):
        (tmp_path / "dotfiles.json").write_text(
            json.dumps({"links": {str(tmp_path / "t"): "gone"}})
        )
        assert run_dot("link", "--yes", cwd=tmp_path).returncode != 0

    def test_contract_never_touch_outside_manifest(self, tmp_path):
        bystander = tmp_path / "bystander"
        bystander.write_text("safe")
        bystander_link = tmp_path / "byslink"
        bystander_link.symlink_to(bystander)
        (tmp_path / "src").write_text("x")
        (tmp_path / "dotfiles.json").write_text(
            json.dumps({"links": {str(tmp_path / "managed"): "src"}})
        )
        r = run_dot("link", "--yes", cwd=tmp_path)
        assert r.returncode == 0 and os.path.lexists(tmp_path / "managed")  # real work happened
        run_dot("unlink", "--yes", cwd=tmp_path)
        assert bystander.read_text() == "safe"
        assert os.path.lexists(bystander_link)  # unmanaged link untouched too

    def test_contract_never_follow_symlink(self, tmp_path):
        secret = tmp_path / "secret"
        secret.write_text("keep")
        t = tmp_path / "t"
        t.symlink_to(secret)
        (tmp_path / "dotfiles.json").write_text(json.dumps({"links": {str(t): "src"}}))
        (tmp_path / "src").write_text("x")
        run_dot("link", "--yes", "--force", cwd=tmp_path)  # repoints the LINK
        assert secret.read_text() == "keep"  # never wrote through it

    def test_contract_adopt_never_loses_data(self, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        (tmp_path / "dotfiles.json").write_text(
            json.dumps({"dotfiles": str(repo), "links": {str(tmp_path / ".rc"): "rc"}})
        )
        t = tmp_path / ".rc"
        t.write_text("precious")
        run_dot("adopt", str(t), "--yes", cwd=tmp_path)
        assert (repo / "rc").read_text() == "precious"

    def test_contract_table_rows_all_have_tests(self):
        readme = Path(__file__).parent.parent / "README.md"
        slugs = re.findall(r"<!-- contract: ([\w-]+) -->", readme.read_text())
        assert slugs, "README safety table must carry contract slugs"
        for slug in slugs:
            name = "test_contract_" + slug.replace("-", "_")
            assert hasattr(TestContract, name), f"missing {name}"


class TestMetadataSync:
    def _root(self):
        return Path(__file__).parent.parent

    def test_version_matches_pyproject(self):
        pyproject = (self._root() / "pyproject.toml").read_text()
        assert 'path = "dot.py"' in pyproject  # hatch reads dot.__version__
        assert dot.__version__ == "2.0.0"

    def test_pep723_agrees_with_pyproject(self):
        src = (self._root() / "dot.py").read_text()
        block = re.search(r"# /// script\n(.*?)# ///", src, re.DOTALL)
        assert block, "PEP 723 block missing"
        m = re.search(r'requires-python = "([^"]+)"', block.group(1))
        assert m
        pyproject = (self._root() / "pyproject.toml").read_text()
        assert f'requires-python = "{m.group(1)}"' in pyproject
