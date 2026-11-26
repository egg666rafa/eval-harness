import pytest

from eval_harness import rsi_runner
from harbor_bridge import rsi_live


def test_proposal_is_serialized_as_data_and_admitted_only_as_one_policy(tmp_path, monkeypatch):
    repo = tmp_path.resolve()
    policy = repo / rsi_live.POLICY
    policy.parent.mkdir(parents=True)
    original = '# frozen\nBENCHMARK_POLICY = (\n    "original guidance"\n)\nother = 42\n'
    policy.write_text(original, encoding='utf-8', newline='\n')
    rsi_runner.git(repo, 'init', '-b', 'main')
    rsi_runner.git(repo, 'add', '--', rsi_live.POLICY)
    rsi_runner.git(repo, '-c', 'user.name=Test', '-c', 'user.email=test@localhost', '-c', 'commit.gpgSign=false', 'commit', '-m', 'base')
    base = rsi_runner.ref(repo, 'HEAD')
    # Even syntactic Python in the model output remains literal string data.
    proposed = 'Use the official deliverable promptly.\n"; raise RuntimeError() #'
    patch = rsi_live.proposal_patch(original, proposed)
    rsi_runner.git(repo, 'apply', '--index', '-', data=patch)
    monkeypatch.setattr(rsi_runner, 'ALLOW', {rsi_live.POLICY: frozenset({rsi_live.SYMBOL})})
    assert rsi_runner.audit(repo, base)['paths'] == [rsi_live.POLICY]
    values = {}
    exec(compile(policy.read_text(encoding='utf-8'), str(policy), 'exec'), values)
    assert values['BENCHMARK_POLICY'] == proposed and values['other'] == 42


def row(score, cost, status=None):
    return {'score': score, 'cost_nano_usd': cost, 'status': status or ('PASS' if score == 1 else 'AGENT_FAIL')}


@pytest.mark.parametrize('target,guard,result', [
    (row(1, 200), row(1, 86), True),
    (row(1, 201), row(1, 86), False),
    (row(1, 200), row(0, 86), False),
    (row(1, None), row(1, 86), False),
    (row(None, 200, 'BUDGET_STOPPED'), row(1, 86), False),
])
def test_only_valid_target_gain_without_per_case_cost_or_guard_regression_promotes(target, guard, result):
    key, control = rsi_live.CASES
    assert rsi_live.qualifies({'baseline': {key: row(0, 200), control: row(1, 86)},
                              'candidate': {key: target, control: guard}}) is result
    assert not rsi_live.qualifies(None)
