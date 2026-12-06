"""Independent scoring of one externally generated, pinned synthetic Dev trial."""
from pathlib import Path
import re
import uuid

from . import file_delivery as io
from . import solo_trial as trial

REQUEST = {'schema','run_id','case_id','source_family','repeat_id','task_sha256','source_sha256',
           'image_id','entry','prompt','baseline','max_calls','max_output','daily_tokens','nonce'}
DELIVERY = {'schema','request_sha256','run_state','runtime_code','cleanup_confirmed','artifact',
            'artifact_sha256','trace_sha256','usage'}


def validate_delivery(request, raw, expected_sha):
    io._require(io._fields(request, REQUEST) and request['schema']=='solo-pilot-request/v1'
                and all(io._matches(io._ID,request[key]) for key in ('run_id','case_id','source_family'))
                and all(io._is_digest(request[key]) for key in ('task_sha256','source_sha256'))
                and io._matches(re.compile(r'sha256:[a-f0-9]{64}'),request['image_id'])
                and io._matches(re.compile(r'[a-f0-9]{32}'),request['nonce'])
                and all(type(request[k]) is int and lo<=request[k]<=hi for k,lo,hi in (
                    ('repeat_id',1,3),('max_calls',1,27),('max_output',256,16384),('daily_tokens',1,100000000))),
                'invalid_pilot_request')
    io._require(isinstance(raw,bytes) and len(raw)<=384*1024 and trial._digest(raw)==expected_sha,
                'pilot_delivery_sha256_mismatch')
    d = io._decode(raw,'invalid_pilot_delivery')
    io._require(io._fields(d,DELIVERY) and d['schema']=='solo-pilot-delivery/v1'
                and d['request_sha256']==trial._digest(io._canonical(request))
                and d['run_state'] in ('completed','failed','stopped','unavailable')
                and io._matches(io._REASON,d['runtime_code']) and type(d['cleanup_confirmed']) is bool,
                'pilot_delivery_binding_failed')
    u = d['usage']
    io._require(io._fields(u,{'attempted','reported','unknown','input','output'})
                and all(type(n) is int and n>=0 for n in u.values())
                and u['reported']+u['unknown']==u['attempted']<=request['max_calls']
                and (u['reported']>0 or u['input']==u['output']==0),'invalid_pilot_usage')
    if d['trace_sha256'] is not None:
        io._require(io._is_digest(d['trace_sha256']),'invalid_pilot_trace_digest')
    if d['run_state']=='completed':
        a = trial._blob(d['artifact'],240*1024)
        io._require(a is not None and d['artifact_sha256']==trial._digest(a)
                    and io._is_digest(d['trace_sha256']),'pilot_artifact_binding_failed')
    else:
        io._require(d['artifact'] is None and d['artifact_sha256'] is None,'unexpected_pilot_artifact')
    return d


def score(task_path, task_sha, request, raw, delivery_sha, out_dir, *, solo_root):
    """Only run the existing Docker probe, never generation or a model client."""
    task = trial._task(task_path,task_sha)
    d = validate_delivery(request,raw,delivery_sha)
    io._require(request['task_sha256']==task_sha and all(request[k]==task[k]
                for k in ('case_id','source_family','entry','prompt','baseline')),'pilot_task_binding_failed')
    root = io._absolute_path(solo_root)
    io._require(trial._candidate_digest(root)==request['source_sha256'],'pilot_probe_source_drift')
    out = io._absolute_path(out_dir)
    io._check_new_output(out)
    out.mkdir(mode=0o700)
    report = dict(schema='solo-pilot-score/v1',status='ENV_OR_GRADER_ERROR',score=None,checks=[],
                  task_sha256=task_sha,delivery_sha256=delivery_sha,request_sha256=d['request_sha256'],
                  scorer_sha256=trial._digest(Path(__file__).read_bytes()),
                  run_state=d['run_state'],usage=d['usage'])
    def finish(reason, **values):
        return trial._result(out,report,reason=reason,**values)
    if not d['cleanup_confirmed'] or d['usage']['unknown'] or (
            d['usage']['output']>request['max_output'] or
            d['usage']['input']+d['usage']['output']>request['daily_tokens']):
        return finish('generation_not_confirmed')
    if d['run_state']=='failed' and d['runtime_code']=='missing_artifact' and d['trace_sha256']:
        return finish('missing_artifact',status='AGENT_FAIL',score=0)
    if d['run_state']!='completed':
        return finish(d['runtime_code'])
    try:
        candidate = trial._blob(d['artifact'],240*1024).decode('utf-8')
        io._require(trial._text(candidate,60_000),'invalid_pilot_candidate')
        files = {**task['baseline'],task['entry']:candidate}
        for ident,case in sorted(task['cases'].items()):
            probe = dict(schema='solo-fixture-cli/v1',op='probe',nonce=uuid.uuid4().hex,
                         entry=task['entry'],source_sha256=request['source_sha256'],
                         image_id=request['image_id'],candidate=files,input=case['input'])
            trial._json(out,f'{ident}.intent.json',{'nonce':probe['nonce'],
                'request_sha256':trial._digest(io._canonical(probe))})
            observed = trial._invoke(root,out,probe,timeout=65)
            kind = observed['probe_status']
            if not observed['cleanup_confirmed'] or kind not in ('observed','invalid_output','candidate_exit'):
                return finish('verifier_environment_error')
            status = ('pass' if io._canonical(observed['output'])==io._canonical(case['expected'])
                      else 'wrong_result') if kind=='observed' else kind
            report['checks'].append(dict(case_id=ident,status=status))
        io._require(trial._candidate_digest(root)==request['source_sha256'],'pilot_probe_source_drift')
    except (trial.TrialError, UnicodeError, OSError) as exc:
        return finish(str(exc) if isinstance(exc,trial.TrialError) else 'invalid_pilot_io')
    passed = all(c['status']=='pass' for c in report['checks'])
    return finish('independent_checks_passed' if passed else 'independent_check_failed',
                  status='PASS' if passed else 'AGENT_FAIL',score=int(passed))
