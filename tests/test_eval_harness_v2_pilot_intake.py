import base64
from hashlib import sha256
import json

import pytest

from eval_harness.v2 import file_delivery
from eval_harness.v2.pilot_intake import validate_delivery
from eval_harness.v2.solo_trial import TrialError


ARTIFACT = b'print("synthetic result")\n'
PRIVATE_TRACE = b'{"schema":"solo-private-trace-v1","private":true,"events":[]}'


@pytest.fixture
def pilot_request():
    return {
        'schema': 'solo-pilot-request/v1',
        'run_id': 'pilot-run',
        'case_id': 'pilot-case',
        'source_family': 'synthetic',
        'repeat_id': 1,
        'task_sha256': 'a' * 64,
        'source_sha256': 'b' * 64,
        'image_id': 'sha256:' + 'c' * 64,
        'entry': 'main.py',
        'prompt': 'Implement a JSON CLI that emits the synthetic result.',
        'baseline': {},
        'max_calls': 2,
        'max_output': 256,
        'daily_tokens': 1024,
        'nonce': 'd' * 32,
    }


@pytest.fixture
def delivery(pilot_request):
    return {
        'schema': 'solo-pilot-delivery/v1',
        'request_sha256': sha256(file_delivery._canonical(pilot_request)).hexdigest(),
        'run_state': 'completed',
        'runtime_code': 'completed',
        'cleanup_confirmed': True,
        'artifact': base64.b64encode(ARTIFACT).decode('ascii'),
        'artifact_sha256': sha256(ARTIFACT).hexdigest(),
        'trace_sha256': sha256(PRIVATE_TRACE).hexdigest(),
        'usage': {'attempted': 2, 'reported': 1, 'unknown': 1, 'input': 32, 'output': 16},
    }


def pack(value):
    raw = json.dumps(value, indent=2).encode('utf-8') + b'\n'
    return raw, sha256(raw).hexdigest()


def test_accepts_pinned_delivery_at_call_limit(pilot_request, delivery):
    assert validate_delivery(pilot_request, *pack(delivery)) == delivery


def test_rejects_delivery_bound_to_another_request(pilot_request, delivery):
    replay_request = {**pilot_request, 'nonce': 'e' * 32}

    with pytest.raises(TrialError):
        validate_delivery(replay_request, *pack(delivery))


def test_rejects_repacked_delivery_with_original_raw_pin(pilot_request, delivery):
    raw, expected_sha = pack(delivery)
    repacked = raw.replace(b'\n', b'\r\n')
    assert json.loads(repacked) == delivery

    with pytest.raises(TrialError):
        validate_delivery(pilot_request, repacked, expected_sha)


@pytest.mark.parametrize('field', ['artifact', 'artifact_sha256'])
def test_rejects_artifact_digest_mismatch(pilot_request, delivery, field):
    replacement = b'print("different synthetic result")\n'
    changed_value = {
        'artifact': base64.b64encode(replacement).decode('ascii'),
        'artifact_sha256': sha256(replacement).hexdigest(),
    }
    delivery[field] = changed_value[field]

    with pytest.raises(TrialError):
        validate_delivery(pilot_request, *pack(delivery))


def test_rejects_invalid_artifact_base64(pilot_request, delivery):
    delivery['artifact'] += '!'

    with pytest.raises(TrialError):
        validate_delivery(pilot_request, *pack(delivery))


@pytest.mark.parametrize('missing', [
    {'artifact': None, 'artifact_sha256': None},
    {'trace_sha256': None},
], ids=['artifact', 'trace-digest'])
def test_completed_delivery_requires_artifact_and_trace_digest(pilot_request, delivery, missing):
    delivery.update(missing)

    with pytest.raises(TrialError):
        validate_delivery(pilot_request, *pack(delivery))


def test_failed_delivery_cannot_carry_an_artifact(pilot_request, delivery):
    delivery.update(run_state='failed', runtime_code='missing_artifact')

    with pytest.raises(TrialError):
        validate_delivery(pilot_request, *pack(delivery))

    delivery.update(artifact=None, artifact_sha256=None)
    assert validate_delivery(pilot_request, *pack(delivery)) == delivery


@pytest.mark.parametrize('usage_changes', [
    {'attempted': 3, 'reported': 2},
    {'unknown': 0},
    {'reported': True},
    {'input': -1},
    {'output': 1.5},
], ids=['over-call-budget', 'unaccounted-attempt', 'bool', 'negative', 'fractional'])
def test_rejects_invalid_usage(pilot_request, delivery, usage_changes):
    delivery['usage'].update(usage_changes)

    with pytest.raises(TrialError):
        validate_delivery(pilot_request, *pack(delivery))


@pytest.mark.parametrize('field', ['trace', 'trace_sha256'])
def test_rejects_private_trace_payload(pilot_request, delivery, field):
    delivery[field] = base64.b64encode(PRIVATE_TRACE).decode('ascii')

    with pytest.raises(TrialError):
        validate_delivery(pilot_request, *pack(delivery))
