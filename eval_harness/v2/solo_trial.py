"""Run one synthetic Solo development trial and score its JSON CLI independently."""
import argparse
import base64
from hashlib import sha256
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import uuid

from . import file_delivery as io


TrialError = io.FileDeliveryError
TASK_SCHEMA = 'solo-dev-task/v1'
SPLIT = 'development-only'
MAX_REQUEST = 384 * 1024
MAX_REPLY = 1200 * 1024
TASK_FIELDS = {'schema','split','case_id','source_family','prompt','entry','baseline','cases'}
REPLY_FIELDS = {'schema','request_sha256','model_api_requests','cleanup_confirmed'}
GENERATION_FIELDS = {'run_state','runtime_code','artifact','trace'}
PROBE_FIELDS = {'probe_status','output'}


def _digest(value):
    return sha256(value).hexdigest()


def _text(value, limit):
    try:
        return isinstance(value,str) and '\0' not in value and 0 < len(value) <= limit and bool(value.encode('utf-8'))
    except UnicodeError:
        return False


def _read_file(value, cap):
    path = io._absolute_path(value)
    io._check_directory_chain(path.parent)
    info = io._unlinked_stat(path)
    io._require(info is not None and stat.S_ISREG(info.st_mode) and info.st_nlink==1,'invalid_trial_file')
    with path.open('rb') as stream:
        raw = stream.read(cap+1)
    io._require(len(raw)<=cap,'trial_file_too_large')
    return raw


def _task(path, expected_sha):
    io._require(io._is_digest(expected_sha),'invalid_task_sha256')
    raw = _read_file(path,MAX_REQUEST)
    io._require(_digest(raw)==expected_sha,'task_sha256_mismatch')
    return validate_task(io._decode(raw,'invalid_task_json'))


def validate_task(task):
    io._require(io._fields(task,TASK_FIELDS) and task['schema']==TASK_SCHEMA and task['split']==SPLIT,
                'invalid_development_task')
    baseline, entry, cases = task['baseline'],task['entry'],task['cases']
    io._require(all(io._matches(io._ID,task[key]) for key in ('case_id','source_family'))
                and _text(task['prompt'],8000) and task['prompt'].strip()
                and io._relative_file(entry) and entry.endswith('.py')
                and isinstance(baseline,dict) and len(baseline)<=16
                and all(_text(v,60_000) for v in baseline.values()),'invalid_task_inputs')
    io._validate_paths(baseline.keys() | {entry},'invalid_task_paths')
    io._require(all(not io._RESTRICTED_PART.search(part) for path in baseline.keys() | {entry}
                    for part in path.split('/')),'restricted_trial_path')
    io._require(isinstance(cases,dict)
                and all(io._fields(pair,{'input','expected'}) for pair in cases.values())
                and io._case_map({k:[v['input'],v['expected']] for k,v in cases.items()}),'invalid_task_cases')
    return task


def _candidate_digest(root):
    source = root/'solo'
    io._check_directory_chain(source)
    manifest = {p.name:_digest(_read_file(p,1024*1024)) for p in sorted(source.glob('*.py'))}
    io._require({'fixture_trial.py','runtime.py'} <= manifest.keys(),'missing_solo_sources')
    return _digest(io._canonical(manifest))


def _invoke(root, cwd, request, *, timeout):
    raw = io._canonical(request)
    io._require(len(raw)<=MAX_REQUEST,'trial_request_too_large')
    # Use a trusted checkout only. Candidate Python files are data, never code
    # loaded into this process or used to choose the child executable.
    launcher = "import runpy,sys; sys.path.insert(0,sys.argv[1]); runpy.run_module('solo.fixture_trial',run_name='__main__')"
    command = [sys.executable,'-I','-B','-X','utf8','-c',launcher,str(root)]
    env = {name:value for name,value in os.environ.items() if name.upper() in io._RUNTIME_ENV}
    try:
        proc = subprocess.run(command,input=raw,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                              cwd=cwd,env=env,shell=False,timeout=timeout,check=False)
    except subprocess.TimeoutExpired:
        raise TrialError('trial_process_timeout') from None
    except OSError:
        raise TrialError('trial_process_start_failed') from None
    io._require(proc.returncode==0 and len(proc.stdout)<=MAX_REPLY,'invalid_trial_process_reply')
    response = io._decode(proc.stdout,'invalid_trial_process_json')
    fields = GENERATION_FIELDS if request['op']=='generate' else PROBE_FIELDS
    io._require(io._fields(response,REPLY_FIELDS|fields) and response['schema']=='solo-fixture-reply/v1'
                and response['request_sha256']==_digest(raw) and type(response['model_api_requests']) is int
                and response['model_api_requests']==0 and type(response['cleanup_confirmed']) is bool,
                'trial_response_binding_failed')
    return response


def _blob(value, cap):
    if value is None:
        return None
    try:
        data = base64.b64decode(value,validate=True)
    except (TypeError, ValueError):
        raise TrialError('invalid_trial_blob_encoding') from None
    io._require(0<len(data)<=cap,'invalid_trial_blob_size')
    return data


def _save(out, name, data):
    with (out/name).open('xb') as stream:
        stream.write(data)
    return dict(path=name,size_bytes=len(data),sha256=_digest(data))


def _json(out, name, data):
    return _save(out,name,io._canonical(data)+b'\n')


def _result(out, report, **updates):
    report.update(updates)
    _json(out,'receipt.json',report)
    return report


def _trace_summary(raw, state, candidate, entry):
    trace = io._decode(raw,'invalid_trial_trace')
    io._require(isinstance(trace,dict) and trace.get('schema')=='solo-private-trace-v1'
                and trace.get('private') is True and trace.get('coverage')=='recorded'
                and isinstance(trace.get('turn'),dict) and trace['turn'].get('state')==state
                and isinstance(trace.get('events'),list),'trial_trace_mismatch')
    terminals = [event['payload'] for event in trace['events'] if event['kind']=='trace.run_result']
    io._require(len(terminals)==1 and terminals[0].get('state')==state,'trial_trace_terminal_mismatch')
    if candidate is not None:
        delivery = terminals[0].get('delivery') or {}
        io._require(delivery.get('status')=='pass'
                    and any(c.get('path')==entry and c.get('bytes')==len(candidate)
                            and c.get('sha256')==_digest(candidate) and c.get('status')=='pass'
                            for c in delivery.get('checks',[])),'trial_artifact_trace_mismatch')
    return terminals[0]


def run_trial(task_path, task_sha256, out_dir, *, solo_root, candidate_source,
              candidate_revision, repeat_id, image_id, run_id):
    """Fresh, development-only fixture. Terminal proof is never inferred from prose."""
    out = io._absolute_path(out_dir)
    io._check_new_output(out)
    task = _task(task_path,task_sha256)
    io._require(io._matches(io._ID,run_id) and io._matches(io._ID,candidate_revision)
                and type(repeat_id) is int and 1<=repeat_id<=1_000_000
                and isinstance(image_id,str) and re.fullmatch(r'sha256:[a-f0-9]{64}',image_id)
                and (candidate_source is None or _text(candidate_source,60_000)),
                'invalid_trial_identity_or_fixture')
    root = io._absolute_path(solo_root)
    io._check_directory_chain(root)
    code_digest = _candidate_digest(root)
    identity = dict(run_id=run_id,harness_id='agentharness-solo',case_id=task['case_id'],
                    source_family=task['source_family'],repeat_id=repeat_id,candidate_revision=candidate_revision,
                    source_sha256=code_digest,task_sha256=task_sha256,
                    fixture_sha256=_digest(io._canonical(candidate_source)),image_id=image_id,
                    scorer_sha256=_digest(Path(__file__).read_bytes()+b'\0'+Path(io.__file__).read_bytes()))
    common = dict(schema='solo-fixture-cli/v1',entry=task['entry'],image_id=image_id,source_sha256=code_digest)
    generation = dict(**common,nonce=uuid.uuid4().hex,op='generate',prompt=task['prompt'],
                      baseline=task['baseline'],fixture_source=candidate_source)
    io._require(len(io._canonical(generation))<=MAX_REQUEST,'trial_request_too_large')
    out.mkdir(mode=0o700,exist_ok=False)
    _json(out,'intent.json',dict(schema='solo-trial-intent/v1',identity=identity,
                                 generation_request_sha256=_digest(io._canonical(generation)),
                                 generation_nonce=generation['nonce']))
    report = dict(schema='solo-trial-receipt/v1',split=SPLIT,identity=identity,model_api_requests=0,
                  status='ENV_OR_GRADER_ERROR',score=None,run_state='unavailable',reason=None,
                  artifact=None,trace=None,cleanup_confirmed=False,checks=[],requests=[])
    try:
        response = _invoke(root,out,generation,timeout=90)
        generation_meta = {key:value for key,value in response.items() if key not in ('trace','artifact')}
        generation_receipt = _json(out,'generation.result.json',generation_meta)
        report['requests'].append(dict(phase='generate',sha256=_digest(io._canonical(generation)),
                                       receipt=generation_receipt))
        state, code = response['run_state'],response['runtime_code']
        io._require(state in ('completed','failed','stopped','interrupted','unavailable')
                    and io._matches(io._REASON,code),'invalid_runtime_state')
        report.update(run_state=state,cleanup_confirmed=response['cleanup_confirmed'])
        trace = _blob(response['trace'],768*1024)
        candidate = _blob(response['artifact'],240*1024)
        io._require(candidate is None or (trace is not None and state=='completed'),'unexpected_artifact')
        terminal = _trace_summary(trace,state,candidate,task['entry']) if trace is not None else None
        if trace is not None:
            report['trace'] = _save(out,'trace.private.json',trace)
        io._require(_candidate_digest(root)==code_digest,'solo_sources_changed')
        if not response['cleanup_confirmed']:
            return _result(out,report,reason=code if state=='unavailable' else 'cleanup_unconfirmed')
        if state=='failed' and code=='missing_artifact' and terminal and terminal.get('failure_code')==code:
            return _result(out,report,status='AGENT_FAIL',score=0,reason='missing_artifact')
        if state!='completed':
            return _result(out,report,reason=code)
        io._require(candidate is not None and terminal is not None,'missing_completed_evidence')
        candidate_text = candidate.decode('utf-8')
        io._require(_text(candidate_text,60_000),'invalid_candidate_text')
        report['artifact'] = _save(out,'artifact.bin',candidate)
        files = {**task['baseline'],task['entry']:candidate_text}
        for case_id,case in sorted(task['cases'].items()):
            probe = dict(**common,nonce=uuid.uuid4().hex,op='probe',candidate=files,input=case['input'])
            report['cleanup_confirmed'] = False
            request = dict(phase='probe',case_id=case_id,nonce=probe['nonce'],sha256=_digest(io._canonical(probe)))
            _json(out,f'probe-{case_id}.intent.json',request)
            observed = _invoke(root,out,probe,timeout=65)
            report['requests'].append({**request,'receipt':_json(out,f'probe-{case_id}.result.json',observed)})
            report['cleanup_confirmed'] = observed['cleanup_confirmed']
            outcome = observed['probe_status']
            io._require(outcome in ('observed','candidate_exit','invalid_output','environment_error')
                        and (outcome=='observed' or observed['output'] is None),'invalid_probe_result')
            if not observed['cleanup_confirmed'] or outcome=='environment_error':
                return _result(out,report,reason='verifier_environment_error')
            output = io._canonical(observed['output']) if outcome=='observed' else None
            passed = output is not None and output==io._canonical(case['expected'])
            report['checks'].append(dict(case_id=case_id,status='pass' if passed else
                                         'wrong_result' if outcome=='observed' else outcome,
                                         observed_sha256=_digest(output) if output is not None else None))
        io._require(_candidate_digest(root)==code_digest,'solo_sources_changed')
    except (TrialError, UnicodeError, RecursionError, KeyError, TypeError) as exc:
        return _result(out,report,reason=str(exc) if isinstance(exc,TrialError) else 'invalid_trial_evidence')
    passed = all(row['status']=='pass' for row in report['checks'])
    return _result(out,report,status='PASS' if passed else 'AGENT_FAIL',score=int(passed),
                   reason='independent_checks_passed' if passed else 'independent_check_failed')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('task','task-sha256','out','solo-root','candidate-revision','image-id','run-id'):
        parser.add_argument('--'+name,required=True)
    parser.add_argument('--repeat-id',type=int,required=True)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--fixture-source')
    group.add_argument('--empty',action='store_true')
    args = parser.parse_args(argv)
    try:
        source = _read_file(args.fixture_source,240*1024).decode('utf-8') if args.fixture_source else None
        result = run_trial(args.task,args.task_sha256,args.out,solo_root=args.solo_root,candidate_source=source,
                           candidate_revision=args.candidate_revision,repeat_id=args.repeat_id,
                           image_id=args.image_id,run_id=args.run_id)
    except (OSError, ValueError, RecursionError):
        parser.exit(2,'Invalid or unreadable trial input.\n')
    print(f"{result['status']} {result['reason']}")
    return {'PASS':0,'AGENT_FAIL':1,'ENV_OR_GRADER_ERROR':2}[result['status']]


if __name__=='__main__':
    raise SystemExit(main())
