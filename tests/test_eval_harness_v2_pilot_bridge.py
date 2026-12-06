"""Exercise the trusted offline model seam across an actual process boundary."""
import json
import subprocess
import sys
from uuid import uuid4

import pytest

from eval_harness.v2 import pilot_intake, solo_trial
from test_eval_harness_v2_solo_trial import solo_docker


SCRIPT = """
import json, sys
sys.path.insert(0,sys.argv[1])
from solo.pilot_trial import generate
from solo.provider import ModelError

class Model:
    started=0
    def answer(self,messages,tools,max_tokens,stop,on_text):
        assert not {'web_search','fetch_public_url'} & {x['name'] for x in tools}
        assert 'truth_marker' not in json.dumps(messages)
        self.started+=1
        if sys.argv[3]=='unknown':
            assert self.started==1
            raise ModelError('fixture timeout',code='network_timeout')
        if self.started==1:
            src='import json,sys\\nprint(json.dumps(json.load(sys.stdin)["n"]*'+ ('2' if sys.argv[3]!='wrong' else '3')+'))\\n'
            return [dict(type='function_call',call_id='fixture',name='edit_patch',
                         arguments=json.dumps(dict(path='main.py',operation='create',old='',new=src)))],(100,25)
        return [dict(type='message',role='assistant',content=[dict(type='output_text',text='Done.')])],(120,5)

model=Model()
generate(json.load(sys.stdin),sys.argv[2],model=model)
assert model.started==(1 if sys.argv[3] in ('unknown','capped') else 2)
"""


@pytest.mark.parametrize(('scenario','verdict','score','unknown'),[
    ('correct','PASS',1,0),('wrong','AGENT_FAIL',0,0),('unknown','ENV_OR_GRADER_ERROR',None,1),
    ('capped','ENV_OR_GRADER_ERROR',None,0),
])
def test_pilot_engine_to_independent_score(tmp_path,solo_docker,scenario,verdict,score,unknown):
    root,image = solo_docker
    task = dict(schema=solo_trial.TASK_SCHEMA,split=solo_trial.SPLIT,case_id='double',
                source_family='arithmetic',prompt='Create main.py. Double integer n read as JSON.',
                baseline={},entry='main.py',cases={'truth_marker':{'input':{'n':3},'expected':6}})
    ref=solo_trial._json(tmp_path,'task.json',task)
    request={k:task[k] for k in ('case_id','source_family','prompt','entry','baseline')} | dict(
        schema='solo-pilot-request/v1',run_id='r52-e2e',repeat_id=1,task_sha256=ref['sha256'],
        source_sha256=solo_trial._candidate_digest(root),image_id=image,max_calls=1 if scenario=='capped' else 2,
        max_output=1024,daily_tokens=100_000,nonce=uuid4().hex)
    generated=tmp_path/'generated'
    subprocess.run([sys.executable,'-I','-B','-X','utf8','-c',SCRIPT,str(root),str(generated),scenario],
                   input=pilot_intake.io._canonical(request),cwd=tmp_path,timeout=75,check=True)
    raw=(generated/'delivery.json').read_bytes()
    result=pilot_intake.score(tmp_path/'task.json',ref['sha256'],request,raw,solo_trial._digest(raw),
                              tmp_path/'score',solo_root=root)
    assert (result['status'],result['score'],result['usage']['unknown'])==(verdict,score,unknown)
    payload=json.loads(raw)
    assert payload['trace_sha256']==solo_trial._digest((generated/'trace.private.json').read_bytes())
    assert 'trace' not in payload and 'truth_marker' not in raw.decode()
    assert len(list(generated.glob('call-*.intent.json')))==payload['usage']['attempted']
    assert len(list(generated.glob('call-*.result.json')))==payload['usage']['attempted']
    assert payload['cleanup_confirmed'] and not list((generated/'private-state'/'staging').iterdir())
