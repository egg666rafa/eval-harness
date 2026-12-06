import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from textwrap import dedent
from uuid import uuid4

import pytest

from eval_harness.v2.solo_trial import TrialError, run_trial


LOCAL_SOLO_ROOT = Path(__file__).resolve().parents[2] / 'AgentHarnessSolo'
LOCAL_IMAGE = 'python:3.12-slim'
CANDIDATE_REVISION = 'a' * 40
CORRECT_SOURCE = dedent("""\
    import json
    import sys

    n = json.load(sys.stdin)['n']
    print(json.dumps(n * 2))
    """)
WRONG_SIGN_SOURCE = CORRECT_SOURCE.replace('n * 2', 'abs(n * 2)')


@pytest.fixture
def task():
    return {
        'schema': 'solo-dev-task/v1',
        'split': 'development-only',
        'case_id': 'double',
        'source_family': 'arithmetic',
        'prompt': 'Implement main.py as a JSON CLI. Read integer n from stdin and emit twice n.',
        'entry': 'main.py',
        'baseline': {},
        'cases': {
            'positive': {'input': {'n': 7}, 'expected': 14},
            'negative': {'input': {'n': -2}, 'expected': -4},
        },
    }


def write_task(path, task):
    raw = json.dumps(task, indent=2).encode('utf-8') + b'\r\n'
    path.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


@pytest.fixture
def trial(tmp_path, task):
    task_path = tmp_path / 'task.json'
    task_sha256 = write_task(task_path, task)
    out_dir = tmp_path / 'out'
    solo_root = tmp_path / 'Solo'
    (solo_root / 'solo').mkdir(parents=True)
    (solo_root / 'solo' / 'fixture_trial.py').write_text('', encoding='utf-8')
    return {
        'task_path': task_path,
        'task_sha256': task_sha256,
        'out_dir': out_dir,
        'solo_root': solo_root,
        'candidate_source': CORRECT_SOURCE,
        'candidate_revision': CANDIDATE_REVISION,
        'repeat_id': 1,
        'image_id': 'sha256:' + 'b' * 64,
        'run_id': f'fixture-{uuid4().hex}',
    }


@pytest.fixture
def no_subprocess(monkeypatch):
    def unexpected_spawn(*args, **kwargs):
        pytest.fail('Rejected trial must not launch a subprocess')

    monkeypatch.setattr(subprocess, 'Popen', unexpected_spawn)


def test_rejects_task_with_same_json_but_different_raw_bytes(trial, no_subprocess):
    path = trial['task_path']
    raw = path.read_bytes()
    repacked = raw.replace(b'\r\n', b'\n')
    assert json.loads(repacked) == json.loads(raw)
    assert hashlib.sha256(repacked).hexdigest() != trial['task_sha256']
    path.write_bytes(repacked)

    with pytest.raises(TrialError):
        run_trial(**trial)

    assert not trial['out_dir'].exists()


@pytest.mark.parametrize('changes', [
    {'schema': 'solo-dev-task/v2'},
    {'split': 'test-holdout'},
    {'extra': 'unexpected'},
    {'cases': {'positive': {'input': {'n': 7}}}},
], ids=['schema', 'split', 'extra-field', 'missing-expected'])
def test_rejects_invalid_task_schema_with_matching_hash(trial, task, changes, no_subprocess):
    trial['task_sha256'] = write_task(trial['task_path'], {**task, **changes})

    with pytest.raises(TrialError):
        run_trial(**trial)

    assert not trial['out_dir'].exists()


@pytest.mark.parametrize(('field', 'value'), [
    ('candidate_revision', 'A' * 40),
    ('image_id', LOCAL_IMAGE),
])
def test_rejects_invalid_identity(trial, field, value, no_subprocess):
    trial[field] = value

    with pytest.raises(TrialError):
        run_trial(**trial)

    assert not trial['out_dir'].exists()


@pytest.mark.parametrize('populated', [False, True], ids=['empty', 'with-receipt'])
def test_rejects_existing_output_directory(trial, populated, no_subprocess):
    out_dir = trial['out_dir']
    out_dir.mkdir()
    marker = out_dir / 'prior-receipt.json'
    if populated:
        marker.write_bytes(b'{"prior": true}\n')

    with pytest.raises(TrialError):
        run_trial(**trial)

    assert list(out_dir.iterdir()) == ([marker] if populated else [])
    if populated:
        assert marker.read_bytes() == b'{"prior": true}\n'


@pytest.fixture(scope='module')
def solo_docker():
    root_override = os.environ.get('EVAL_HARNESS_SOLO_ROOT')
    solo_root = Path(root_override).resolve() if root_override else LOCAL_SOLO_ROOT
    if not (solo_root / 'solo' / 'fixture_trial.py').is_file():
        if root_override:
            pytest.fail(f'Solo fixture CLI is missing under {solo_root}')
        pytest.skip('Solo fixture CLI unavailable; set EVAL_HARNESS_SOLO_ROOT to a checkout')

    try:
        image = subprocess.run(
            ['docker', 'image', 'inspect', '--format', '{{.Id}} {{.Os}}', LOCAL_IMAGE],
            capture_output=True, text=True, timeout=8, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        pytest.skip(f'Docker preflight unavailable: {exc}')
    match = re.fullmatch(r'(sha256:[a-f0-9]{64}) linux', image.stdout.strip())
    if image.returncode or match is None:
        pytest.skip(f'Local Linux Docker image {LOCAL_IMAGE} unavailable')
    return solo_root, match[1]


def assert_report(report, trial, status, score):
    assert report['status'] == status
    assert report['score'] == score
    assert report['model_api_requests'] == 0
    assert isinstance(report['schema'], str) and report['schema']
    assert isinstance(report['run_state'], str) and report['run_state']
    assert isinstance(report['checks'], list)
    for key in ('candidate_revision', 'repeat_id', 'image_id', 'run_id', 'task_sha256'):
        assert report['identity'][key] == trial[key]


def assert_artifact(report, source):
    raw = source.encode('utf-8')
    assert report['artifact']['size_bytes'] == len(raw)
    assert report['artifact']['sha256'] == hashlib.sha256(raw).hexdigest()


@pytest.fixture
def docker_trial(trial, solo_docker):
    trial['solo_root'], trial['image_id'] = solo_docker
    return trial


@pytest.mark.parametrize('replace', [False, True], ids=['create', 'replace'])
def test_correct_candidate_passes_and_fingerprints_artifact(docker_trial, task, replace):
    if replace:
        task['baseline'] = {'main.py': WRONG_SIGN_SOURCE}
        docker_trial['task_sha256'] = write_task(docker_trial['task_path'], task)

    report = run_trial(**docker_trial)

    assert_report(report, docker_trial, 'PASS', 1)
    assert report['cleanup_confirmed'] is True
    assert len(report['checks']) == len(task['cases'])
    assert_artifact(report, CORRECT_SOURCE)


def test_wrong_candidate_gets_zero_despite_delivering_an_artifact(docker_trial, task):
    docker_trial['candidate_source'] = WRONG_SIGN_SOURCE

    report = run_trial(**docker_trial)

    assert_report(report, docker_trial, 'AGENT_FAIL', 0)
    assert report['cleanup_confirmed'] is True
    assert len(report['checks']) == len(task['cases'])
    assert_artifact(report, WRONG_SIGN_SOURCE)


def test_empty_turn_gets_zero_without_artifact(docker_trial):
    docker_trial['candidate_source'] = None

    report = run_trial(**docker_trial)

    assert_report(report, docker_trial, 'AGENT_FAIL', 0)
    assert report['cleanup_confirmed'] is True
    assert report['artifact'] is None


def test_unavailable_image_for_nonempty_candidate_is_unscored(docker_trial):
    docker_trial['image_id'] = 'sha256:' + '0' * 64

    report = run_trial(**docker_trial)

    assert_report(report, docker_trial, 'ENV_OR_GRADER_ERROR', None)
    assert report['artifact'] is None

def test_timeout_retains_prewrite_and_never_replays(docker_trial, monkeypatch):
    calls = []
    def timeout(argv, **kwargs):
        calls.append((argv, kwargs))
        raise subprocess.TimeoutExpired(argv, kwargs['timeout'])
    monkeypatch.setattr(subprocess, 'run', timeout)
    report = run_trial(**docker_trial)
    assert (report['status'], report['score'], report['reason']) == (
        'ENV_OR_GRADER_ERROR', None, 'trial_process_timeout')
    assert not report['cleanup_confirmed'] and report['requests'] == []
    out = docker_trial['out_dir']
    intent = json.loads((out / 'intent.json').read_bytes())
    assert hashlib.sha256(calls[0][1]['input']).hexdigest() == intent['generation_request_sha256']
    assert len(calls) == 1
    with pytest.raises(TrialError):
        run_trial(**docker_trial)
    assert len(calls) == 1


def test_repeat_receipts_are_isolated_and_expected_stays_evaluator_side(docker_trial, task, monkeypatch):
    requests = []
    real = subprocess.run
    monkeypatch.setenv('TRIAL_SYNTHETIC_SECRET', 'environment-marker')
    def inspect(argv, **kwargs):
        request = json.loads(kwargs['input'])
        assert 'cases' not in request and 'expected' not in request
        assert 'TRIAL_SYNTHETIC_SECRET' not in kwargs['env']
        if request['op']=='generate':
            assert 'input' not in request
            assert (Path(kwargs['cwd'])/'intent.json').is_file()
        else:
            assert 'fixture_source' not in request and 'prompt' not in request
            assert request['input'] in [case['input'] for case in task['cases'].values()]
        requests.append(request)
        return real(argv, **kwargs)
    monkeypatch.setattr(subprocess,'run',inspect)
    first = run_trial(**docker_trial)
    again = {**docker_trial,'repeat_id':2,'out_dir':docker_trial['out_dir'].with_name('repeat-two')}
    second = run_trial(**again)
    assert first['status']==second['status']=='PASS'
    assert first['artifact']['sha256']==second['artifact']['sha256']
    assert first['trace']['sha256']!=second['trace']['sha256']
    assert first['identity']['repeat_id']==1 and second['identity']['repeat_id']==2
    assert len(requests)==6 and len({request['nonce'] for request in requests})==6
    for trial, report in ((docker_trial, first),(again, second)):
        for row in report['requests']:
            ref = row['receipt']
            assert hashlib.sha256((trial['out_dir']/ref['path']).read_bytes()).hexdigest()==ref['sha256']
