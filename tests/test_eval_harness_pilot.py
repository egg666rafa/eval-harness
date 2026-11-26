import asyncio
import json

import pytest

from eval_harness import __main__ as pilot, evidence


@pytest.mark.parametrize('valid,rewards,cause,expected', [
    (True, {'reward': 1}, None, ('PASS', 1.0)),
    (True, {'reward': 0}, None, ('FAIL', 0.0)),
    (False, {'reward': 0}, 'verifier_failed', ('UNSCORED', None)),
    (False, {}, 'sandbox_failed', ('UNSCORED', None)),
    (True, {'other': 0}, None, ('UNSCORED', None)),
    (True, {'reward': 0.5}, None, ('UNSCORED', None)),
    (True, {'reward': 1}, 'cancelled', ('CANCELLED', None)),
])
def test_binary_score_distinguishes_zero_from_invalid(valid, rewards, cause, expected):
    assert pilot.classify(reward_valid=valid, rewards=rewards, failure_cause=cause) == expected


def test_residual_audit_only_attributes_exact_compose_projects(monkeypatch):
    rows = [
        {'ID': 'owned', 'Labels': 'com.docker.compose.project=trial__env'},
        {'ID': 'unrelated', 'Labels': 'com.docker.compose.project=trial__env-other'},
        {'ID': 'not-a-project', 'Labels': 'com.docker.compose.project.working_dir=trial__env'},
    ]
    calls = []

    async def fake_docker(*argv):
        calls.append(argv)
        return '\n'.join(map(json.dumps, rows))

    monkeypatch.setattr(evidence, 'docker', fake_docker)
    owned = asyncio.run(pilot.inventory({'trial__env'}))
    assert {c[0] for c in calls} == {'ps', 'network', 'volume'}
    assert owned == {kind: ['owned']
                     for kind in ('containers', 'networks', 'volumes')}


def test_locked_session_mapping_rejects_truncation():
    assert pilot.project_names('file-delivery__AbC123') == [
        'file-delivery__abc123__env', 'file-delivery__abc123__verifier__trial',
    ]
    with pytest.raises(RuntimeError, match='Unsupported fixture project name'):
        pilot.project_names('a' * 63)


def test_only_fixed_no_model_runtime_adapter(tmp_path):
    import shutil

    instance = pilot.Pilot(tmp_path)
    shutil.copytree(pilot.FIXTURES, instance.fixtures)
    for task in pilot.TASKS:
        config = instance.scripted(task)
        assert config['import_path'] == pilot.ADAPTER
        assert set(config['kwargs']) == {'readiness_command'}
        assert config['kwargs']['readiness_command']
        assert instance.receipt['model_api_requests'] == 0

