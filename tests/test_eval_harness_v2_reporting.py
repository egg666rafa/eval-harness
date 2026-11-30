import json
from pathlib import Path

import pytest

from eval_harness.v2 import compare, result_manifest as manifests


def put(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding='utf-8')
    return path


def model(role='solver', provider='deepseek', name='deepseek-flash'):
    return {'role': role, 'provider': provider, 'model': name}


def strict_evidence(run, *, host='https://api.deepseek.com', reported='deepseek-flash', missing=False):
    route = put(run / 'live-manifest.json', {'route': {'base_url': host, 'model': 'deepseek-flash'}})
    rows = [{'model_reported': reported, 'usage': {'prompt_tokens': 17, 'completion_tokens': 3}}]
    if missing:
        rows.append({'model_reported': None, 'usage': None})
    return {'route_receipt': route, 'usage_receipt': put(run / 'usage.json', rows)}


def options(tmp_path, run_id, *, profile=manifests.OFFICIAL, mode=manifests.STRICT, passed=1, valid=2,
            dataset='frozen-dev-v1', scoring='unified-v1', models=None, missing=False):
    run = tmp_path / run_id
    receipt = put(run / 'summary.json', {'score': {'passed': passed, 'valid': valid, 'scheduled': 3}, 'cost_usd': .01})
    if models is None:
        models = [model()]
    return dict(run_id=run_id, provider_profile=profile, billing_mode=mode, models=models,
                dataset_id=dataset, scoring_contract=scoring, result_receipt=receipt,
                **(strict_evidence(run, missing=missing) if mode == manifests.STRICT else {}))


def register(tmp_path, run_id, **options_kwargs):
    return manifests.write_manifest(tmp_path / f'{run_id}-sidecar', **options(tmp_path, run_id, **options_kwargs))


def test_mixed_routes_are_only_side_by_side_and_deltas_stay_in_the_same_contract(tmp_path):
    official = register(tmp_path, 'baseline')
    candidate = register(tmp_path, 'candidate', passed=2)
    relay = register(tmp_path, 'relay', profile='relay-gpt', mode=manifests.ESTIMATED, passed=2,
                     models=[model(provider='relay', name='gpt')])
    mixed = register(tmp_path, 'dual', profile=manifests.DUAL, mode=manifests.ESTIMATED, passed=0,
                     models=[model('planner', 'relay', 'gpt'), model('executor')])
    no_valid = register(tmp_path, 'unscored', passed=0, valid=0)
    different_billing = register(tmp_path, 'estimated-official', mode=manifests.ESTIMATED)
    different_dataset = register(tmp_path, 'other-dataset', dataset='different-v1')
    different_scoring = register(tmp_path, 'other-scoring', scoring='different-v1')
    out = tmp_path / 'comparison'
    report = compare.write_comparison(out, [official.parent, relay, mixed, candidate, different_billing,
                                            different_dataset, different_scoring, no_valid])
    groups = report['groups']
    assert len(groups) == 6
    assert 'score' not in report and 'cost_usd' not in report
    strict_group = groups[0]
    assert strict_group['reference_run_id'] == 'baseline'
    assert 'score' not in strict_group and 'cost_usd' not in strict_group
    assert [(r['run_id'], r['delta_vs_group_reference_pp']) for r in strict_group['runs']] == [
        ('baseline', None), ('candidate', 50), ('unscored', None)]
    assert strict_group['runs'][2]['success_rate_among_valid'] is None
    for group in groups[1:]:
        row, = group['runs']
        assert row['delta_vs_group_reference_pp'] is None
        assert row['provider_profile'] == group['provider_profile']
        assert row['billing_mode'] == group['billing_mode']
    assert groups[2]['runs'][0]['models'] == [model('planner', 'relay', 'gpt'), model('executor')]
    assert json.loads((out / 'comparison.json').read_text(encoding='utf-8')) == report
    text = (out / 'comparison.md').read_text(encoding='utf-8')
    assert '| relay | relay-gpt | estimated_or_relay | solver: relay/gpt |' in text
    assert '| baseline | official-deepseek | strict_reported |' in text
    assert '| dual | dual-planner-executor | estimated_or_relay | planner: relay/gpt, executor: deepseek/deepseek-flash |' in text
    assert str(tmp_path / 'baseline' / 'summary.json').replace('\\', '\\\\') in text


def test_legacy_receipts_stay_visible_without_being_upgraded_or_rewritten(tmp_path):
    official = register(tmp_path, 'official')
    legacy_score = {'unified_score': {'passed': 7, 'valid': 9, 'scheduled': 11}, 'verdict': 'CONDITIONAL_PASS',
                    'provider_model_reported': 'deepseek-flash', 'total_known_window_cost_usd': .33,
                    'total_unknown_charge_requests': 0}
    raw = put(tmp_path / 'legacy-no-route' / 'report.json', legacy_score)
    old_route = put(tmp_path / 'legacy-official' / 'live-manifest.json',
                    {'route': {'base_url': 'https://api.deepseek.com', 'model': 'deepseek-flash'}})
    old_report = put(old_route.with_name('report.json'), legacy_score)
    old_rsi = put(tmp_path / 'rsi' / 'rsi-receipt.json', {
        'route': {'base_url': 'https://api.deepseek.com', 'model': 'deepseek-flash'}, 'status': 'REJECTED', 'pairs': {}})
    originals = {path: path.read_bytes() for path in (raw, old_route, old_report, old_rsi)}
    report = compare.write_comparison(tmp_path / 'legacy-compare', [official, raw.parent, old_report, old_rsi])
    no_route, verified_route = report['groups'][1:]
    assert no_route['provider_profile'] == no_route['billing_mode'] == 'unknown'
    assert verified_route['provider_profile'] == 'official-deepseek'
    assert verified_route['billing_mode'] == 'unknown' and verified_route['reference_run_id'] is None
    legacy_row, rsi_row = verified_route['runs']
    assert legacy_row['score'] == legacy_score['unified_score']
    assert legacy_row['cost_usd'] == .33
    assert rsi_row['status'] == 'REJECTED' and rsi_row['score'] is None
    assert all(row['legacy'] and row['delta_vs_group_reference_pp'] is None for row in (legacy_row, rsi_row))
    assert all(path.read_bytes() == before for path, before in originals.items())


def test_frozen_round1_receipt_can_be_explicitly_registered_and_missing_usage_is_not_zero(tmp_path):
    run = tmp_path / 'run'
    result = put(run / 'report.json', {'unified_score': {'passed': 7, 'valid': 9, 'scheduled': 11},
                 'provider_model_reported': 'deepseek-flash', 'total_known_window_cost_usd': .33,
                 'total_unknown_charge_requests': 1})
    sidecar = manifests.write_manifest(tmp_path / 'sidecar', run_id='v1-verified', models=[model()],
        provider_profile=manifests.OFFICIAL, billing_mode=manifests.STRICT, dataset_id='v1',
        scoring_contract='unified-v1', result_receipt=result, result_format=manifests.ROUND1,
        **strict_evidence(run, missing=True))
    row = compare.compare_runs([sidecar])['groups'][0]['runs'][0]
    assert row['score'] == {'passed': 7, 'valid': 9, 'scheduled': 11}
    assert row['usage_coverage'] == {'reported_requests': 1, 'total_requests': 2}
    assert row['cost_usd'] is None
    assert len(row['receipts']['result']['sha256']) == 64


@pytest.mark.parametrize(('bad', 'error'), [
    ('relay-profile', 'only verifies strict_reported'), ('spoofed-host', 'official DeepSeek route'),
    ('missing-proof', 'requires route and usage'), ('borrowed-proof', 'same run directory'),
    ('mismatched-model', 'Unexpected model'), ('dual-missing-role', 'requires exactly these model roles'),
    ('unknown-mode', 'billing_mode'), ('inconsistent-counts', 'passed <= valid')])
def test_bad_labels_evidence_and_scores_fail_before_writing(tmp_path, bad, error):
    kwargs = options(tmp_path, 'run')
    if bad == 'relay-profile':
        kwargs['provider_profile'] = 'relay-gpt'
    elif bad == 'spoofed-host':
        kwargs.update(strict_evidence(tmp_path / 'run', host='https://api.deepseek.com.relay.invalid'))
    elif bad == 'missing-proof':
        del kwargs['usage_receipt']
    elif bad == 'borrowed-proof':
        kwargs.update(strict_evidence(tmp_path / 'unrelated'))
    elif bad == 'mismatched-model':
        kwargs.update(strict_evidence(tmp_path / 'run', reported='different-model'))
    elif bad == 'dual-missing-role':
        kwargs.update(provider_profile=manifests.DUAL, billing_mode=manifests.ESTIMATED, models=[model('planner')])
    elif bad == 'unknown-mode':
        kwargs['billing_mode'] = 'unknown'
    else:
        put(kwargs['result_receipt'], {'score': {'passed': 2, 'valid': 1, 'scheduled': 3}})
    out = tmp_path / 'must-not-exist'
    with pytest.raises(ValueError, match=error):
        manifests.write_manifest(out, **kwargs)
    assert not out.exists()


def test_report_checks_receipt_digests_and_duplicate_inputs(tmp_path):
    sidecar = register(tmp_path, 'run')
    with pytest.raises(ValueError, match='more than once'):
        compare.compare_runs([sidecar, sidecar.parent])
    usage = tmp_path / 'run' / 'usage.json'
    usage.write_bytes(usage.read_bytes() + b'\n')
    with pytest.raises(ValueError, match='SHA-256 mismatch'):
        compare.compare_runs([sidecar])


def test_manifest_and_comparison_cli_write_only_to_new_output_dirs(tmp_path):
    opts = options(tmp_path, 'cli', profile='relay-gpt', mode=manifests.ESTIMATED)
    sidecar = tmp_path / 'sidecar'
    manifests.main(['--run-id', 'cli', '--model', 'solver:relay:gpt', '--provider-profile', 'relay-gpt',
                    '--billing-mode', 'estimated_or_relay', '--dataset-id', 'dev', '--scoring-contract', 'v1',
                    '--result-receipt', str(opts['result_receipt']), '--out-dir', str(sidecar)])
    out = tmp_path / 'comparison'
    compare.main([str(sidecar), '--out-dir', str(out)])
    with pytest.raises(FileExistsError):
        compare.write_comparison(out, [sidecar])
    assert (out / 'comparison.md').is_file()


def test_v2_modules_are_outside_frozen_runner_python_glob():
    package = Path(manifests.__file__).parent.parent
    assert {p.name for p in package.glob('*.py')} == {
        '__init__.py', '__main__.py', 'cache.py', 'evidence.py', 'fixture_agent.py', 'formal.py', 'formal_live.py',
        'grading.py', 'reference_agent.py', 'report.py', 'round1.py', 'rsi_runner.py', 'scb.py', 'spend_wallet.py'}
    assert Path(manifests.__file__).parent == package / 'v2'
