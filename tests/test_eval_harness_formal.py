import ast
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from eval_harness import round1
from eval_harness.evidence import atomic_json
from eval_harness.grading import compare_scb, ctrf
from eval_harness.reference_agent import ProviderError, parse_sse, pricing


@pytest.mark.parametrize('good', [True, False])
def test_ctrf_two_way_count_guard(tmp_path, good):
    path = tmp_path / 'ctrf.json'
    atomic_json(path, {'results': {'summary': {'tests': 2, 'passed': 1, 'failed': 1 if good else 0,
                                              'skipped': 0, 'pending': 0, 'other': 0},
                                  'tests': [{'name': 'retained', 'status': 'passed'}, {'name': 'new', 'status': 'failed'}]}})
    if good:
        assert ctrf(path)['tests'] == [['new', 'failed'], ['retained', 'passed']]
    else:
        with pytest.raises(ValueError, match='Incomplete CTRF'):
            ctrf(path)


def test_unapproved_parity_blocks_paid_provider(tmp_path, monkeypatch):
    atomic_json(tmp_path / 'parity.json', {'status': 'FAIL'})
    monkeypatch.setattr(round1, 'Meter', lambda *a: pytest.fail('Parity failure reached paid setup'))
    with pytest.raises(ValueError, match='parity is mandatory'):
        asyncio.run(round1.live(tmp_path, {}, None, round1.ADAPTER))
    assert not (tmp_path / 'usage.json').exists()


def test_fragmented_sse_keeps_tool_arguments_and_usage():
    async def lines():
        chunks = [{'model': 'flash', 'choices': [{'delta': {'tool_calls': [{'index': 0, 'id': 'a', 'function': {'name': 'terminal', 'arguments': '{"com'}}]}}]},
                  {'choices': [{'delta': {'tool_calls': [{'index': 0, 'function': {'arguments': 'mand":"true"}'}}]}, 'finish_reason': 'tool_calls'}]},
                  {'usage': {'completion_tokens': 4}}]
        for row in chunks:
            yield 'data: ' + json.dumps(row)
        yield 'data: [DONE]'
    message, reasoning, usage, finish, model = asyncio.run(parse_sse(lines()))
    assert json.loads(message['tool_calls'][0]['function']['arguments']) == {'command': 'true'}
    assert (reasoning, usage, finish, model) == ('', {'completion_tokens': 4}, 'tool_calls', 'flash')


def test_disconnected_stream_is_not_a_valid_completion():
    async def lines():
        yield 'data: ' + json.dumps({'model': 'test', 'choices': [{'finish_reason': 'stop'}]})
    with pytest.raises(ProviderError, match='incomplete_sse'):
        asyncio.run(parse_sse(lines()))


def test_cost_requires_complete_provider_cache_breakdown():
    usage = {'prompt_tokens': 1000, 'prompt_cache_hit_tokens': 800,
             'prompt_cache_miss_tokens': 200, 'completion_tokens': 100}
    assert pricing(usage) == pytest.approx(.0001848)
    assert pricing({**usage, 'prompt_cache_hit_tokens': 799}) is None


def test_invalids_do_not_become_valid_zeros_and_no_false_gain():
    def row(case, status, score=None):
        return dict(case=case, slot=case, status=status, score=score)
    primary = dict(rows=[row('one', 'PASS', 1), row('two', 'AGENT_FAIL', 0), row('three', 'PROVIDER_ERROR')],
                   elapsed_seconds=60, concurrency=3, residual={})
    repeats = dict(rows=[row('one', 'AGENT_FAIL', 0), row('two', 'BUDGET_STOPPED')], expected=2, residual={})
    report = round1.metrics(primary, repeats, [], ['one', 'two', 'three'])
    assert report['valid_score_rate'] == pytest.approx(2/3)
    assert report['success_rate_among_valid'] == .5
    assert report['repeats']['pass_at_2'] == 1 and report['repeats']['pass_all_2'] == 0
    assert report['repeats']['certified_noise_band'] is None


def test_checkpoint_requires_retained_and_new_assertions():
    a = dict(score=1, checks={'retained_cp1': {'tests': 13, 'passed': True}, 'new_cp2': {'tests': 12, 'passed': True}})
    assert compare_scb(a, a)
    assert not compare_scb(a, dict(score=1, checks={'new_cp2': {'tests': 12, 'passed': True}}))


def test_evalharness_package_has_no_runtime_or_legacy_imports():
    package = Path(round1.__file__).parent
    for path in package.glob('*.py'):
        for node in ast.walk(ast.parse(path.read_text('utf-8'))):
            if isinstance(node, ast.Import):
                assert all(not item.name.startswith(('agentharness', 'eval.')) for item in node.names), path
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                assert node.module != 'eval' and not node.module.startswith(('agentharness', 'eval.')), path


def test_invalidated_run_is_blocked_before_parity_or_credentials(tmp_path):
    atomic_json(tmp_path / 'live-blocked.json', {'status': 'BLOCKED_BEFORE_PAID'})
    with pytest.raises(ValueError, match='barred'):
        asyncio.run(round1.live(tmp_path, {}, None, round1.ADAPTER))


def test_thinking_sse_preserves_streamed_reasoning_for_next_tool_turn():
    async def lines():
        for row in [
            {'model': 'flash', 'choices': [{'delta': {'reasoning_content': 'r1'}}]},
            {'choices': [{'delta': {'reasoning_content': 'r2', 'tool_calls': [
                {'index': 0, 'id': 'call', 'function': {'name': 'terminal', 'arguments': '{}'}}]},
                'finish_reason': 'tool_calls'}]}, {'usage': {'completion_tokens': 12}},
        ]:
            yield 'data: ' + json.dumps(row)
        yield 'data: [DONE]'
    message, reasoning, _, _, _ = asyncio.run(parse_sse(lines()))
    assert round1.ROUTE['reasoning_effort'] == 'low' and round1.ROUTE['thinking'] == {'type': 'enabled'}
    assert message['reasoning_content'] == reasoning == 'r1r2'


def test_service_cannot_change_unified_score_or_paired_noise():
    def row(case, score):
        return {'case': case, 'status': 'PASS' if score else 'AGENT_FAIL', 'score': score}
    svc, one, two = 'nginx-request-logging', 'regex-log', 'scb-code_search'
    first = {'rows': [row(svc, 0), row(one, 1), row(two, 1)]}
    follow = {'rows': [row(svc, 1), row(one, 1), row(two, 1)]}
    r = round1.separate_scores(first, follow, [svc,one,two])
    assert r['unified_score'] == dict(scheduled=2, valid=2, passed=2, score_among_valid=1)
    assert r['unified_repeats']['usable_pairs'] == 2
    assert r['unified_repeats']['observed_abs_mean_delta'] == 0
    assert r['service_repeats'][0]['primary_score'] == 0 and r['service_repeats'][0]['repeat_score'] == 1


def test_isolated_admission_blocks_paid_client_without_passed_receipt(tmp_path, monkeypatch):
    terminal = ['nginx-request-logging', 'regex-log', *[f'terminal-{n}' for n in range(6)]]
    incremental = ['scb-code_search', 'scb-one', 'scb-two', 'scb-three']
    atomic_json(tmp_path / 'parity.json', {'status': 'PASS', 'terminal_admitted': terminal})
    atomic_json(tmp_path / 'scb-index.json', dict.fromkeys(incremental))
    atomic_json(tmp_path / 'physical-isolation.json', {})
    monkeypatch.setattr(round1, 'Meter', lambda *a: pytest.fail('Paid client opened before admission'))
    with pytest.raises(ValueError, match='separate passed admission'):
        asyncio.run(round1.live(tmp_path, {'terminal_oracle_bytes_mounted': False}, None, round1.ADAPTER))
    assert not any((tmp_path / name).exists() for name in ('traces', 'live-manifest.json', 'usage.json'))


def test_admission_rejects_material_drift_before_paid_client(tmp_path, monkeypatch):
    receipt = {'status': 'PASS', 'model_api_requests': 0, 'null_valid': 12,
               'oracle': ['a', 'b', 'c'], 'scb_null_parity': ['a', 'b', 'c', 'd'],
               'residual': {'containers': [], 'networks': [], 'volumes': []}, 'contract': {'frozen': 'old'}}
    atomic_json(tmp_path / 'isolated-admission-receipt.json', receipt)
    monkeypatch.setattr(round1, 'isolated_contract', lambda *a: {'frozen': 'new'})
    with pytest.raises(ValueError, match='incompatible'):
        round1.require_isolated_admission(tmp_path, {'terminal_oracle_bytes_mounted': False}, [])


def test_historical_scb_help_difference_never_changes_real_score_or_coverage():
    node = 'tests.test_checkpoint_1::test_help_ignores_json_flag'
    def row(nodes, *, count=36, score=0):
        return {'score': score, 'checks': {'retained_cp1': {'tests': count, 'failures': len(nodes),
                'failed_nodeids': nodes, 'errors': 0, 'skipped': 0, 'passed': False}}}
    case = 'scb-circuit_eval'
    assert round1.scb_null_parity(case, row(['foo', node, 'bar']), row(['foo', 'bar'])) == 'binary_and_suite_equivalent_legacy_help_false_positive_removed'
    assert round1.scb_null_parity(case, row(['foo', node], count=37), row(['foo'])) is None
    assert round1.scb_null_parity(case, row(['foo', node], score=1), row(['foo'])) is None
    assert round1.scb_null_parity(case, row(['foo', node, 'other']), row(['foo'])) is None
    assert round1.scb_null_parity('scb-log_query', row(['foo', node]), row(['foo'])) is None


def test_ctrf_comparison_survives_json_receipt_roundtrip(tmp_path):
    path = tmp_path / 'ctrf.json'
    atomic_json(path, {'results': {'summary': dict(tests=1, passed=0, failed=1, skipped=0, pending=0, other=0),
                                  'tests': [{'name': 'test_example', 'status': 'failed'}]}})
    assert round1.ctrf(path) == json.loads(json.dumps(round1.ctrf(path)))


def test_scb_grade_creates_output_root_without_changing_groups(tmp_path, monkeypatch):
    import eval_harness.grading as grading
    submission = tmp_path / 'solution'
    dest = tmp_path / 'isolated' / 'oracle-results'
    for cp in ('cp1', 'cp2'):
        (submission / cp).mkdir(parents=True)
    invocation = []
    def mock_grade(entry, home, snapshot, out, groups, counts, image):
        assert out.parent == dest and not out.exists()
        out.mkdir()
        invocation.append((snapshot.name, groups))
        return {g: {'passed': True} for g in groups}
    monkeypatch.setattr(grading, 'grade', mock_grade)
    result = asyncio.run(grading.scb_grade(tmp_path, submission, dest, {
        'entry': 'sample.py', 'counts': {'1': {}, '2': {}}, 'image': 'frozen'}))
    assert invocation == [('cp1', ('retained_cp1',)), ('cp2', ('retained_cp1', 'new_cp2'))]
    assert all(row['score'] == 1.0 for row in result.values())


def test_offline_meter_reassembles_large_identity_sse_and_keeps_billing(tmp_path):
    import httpx
    from eval_harness.reference_agent import Meter, PROFILES, ROUTE

    reason = '核对任务限制及边界。' * 320
    command = "cat > sample.txt <<'EOF'\n" + 'sample output ✓\n' * 1900 + 'EOF'
    arguments = json.dumps({'command': command}, ensure_ascii=False)
    usage = {'prompt_tokens': 1000, 'prompt_cache_hit_tokens': 800, 'prompt_cache_miss_tokens': 200,
             'completion_tokens': 3950, 'total_tokens': 4950}
    metadata = {'id': 'same-chunk-id-' * 6, 'object': 'chat.completion.chunk', 'created': 1795700000,
                'system_fingerprint': 'fp_' + 'a' * 60, 'model': ROUTE['model']}
    events = [{**metadata, 'choices': [{'index': 0, 'delta': {'role': 'assistant', 'reasoning_content': ''}, 'finish_reason': None}]}]
    for i in range(0, len(reason), 6):
        events.append({**metadata, 'choices': [{'index': 0, 'delta': {'reasoning_content': reason[i:i+6]}, 'finish_reason': None}]})
    for i in range(0, len(arguments), 12):
        call = {'index': 0, 'function': {'arguments': arguments[i:i+12]}}
        if i == 0:
            call.update(id='call_example', type='function')
            call['function']['name'] = 'terminal'
        events.append({**metadata, 'choices': [{'index': 0, 'delta': {'tool_calls': [call]}, 'finish_reason': None}]})
    events.extend([{**metadata, 'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'tool_calls'}]},
                   {**metadata, 'choices': [], 'usage': usage}])
    old_counter = sum(len(json.dumps(e, ensure_ascii=False)) for e in events)
    assert old_counter > 1_000_000  # old parser cut off at 512,000 raw JSON chars
    wire = (''.join('data: ' + json.dumps(e, ensure_ascii=False) + '\r\n\r\n' for e in events)
            + 'data: [DONE]\r\n\r\n').encode('utf-8')

    class Replay(httpx.AsyncByteStream):
        async def __aiter__(self):
            for offset in range(0, len(wire), 643):
                yield wire[offset:offset+643]

    async def mock_provider(request):
        assert request.headers['accept-encoding'] == 'identity'
        body = json.loads(request.content)
        assert body['model'] == ROUTE['model'] and body['reasoning_effort'] == 'low' and body['stream'] is True
        assert body['max_tokens'] == 16_384
        return httpx.Response(200, headers={'content-type': 'text/event-stream'}, stream=Replay())

    credential = tmp_path / 'mock-credential.json'
    atomic_json(credential, {'base_url': ROUTE['base_url'], 'model': ROUTE['model'], 'api_key': 'offline-only'})
    ledger = tmp_path / 'usage.json'

    async def run():
        meter = Meter(ledger, credential)
        await meter.client.aclose()
        async with httpx.AsyncClient(transport=httpx.MockTransport(mock_provider), headers={'Accept-Encoding': 'identity'}) as client:
            meter.client = client
            return await meter.call([{'role': 'user', 'content': 'fixture'}], 'offline', profile=PROFILES['standard'])

    message, thinking, reported_usage, finish, model = asyncio.run(run())
    assert message['reasoning_content'] == thinking == reason
    assert json.loads(message['tool_calls'][0]['function']['arguments']) == {'command': command}
    assert (reported_usage, finish, model) == (usage, 'tool_calls', ROUTE['model'])
    recorded, = json.loads(ledger.read_text('utf-8'))
    assert recorded['state'] == 'OK' and recorded['usage'] == usage
    assert recorded['peak_usd'] == pytest.approx(pricing(usage))


@pytest.mark.parametrize(('key','chunks','error'), [
    ('sse_line_bytes', [b'data:', b'0123456789'], 'response_line_limit'),
    ('sse_wire_bytes', [b':123\n', b':456\n', b':789\n'], 'response_size_limit'),
    ('sse_content_bytes', [b'data: {"choices":[{"delta":{"reasoning_content":"1234567"}}]}\n',
                           b'data: {"choices":[{"delta":{"content":"8901"}}]}\n'], 'response_content_limit'),
])
def test_sse_oom_guards_are_independent(key, chunks, error, monkeypatch):
    from eval_harness.reference_agent import LIMITS, bounded_sse_lines
    monkeypatch.setitem(LIMITS, key, 10)

    async def replay():
        for chunk in chunks:
            yield chunk

    with pytest.raises(ProviderError, match=error):
        asyncio.run(parse_sse(bounded_sse_lines(replay())))



def test_task_profile_contract_is_static_and_excludes_only_service_from_scoring(tmp_path):
    terminal = ['nginx-request-logging', *[f'terminal-{n}' for n in range(7)]]
    incremental = [f'scb-{n}' for n in range(4)]
    atomic_json(tmp_path / 'parity.json', {'status': 'PASS', 'terminal_admitted': terminal})
    atomic_json(tmp_path / 'scb-index.json', dict.fromkeys(incremental))
    selected = round1.selected_cases(tmp_path)
    lock = round1.task_profile_contract(tmp_path, selected)
    assert lock['version'] == 'task-tiered-v1'
    assert lock['task_tiers'] == {**dict.fromkeys(terminal, 'standard'), **dict.fromkeys(incremental, 'incremental')}
    assert lock['profiles'] == {
        'standard': dict(request_total_seconds=180, calls_per_stage=24, stages=1, output_tokens=16384),
        'incremental': dict(request_total_seconds=180, calls_per_stage=20, stages=2, output_tokens=16384),
    }
    assert lock['shared_limits']['read_idle_seconds'] == 60
    assert lock['shared_limits']['task_seconds'] == 330
    assert lock['repeated_tool_error']['consecutive_failures'] == 3
    assert round1.SERVICES == {'nginx-request-logging'}
    lock['profiles']['incremental']['calls_per_stage'] = 99
    assert round1.task_profile_contract(tmp_path, selected)['profiles']['incremental']['calls_per_stage'] == 20


@pytest.mark.parametrize(('tier', 'failure'), [('standard', 'request_total_timeout'), ('incremental', 'ReadTimeout')])
def test_meter_has_distinct_idle_and_total_timeouts(tmp_path, monkeypatch, tier, failure):
    import httpx
    from eval_harness.reference_agent import Meter, PROFILES, ROUTE

    credential = tmp_path / 'offline.json'
    atomic_json(credential, {'base_url': ROUTE['base_url'], 'model': ROUTE['model'], 'api_key': 'offline'})
    ledger = tmp_path / 'usage.json'
    real_timeout = asyncio.timeout
    budgets = []

    class Replay(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b':heartbeat\n\n'
            if failure == 'ReadTimeout':
                raise httpx.ReadTimeout('simulated idle stream')
            await asyncio.sleep(10)

    async def mock_provider(request):
        assert request.extensions['timeout']['read'] == 60
        assert json.loads(request.content)['max_tokens'] == 16384
        return httpx.Response(200, headers={'content-type': 'text/event-stream'}, stream=Replay())

    def scaled_timeout(seconds):
        budgets.append(seconds)
        return real_timeout(.02)

    async def replay():
        meter = Meter(ledger, credential)
        await meter.client.aclose()
        async with httpx.AsyncClient(transport=httpx.MockTransport(mock_provider), timeout=meter.client.timeout) as client:
            meter.client = client
            monkeypatch.setattr(asyncio, 'timeout', scaled_timeout)
            with pytest.raises(ProviderError, match=failure):
                await meter.call([{'role': 'user', 'content': 'offline'}], 'fixture', profile=PROFILES[tier])

    asyncio.run(replay())
    assert budgets == [180]
    recorded, = json.loads(ledger.read_text('utf-8'))
    assert (recorded['state'], recorded['reason'], recorded['http_status'], recorded['usage']) == ('PROVIDER_ERROR', failure, 200, None)


def test_reference_agent_stops_on_third_identical_error_and_keeps_grader_evidence(tmp_path, monkeypatch):
    from eval_harness.reference_agent import METERS, PROFILES, ReferenceAgent

    class OfflineMeter:
        calls = 0
        async def call(self, messages, slot, *, profile):
            self.calls += 1
            assert profile is PROFILES['standard']
            tool = {'id': str(self.calls), 'function': {'name': 'terminal', 'arguments': '{"command":"false"}'}}
            return {'role': 'assistant', 'tool_calls': [tool]}, '', None, 'tool_calls', 'offline'

    meter = OfflineMeter()
    monkeypatch.setitem(METERS, 'offline', meter)
    agent_dir = tmp_path / 'agent'
    agent_dir.mkdir()
    agent = ReferenceAgent(logs_dir=agent_dir, ledger='offline', evidence=tmp_path,
                           task_tiers={'case': 'standard'}, task_dir=tmp_path / 'case')
    execs = 0

    async def exec_tool(*args, **kwargs):
        nonlocal execs
        execs += 1
        return SimpleNamespace(stdout='failure\n[EVAL_EXIT:1]', return_code=0)

    asyncio.run(agent.run('offline', SimpleNamespace(exec=exec_tool), SimpleNamespace()))
    assert execs == meter.calls == 3
    assert not (tmp_path / 'invalid.json').exists()
    out = tmp_path / 'verifier'
    out.mkdir()
    atomic_json(out / 'ctrf.json', {'results': {'summary': {'tests': 1, 'passed': 1, 'failed': 0,
            'skipped': 0, 'pending': 0, 'other': 0}, 'tests': [{'name': 'output', 'status': 'passed'}]}})
    label, score, reason, checks = round1.classify_trial(tmp_path, 'case', 1, None)
    assert (label, score, reason) == ('AGENT_FAIL', 0, 'repeated_identical_tool_error')
    assert checks['summary']['passed'] == 1
    assert round1.classify_trial(tmp_path, 'case', None, 'VerifierTimeout')[:3] == ('ENV_OR_GRADER_ERROR', None, 'VerifierTimeout')


@pytest.mark.parametrize(('tier', 'expected'), [('standard', [24]), ('incremental', [20, 20])])
def test_profile_call_limits_and_stable_success_do_not_trigger_breaker(tmp_path, monkeypatch, tier, expected):
    from eval_harness.reference_agent import METERS, PROFILES, ReferenceAgent

    class OfflineMeter:
        starts = []
        async def call(self, messages, slot, *, profile):
            assert profile is PROFILES[tier]
            if len(messages) == 2:
                self.starts.append(0)
            self.starts[-1] += 1
            if tier == 'incremental' and self.starts[-1] == 20 and len(self.starts) == 1:
                return {'role': 'assistant'}, '', None, 'stop', 'offline'
            tool = {'id': str(len(messages)), 'function': {'name': 'terminal', 'arguments': '{"command":"true"}'}}
            return {'role': 'assistant', 'tool_calls': [tool]}, '', None, 'tool_calls', 'offline'

    async def exec_tool(*args, **kwargs):
        return SimpleNamespace(stdout='\n[EVAL_EXIT:0]', return_code=0)

    async def download_file(source, target):
        target.write_text('offline snapshot', 'utf-8')

    meter = OfflineMeter()
    monkeypatch.setitem(METERS, 'offline', meter)
    traces = tmp_path / 'traces'
    traces.mkdir()
    agent_dir = tmp_path / 'agent'
    agent_dir.mkdir()
    atomic_json(tmp_path / 'scb-index.json', {'case': {'entry': 'file.py', 'cp2_instruction': 'checkpoint 2'}})
    agent = ReferenceAgent(logs_dir=agent_dir, ledger='offline', evidence=traces,
                           task_tiers={'case': tier}, task_dir=tmp_path / 'case')
    asyncio.run(agent.run('offline', SimpleNamespace(exec=exec_tool, download_file=download_file), SimpleNamespace()))
    assert meter.starts == expected
    assert not (tmp_path / 'agent-stop.json').exists()
    assert json.loads((tmp_path / 'invalid.json').read_text('utf-8')) == {'invalid': 'BUDGET_STOPPED', 'reason': 'model_call_limit'}


@pytest.mark.parametrize(('output', 'truncated', 'transport_exit'), [
    ('error\n[EVAL_EXIT:0]', False, 0), ('error\n[EVAL_EXIT:1]', True, 0),
    ('error\n[EVAL_EXIT:1]', False, 1), ('error', False, 0),
])
def test_loop_signature_requires_complete_confirmed_shell_error(output, truncated, transport_exit):
    from eval_harness.reference_agent import error_signature
    assert error_signature('cmd', dict(output=output, truncated=truncated, transport_exit=transport_exit)) is None
