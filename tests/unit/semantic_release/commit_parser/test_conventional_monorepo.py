"""Unit tests for the monorepo parser's batched changed-path index."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from git import Git, Repo

from semantic_release.commit_parser.conventional.options_monorepo import (
    ConventionalCommitMonorepoParserOptions,
)
from semantic_release.commit_parser.conventional.parser_monorepo import (
    ConventionalCommitMonorepoParser,
)

if TYPE_CHECKING:
    from git.objects.commit import Commit

    from semantic_release.commit_parser.token import ParseResult

PKG_A = "packages/pkg-a"
PKG_B = "packages/pkg-b"


def _make_parser(ignore_merge_commits: bool) -> ConventionalCommitMonorepoParser:
    # Options resolve relative path_filters against Path.cwd() at construction
    # time (like production, where PSR runs from the package directory), so
    # tests chdir into the package before constructing the parser.
    return ConventionalCommitMonorepoParser(
        ConventionalCommitMonorepoParserOptions(
            path_filters=(".",),
            scope_prefix="pkg-a",
            parse_squash_commits=True,
            ignore_merge_commits=ignore_merge_commits,
        )
    )

def _commit_files(repo: Repo, message: str, changes: dict[str, str | None]) -> Commit:
    """Write/delete files relative to the repo root and create a commit."""
    workdir = Path(repo.working_tree_dir or repo.working_dir)
    for rel_path, content in changes.items():
        target = workdir / rel_path
        if content is None:
            target.unlink()
            repo.index.remove([rel_path], r=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
            repo.index.add([rel_path])
    return repo.index.commit(message)


@pytest.fixture
def git_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repo:
    """A two-package monorepo with commits covering the path-filter edge cases."""
    repo = Repo.init(tmp_path, initial_branch="main")
    with repo.config_writer() as config:
        config.set_value("user", "name", "pytest")
        config.set_value("user", "email", "pytest@example.com")

    _commit_files(
        repo,
        "feat(pkg-a): add module",
        {f"{PKG_A}/mod.py": "a", f"{PKG_A}/util.py": "u"},
    )
    _commit_files(repo, "feat(pkg-b): add docs", {f"{PKG_B}/doc.md": "b"})

    # Rename within the package: relevant through the added path
    _commit_files(
        repo,
        "refactor(pkg-a): rename module",
        {f"{PKG_A}/renamed.py": "a", f"{PKG_A}/mod.py": None},
    )

    # Rename out of the package: with --no-renames the deletion path is still
    # visible, so the commit stays relevant. With rename detection the record
    # collapses into a single destination path and the verdict would change.
    _commit_files(
        repo,
        "refactor(pkg-a): move util to pkg-b",
        {f"{PKG_B}/util.py": "u", f"{PKG_A}/util.py": None},
    )

    # Non-conventional message inside the package: ParseError either way
    _commit_files(repo, "just some notes", {f"{PKG_A}/notes.txt": "n"})

    # Wrong scope but relevant files: still parsed (truth table case 5)
    _commit_files(repo, "feat(other-scope): touch pkg-a", {f"{PKG_A}/x.py": "x"})

    # Squash-style message: multiple conventional commits in one commit object,
    # all sharing the same sha and file list
    _commit_files(
        repo,
        "feat(pkg-a): add feature\n\nbody\n\nfix(pkg-a): fix bug\n\nbody",
        {f"{PKG_A}/feature.py": "f", f"{PKG_A}/bugfix.py": "f"},
    )

    # Empty commit: no changed files at all
    repo.index.commit("chore(pkg-a): empty commit", skip_hooks=True)

    # Merge commit: `git log --name-only` prints no entries for it, so it is
    # not in the index and must fall back to Commit.stats()
    main = repo.branches.main
    side = repo.create_head("side")
    side.checkout()
    _commit_files(repo, "feat(pkg-a): side change", {f"{PKG_A}/side.py": "s"})
    main.checkout()
    repo.git.merge("side", no_ff=True, m="chore: merge side branch")

    # Match production layout: PSR runs from inside the package directory,
    # and the parser options resolve relative path filters against cwd.
    monkeypatch.chdir(tmp_path / PKG_A)

    return repo


def _classify(parser: ConventionalCommitMonorepoParser, commit: Commit) -> tuple:
    """Normalize a parse result into comparable tuples."""
    parsed: ParseResult | list[ParseResult] = parser.parse(commit)
    pieces = parsed if isinstance(parsed, list) else [parsed]
    return tuple(
        (
            type(piece).__name__,
            getattr(piece, "type", None),
            str(getattr(piece, "bump", None)),
            getattr(piece, "include_in_changelog", None),
        )
        for piece in pieces
    )


def _all_classifications(
    parser: ConventionalCommitMonorepoParser, repo: Repo
) -> dict[str, tuple]:
    return {c.hexsha: _classify(parser, c) for c in repo.iter_commits("HEAD")}


@pytest.mark.parametrize(
    "ignore_merge_commits", [True, False], ids=["ignore-merges", "keep-merges"]
)
def test_parse_results_identical_with_and_without_index(
    git_repo: Repo, ignore_merge_commits: bool
):
    indexed_parser = _make_parser(ignore_merge_commits)
    indexed_parser.prepare_changed_paths(git_repo)
    assert indexed_parser._changed_paths_index is not None

    unindexed_parser = _make_parser(ignore_merge_commits)
    assert unindexed_parser._changed_paths_index is None

    with_index = _all_classifications(indexed_parser, git_repo)
    without_index = _all_classifications(unindexed_parser, git_repo)

    assert with_index == without_index


@pytest.mark.parametrize(
    "ignore_merge_commits", [True, False], ids=["ignore-merges", "keep-merges"]
)
def test_index_matches_per_commit_stats(git_repo: Repo, ignore_merge_commits: bool):
    """The index verdict equals what the per-commit stats lookup decides."""
    parser = _make_parser(ignore_merge_commits)
    parser.prepare_changed_paths(git_repo)
    index = parser._changed_paths_index
    assert index is not None

    for commit in git_repo.iter_commits("HEAD"):
        if commit.hexsha in index:
            # Point the fast path at a copy without the entry to force stats
            saved, parser._changed_paths_index = parser._changed_paths_index, None
            expected = parser._has_relevant_changed_files(commit)
            parser._changed_paths_index = saved
            assert index[commit.hexsha] == expected


def test_rename_out_of_package_is_relevant(git_repo: Repo):
    """A rename out of the package keeps the deletion path visible (no-renames)."""
    parser = _make_parser(ignore_merge_commits=True)
    rename_commit = next(
        c for c in git_repo.iter_commits("HEAD") if "move util to pkg-b" in c.message
    )
    parser.prepare_changed_paths(git_repo)
    assert parser._changed_paths_index is not None
    assert parser._changed_paths_index[rename_commit.hexsha] is True


def test_merge_commit_falls_back_to_stats(git_repo: Repo):
    """Merge commits are absent from the index and resolved via Commit.stats."""
    parser = _make_parser(ignore_merge_commits=False)
    merge_commit = next(
        c for c in git_repo.iter_commits("HEAD") if len(c.parents) > 1
    )
    parser.prepare_changed_paths(git_repo)
    index = parser._changed_paths_index
    assert index is not None
    assert merge_commit.hexsha not in index

    assert parser._has_relevant_changed_files(merge_commit) is True

    unindexed_parser = _make_parser(ignore_merge_commits=False)
    assert unindexed_parser._has_relevant_changed_files(merge_commit) is True


def test_empty_commit_falls_back_to_stats(git_repo: Repo):
    parser = _make_parser(ignore_merge_commits=True)
    empty_commit = next(
        c for c in git_repo.iter_commits("HEAD") if "empty commit" in c.message
    )
    parser.prepare_changed_paths(git_repo)
    index = parser._changed_paths_index
    assert index is not None
    assert empty_commit.hexsha not in index

    unindexed_parser = _make_parser(ignore_merge_commits=True)
    assert unindexed_parser._has_relevant_changed_files(empty_commit) is False


def test_batch_failure_falls_back_to_stats(git_repo: Repo, mocker):
    """If the batched git pass fails, parsing still works via Commit.stats."""
    parser = _make_parser(ignore_merge_commits=True)
    real_execute = Git.execute

    def failing_execute(self, command, *args, **kwargs):
        if len(command) > 1 and command[1] == "log":
            raise RuntimeError("batch command failed")
        return real_execute(self, command, *args, **kwargs)

    mocker.patch.object(Git, "execute", failing_execute)

    parser.prepare_changed_paths(git_repo)
    assert parser._changed_paths_index is None

    unindexed_parser = _make_parser(ignore_merge_commits=True)
    assert _all_classifications(parser, git_repo) == _all_classifications(
        unindexed_parser, git_repo
    )


def test_prepare_changed_paths_is_idempotent(git_repo: Repo):
    parser = _make_parser(ignore_merge_commits=True)
    parser.prepare_changed_paths(git_repo)
    first_index = dict(parser._changed_paths_index or {})
    parser.prepare_changed_paths(git_repo)
    assert parser._changed_paths_index == first_index


def test_index_covers_full_history(git_repo: Repo):
    """Every commit with changed files is in the index, in any walk order."""
    parser = _make_parser(ignore_merge_commits=True)
    parser.prepare_changed_paths(git_repo)
    index = parser._changed_paths_index
    assert index is not None

    expected_shas = {
        c.hexsha
        for c in git_repo.iter_commits("HEAD")
        if len(c.parents) <= 1 and c.stats.files
    }
    assert set(index) == expected_shas


def test_index_hit_avoids_stats_subprocess(git_repo: Repo, mocker):
    """Parsing an indexed commit must not spawn any per-commit git diff."""
    from semantic_release.commit_parser import ParseError

    parser = _make_parser(ignore_merge_commits=True)
    parser.prepare_changed_paths(git_repo)

    out_of_scope_commit = next(
        c for c in git_repo.iter_commits("HEAD") if "add docs" in c.message
    )

    executed_commands: list[list[str]] = []
    real_execute = Git.execute

    def spying_execute(self, command, *args, **kwargs):
        executed_commands.append(command)
        return real_execute(self, command, *args, **kwargs)

    mocker.patch.object(Git, "execute", spying_execute)

    results = parser.parse(out_of_scope_commit)
    pieces = results if isinstance(results, list) else [results]

    assert all(isinstance(piece, ParseError) for piece in pieces)
    assert not any(
        len(cmd) > 1 and cmd[1] in ("diff", "diff-tree") for cmd in executed_commands
    )
