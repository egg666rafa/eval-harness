from copy import deepcopy
import json
from pathlib import Path

import pytest

from eval_harness.v2.platform.mutations import generate_variants
from eval_harness.v2.platform.trace import parse_trace, stable_bytes
from eval_harness.v2.platform.triage_and_mutate import triage_and_mutate


def trace(run_id, codes, *, status='AGENT_FAIL', harness='replay-codex', case='markdown', split='dev_expansion'):
    meta = {'schema': 'evalharness-trace-v1', 'run_id': run_id, 'harness_id': harness, 'case_id': case,
            'source_family': 'synthetic', 'split': split, 'sanitized': True}
    rows = [{'seq': i, 'kind': 'evidence', 'code': code, 'detail': detail}
            for i, (code, detail) in enumerate(codes, 1)]
    return b'\n'.join(stable_bytes(row) for row in [meta, *rows,
                     {'seq': len(rows) + 1, 'kind': 'terminal', 'code': status, 'detail': ''}]) + b'\n'


ORDER = ('wrong_order', 'expected tie ordering was not retained')
TOOL = ('bad_tool_arguments', 'dispatch was observed after schema rejection')
TIMEOUT = ('network_timeout', 'provider read deadline')


def offline_attribution(request):
    return {'schema': 'evalharness-attribution-v1', 'findings': [
        {'phenomenon': code, 'root_cause': allowed['root_cause'],
         'condition_events': [next(row['seq'] for row in request['untrusted_evidence'] if row['code'] == code)],
         'suggested_assertions': [allowed['assertion']]}
        for code, allowed in request['allowed'].items()]}


def forbidden(*args):
    pytest.fail('Unreachable model or filesystem access')


def test_intake_dedup_and_orthogonal_store_closed_loop(tmp_path, monkeypatch):
    holdout = tmp_path / 'test_holdout'
    holdout.mkdir()
    sentinel = holdout / 'sealed.jsonl'
    sentinel.write_text('untouched holdout', encoding='utf-8')
    access = []
    for method in ('open', 'stat', 'lstat', 'resolve', 'iterdir'):
        def instrument(original):
            def checked(path, *args, **kwargs):
                if path == holdout or holdout in path.parents:
                    access.append(path)
                    forbidden()
                return original(path, *args, **kwargs)
            return checked
        monkeypatch.setattr(Path, method, instrument(getattr(Path, method)))
    traces = [trace('only-timeout', [TIMEOUT], status='NETWORK_TIMEOUT'),
              trace('not-a-failure', [ORDER], status='PASS'),
              trace('first', [ORDER, TIMEOUT, TOOL]),
              trace('duplicate', [TIMEOUT, TOOL, ORDER], harness='replay-runtime'),
              trace('separate', [ORDER], case='different')]
    report = triage_and_mutate(traces, work_root=tmp_path, attribution_judge=offline_attribution)
    assert [row['disposition'] for row in report['traces']] == [
        'pure_network_timeout', 'not_a_valid_failure', 'routed_to_dev', 'duplicate', 'routed_to_dev']
    assert report['counts'] == {'accepted': 2, 'judge_calls': 2, 'variants_written': 6, 'variants_reused': 0}
    dev = tmp_path / 'dev_expansion/generated'
    rows = [json.loads(line) for line in (dev / 'badcases.jsonl').read_bytes().splitlines()]
    assert len(rows) == 2 and len(rows[0]['findings']) == 2
    assert set(rows[1]['variant_ids']) < set(rows[0]['variant_ids'])
    assert b'expected tie ordering was not retained' not in (dev / 'badcases.jsonl').read_bytes()
    assert all(json.loads(path.read_bytes())['state'] == 'pending_admission' for path in dev.glob('*.json'))
    assert not access
    previous = {path.name: path.read_bytes() for path in dev.iterdir()}
    replay = triage_and_mutate(traces, work_root=tmp_path, attribution_judge=forbidden)
    assert replay['counts'] == {'accepted': 0, 'judge_calls': 0, 'variants_written': 0, 'variants_reused': 6}
    assert previous == {path.name: path.read_bytes() for path in dev.iterdir()}
    fixture = dev / f"{rows[0]['variant_ids'][0]}.json"
    fixture.unlink()
    replay = triage_and_mutate(traces, work_root=tmp_path, attribution_judge=forbidden)
    assert replay['counts']['variants_written'] == 1 and fixture.read_bytes() == previous[fixture.name]


def test_generated_axes_and_deterministic_golden_outputs():
    variants = generate_variants('ordering')
    assert variants == generate_variants('ordering')
    assert len({v['variant_id'] for v in variants}) == 3
    rotated_rows, bigger, unicode_names = [item['input']['rows'] for item in variants]
    assert rotated_rows[-1:] + rotated_rows[:-1] == bigger[:-1]
    assert [r['score'] for r in unicode_names] == [r['score'] for r in bigger[:-1]]
    assert all(any(not char.isascii() for char in r['name']) for r in unicode_names)
    assert [item['expected']['sorted_labels'] for item in variants] == [
        ['a', 'c', 'b'], ['a', 'c', 'd', 'b'], ['あ', '界', 'é']]
    assert all([row['name'] for row in item['input']['rows']] != item['expected']['sorted_labels'] for item in variants)
    cases = generate_variants('tool_arguments')
    assert [case['input']['arguments'] for case in cases] == [
        {'format': 'celsius'}, {'city': 123, 'format': 'celsius'},
        {'city': 'Oslo', 'format': 'celsius', 'debug': True}]
    assert all(case['expected'] == {'accepted': False, 'dispatch_count': 0} for case in cases)


@pytest.mark.parametrize('bad', ['holdout', 'not_sanitized', 'unknown_code', 'bad_seq', 'duplicate_key', 'missing_terminal'])
def test_invalid_trace_batch_cannot_access_store_or_judge(tmp_path, bad):
    approved = trace('approved', [ORDER])
    invalid = {
        'holdout': approved.replace(b'dev_expansion', b'test_holdout'),
        'not_sanitized': approved.replace(b'"sanitized":true', b'"sanitized":false'),
        'unknown_code': approved.replace(b'wrong_order', b'else'),
        'bad_seq': approved.replace(b'"seq":1', b'"seq":3'),
        'duplicate_key': approved.replace(b'"seq":1', b'"seq":1,"seq":1'),
        'missing_terminal': b'\n'.join(approved.splitlines()[:-1]),
    }[bad]
    with pytest.raises(ValueError):
        triage_and_mutate([approved, invalid], work_root=tmp_path, attribution_judge=forbidden)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize('issue', ['wrong_type', 'hallucinated_event', 'unsupported_assertion', 'mismatched_root', 'judge_error'])
def test_rejected_attribution_creates_no_journal_or_fixtures(tmp_path, issue):
    def judge(request):
        if issue == 'judge_error':
            raise TimeoutError('internal provider payload')
        if issue == 'wrong_type':
            return 'PASS'
        answer = offline_attribution(request)
        invalid = {'hallucinated_event': {'condition_events': [4]},
                   'unsupported_assertion': {'suggested_assertions': ['arbitrary executable statement']},
                   'mismatched_root': {'root_cause': 'tool_arguments'}}[issue]
        answer['findings'][0].update(invalid)
        return answer

    report = triage_and_mutate([trace('failure', [ORDER])], work_root=tmp_path, attribution_judge=judge)
    assert report['traces'][0]['disposition'] == ('judge_error' if issue == 'judge_error' else 'judge_unscored')
    assert not list((tmp_path / 'dev_expansion/generated').iterdir())


def test_unclassified_is_recorded_but_never_promoted(tmp_path):
    def judge(request):
        answer = offline_attribution(request)
        answer['findings'][0].update(root_cause='unclassified', suggested_assertions=[])
        return answer

    raw = trace('not-confident', [TOOL])
    report = triage_and_mutate([raw], work_root=tmp_path, attribution_judge=judge)
    assert report['traces'][0]['disposition'] == 'recorded_for_review'
    assert report['counts']['variants_written'] == 0
    assert parse_trace(raw).harness_id == 'replay-codex'
