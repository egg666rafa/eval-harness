from pathlib import Path

import pytest

from eval_harness.v2.solo_campaign import validate_registry
from eval_harness.v2.solo_trial import TrialError


POOL_STATUSES = {
    'regression': 'local',
    'dev': 'local',
    'validation_id': 'unbound',
    'heldout_ood': 'unbound',
}


def entry(name, digest_digit):
    return {
        'case_id': f'{name}-case',
        'source_family': f'{name}-family',
        'path': f'synthetic-tasks/{name}.json',
        'sha256': digest_digit * 64,
    }


@pytest.fixture
def pools():
    return {
        name: {'id': name, 'status': status, 'entries': []}
        for name, status in POOL_STATUSES.items()
    }


@pytest.fixture
def registry(pools):
    pools['regression']['entries'].append(entry('regression', 'a'))
    pools['dev']['entries'].append(entry('dev', 'b'))
    return {'schema': 'solo-campaign-registry/v1', 'pools': list(pools.values())}


def test_indexes_all_four_pools_using_only_registry_metadata(registry, monkeypatch):
    def unexpected_fs_access(*args, **kwargs):
        raise AssertionError('Registry validation accessed the filesystem')

    with monkeypatch.context() as patch:
        patch.setattr('builtins.open', unexpected_fs_access)
        for method in ('open', 'stat', 'lstat', 'resolve'):
            patch.setattr(Path, method, unexpected_fs_access)
        by_name = validate_registry(registry)

    assert isinstance(by_name, dict)
    assert by_name.keys() == POOL_STATUSES.keys()


@pytest.mark.parametrize('name', POOL_STATUSES)
def test_rejects_missing_pool(registry, pools, name):
    registry['pools'].remove(pools[name])

    with pytest.raises(TrialError):
        validate_registry(registry)


@pytest.mark.parametrize('pool_id', ['dev', 'extra'], ids=['duplicate', 'unknown'])
def test_rejects_unexpected_pool(registry, pools, pool_id):
    pools['regression']['id'] = pool_id

    with pytest.raises(TrialError):
        validate_registry(registry)


@pytest.mark.parametrize('name', POOL_STATUSES)
def test_rejects_wrong_pool_status(registry, pools, name):
    wrong_status = {'local': 'unbound', 'unbound': 'local'}
    pools[name]['status'] = wrong_status[pools[name]['status']]
    pools[name]['entries'].clear()

    with pytest.raises(TrialError):
        validate_registry(registry)


@pytest.mark.parametrize('name', ['validation_id', 'heldout_ood'])
def test_rejects_entries_in_unbound_pool(registry, pools, name):
    pools[name]['entries'].append(entry('unbound', 'c'))

    with pytest.raises(TrialError):
        validate_registry(registry)


@pytest.mark.parametrize(('scope', 'required_field'), [
    ('registry', 'schema'),
    ('pool', 'status'),
    ('entry', 'sha256'),
])
@pytest.mark.parametrize('change', ['missing', 'extra'])
def test_requires_exact_fields(registry, pools, scope, required_field, change):
    targets = {'registry': registry, 'pool': pools['dev'], 'entry': pools['dev']['entries'][0]}
    if change == 'missing':
        del targets[scope][required_field]
    else:
        targets[scope]['extra'] = 'unexpected'

    with pytest.raises(TrialError):
        validate_registry(registry)


@pytest.mark.parametrize(('field', 'invalid'), [
    ('schema', 'solo-campaign-registry/v2'),
    ('pools', {}),
])
def test_rejects_invalid_registry_values(registry, field, invalid):
    registry[field] = invalid

    with pytest.raises(TrialError):
        validate_registry(registry)


def test_requires_entries_list(registry, pools):
    pools['dev']['entries'] = {}

    with pytest.raises(TrialError):
        validate_registry(registry)


@pytest.mark.parametrize(('field', 'invalid'), [
    pytest.param('case_id', 'bad case', id='case-id'),
    pytest.param('source_family', 'bad/family', id='source-family'),
    pytest.param('sha256', 'A' * 64, id='uppercase-digest'),
    pytest.param('sha256', 'g' * 64, id='nonhex-digest'),
    pytest.param('path', '/tasks/dev.json', id='absolute-path'),
    pytest.param('path', 'D:/tasks/dev.json', id='drive-path'),
    pytest.param('path', 'tasks/../dev.json', id='parent-traversal'),
    pytest.param('path', r'tasks\dev.json', id='backslash'),
])
def test_rejects_invalid_entry_metadata(registry, pools, field, invalid):
    pools['dev']['entries'][0][field] = invalid

    with pytest.raises(TrialError):
        validate_registry(registry)


@pytest.mark.parametrize('field', ['case_id', 'path', 'sha256'])
@pytest.mark.parametrize('target_pool', ['regression', 'dev'], ids=['same-pool', 'across-pools'])
def test_rejects_duplicate_case_path_or_digest(registry, pools, field, target_pool):
    original = pools['regression']['entries'][0]
    duplicate = entry('distinct', 'c')
    duplicate[field] = original[field]
    if field == 'path':
        duplicate[field] = duplicate[field].upper()
    pools[target_pool]['entries'].append(duplicate)

    with pytest.raises(TrialError):
        validate_registry(registry)


def test_rejects_shared_source_family_across_pools(registry, pools):
    pools['dev']['entries'][0]['source_family'] = pools['regression']['entries'][0]['source_family']

    with pytest.raises(TrialError):
        validate_registry(registry)


def test_allows_shared_source_family_in_one_pool(registry, pools):
    variant = entry('dev-variant', 'c')
    variant['source_family'] = pools['dev']['entries'][0]['source_family']
    pools['dev']['entries'].append(variant)

    validate_registry(registry)

def test_registered_asset_drift_stops_before_any_trial(tmp_path, monkeypatch):
    from eval_harness.v2 import solo_campaign as campaign
    read = campaign.trial._read_file

    def changed(path, cap):
        raw = read(path, cap)
        return raw + b'\n' if Path(path).name == 'lab_duration_checkpoints.json' else raw

    monkeypatch.setattr(campaign.trial, '_read_file', changed)
    monkeypatch.setattr(campaign.trial, 'run_trial', lambda *a, **k: pytest.fail('unexpected trial'))
    out = tmp_path / 'out'
    with pytest.raises(TrialError, match='campaign_sha256_mismatch'):
        campaign.calibrate(out, solo_root=tmp_path, image_id='sha256:'+'a'*64, run_id='fixture')
    assert not out.exists()


def test_checkpoint_failure_stops_chain(tmp_path, monkeypatch):
    import json
    from eval_harness.v2 import solo_campaign as campaign

    monkeypatch.setattr(campaign.trial, '_candidate_digest', lambda *_: 'a'*64)
    calls = []
    def unavailable(task_path, digest, directory, **kwargs):
        calls.append(json.loads(task_path.read_bytes()))
        directory.mkdir()
        result = dict(status='ENV_OR_GRADER_ERROR', reason='image_unavailable', checks=[],
                      artifact=None, cleanup_confirmed=False, identity={'source_sha256':'a'*64})
        campaign.trial._json(directory,'receipt.json',result)
        return result

    monkeypatch.setattr(campaign.trial, 'run_trial', unavailable)
    out = tmp_path / 'out'
    actual = campaign.calibrate(out, solo_root=tmp_path, image_id='sha256:'+'a'*64, run_id='fixture')
    assert actual['admission']=='denied' and actual['reason']=='oracle_not_confirmed'
    assert len(calls)==1 and not calls[0]['baseline']
    assert len(actual['rows'])==1 and not (out/'oracle-2').exists()
    assert (out/'intent.json').is_file() and (out/'receipt.json').is_file()
