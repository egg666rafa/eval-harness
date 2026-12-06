from copy import deepcopy

import pytest

from eval_harness.v2 import solo_panel as panel
from eval_harness.v2 import solo_trial as trial


def sample():
    task = dict(schema=trial.TASK_SCHEMA,split=trial.SPLIT,case_id='case0',source_family='family0',
                prompt='Return an integer as JSON.',entry='main.py',baseline={},
                cases={'a':{'input':0,'expected':0},'b':{'input':1,'expected':1}})
    return dict(schema='solo-pilot-fixtures/v1',fixtures=[
        dict(task={**task,'case_id':f'case{i}','source_family':f'family{i}'},
             oracle='print(0)',known_wrong='print(1)') for i in range(11)])


def load(pack, reserved=()):
    raw=panel.io._canonical(pack)
    return panel.load_pack(raw,trial._digest(raw),reserved)


def test_pilot_pack_is_explicitly_pinned():
    raw=panel.io._canonical(sample())
    with pytest.raises(trial.TrialError,match='pilot_pack_sha256_mismatch'):
        panel.load_pack(raw+b'\n',trial._digest(raw),[])
    assert len(load(sample()))==11


@pytest.mark.parametrize('field',['case_id','source_family'])
def test_pilot_cannot_reuse_reserved_identity(field):
    reserved=dict(case_id='other-case',source_family='other-family')
    reserved[field]=sample()['fixtures'][0]['task'][field]
    with pytest.raises(trial.TrialError,match='pilot_case_or_family_conflict'):
        load(sample(),[reserved])


def test_pilot_rejects_control_that_is_the_baseline():
    pack=sample()
    fixture=pack['fixtures'][0]
    fixture['task']['baseline']={'main.py':fixture['known_wrong']}
    with pytest.raises(trial.TrialError,match='invalid_pilot_controls'):
        load(pack)


def test_known_wrong_requires_valid_mixed_behavior_not_environment_or_crash():
    cases=sample()['fixtures'][0]['task']['cases']
    control=panel.CONTROLS[2]
    valid=dict(status='AGENT_FAIL',score=0,cleanup_confirmed=True,artifact={'sha256':'abc'},
               checks=[dict(case_id='a',status='pass'),dict(case_id='b',status='wrong_result')])
    assert panel.confirmed(valid,control,cases)
    assert not panel.confirmed({**valid,'status':'ENV_OR_GRADER_ERROR','score':None},control,cases)
    assert not panel.confirmed({**valid,'cleanup_confirmed':False},control,cases)
    for code in ('pass','candidate_exit','invalid_output'):
        bad=deepcopy(valid)
        bad['checks'][1]['status']=code
        assert not panel.confirmed(bad,control,cases)
    assert not panel.confirmed({**valid,'checks':valid['checks'][:1]*2},control,cases)


def test_calibration_denial_does_not_write_schedule(tmp_path, monkeypatch):
    raw=panel.io._canonical(sample())
    registry=dict(schema='solo-campaign-registry/v1',
                  pools=[dict(id=k,status=v,entries=[]) for k,v in panel.campaign.POOLS.items()])
    def read(path, cap):
        assert path in (panel.PACK,panel.campaign.REGISTRY)
        return raw if path==panel.PACK else panel.io._canonical(registry)
    monkeypatch.setattr(trial,'_read_file',read)
    monkeypatch.setattr(trial,'_candidate_digest',lambda _: 'b'*64)
    monkeypatch.setattr(panel.campaign,'calibrate',lambda *a,**k: dict(admission='denied'))
    out=tmp_path/'output'
    result=panel.calibrate(out,pack_sha256=trial._digest(raw),solo_root=tmp_path,
                           image_id='sha256:'+'c'*64,run_id='fixture')
    assert result['reason']=='checkpoint_campaign_not_confirmed'
    assert result['admission']=='denied'
    assert result['schedule'] is None and not (out/'schedule.draft.json').exists()
