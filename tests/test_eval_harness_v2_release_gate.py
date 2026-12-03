import hashlib
import json
from types import SimpleNamespace

import pytest

from eval_harness.v2.release_gate import run_release


CRITICAL = ('build', 'standard', 1)
REPEAT = ('build', 'standard', 2)
OPTIONAL_NULL = ('verify', 'standard', 2)
SCORES = {
    'PASS': 1,
    'AGENT_FAIL': 0,
    'PROVIDER_ERROR': None,
    'ENV_OR_GRADER_ERROR': None,
    'BUDGET_STOPPED': None,
}
PASS_COUNTS = {
    'wins': 2, 'losses': 0, 'both_pass': 1, 'both_fail': 1,
    'invalid': 1, 'scheduled': 5, 'valid': 4,
}


def _digest(raw):
    return hashlib.sha256(raw).hexdigest()


def _key(row):
    return row['case_id'], row['variant_id'], row['repeat_id']


def _row(key, status):
    case_id, variant_id, repeat_id = key
    return dict(case_id=case_id, variant_id=variant_id, repeat_id=repeat_id,
                status=status, score=SCORES[status])


def _set_status(receipt, arm, key, status):
    evidence = next(row for row in receipt[arm]['rows'] if _key(row) == key)
    evidence.update(status=status, score=SCORES[status])


@pytest.fixture
def release():
    split = 'development-only'
    baseline_revision = 'a' * 40
    candidate_revision = 'b' * 40
    contract = dict(dataset_sha256='1' * 64, scoring_contract_sha256='2' * 64,
                    image_sha256='3' * 64, budget_sha256='4' * 64,
                    route_sha256='5' * 64, provider_profile='official-deepseek',
                    billing_mode='strict_reported')
    outcomes = {
        CRITICAL: ('PASS', 'PASS'),
        REPEAT: ('AGENT_FAIL', 'PASS'),
        ('build', 'alternate', 1): ('AGENT_FAIL', 'PASS'),
        ('verify', 'standard', 1): ('AGENT_FAIL', 'AGENT_FAIL'),
        OPTIONAL_NULL: ('ENV_OR_GRADER_ERROR', 'BUDGET_STOPPED'),
    }
    schedule = [dict(case_id=case, variant_id=variant, repeat_id=repeat,
                     critical=(case, variant, repeat) == CRITICAL)
                for case, variant, repeat in outcomes]
    admission_bytes = {
        (case, variant): json.dumps(dict(
            schema='evalharness-admission-v1', case_id=case, variant_id=variant,
            split=split, admitted=True, bundle_sha256='6' * 64,
        )).encode('utf-8')
        for case, variant in dict.fromkeys(key[:2] for key in outcomes)
    }
    plan = dict(
        schema='evalharness-release-plan-v1', split=split,
        baseline_revision=baseline_revision, candidate_revision=candidate_revision,
        vdd_checks=['unit', 'contract'], run_contract=contract,
        admissions=[dict(case_id=case, variant_id=variant, sha256=_digest(raw))
                    for (case, variant), raw in admission_bytes.items()],
        schedule=schedule, min_valid_pairs=4,
    )
    vdd = dict(schema='evalharness-vdd-v1', candidate_revision=candidate_revision,
               model_api_requests=0, checks={'unit': 'PASS', 'contract': 'PASS'})
    smoke = dict(schema='evalharness-smoke-v1', candidate_revision=candidate_revision,
                 model_api_requests=0, split=split, status='PASS')
    paired = dict(
        schema='evalharness-paired-v1', split=split,
        baseline=dict(revision=baseline_revision, run_contract=contract.copy(),
                      model_api_requests=0, cleanup_verified=True,
                      rows=[_row(key, statuses[0]) for key, statuses in outcomes.items()]),
        candidate=dict(revision=candidate_revision, run_contract=contract.copy(),
                       model_api_requests=0, cleanup_verified=True,
                       rows=[_row(key, outcomes[key][1]) for key in reversed(outcomes)]),
    )
    calls = []

    def load_admission(case_id, variant_id):
        calls.append(('admission', case_id, variant_id))
        return admission_bytes[case_id, variant_id]

    def run_smoke():
        calls.append(('smoke',))
        return smoke

    def load_pairs():
        calls.append(('pairs',))
        return paired

    def run():
        return run_release(plan, vdd, load_admission=load_admission,
                           run_smoke=run_smoke, load_pairs=load_pairs)

    return SimpleNamespace(run=run, calls=calls, plan=plan, vdd=vdd, smoke=smoke,
                           paired=paired, admission_bytes=admission_bytes)


def _assert_decision(result, decision, counts):
    assert result['decision'] == decision
    assert result['counts'] == counts
    assert isinstance(result['reasons'], list)
    assert all(isinstance(reason, str) and reason for reason in result['reasons'])
    if decision != 'PASS':
        assert result['reasons']
    assert isinstance(result['pairs'], list)
    if counts is None:
        assert result['pairs'] == []


def _admission_calls(release):
    return sorted(('admission', case, variant) for case, variant in release.admission_bytes)


def test_vdd_red_blocks_before_any_callbacks(release):
    release.vdd['checks']['contract'] = 'FAIL'

    _assert_decision(release.run(), 'BLOCKED_VDD', None)
    assert release.calls == []


def test_admission_pin_checks_raw_bytes_not_reserialized_json(release):
    pin = release.plan['admissions'][0]
    key = pin['case_id'], pin['variant_id']
    # Same parsed JSON, different bytes: this is an integrity error, not a negative vote.
    release.admission_bytes[key] += b'\n'

    with pytest.raises(ValueError):
        release.run()
    assert ('admission', *key) in release.calls
    assert all(call[0] == 'admission' for call in release.calls)


def test_pinned_rejected_admission_blocks_before_smoke_or_pairs(release):
    pin = release.plan['admissions'][0]
    key = pin['case_id'], pin['variant_id']
    receipt = json.loads(release.admission_bytes[key])
    receipt['admitted'] = False
    raw = json.dumps(receipt).encode('utf-8')
    release.admission_bytes[key] = raw
    pin['sha256'] = _digest(raw)

    _assert_decision(release.run(), 'BLOCKED_ADMISSION', None)
    assert ('admission', *key) in release.calls
    assert all(call[0] == 'admission' for call in release.calls)


def test_red_smoke_blocks_before_loading_pairs(release):
    release.smoke['status'] = 'FAIL'

    _assert_decision(release.run(), 'BLOCKED_SMOKE', None)
    assert sorted(release.calls[:-1]) == _admission_calls(release)
    assert release.calls[-1:] == [('smoke',)]


def test_pass_joins_by_case_variant_and_repeat_not_row_order(release):
    result = release.run()

    _assert_decision(result, 'PASS', PASS_COUNTS)
    assert len(result['pairs']) == PASS_COUNTS['scheduled']
    assert sorted(release.calls[:-2]) == _admission_calls(release)
    assert release.calls[-2:] == [('smoke',), ('pairs',)]


def test_critical_loss_blocks_even_with_more_wins_than_losses(release):
    _set_status(release.paired, 'candidate', CRITICAL, 'AGENT_FAIL')

    _assert_decision(release.run(), 'BLOCKED_REGRESSION',
                     PASS_COUNTS | {'losses': 1, 'both_pass': 0})


@pytest.mark.parametrize(('baseline_score_status', 'candidate_score_status'), [
    ('PASS', 'AGENT_FAIL'),
    ('AGENT_FAIL', 'PASS'),
])
def test_balanced_mixed_null_pairs_are_neither_wins_nor_losses(
    release, baseline_score_status, candidate_score_status,
):
    release.plan['min_valid_pairs'] = 3
    _set_status(release.paired, 'baseline', OPTIONAL_NULL, baseline_score_status)
    _set_status(release.paired, 'baseline', REPEAT, 'PROVIDER_ERROR')
    _set_status(release.paired, 'candidate', REPEAT, candidate_score_status)

    _assert_decision(release.run(), 'PASS', PASS_COUNTS | {'wins': 1, 'invalid': 2, 'valid': 3})


def test_extra_candidate_null_is_insufficient_even_at_valid_threshold(release):
    _set_status(release.paired, 'baseline', OPTIONAL_NULL, 'PASS')

    _assert_decision(release.run(), 'INSUFFICIENT_EVIDENCE', PASS_COUNTS)


def test_balanced_critical_null_is_insufficient_even_at_valid_threshold(release):
    release.plan['min_valid_pairs'] = 3
    _set_status(release.paired, 'baseline', CRITICAL, 'PROVIDER_ERROR')
    _set_status(release.paired, 'candidate', CRITICAL, 'PROVIDER_ERROR')

    _assert_decision(release.run(), 'INSUFFICIENT_EVIDENCE',
                     PASS_COUNTS | {'both_pass': 0, 'invalid': 2, 'valid': 3})


def test_balanced_optional_null_is_insufficient_below_valid_threshold(release):
    release.plan['min_valid_pairs'] = 5

    _assert_decision(release.run(), 'INSUFFICIENT_EVIDENCE', PASS_COUNTS)


@pytest.mark.parametrize('missing_arms', [('baseline',), ('candidate',), ('baseline', 'candidate')],
                         ids=['baseline-only', 'candidate-only', 'both'])
def test_missing_scheduled_rows_count_as_one_invalid_pair(release, missing_arms):
    release.plan['min_valid_pairs'] = 3
    for arm in missing_arms:
        release.paired[arm]['rows'] = [row for row in release.paired[arm]['rows']
                                       if _key(row) != CRITICAL]

    _assert_decision(release.run(), 'INSUFFICIENT_EVIDENCE',
                     PASS_COUNTS | {'both_pass': 0, 'invalid': 2, 'valid': 3})


@pytest.mark.parametrize('kind', ['duplicate', 'unexpected'])
def test_out_of_contract_arm_rows_raise_value_error(release, kind):
    rows = release.paired['candidate']['rows']
    rows.append(rows[0].copy() if kind == 'duplicate' else _row(('build', 'standard', 3), 'PASS'))

    with pytest.raises(ValueError):
        release.run()


@pytest.mark.parametrize('changed_arms', [('candidate',), ('baseline', 'candidate')],
                         ids=['one-arm-drift', 'both-arms-drift-from-plan'])
def test_arm_contract_must_match_pinned_plan(release, changed_arms):
    for arm in changed_arms:
        release.paired[arm]['run_contract']['budget_sha256'] = '7' * 64

    with pytest.raises(ValueError):
        release.run()
