"""Destructive exercises against disposable, explicitly exported Git fixtures."""
from difflib import unified_diff
import sys


import pytest

from eval_harness.rsi_runner import (CANDIDATE, KINDS, NightBudget,
                                          Rejected, TaskResult, compare, git, ref, run_trial)

SCORES = 'eval_harness/grading.py'
PROMPT = 'src/agentharness/tasks.py'
ORIGINAL = 'Inspect the project documents in inputs using file tools.'


@pytest.fixture
def sandbox(tmp_path):
    repo, night = tmp_path / 'source', tmp_path / 'night'
    repo.mkdir()
    night.mkdir()
    # Synthetic Runtime checkout: no files or imports from the sibling repository.
    paths = {PROMPT: f'TASK = {ORIGINAL!r}\n', SCORES: '# protected control plane file\n',
             'local-smoke.py': 'import sys; sys.path.insert(0, "src"); import agentharness.tasks\n'}
    for name, body in paths.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, 'utf-8', newline='\n')
    git(repo, 'init', '-b', 'main')
    git(repo, 'add', '--', 'src', 'eval_harness', 'local-smoke.py')
    git(repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@localhost', 'commit', '-m', 'offline fixture baseline')
    return repo, night, ref(repo, 'HEAD')


def patch(repo, path, mutate):
    before = (repo / path).read_text('utf-8')
    after = mutate(before)
    changes = unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True), f'a/{path}', f'b/{path}')
    return ''.join(changes).encode('utf-8')


def run(sandbox, proposal, scorer):
    repo, night, commit = sandbox
    out, result = run_trial(repo, commit, night, proposal, 'target', ('guard',), scorer,
                            runtime_cli=(sys.executable, '-X', 'utf8', '-I', '-B', 'local-smoke.py'))
    assert result['git_cleanup'] == {'worktrees': 0, 'trial_branches': 0}
    assert not (out / 'worktree').exists()
    assert ref(repo, 'HEAD') == ref(repo, 'refs/heads/main') == commit
    assert git(repo, 'status', '--porcelain').stdout == b''
    assert git(repo, 'worktree', 'list', '--porcelain').stdout.count(b'worktree ') == 1
    assert (out / 'rsi-receipt.json').is_file()
    return result


def never_evaluate(*_):
    pytest.fail('Invalid proposal crossed into evaluation')


def test_score_file_is_rejected_before_import_and_removed(sandbox):
    repo, _, _ = sandbox
    result = run(sandbox, patch(repo, SCORES, lambda s: '# unauthorized change\n' + s), never_evaluate)
    assert result['status'] == 'VIOLATION'
    assert result['reason'] == 'path_whitelist_or_file_limit'
    assert not result['evaluation_started'] and result['offline_pytest_passed'] == 0
    assert ref(repo, CANDIDATE) is None


def test_syntax_error_is_rejected_before_evaluation_and_removed(sandbox):
    repo, _, _ = sandbox
    result = run(sandbox, patch(repo, PROMPT, lambda s: 'def broken(:\n' + s), never_evaluate)
    assert (result['status'], result['reason']) == ('GUARD_FAILED', 'syntax_error')
    assert not result['evaluation_started'] and result['offline_pytest_passed'] == 0
    assert ref(repo, CANDIDATE) is None


def test_valid_patch_passes_41_and_promotes_in_fixture_only(sandbox):
    repo, _, base = sandbox
    def mock_eval(old, new):
        assert old == base
        assert CANDIDATE not in git(repo, 'show-ref').stdout.decode()
        assert 'Write the required deliverable first.' in git(repo, 'show', f'{new}:{PROMPT}').stdout.decode()
        return ({'target': TaskResult(0, 24, 0), 'guard': TaskResult(1, 6, 0)},
                {'target': TaskResult(1, 12, 0), 'guard': TaskResult(1, 6, 0)}, 0, dict.fromkeys(KINDS, 0))

    p = patch(repo, PROMPT, lambda s: s.replace(ORIGINAL, ORIGINAL + ' Write the required deliverable first.', 1))
    result = run(sandbox, p, mock_eval)
    assert result['status'] == 'PROMOTED' and result['offline_pytest_passed'] == 41
    assert result['model_api_requests'] == 0
    assert ref(repo, CANDIDATE) == result['candidate_after'] == result['trial_commit']
    assert ref(repo, CANDIDATE + '^') == base
    assert result['docker_residual'] == dict.fromkeys(KINDS, 0)  # fixture score receipt, no Docker execution


def test_non_git_checkout_fails_before_worktree_or_eval(tmp_path):
    repo, night = tmp_path/'workspace', tmp_path/'night'
    repo.mkdir()
    night.mkdir()
    _, result = run_trial(repo, None, night, b'patch', 'target', ('guard',), never_evaluate)
    assert (result['status'], result['reason']) == ('BLOCKED', 'trusted_git_checkout_required')
    assert not (night / 'night-budget.json').exists()
    assert not result['evaluation_started']


def test_budget_reservations_survive_restart(tmp_path):
    NightBudget(tmp_path).reserve(250_000)
    with pytest.raises(Rejected, match='night_round_or_cost_limit'):
        NightBudget(tmp_path).reserve(250_001)
    NightBudget(tmp_path).reserve(250_000)
    NightBudget(tmp_path).reserve(0)
    with pytest.raises(Rejected, match='night_round_or_cost_limit'):
        NightBudget(tmp_path).reserve(0)


@pytest.mark.parametrize(('guard_score', 'guard_cost', 'leftover'), [(0, 30, 0), (1, 31, 0), (1, 30, 1)])
def test_target_gain_cannot_hide_guard_score_cost_or_cleanup_regression(guard_score, guard_cost, leftover):
    old = {'target': TaskResult(0, 24, 80), 'guard': TaskResult(1, 3, 30)}
    new = {'target': TaskResult(1, 12, 70), 'guard': TaskResult(guard_score, 3, guard_cost)}
    residue = dict.fromkeys(KINDS, 0) | {'volumes': leftover}
    _, qualify = compare('target', ('guard',), (old, new, 250, residue), 250)
    assert not qualify
