from dataclasses import replace
import json

import pytest

from eval_harness.v2.platform.adapters import (
    MAX_REFERENCES,
    ArtifactRef,
    ReplayAdapter,
    TargetHarnessAdapter,
    TargetRequest,
)
from eval_harness.v2.platform.trace import DEV, MAX_DETAIL, MAX_EVENTS, MAX_TRACE_BYTES, TRACE_SCHEMA


META = dict(schema=TRACE_SCHEMA, run_id='run-1', harness_id='harness-1',
            case_id='case-1', source_family='synthetic', split=DEV, sanitized=True)
EVIDENCE = dict(seq=1, kind='evidence', code='observed_context', detail='合成证据')
TERMINAL = dict(seq=1, kind='terminal', code='PASS', detail='')
AFTER_EVIDENCE = TERMINAL | {'seq': 2}


def _jsonl(*rows):
    return b'\n'.join(json.dumps(row, ensure_ascii=False).encode('utf-8') for row in rows) + b'\n'


def _request(**changes):
    values = dict(run_id='run-1', harness_id='harness-1', case_id='case-1', source_family='synthetic',
                  inputs=(), timeout_seconds=1.5, max_input_bytes=0, max_trace_bytes=4096)
    return TargetRequest(**(values | changes))


@pytest.mark.parametrize('code', ['observed_context', 'wrong_order'])
def test_replay_preserves_exact_bytes_and_only_returns_artifact_metadata(tmp_path, code):
    trace = _jsonl(META, EVIDENCE | {'code': code}, AFTER_EVIDENCE)
    trace = trace.rstrip(b'\n').replace(b'\n', b'\r\n')
    input_path, artifact_path = tmp_path / 'unopened-input', tmp_path / 'uncopied-output'
    source = ArtifactRef(path=str(input_path), size_bytes=15, sha256='a' * 64)
    artifact = ArtifactRef(path=str(artifact_path), size_bytes=42)
    request = _request(inputs=(source,), max_input_bytes=15, max_trace_bytes=len(trace))
    adapter: TargetHarnessAdapter = ReplayAdapter(trace_jsonl=trace, artifacts=(artifact,))

    output = adapter.run(request)

    assert output.trace_jsonl is trace
    assert output.artifacts == (artifact,)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize('code', [
    'PASS', 'AGENT_FAIL', 'NETWORK_TIMEOUT', 'PROVIDER_ERROR',
    'ENV_OR_GRADER_ERROR', 'BUDGET_STOPPED',
])
def test_replay_preserves_terminal_outcomes_without_reclassifying_them(code):
    trace = _jsonl(META, TERMINAL | {'code': code})
    output = ReplayAdapter(trace_jsonl=trace).run(_request())
    assert output.trace_jsonl == trace
    assert output.artifacts == ()


@pytest.mark.parametrize('change', [
    {'schema': 'wrong'}, {'split': 'confirmation'}, {'sanitized': False}, {'sanitized': 1},
    {'source_family': []}, {'extra': 1},
])
def test_replay_rejects_inexact_metadata(change):
    with pytest.raises(ValueError, match='trace header'):
        ReplayAdapter(trace_jsonl=_jsonl(META | change, TERMINAL)).run(_request())


@pytest.mark.parametrize('field', ['run_id', 'harness_id', 'case_id', 'source_family'])
def test_replay_rejects_trace_for_another_request(field):
    with pytest.raises(ValueError, match=f'trace metadata {field} does not match'):
        ReplayAdapter(trace_jsonl=_jsonl(META | {field: 'other'}, TERMINAL)).run(_request())


def test_replay_rejects_missing_metadata_field():
    trace = _jsonl({k: v for k, v in META.items() if k != 'sanitized'}, TERMINAL)
    with pytest.raises(ValueError, match='trace header'):
        ReplayAdapter(trace_jsonl=trace).run(_request())


@pytest.mark.parametrize(('trace', 'error'), [
    (b'', 'nonempty JSONL bytes'),
    (b'\xff\n' + _jsonl(TERMINAL), 'utf-8'),
    (_jsonl(META) + b'\n' + _jsonl(TERMINAL), 'Expecting value'),
    (_jsonl(META, ['not', 'an', 'event']), 'Invalid trace event'),
    (_jsonl(META) + b'{"seq":1,"seq":2,"kind":"terminal","code":"PASS","detail":""}\n', 'Duplicate JSON property'),
    (_jsonl(META, EVIDENCE), 'Invalid trace event'),
    (_jsonl(META, TERMINAL, EVIDENCE), 'Invalid trace event'),
    (_jsonl(META, TERMINAL, AFTER_EVIDENCE), 'Invalid trace event'),
    (_jsonl(META, TERMINAL | {'code': 'UNKNOWN'}), 'Invalid trace event'),
    (_jsonl(META, EVIDENCE | {'code': 'unregistered'}, AFTER_EVIDENCE), 'Invalid trace event'),
    (_jsonl(META, EVIDENCE | {'code': []}, AFTER_EVIDENCE), 'Invalid trace event'),
    (_jsonl(META, EVIDENCE | {'kind': 'log'}, AFTER_EVIDENCE), 'Invalid trace event'),
    (_jsonl(META, EVIDENCE | {'seq': True}, AFTER_EVIDENCE), 'Invalid trace event'),
    (_jsonl(META, EVIDENCE | {'seq': 0}, AFTER_EVIDENCE), 'Invalid trace event'),
    (_jsonl(META, EVIDENCE, TERMINAL | {'seq': 3}), 'Invalid trace event'),
    (_jsonl(META, EVIDENCE | {'extra': 1}, AFTER_EVIDENCE), 'Invalid trace event'),
    (_jsonl(META, EVIDENCE | {'detail': 123}, AFTER_EVIDENCE), 'Invalid trace event'),
    (_jsonl(META, TERMINAL | {'detail': 'x' * (MAX_DETAIL + 1)}), 'Invalid trace event'),
])
def test_replay_rejects_invalid_trace(trace, error):
    with pytest.raises(ValueError, match=error):
        ReplayAdapter(trace_jsonl=trace).run(_request())


def test_replay_uses_shared_event_limit():
    events = [EVIDENCE | {'seq': seq} for seq in range(1, MAX_EVENTS + 1)]
    trace = _jsonl(META, *events, TERMINAL | {'seq': MAX_EVENTS + 1})
    with pytest.raises(ValueError, match='event limit'):
        ReplayAdapter(trace_jsonl=trace).run(_request(max_trace_bytes=MAX_TRACE_BYTES))


def test_replay_checks_trace_byte_limit_before_parsing():
    with pytest.raises(ValueError, match='exceeds max_trace_bytes'):
        ReplayAdapter(trace_jsonl=b'not-json').run(_request(max_trace_bytes=7))


@pytest.mark.parametrize(('change', 'error'), [
    ({'case_id': ' '}, 'case_id'),
    ({'case_id': 'x' * 97}, 'case_id'),
    ({'run_id': 'Upper'}, 'run_id'),
    ({'harness_id': 'no/slash'}, 'harness_id'),
    ({'source_family': '-prefix'}, 'source_family'),
    ({'timeout_seconds': 0}, 'timeout_seconds'),
    ({'timeout_seconds': float('inf')}, 'timeout_seconds'),
    ({'timeout_seconds': float('nan')}, 'timeout_seconds'),
    ({'timeout_seconds': True}, 'timeout_seconds'),
    ({'max_input_bytes': -1}, 'max_input_bytes'),
    ({'max_trace_bytes': True}, 'max_trace_bytes'),
    ({'max_trace_bytes': MAX_TRACE_BYTES + 1}, 'max_trace_bytes'),
    ({'inputs': []}, 'artifact refs'),
    ({'inputs': (ArtifactRef(path='unopened', size_bytes=1),)}, 'exceed max_input_bytes'),
])
def test_request_requires_bounded_case_inputs_and_timeout(change, error):
    with pytest.raises(ValueError, match=error):
        _request(**change)


def test_replay_rejects_oversized_reference_metadata():
    ref = ArtifactRef(path='unopened', size_bytes=0)
    refs = (ref,) * (MAX_REFERENCES + 1)
    with pytest.raises(ValueError, match='artifact refs'):
        replace(_request(), inputs=refs)
    with pytest.raises(ValueError, match='artifact refs'):
        ReplayAdapter(trace_jsonl=_jsonl(META, TERMINAL), artifacts=refs).run(_request())
