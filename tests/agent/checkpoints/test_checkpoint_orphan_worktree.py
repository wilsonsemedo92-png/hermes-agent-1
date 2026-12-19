"""An orphan worktree no longer eats the checkpoint: the turn keeps something to roll back.

A worktree pruned behind Hermes's back leaves ``.git`` pointing at a missing admin directory.
Every checkpoint call about that directory died ``rc=128 fatal: not a git repository`` at ERROR,
silently, 25 times a day — so the turn ended with nothing to restore. The fix walks to the
enclosing repository when there is one, and otherwise records an honest ``partial: true`` entry
plus a WARNING naming the cause.
"""

import json
import logging
import subprocess

from agent.checkpoints.manager import (
    CheckpointManager, _load_ledger, _project_hash, _ref_name, _store_path,
)


def _git(cwd, *args):
    return subprocess.run(['git', *args], cwd=str(cwd), capture_output=True, text=True, check=True)


def _orphan_worktree(path, gitdir='/nonexistent/wroom-platform/.git/worktrees/fix404-offre'):
    path.mkdir(parents=True, exist_ok=True)
    (path / '.git').write_text(f'gitdir: {gitdir}\n', encoding='utf-8')
    return path


def _manager():
    return CheckpointManager(enabled=True, max_snapshots=20, max_total_size_mb=500, max_file_size_mb=10)


def test_orphan_worktree_without_parent_records_a_partial_entry(tmp_path, caplog):
    """No enclosing repository: no Git call at all, a ``partial: true`` entry, and a WARNING that names why."""
    work = _orphan_worktree(tmp_path / 'standalone' / 'fix404-offre')
    (work / 'written.txt').write_text('P2_FILE_WRITTEN', encoding='utf-8')

    with caplog.at_level(logging.WARNING):
        taken = _manager().ensure_checkpoint(str(work), 'before write_file')

    assert taken is False  # nothing to snapshot, and that is said out loud instead of dying rc=128
    ledger = _load_ledger(_store_path(), _manager()._ledger_key(str(work)))
    entry = ledger.get('__partial__')
    assert entry and entry['partial'] is True
    assert 'worktrees/fix404-offre' in entry['missing_gitdir']
    assert entry['working_dir'].endswith('fix404-offre')
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any('no snapshot' in line and 'gitdir is gone' in line for line in warnings), warnings
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR], 'the old mute ERROR must be gone'


def test_orphan_worktree_inside_a_repository_snapshots_the_parent(tmp_path, caplog):
    """A pruned worktree that lives inside a real repository: the parent repo is snapshotted, rc=0."""
    repo = tmp_path / 'wroom-platform'
    repo.mkdir()
    _git(repo, 'init', '-q')
    (repo / 'README.md').write_text('parent\n', encoding='utf-8')
    work = _orphan_worktree(repo / 'wt' / 'fix404-offre')
    (work / 'written.txt').write_text('P2_FILE_WRITTEN', encoding='utf-8')

    with caplog.at_level(logging.WARNING):
        taken = _manager().ensure_checkpoint(str(work), 'before write_file')

    assert taken is True
    refs = subprocess.run(['git', 'rev-parse', '--verify', _ref_name(_project_hash(str(repo)))],
                          cwd=str(_store_path()), capture_output=True, text=True)
    assert refs.returncode == 0, refs.stderr
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any('snapshotting the parent repository' in line for line in warnings), warnings
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_a_git_failure_on_an_orphan_worktree_is_reported_as_its_cause(tmp_path, caplog):
    """The generic rc=128 line names the orphan gitdir instead of a mute ERROR with stderr only."""
    work = _orphan_worktree(tmp_path / 'fix404-offre')
    from agent.checkpoints.manager import _run_git

    with caplog.at_level(logging.WARNING):
        ok, _, _ = _run_git(['add', '-A'], _store_path(), str(work))

    assert ok is False
    lines = [r.getMessage() for r in caplog.records]
    assert any('orphan worktree' in line and 'gitdir gone' in line for line in lines), lines
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
