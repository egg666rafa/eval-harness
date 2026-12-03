"""A replayed target failure goes through triage, fixture intake and both quality gates."""
import json
import socket

from eval_harness.v2.platform.adapters import ReplayAdapter, TargetRequest
from eval_harness.v2.platform.judge import evaluate
from eval_harness.v2.platform.trace import stable_bytes
from eval_harness.v2.platform.triage_and_mutate import triage_and_mutate


def test_offline_platform_workflow(tmp_path, monkeypatch):
    def no_io(*_args, **_kwargs):
        raise AssertionError('No network or model transport in offline workflow')

    monkeypatch.setattr(socket, 'socket', no_io)
    trace_meta = {'schema': 'evalharness-trace-v1', 'run_id': 'case-run', 'harness_id': 'fixture-target',
                  'case_id': 'sorting-demo', 'source_family': 'synthetic-order',
                  'split': 'dev_expansion', 'sanitized': True}
    raw = b''.join(stable_bytes(row) + b'\n' for row in [trace_meta,
        {'seq': 1, 'kind': 'evidence', 'code': 'wrong_order', 'detail': 'Tie-break selected the wrong order'},
        {'seq': 2, 'kind': 'terminal', 'code': 'AGENT_FAIL', 'detail': ''}])
    request = TargetRequest(run_id='case-run', harness_id='fixture-target', case_id='sorting-demo',
                            source_family='synthetic-order', inputs=(), timeout_seconds=1,
                            max_input_bytes=0, max_trace_bytes=4096)
    trace = ReplayAdapter(trace_jsonl=raw).run(request).trace_jsonl
    assert trace == raw
    attribution_calls = []

    def attribution(payload):
        attribution_calls.append(payload['untrusted_evidence'][0]['seq'])
        return {'schema': 'evalharness-attribution-v1', 'findings': [
            {'phenomenon': 'wrong_order', 'root_cause': 'ordering', 'condition_events': [1],
             'suggested_assertions': ['sorted_output']}]}

    triaged = triage_and_mutate([trace, trace], work_root=tmp_path, attribution_judge=attribution)
    replayed = triage_and_mutate([trace], work_root=tmp_path, attribution_judge=attribution)
    assert attribution_calls == [1]
    assert triaged['counts'] == {'accepted': 1, 'judge_calls': 1, 'variants_written': 3, 'variants_reused': 0}
    assert replayed['counts'] == {'accepted': 0, 'judge_calls': 0, 'variants_written': 0, 'variants_reused': 3}
    generated = tmp_path / 'dev_expansion/generated'
    fixtures = [json.loads(path.read_bytes()) for path in generated.glob('*.json')]
    witness = next(fixture for fixture in fixtures if fixture['axis'] == 'input_order')
    expected = witness['expected']['sorted_labels']
    wrong = [row['name'] for row in witness['input']['rows']]
    assert wrong != expected
    rubric = {'clear': 'Explain how ties are handled in the delivery note.'}
    evidence = {'delivery': 'Within equal scores, sort labels in ascending order.'}
    notes = []

    def quality(payload, status='PASS'):
        notes.append(payload['frame'])
        return {'frame': 'quality-judge/v1', 'steps': [
            {'kind': 'assessment', 'rubric_id': 'clear', 'evidence_ids': ['delivery'],
             'rationale': 'The rule for ties is explicit.' if status == 'PASS' else 'The note does not specify a tie rule.',
             'status': status}, {'kind': 'verdict', 'status': status}]}

    hard_fail = evaluate({'exact-order': lambda: wrong == expected}, rubric, evidence, quality)
    assert hard_fail['hard_status'] == 'FAIL' and hard_fail['soft_status'] == 'UNSCORED' and not notes
    candidate = sorted(witness['input']['rows'], key=lambda row: (-row['score'], row['name']))
    hard_checks = {'exact-order': lambda: [row['name'] for row in candidate] == expected}
    soft_pass = evaluate(hard_checks, rubric, evidence, quality)
    soft_fail = evaluate(hard_checks, rubric, {'delivery': 'Sorted the data.'}, lambda payload: quality(payload, 'FAIL'))
    invalid = evaluate(hard_checks, rubric, evidence, lambda payload: {'frame': 'quality-judge/v1', 'steps': [
        {'kind': 'verdict', 'status': 'PASS'}]})
    assert soft_pass['hard_status'] == soft_fail['hard_status'] == invalid['hard_status'] == 'PASS'
    assert soft_pass['soft_status'] == 'PASS' and soft_fail['soft_status'] == 'FAIL'
    assert invalid['soft_status'] == 'UNSCORED' and invalid['soft_reason'] == 'invalid_response'
    receipt = {'attribution_calls': len(attribution_calls), 'valid_frame_quality_calls': len(notes),
               'invalid_frame_quality_calls': 1, 'model_api_requests': 0,
               'triage': triaged, 'repeat': replayed, 'decisions': {'hard_fail': hard_fail,
                   'soft_pass': soft_pass, 'soft_fail': soft_fail, 'invalid': invalid}}
    (tmp_path / 'offline-platform-evidence.json').write_text(json.dumps(receipt, indent=2) + '\n', encoding='utf-8')
