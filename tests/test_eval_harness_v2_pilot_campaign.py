from hashlib import sha256
import json
import subprocess
import sys

import pytest

from eval_harness.v2 import pilot_batch, pilot_campaign, pilot_preflight, solo_campaign, solo_trial
from eval_harness.v2.file_delivery import _canonical
from test_eval_harness_v2_solo_trial import solo_docker


WORKER = """
import json, sys
sys.path.insert(0, sys.argv[1])
from solo.fixture_trial import FixtureModel
from solo.pilot_trial import generate
from solo.pilot_wallet import BatchWallet, Limits

class MeteredFixture(FixtureModel):
    def answer(self, *args, **kwargs):
        items, _ = super().answer(*args, **kwargs)
        return items, (100, 25)

inputs = json.load(sys.stdin)
request, source = inputs['request'], inputs['source']
limits = Limits(request['run_id'], 'offline-fixture', inputs['batch_calls'],
                1_000_000, 5000, 1024, 1, 1)
wallet = BatchWallet(sys.argv[3], limits)
model = MeteredFixture(request['entry'], request['baseline'].get(request['entry']), source)
generate(request, sys.argv[2], model=model, wallet=wallet)
"""


def test_custody_metadata_does_not_bind_or_match_a_different_schedule():
    data = dict(schema='solo-r6-custody/v1', dev_schedule_sha256='a'*64, pools={
        key: dict(version='fixture-v1', count=1, material_sha256='b'*64, scorer_sha256='c'*64,
                  overlap_review='case_ids_and_source_family_labels_only',
                  acl='custodian_and_system_reported', read_denial='pending', timing=timing,
                  run_limit=None, summary=['total', 'valid', 'passed', 'verdict'])
        for key, timing in (('validation_id', 'before_merge'), ('heldout_ood', 'milestone'))
    })
    raw = _canonical(data)
    assert pilot_preflight.custody_status(raw, data['dev_schedule_sha256'])['status'] == 'declared_pending_verification'
    assert pilot_preflight.custody_status(raw, '0'*64)['status'] == 'dev_schedule_mismatch'
    data['pools']['heldout_ood']['material_path'] = 'private.zip'
    with pytest.raises(solo_trial.TrialError, match='invalid_r6_custody_pool'):
        pilot_preflight.custody_status(_canonical(data), data['dev_schedule_sha256'])


def test_batch_refuses_to_load_schedule_without_custody(tmp_path, monkeypatch):
    def preflight(_panel, _solo, *, custody_path):
        return dict(blockers=[], custody=pilot_preflight._custody_readiness(custody_path, 'a'*64))

    monkeypatch.setattr(pilot_preflight, 'check', preflight)
    with pytest.raises(solo_trial.TrialError, match='batch_custody_not_configured'):
        pilot_batch.load_panel(tmp_path, tmp_path, custody_path=tmp_path/'absent.json')


@pytest.mark.parametrize(('scenario', 'status', 'score', 'calls'), [
    ('correct', 'PASS', 1, 6), ('regression', 'AGENT_FAIL', 0, 6),
    ('capped', 'BUDGET_STOPPED', None, 3),
])
def test_live_campaign_contract_with_fixture(tmp_path, solo_docker, scenario, status, score, calls):
    root, image = solo_docker
    registry = solo_campaign.validate_registry(json.loads(solo_campaign.REGISTRY.read_bytes()))
    enrollment = registry['dev']['entries'][0]
    campaign = json.loads((solo_campaign.ROOT/enrollment['path']).read_bytes())
    seen = []

    def generate(request, out):
        index = len(seen)
        assert set(request).isdisjoint({'cases', 'oracle', 'expected', 'known_wrong_final'})
        assert request['prompt'] == campaign['steps'][index]['prompt']
        assert request['baseline'] == ({} if index == 0 else {request['entry']: seen[-1]})
        source = (campaign['known_wrong_final'] if index == 2 and scenario == 'regression'
                  else campaign['steps'][index]['oracle'])
        # Distinguish the delivered code from the registered reference bytes.
        source += f'\n# Fixture generated checkpoint {index+1}\n'
        seen.append(source)
        arguments = dict(request=request, source=source, batch_calls=3 if scenario == 'capped' else 6)
        subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', '-c', WORKER, str(root), str(out),
                        str(tmp_path/'batch.sqlite')], input=_canonical(arguments), cwd=tmp_path,
                       timeout=85, check=True)
        assert not list((out/'private-state'/'staging').iterdir())
        return (out/'delivery.json').read_bytes()

    report = pilot_campaign.run(tmp_path/'campaign', solo_root=root, image_id=image, run_id='r6-offline',
                                repeat_id=1, task_sha256=enrollment['sha256'],
                                source_sha256=solo_trial._candidate_digest(root), max_calls=2,
                                max_output=1024, daily_tokens=100_000, generate=generate)
    assert (report['status'], report['score']) == (status, score)
    assert report['usage']['attempted'] == report['usage']['reported'] == calls
    assert report['usage']['unknown'] == 0
    first, second, third = report['checkpoints']
    assert first['predecessor_sha256'] is None
    assert second['predecessor_sha256'] == first['artifact_sha256'] == sha256(seen[0].encode()).hexdigest()
    if scenario == 'capped':
        assert second['status'] == 'BUDGET_STOPPED' and third['status'] == 'NOT_RUN' and len(seen) == 2
    else:
        assert third['predecessor_sha256'] == second['artifact_sha256'] == sha256(seen[1].encode()).hexdigest()
        assert set(third['new_feature'].values()) == {'pass'}
        assert ('wrong_result' in third['regression'].values()) == (scenario == 'regression')
