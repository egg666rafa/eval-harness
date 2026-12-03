from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path

import pytest

from eval_harness.v2.admission import (
    AdmissionError,
    DEV_SPLIT,
    LedgerEntry,
    TEST_SPLIT,
    run_development_admission,
)
from eval_harness.v2.file_delivery import FileDeliveryError


ROOT = Path(__file__).absolute().parents[1]
FIXTURE = ROOT / 'eval_harness/v2/release_fixtures/markdown_controls.json'
FIXTURE_SHA256 = '362591e080140666baa323fcd7d06f566fa52fdb3806f431173762ab75987a1b'
DEV = LedgerEntry('markdown', 'synthetic-markdown', DEV_SPLIT, FIXTURE_SHA256, FIXTURE)
RUNNER = ['trusted-file-delivery-runner']
ORACLE = 'compliant-patch'
NULL = 'null-candidate'
KNOWN_WRONG = 'public-pass-hidden-fail'


def digest(data):
    return sha256(data).hexdigest()


def canonical(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def fixture_runner(argv, raw):
    """Offline protocol double for just the three known one-line patches; no exec."""
    assert argv == RUNNER
    req = json.loads(raw)
    assert req['mode'] == 'patch'
    baseline = {name: digest(text.encode('utf-8')) for name, text in req['baseline'].items()}
    removed, added = req['patch'].splitlines()[5:7]
    assert removed == '-ordered = rows'
    implementations = {
        ORACLE: ('+ordered = sorted(rows, key=lambda row: (-row["score"], row["title"]))',
                 lambda rows: sorted(rows, key=lambda row: (-row['score'], row['title']))),
        NULL: ('+ordered = list(rows)', list),
        KNOWN_WRONG: ('+ordered = sorted(rows, key=lambda row: -row["score"])',
                      lambda rows: sorted(rows, key=lambda row: -row['score'])),
    }
    new_line, rank = implementations[req['id']]
    assert added == new_line
    entry = req['entry']
    candidate_text = req['baseline'][entry].replace(removed[1:], added[1:])
    candidate = {**baseline, entry: digest(candidate_text.encode('utf-8'))}
    assert req['plan']['baseline_sha256'] == digest(canonical(baseline))
    assert req['plan']['check_ids'] == sorted(req['hidden_cases'])
    checks = [{'id': key, 'passed': [row['title'] for row in rank(rows)] == expected}
              for key, (rows, expected) in req['hidden_cases'].items()]
    public = req['public_cases']
    if public:
        assert all([row['title'] for row in rank(rows)] == expected for rows, expected in public.values())
    passed = all(check['passed'] for check in checks)
    return canonical({
        'schema': 'file-delivery-receipt/v1', 'request_sha256': digest(raw),
        'scenario_id': req['id'], 'model_requests': 0, 'status': 'PASS' if passed else 'FAIL',
        'reason': 'host_checks_completed' if passed else 'hidden_checks_failed', 'phase': 'hidden',
        'baseline_sha256': digest(canonical(baseline)), 'candidate_sha256': digest(canonical(candidate)),
        'plan_sha256': digest(canonical(req['plan'])), 'diff': [{
            'path': f'work/{entry}', 'action': req['action'],
            'before_sha256': baseline[entry], 'sha256': candidate[entry],
        }], 'checks': checks, 'cleanup_confirmed': True, 'public_status': 'PASS' if public else None,
    })


def never_invoke(*args):
    pytest.fail('Runtime protocol must not be invoked')


def protect_paths(monkeypatch, *paths):
    """Assert protected paths are not even inspected, independently of their bytes."""
    def guard(original):
        def checked(path, *args, **kwargs):
            assert path not in paths, 'protected material was accessed'
            return original(path, *args, **kwargs)
        return checked

    for method in ('open', 'stat', 'lstat', 'resolve'):
        monkeypatch.setattr(Path, method, guard(getattr(Path, method)))


def test_admits_registered_dev_only_and_pins_each_verified_receipt(tmp_path, monkeypatch):
    sentinel = tmp_path / 'decoy.json'
    sentinel_bytes = b'Test sentinel, not a development bundle'
    sentinel.write_bytes(sentinel_bytes)
    test = LedgerEntry('only-test', 'separate-family', TEST_SPLIT, digest(sentinel_bytes), sentinel)
    protect_paths(monkeypatch, sentinel)
    dev = replace(DEV, variant_id='patched')
    out = tmp_path / 'out'
    calls = []

    def invoke(argv, raw):
        request = json.loads(raw)
        assert request['split'] == DEV_SPLIT and request['dataset_id'] == 'synthetic-markdown-rank-controls-v1'
        assert sentinel_bytes not in raw
        calls.append(request['id'])
        return fixture_runner(argv, raw)

    result = run_development_admission([test, dev], dev.case_id, out, RUNNER, variant_id='patched', invoke=invoke)
    assert calls == [ORACLE, NULL, KNOWN_WRONG]
    stored = (out / 'admission.json').read_bytes()
    assert result == json.loads(stored)
    assert sentinel_bytes not in stored and str(sentinel).encode() not in stored
    assert {key: result[key] for key in ('schema', 'admitted', 'case_id', 'variant_id', 'source_family',
                                        'split', 'bundle_sha256')} == {
        'schema': 'evalharness-admission-v1', 'admitted': True, 'case_id': dev.case_id,
        'variant_id': 'patched', 'source_family': dev.source_family, 'split': 'development-only',
        'bundle_sha256': FIXTURE_SHA256,
    }
    assert digest(FIXTURE.read_bytes()) == FIXTURE_SHA256
    for role, scenario_id, status in [('oracle', ORACLE, 'PASS'), ('null', NULL, 'FAIL'),
                                      ('known_wrong', KNOWN_WRONG, 'FAIL')]:
        control = result['control_verdicts'][role]
        assert control['scenario_id'] == scenario_id and control['accepted'] is True
        assert control['status'] == control['expected_status'] == status
        receipt_bytes = (out / control['receipt']).read_bytes()
        assert control['receipt'].startswith('file_delivery/')
        assert digest(receipt_bytes) == control['receipt_sha256']
        receipt = json.loads(receipt_bytes)
        assert receipt['scenario_id'] == scenario_id and receipt['phase'] == 'hidden'
        assert receipt['cleanup_confirmed'] is True and receipt['model_requests'] == 0
        assert any(check['passed'] == (status == 'PASS') for check in receipt['checks'])
    assert (out / 'file_delivery/summary.json').is_file()


@pytest.mark.parametrize('case_id,variant_id', [('only-test', 'default'), ('not-listed', 'default'),
                                              ('only-test', 'test-variant'), ('markdown', 'not-listed')])
def test_unregistered_or_test_case_variant_never_opens_payload(tmp_path, monkeypatch, case_id, variant_id):
    sentinel = tmp_path / 'sentinel.json'
    test = LedgerEntry('only-test', 'separate-family', TEST_SPLIT, '1' * 64, sentinel)
    other = replace(test, variant_id='test-variant')
    protect_paths(monkeypatch, FIXTURE, sentinel)
    out = tmp_path / 'out'
    with pytest.raises(AdmissionError, match='^case_variant_not_registered_for_development$'):
        run_development_admission([DEV, test, other], case_id, out, RUNNER, variant_id=variant_id,
                                  invoke=never_invoke)
    assert not out.exists()


def test_selects_exact_registered_variant_not_first_case_match(tmp_path, monkeypatch):
    other_path = tmp_path / 'other.json'
    other = replace(DEV, artifact_path=other_path, artifact_sha256='1' * 64, variant_id='other')
    protect_paths(monkeypatch, other_path)
    result = run_development_admission([other, DEV], DEV.case_id, tmp_path / 'out', RUNNER,
                                       invoke=fixture_runner)
    assert result['admitted'] is True
    assert result['variant_id'] == 'default'


def test_rejects_duplicate_case_variant_before_opening(tmp_path, monkeypatch):
    protect_paths(monkeypatch, FIXTURE)
    with pytest.raises(AdmissionError, match='^duplicate_case_variant$'):
        run_development_admission([DEV, DEV], DEV.case_id, tmp_path / 'out', RUNNER, invoke=never_invoke)


def test_ledger_wide_family_overlap_blocks_before_any_payload_access(tmp_path, monkeypatch):
    dev_decoy = tmp_path / 'dev-decoy.json'
    test_decoy = tmp_path / 'test-decoy.json'
    rows = [DEV, LedgerEntry('other-dev', 'leaky-family', DEV_SPLIT, '1' * 64, dev_decoy),
            LedgerEntry('other-test', 'leaky-family', TEST_SPLIT, '2' * 64, test_decoy)]
    protect_paths(monkeypatch, FIXTURE, dev_decoy, test_decoy)
    out = tmp_path / 'out'
    with pytest.raises(AdmissionError, match='^source_family_crosses_splits$'):
        run_development_admission(rows, DEV.case_id, out, RUNNER, invoke=never_invoke)
    assert not out.exists()


def test_case_variants_cannot_cross_splits_by_relabeling_family(tmp_path, monkeypatch):
    sentinel = tmp_path / 'test-shadow.json'
    shadow = LedgerEntry(DEV.case_id, 'different-family', TEST_SPLIT, '2' * 64, sentinel, 'alternate')
    protect_paths(monkeypatch, FIXTURE, sentinel)
    with pytest.raises(AdmissionError, match='^case_crosses_splits$'):
        run_development_admission([DEV, shadow], DEV.case_id, tmp_path / 'out', RUNNER, invoke=never_invoke)


@pytest.mark.parametrize('alias_kind', ['digest', 'path', 'windows-case'])
def test_test_artifact_alias_is_blocked_using_metadata_only(tmp_path, monkeypatch, alias_kind):
    sentinel = tmp_path / 'Not-Accessed.json'
    pin = '1' * 64
    if alias_kind == 'digest':
        pin = FIXTURE_SHA256
    elif alias_kind == 'path':
        sentinel = FIXTURE.parent / 'nonexistent' / '..' / FIXTURE.name
    elif os.name == 'nt':
        sentinel = Path(str(FIXTURE).swapcase())
    else:
        pytest.skip('case-insensitive Windows path identity')
    test = LedgerEntry('other-test', 'distinct-family', TEST_SPLIT, pin, sentinel)
    protect_paths(monkeypatch, FIXTURE, sentinel)
    with pytest.raises(AdmissionError, match='^artifact_crosses_splits$'):
        run_development_admission([DEV, test], DEV.case_id, tmp_path / 'out', RUNNER, invoke=never_invoke)


def test_bundle_must_be_pinned_and_only_contain_the_three_controls(tmp_path):
    out = tmp_path / 'out'
    with pytest.raises(FileDeliveryError, match='^bundle_sha256_mismatch$'):
        run_development_admission([replace(DEV, artifact_sha256='0' * 64)], DEV.case_id, out, RUNNER,
                                  invoke=never_invoke)
    bundle = json.loads(FIXTURE.read_bytes())
    bundle['scenarios'].append({**bundle['scenarios'][0], 'id': 'unapproved-scenario'})
    path = tmp_path / 'extra.json'
    raw = canonical(bundle)
    path.write_bytes(raw)
    with pytest.raises(AdmissionError, match='^invalid_control_scenario_set$'):
        run_development_admission([replace(DEV, artifact_path=path, artifact_sha256=digest(raw))],
                                  DEV.case_id, out, RUNNER, invoke=never_invoke)
    assert not out.exists()


@pytest.mark.parametrize('status,phase,cleanup', [
    ('PASS', 'hidden', True),  # A mistakenly passing known-wrong is evidence against admission.
    ('ERROR', 'hidden', True),
    ('VIOLATION', 'hidden', True),
    ('FAIL', 'public', True),
    ('FAIL', 'hidden', False),
    ('FAIL', 'hidden', None),
])
def test_negative_requires_clean_hidden_zero_not_merely_nonpass(tmp_path, status, phase, cleanup):
    def invoke(argv, raw):
        receipt = json.loads(fixture_runner(argv, raw))
        if receipt['scenario_id'] == KNOWN_WRONG:
            receipt.update(status=status, phase=phase, cleanup_confirmed=cleanup)
            if phase == 'public':
                receipt.update(checks=[], public_status=status)
            if status == 'PASS':
                for check in receipt['checks']:
                    check['passed'] = True
        return canonical(receipt)

    out = tmp_path / 'out'
    result = run_development_admission([DEV], DEV.case_id, out, RUNNER, invoke=invoke)
    assert result['admitted'] is False and result['reason'] == 'control_expectations_not_met'
    controls = result['control_verdicts']
    assert controls['oracle']['accepted'] is controls['null']['accepted'] is True
    assert controls['known_wrong']['accepted'] is False and controls['known_wrong']['status'] == status
    assert json.loads((out / 'admission.json').read_bytes()) == result


def test_malformed_runtime_reply_is_explicit_denial_not_scored(tmp_path):
    out = tmp_path / 'out'
    result = run_development_admission([DEV], DEV.case_id, out, RUNNER, invoke=lambda *_: b'tainted-payload')
    assert result['admitted'] is False and result['reason'] == 'file_delivery_rejected'
    assert all(control['accepted'] is False and control['status'] is None and control['receipt'] is None
               and control['receipt_sha256'] is None for control in result['control_verdicts'].values())
    assert b'tainted-payload' not in (out / 'admission.json').read_bytes()
    assert not (out / 'file_delivery').exists()
