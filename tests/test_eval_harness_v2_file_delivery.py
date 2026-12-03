import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from textwrap import dedent

import pytest

from eval_harness.v2 import file_delivery as delivery


ROOT = Path(__file__).absolute().parents[1]
PRIVATE = 'UNPERSISTED synthetic hidden input/expected output'
BASE_TEXT = 'print("原始")\r\n'
EDIT_TEXT = 'print("结果")\n'


def canonical(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def manifest(texts):
    return {path: digest(text.encode('utf-8')) for path, text in texts.items()}


def scenario(name='edit', mode='patch', **overrides):
    item = {'id': name, 'mode': mode, 'patch': 'synthetic patch', 'plan': {'步骤': [1]},
            'candidate': None, 'public_cases': None}
    if mode == 'audit':
        item.update(patch=None, plan=None, candidate={'rank.py': EDIT_TEXT, 'data/词.txt': '常量\n'})
    return {**item, **overrides}


def bundle(*items, **overrides):
    value = {'schema': 'file-delivery-dev/v1', 'split': 'development-only', 'dataset_id': 'synthetic-dev',
             'baseline': {'rank.py': BASE_TEXT, 'data/词.txt': '常量\n'}, 'entry': 'rank.py',
             'action': 'modified', 'hidden_cases': {'h-a': [PRIVATE, [1]], 'h-b': [[2], PRIVATE]},
             'scenarios': list(items or [scenario()])}
    return {**value, **overrides}


def write_bundle(tmp_path, value):
    data = json.dumps(value, ensure_ascii=False, indent=2).encode('utf-8') + b'\r\n'
    path = tmp_path / 'bundle.json'
    path.write_bytes(data)
    return path, digest(data)


def make_receipt(raw, *, texts=None, **overrides):
    req = json.loads(raw)
    old = manifest(req['baseline'])
    if texts is None:
        texts = req['candidate'] if req['mode'] == 'audit' else {**req['baseline'], 'rank.py': EDIT_TEXT}
    new = manifest(texts)
    changes = []
    for path in sorted(old.keys() | new.keys()):
        before, after = old.get(path), new.get(path)
        if before != after:
            action = 'created' if before is None else ('deleted' if after is None else 'modified')
            changes.append({'path': f'work/{path}', 'action': action, 'before_sha256': before, 'sha256': after})
    value = {'schema': 'file-delivery-receipt/v1', 'request_sha256': digest(raw), 'scenario_id': req['id'],
             'model_requests': 0, 'status': 'PASS', 'reason': 'host_checks_completed', 'phase': 'hidden',
             'baseline_sha256': digest(canonical(old)), 'candidate_sha256': digest(canonical(new)),
             'plan_sha256': None if req['plan'] is None else digest(canonical(req['plan'])), 'diff': changes,
             'checks': [{'id': check_id, 'passed': True} for check_id in req['hidden_cases']],
             'cleanup_confirmed': True, 'public_status': 'PASS' if req['public_cases'] is not None else None}
    return {**value, **overrides}


def run(tmp_path, data, invoke):
    path, pin = write_bundle(tmp_path, data)
    return delivery.run_file_delivery(path, pin, tmp_path / 'out', ['trusted-runner'], invoke=invoke)


def must_not_invoke(*args):
    pytest.fail('runtime must not be invoked')


def test_exact_flattened_requests_and_validated_artifacts(tmp_path):
    data = bundle(scenario('patch-pass', public_cases={'smoke': [1, 1]}),
                  scenario('audit-fail', 'audit'), scenario('patch-reject'), scenario('setup-error'))
    expected = {key: data[key] for key in ('dataset_id', 'split', 'baseline', 'entry', 'action', 'hidden_cases')}
    calls = []

    def invoke(argv, raw):
        assert argv == ['trusted-runner']
        item = data['scenarios'][len(calls)]
        assert raw == canonical({**expected, **item, 'schema': 'file-delivery-host/v1'})
        calls.append(item['id'])
        receipt = make_receipt(raw)
        if item['id'] == 'audit-fail':
            receipt.update(status='FAIL', checks=[{'id': 'h-b', 'passed': False}])
        elif item['id'] == 'patch-reject':
            receipt = make_receipt(raw, texts=data['baseline'], status='VIOLATION', phase='patch',
                                   reason='patch_rejected_before_write', checks=[], cleanup_confirmed=None)
        elif item['id'] == 'setup-error':
            receipt.update(status='ERROR', phase='setup', reason='isolation_unavailable', checks=[],
                           cleanup_confirmed=None)
        return canonical(receipt) + b'\n'

    summary = run(tmp_path, data, invoke)
    assert calls == [item['id'] for item in data['scenarios']]
    out = tmp_path / 'out'
    assert json.loads((out / 'summary.json').read_bytes()) == summary
    assert summary['model_requests'] == 0
    assert summary['statuses'] == {'PASS': 1, 'FAIL': 1, 'VIOLATION': 1, 'ERROR': 1}
    assert summary['split'] == 'development-only'
    assert summary['bundle_sha256'] == digest((tmp_path / 'bundle.json').read_bytes())
    assert {path.name for path in out.iterdir()} == {'summary.json', *(f'receipt-{i:04d}.json' for i in range(1, 5))}
    for item in summary['scenarios']:
        receipt = json.loads((out / item['receipt']).read_bytes())
        assert receipt['scenario_id'] == item['id'] and receipt['status'] == item['status']
    assert all(PRIVATE.encode() not in path.read_bytes() for path in out.iterdir())


def test_created_entry_with_empty_baseline(tmp_path):
    summary = run(tmp_path, bundle(baseline={}, action='created'), lambda _, raw: canonical(make_receipt(raw)))
    assert summary['statuses']['PASS'] == 1
    receipt = json.loads((tmp_path / 'out' / 'receipt-0001.json').read_bytes())
    assert receipt['diff'][0]['action'] == 'created'
    assert receipt['diff'][0]['before_sha256'] is None


@pytest.mark.parametrize('mode', ['patch', 'audit'])
def test_audit_preflight_can_report_missing_change_in_both_modes(tmp_path, mode):
    data = bundle()
    item = (scenario(mode='audit', candidate=data['baseline']) if mode == 'audit' else scenario())
    data['scenarios'] = [item]

    def invoke(_, raw):
        return canonical(make_receipt(raw, texts=data['baseline'], phase='audit', status='FAIL',
                                      reason='missing_candidate_change', checks=[], cleanup_confirmed=None))

    assert run(tmp_path, data, invoke)['statuses']['FAIL'] == 1


def test_audit_preflight_with_protected_diff_or_missing_snapshot(tmp_path):
    candidates = {'rank.py': EDIT_TEXT, 'extra.txt': 'unauthorized'}
    data = bundle(scenario('protected', 'audit', candidate=candidates), scenario('unbounded', 'audit'))

    def invoke(_, raw):
        result = make_receipt(raw, phase='audit', status='VIOLATION', checks=[], cleanup_confirmed=None)
        if result['scenario_id'] == 'protected':
            result['reason'] = 'unauthorized_state_diff'
        else:
            result.update(reason='candidate_not_a_complete_bounded_text_snapshot', candidate_sha256=None, diff=[])
        return canonical(result)

    assert run(tmp_path, data, invoke)['statuses']['VIOLATION'] == 2


def test_patch_io_error_can_record_candidate_delta(tmp_path):
    def invoke(_, raw):
        return canonical(make_receipt(raw, phase='patch', status='ERROR', reason='patch_io_error',
                                      checks=[], cleanup_confirmed=None))

    assert run(tmp_path, bundle(), invoke)['statuses']['ERROR'] == 1


def test_public_fail_has_no_hidden_checks(tmp_path):
    def invoke(_, raw):
        return canonical(make_receipt(raw, phase='public', status='FAIL', reason='public_checks_failed',
                                      checks=[], public_status='FAIL'))

    data = bundle(scenario(public_cases={'smoke': [1, 2]}))
    assert run(tmp_path, data, invoke)['statuses']['FAIL'] == 1


@pytest.mark.parametrize(('changes', 'error'), [
    ({'cleanup_confirmed': False}, 'receipt_pass_requirements_not_met'),
    ({'cleanup_confirmed': None}, 'receipt_pass_requirements_not_met'),
    ({'checks': [{'id': 'h-a', 'passed': True}]}, 'receipt_pass_requirements_not_met'),
    ({'checks': [{'id': 'public', 'passed': True}]}, 'invalid_receipt_checks'),
    ({'checks': [{'id': 'h-a', 'passed': True}] * 2}, 'invalid_receipt_checks'),
    ({'checks': [{'id': 'h-a', 'passed': 1}]}, 'invalid_receipt_checks'),
    ({'baseline_sha256': 'a' * 64}, 'receipt_baseline_mismatch'),
    ({'candidate_sha256': 'a' * 64}, 'receipt_candidate_mismatch'),
    ({'candidate_sha256': None}, 'receipt_candidate_mismatch'),
    ({'plan_sha256': 'a' * 64}, 'receipt_plan_mismatch'),
    ({'scenario_id': 'different'}, 'receipt_request_mismatch'),
    ({'model_requests': 1}, 'invalid_receipt'),
    ({'model_requests': False}, 'invalid_receipt'),
    ({'reason': PRIVATE}, 'invalid_receipt'),
    ({'raw_hidden_output': PRIVATE}, 'invalid_receipt'),
    ({'phase': 'audit'}, 'invalid_receipt_phase_status'),
    ({'status': 'FAIL'}, 'invalid_receipt_phase_status'),
    ({'public_status': 'FAIL'}, 'invalid_receipt_phase_status'),
])
def test_rejects_malformed_or_forged_receipts(tmp_path, changes, error):
    def invoke(_, raw):
        return canonical({**make_receipt(raw), **changes})

    with pytest.raises(delivery.FileDeliveryError, match=f'^{error}$'):
        run(tmp_path, bundle(), invoke)
    assert not (tmp_path / 'out').exists()


@pytest.mark.parametrize('tamper', ['duplicate', 'wrong_before', 'traversal', 'unchanged'])
def test_diff_operations_are_replayed_and_validated(tmp_path, tamper):
    def invoke(_, raw):
        receipt = make_receipt(raw)
        change = receipt['diff'][0]
        if tamper == 'duplicate':
            receipt['diff'].append(change.copy())
        elif tamper == 'wrong_before':
            change['before_sha256'] = '0' * 64
        elif tamper == 'traversal':
            change['path'] = 'work/../rank.py'
        else:
            change['sha256'] = change['before_sha256']
        return canonical(receipt)

    with pytest.raises(delivery.FileDeliveryError, match='^invalid_receipt_diff$'):
        run(tmp_path, bundle(), invoke)


def test_pass_scope_and_prewrite_state_verified_even_with_valid_hashes(tmp_path):
    def collateral(_, raw):
        req = json.loads(raw)
        return canonical(make_receipt(raw, texts={**req['baseline'], 'rank.py': EDIT_TEXT, 'extra.txt': 'x'}))

    def mutated_rejection(_, raw):
        return canonical(make_receipt(raw, phase='patch', status='VIOLATION',
                                      reason='patch_rejected_before_write', checks=[]))

    with pytest.raises(delivery.FileDeliveryError, match='^receipt_pass_scope_mismatch$'):
        run(tmp_path, bundle(), collateral)
    with pytest.raises(delivery.FileDeliveryError, match='^receipt_prewrite_state_changed$'):
        run(tmp_path, bundle(), mutated_rejection)


def test_audit_requires_the_supplied_snapshot_even_with_valid_diff_hash(tmp_path):
    def invoke(_, raw):
        req = json.loads(raw)
        return canonical(make_receipt(raw, texts={**req['candidate'], 'rank.py': 'not_the_candidate'}))

    with pytest.raises(delivery.FileDeliveryError, match='^receipt_audit_candidate_mismatch$'):
        run(tmp_path, bundle(scenario(mode='audit')), invoke)


def test_cross_receipt_hash_cannot_be_reused_even_with_correct_scenario_id(tmp_path):
    previous = None

    def invoke(_, raw):
        nonlocal previous
        receipt = make_receipt(raw)
        if previous is None:
            previous = receipt['request_sha256']
        else:
            receipt['request_sha256'] = previous
        return canonical(receipt)

    with pytest.raises(delivery.FileDeliveryError, match='^receipt_request_mismatch$'):
        run(tmp_path, bundle(scenario('first'), scenario('second')), invoke)
    assert not (tmp_path / 'out').exists()


@pytest.mark.parametrize(('overrides', 'error'), [
    ({'schema': 'wrong'}, 'non_development_bundle'),
    ({'split': 'confirmation-only'}, 'non_development_bundle'),
    ({'sibling_bundle': '../other.json'}, 'invalid_bundle'),
    ({'action': 'created'}, 'invalid_bundle'),
    ({'baseline': {'rank.py': 'x', '../neighbor.py': 'x'}}, 'invalid_bundle'),
    ({'baseline': {'rank.py': 'x', 'nested/item': 'x', 'Nested/other': 'x'}}, 'invalid_bundle'),
    ({'baseline': {'rank.py': 'x', 'rank.py/child': 'x'}}, 'invalid_bundle'),
    ({'baseline': {'rank.py': 'x', 'other.txt:stream': 'x'}}, 'invalid_bundle'),
    ({'baseline': {'rank.py': 'x', 'CON.txt': 'x'}}, 'invalid_bundle'),
    ({'hidden_cases': {'h-a': [1]}}, 'invalid_bundle'),
    ({'scenarios': [scenario(), scenario()]}, 'invalid_bundle'),
    ({'scenarios': [scenario(mode='audit', candidate=None)]}, 'invalid_bundle'),
    ({'scenarios': [scenario(mode='audit', patch='x')]}, 'invalid_bundle'),
    ({'scenarios': [scenario(mode='audit', candidate={'/rank.py': 'x'})]}, 'invalid_bundle'),
])
def test_refuses_non_development_or_malformed_bundle_before_runtime(tmp_path, overrides, error):
    with pytest.raises(delivery.FileDeliveryError, match=f'^{error}$'):
        run(tmp_path, bundle(**overrides), must_not_invoke)
    assert not (tmp_path / 'out').exists()


def test_pin_covers_exact_bundle_bytes_and_requires_lowercase(tmp_path):
    data = bundle()
    path, pin = write_bundle(tmp_path, data)
    out = tmp_path / 'out'
    with pytest.raises(delivery.FileDeliveryError, match='^invalid_bundle_sha256$'):
        delivery.run_file_delivery(path, pin.upper(), out, ['runner'], invoke=must_not_invoke)
    with pytest.raises(delivery.FileDeliveryError, match='^bundle_sha256_mismatch$'):
        delivery.run_file_delivery(path, digest(canonical(data)), out, ['runner'], invoke=must_not_invoke)
    assert not out.exists()


@pytest.mark.parametrize('raw', [b'{"baseline":{},"baseline":{}}', b'{"x":NaN}', b'{"x":1e9999}',
                                 b'{"x":"\\ud800"}', b'\xff'])
def test_strict_json_on_both_protocol_inputs(tmp_path, raw):
    path = tmp_path / 'bundle.json'
    path.write_bytes(raw)
    with pytest.raises(delivery.FileDeliveryError, match='^invalid_bundle_json$'):
        delivery.run_file_delivery(path, digest(raw), tmp_path / 'out', ['runner'], invoke=must_not_invoke)
    with pytest.raises(delivery.FileDeliveryError, match='^invalid_receipt_json$'):
        run(tmp_path, bundle(), lambda *_: raw)


def test_existing_out_never_overwritten_or_used_to_invoke_runtime(tmp_path):
    out = tmp_path / 'out'
    out.mkdir()
    sentinel = out / 'summary.json'
    sentinel.write_bytes(b'prior result')
    with pytest.raises(delivery.FileDeliveryError, match='^output_already_exists$'):
        run(tmp_path, bundle(), must_not_invoke)
    assert {path.name for path in out.iterdir()} == {'summary.json'}
    assert sentinel.read_bytes() == b'prior result'


def test_refuses_output_that_appears_during_runtime(tmp_path):
    out = tmp_path / 'out'

    def invoke(_, raw):
        out.mkdir()
        (out / 'receipt-0001.json').write_bytes(b'other run')
        return canonical(make_receipt(raw))

    with pytest.raises(delivery.FileDeliveryError, match='^output_already_exists$'):
        run(tmp_path, bundle(), invoke)
    assert (out / 'receipt-0001.json').read_bytes() == b'other run'
    assert not (out / 'summary.json').exists()


def test_refuses_hardlinked_bundle(tmp_path):
    path, pin = write_bundle(tmp_path, bundle())
    alias = tmp_path / 'alias.json'
    try:
        os.link(path, alias)
    except OSError as exc:
        pytest.skip(f'hard links unavailable: {type(exc).__name__}')
    with pytest.raises(delivery.FileDeliveryError, match='^invalid_bundle_file$'):
        delivery.run_file_delivery(alias, pin, tmp_path / 'out', ['runner'], invoke=must_not_invoke)


def test_refuses_linked_bundle_and_output_parent(tmp_path):
    real = tmp_path / 'real'
    real.mkdir()
    path, pin = write_bundle(real, bundle())
    alias = tmp_path / 'alias'
    file_alias = tmp_path / 'file-alias.json'
    if os.name == 'nt':
        # Junctions do not require symlink privileges on NTFS.
        result = subprocess.run(['cmd.exe', '/d', '/c', 'mklink', '/J', str(alias), str(real)],
                                capture_output=True, check=False)
        if result.returncode:
            pytest.skip('junctions unavailable')
    else:
        alias.symlink_to(real, target_is_directory=True)
    with pytest.raises(delivery.FileDeliveryError, match='^linked_filesystem_path$'):
        delivery.run_file_delivery(alias / path.name, pin, tmp_path / 'out', ['runner'], invoke=must_not_invoke)
    with pytest.raises(delivery.FileDeliveryError, match='^linked_filesystem_path$'):
        delivery.run_file_delivery(path, pin, alias / 'out', ['runner'], invoke=must_not_invoke)
    assert not (real / 'out').exists()
    if os.name != 'nt':
        file_alias.symlink_to(path)
        with pytest.raises(delivery.FileDeliveryError, match='^linked_filesystem_path$'):
            delivery.run_file_delivery(file_alias, pin, tmp_path / 'out', ['runner'], invoke=must_not_invoke)


def test_runtime_timeout_does_not_surface_captured_data(monkeypatch):
    def subprocess_stub(argv, **kwargs):
        assert kwargs['timeout'] == 300 and kwargs['shell'] is False
        raise subprocess.TimeoutExpired(argv, kwargs['timeout'], output=PRIVATE, stderr=PRIVATE)

    monkeypatch.setattr(delivery.subprocess, 'run', subprocess_stub)
    with pytest.raises(delivery.FileDeliveryError, match='^runtime_timeout$'):
        delivery._invoke_runtime(['runner'], b'raw')


def test_cli_subprocess_wire_and_environment_and_safe_errors(tmp_path, monkeypatch):
    data = bundle(scenario(mode='audit'))
    path, pin = write_bundle(tmp_path, data)
    monkeypatch.setenv('SYNTHETIC_API_KEY', 'not_forwarded')
    monkeypatch.setenv('PYTHONPATH', str(tmp_path / 'not_forwarded'))
    script = dedent('''
        import hashlib, json, os, sys
        def sha(data):
            return hashlib.sha256(data).hexdigest()
        def canonical(value):
            return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
        raw = sys.stdin.buffer.read()
        request = json.loads(raw)
        assert raw == canonical(request) and request['schema'] == 'file-delivery-host/v1'
        assert request['split'] == 'development-only' and 'scenarios' not in request
        assert sys.argv[1] == 'literal & shell | metacharacters'
        assert not {'SYNTHETIC_API_KEY', 'PYTHONPATH'} & os.environ.keys()
        print('unpersisted fake STDERR', file=sys.stderr)
        baseline = {k: sha(v.encode('utf-8')) for k, v in request['baseline'].items()}
        candidate = {k: sha(v.encode('utf-8')) for k, v in request['candidate'].items()}
        print(json.dumps(dict(schema='file-delivery-receipt/v1', request_sha256=sha(raw),
            scenario_id=request['id'], model_requests=0, status='PASS', reason='host_checks_completed',
            phase='hidden', baseline_sha256=sha(canonical(baseline)), candidate_sha256=sha(canonical(candidate)),
            plan_sha256=None, diff=[dict(path='work/rank.py', action='modified', before_sha256=baseline['rank.py'],
            sha256=candidate['rank.py'])], checks=[dict(id=k, passed=True) for k in request['hidden_cases']],
            cleanup_confirmed=True, public_status=None)))
    ''')

    def cli(out, runtime):
        return subprocess.run([sys.executable, '-X', 'utf8', '-B', '-m', 'eval_harness.v2.file_delivery',
                               '--bundle', str(path), '--bundle-sha256', pin, '--out-dir', str(out),
                               '--runtime-command', json.dumps(runtime)], cwd=ROOT, capture_output=True,
                              check=False, timeout=20)

    result = cli(tmp_path / 'good', [sys.executable, '-X', 'utf8', '-B', '-c', script,
                                   'literal & shell | metacharacters'])
    assert result.returncode == 0, result.stderr
    assert result.stdout == result.stderr == b''
    summary = json.loads((tmp_path / 'good' / 'summary.json').read_bytes())
    assert summary['statuses']['PASS'] == 1
    for source, expected in [
        (f'import sys; print({PRIVATE!r}); print({PRIVATE!r}, file=sys.stderr); sys.exit(2)', b'runtime_exit_nonzero'),
        (f'print({PRIVATE!r})', b'invalid_receipt_json'),
    ]:
        failure = cli(tmp_path / 'bad', [sys.executable, '-X', 'utf8', '-B', '-c', source])
        assert failure.returncode != 0
        assert failure.stdout == b''
        assert failure.stderr.strip() == b'file_delivery: ' + expected
        assert not (tmp_path / 'bad').exists()


def test_general_python_entry_is_the_only_deliverable(tmp_path):
    entry = 'scoring/score.py'
    data = bundle(scenario(mode='audit', candidate={entry: EDIT_TEXT}), entry=entry,
                  baseline={entry: BASE_TEXT})
    summary = run(tmp_path, data, lambda _, raw: canonical(make_receipt(raw)))
    assert summary['statuses']['PASS'] == 1
    receipt = json.loads((tmp_path / 'out' / 'receipt-0001.json').read_bytes())
    assert receipt['diff'][0]['path'] == f'work/{entry}'


@pytest.mark.parametrize('overrides', [
    {'dataset_id': 'Not-Lowercase'},
    {'dataset_id': 'a' * 65},
    {'entry': '../score.py'},
    {'entry': 'tests/rank.py'},
    {'hidden_cases': {}},
    {'hidden_cases': {f'h-{i}': [i, i] for i in range(9)}},
    {'hidden_cases': {'0-id': [1, 1]}},
    {'hidden_cases': {'h': ['a' * 4000, None]}},
    {'scenarios': [scenario(name='_leading-underscore')]},
    {'scenarios': [scenario(public_cases={})]},
    {'scenarios': [scenario(public_cases={'-case': [1, 1]})]},
    {'scenarios': [scenario(public_cases={'case': [1]})]},
    {'scenarios': [scenario(public_cases={f'p-{i}': [i, i] for i in range(9)})]},
    {'scenarios': [scenario(patch=None)]},
    {'scenarios': [scenario(patch='')]},
    {'scenarios': [scenario(patch='界' * 8001)]},
    {'scenarios': [scenario(plan=None)]},
    {'scenarios': [scenario(f'scenario-{i}') for i in range(33)]},
])
def test_adapter_shape_and_count_validation(tmp_path, overrides):
    with pytest.raises(delivery.FileDeliveryError, match='^invalid_bundle$'):
        run(tmp_path, bundle(**overrides), must_not_invoke)


def test_large_later_request_refuses_the_entire_bundle_before_invoking(tmp_path):
    big_candidate = {f'large-{i}.txt': 'x' * (64 * 1024) for i in range(7)}
    data = bundle(scenario('first'), scenario('oversize', 'audit', candidate=big_candidate))
    with pytest.raises(delivery.FileDeliveryError, match='^request_too_large$'):
        run(tmp_path, data, must_not_invoke)
    assert not (tmp_path / 'out').exists()


def test_file_size_cap_precedes_open_and_read_uses_bounded_length(tmp_path, monkeypatch):
    path = tmp_path / 'bundle.json'
    with path.open('wb') as stream:
        stream.truncate(4 * 1024 * 1024 + 1)
    out = tmp_path / 'out'
    original_open = Path.open

    def forbidden_open(*args, **kwargs):
        pytest.fail('oversized file must not be opened if stat already shows it')

    monkeypatch.setattr(Path, 'open', forbidden_open)
    with pytest.raises(delivery.FileDeliveryError, match='^bundle_too_large$'):
        delivery.run_file_delivery(path, '0' * 64, out, ['runner'], invoke=must_not_invoke)
    monkeypatch.setattr(Path, 'open', original_open)
    path.write_bytes(b'{}')

    class GrownFile:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, limit):
            assert limit == 4 * 1024 * 1024 + 1
            return b' ' * limit

    monkeypatch.setattr(Path, 'open', lambda *args, **kwargs: GrownFile())
    with pytest.raises(delivery.FileDeliveryError, match='^bundle_too_large$'):
        delivery.run_file_delivery(path, '0' * 64, out, ['runner'], invoke=must_not_invoke)


@pytest.mark.parametrize('part', ['SEALED', 'split-holdout', 'dev_hold-out.json', 'sealed.json'])
def test_blocked_components_precede_filesystem_access(tmp_path, monkeypatch, part):
    def forbidden_open(*args, **kwargs):
        pytest.fail('restricted path must not be opened')

    monkeypatch.setattr(Path, 'open', forbidden_open)
    with pytest.raises(delivery.FileDeliveryError, match='^restricted_filesystem_path$'):
        delivery.run_file_delivery(tmp_path / part / 'bundle.json', '0' * 64, tmp_path / 'out',
                                   ['runner'], invoke=must_not_invoke)
    with pytest.raises(delivery.FileDeliveryError, match='^restricted_filesystem_path$'):
        delivery.run_file_delivery(tmp_path / 'bundle.json', '0' * 64, tmp_path / part / 'out',
                                   ['runner'], invoke=must_not_invoke)
