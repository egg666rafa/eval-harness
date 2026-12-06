"""Calibrate one registered three-checkpoint Solo development task, offline."""
import argparse
import ast
from pathlib import Path
import re
import sys

from . import file_delivery as io
from . import solo_trial as trial


POOLS = {'regression':'local', 'dev':'local', 'validation_id':'unbound', 'heldout_ood':'unbound'}
ROOT = Path(__file__).resolve().parents[2]
ASSETS = ROOT/'eval_harness'/'v2'/'platform'/'datasets'
REGISTRY = ASSETS/'solo_campaign_registry.json'


def validate_registry(registry):
    """Validate metadata only; never read validation or holdout materials."""
    io._require(io._fields(registry,{'schema','pools'}) and registry['schema']=='solo-campaign-registry/v1'
                and isinstance(registry['pools'],list),'invalid_pool_registry')
    pools, families, identities = {}, {}, (set(),set(),set())
    for row in registry['pools']:
        io._require(io._fields(row,{'id','status','entries'}) and isinstance(row['id'],str)
                    and row['id'] in POOLS and row['id'] not in pools
                    and row['status']==POOLS[row['id']] and isinstance(row['entries'],list)
                    and (row['status']=='local' or not row['entries']),'invalid_pool_row')
        pools[row['id']] = row
        for entry in row['entries']:
            io._require(io._fields(entry,{'case_id','source_family','path','sha256'})
                        and all(io._matches(io._ID,entry[k]) for k in ('case_id','source_family'))
                        and io._relative_file(entry['path']) and io._is_digest(entry['sha256'])
                        and not any(io._RESTRICTED_PART.search(part) for part in entry['path'].split('/')),
                        'invalid_pool_entry')
            family = entry['source_family']
            io._require(families.setdefault(family,row['id'])==row['id'],'source_family_crosses_pools')
            values = entry['case_id'],entry['path'].casefold(),entry['sha256']
            for seen,value in zip(identities,values):
                io._require(value not in seen,'duplicate_pool_artifact_or_case')
                seen.add(value)
    io._require(pools.keys()==POOLS.keys(),'missing_campaign_pool')
    return pools


def _campaign(raw, enrollment):
    data = io._decode(raw,'invalid_checkpoint_task')
    io._require(io._fields(data,{'schema','case_id','source_family','entry','steps','known_wrong_final'})
                and data['schema']=='solo-checkpoint-dev/v1'
                and all(data[k]==enrollment[k] for k in ('case_id','source_family'))
                and io._relative_file(data['entry']) and data['entry'].endswith('.py')
                and isinstance(data['steps'],list) and len(data['steps'])==3
                and trial._text(data['known_wrong_final'],60_000),'invalid_checkpoint_task')
    cases, sources = {}, set()
    for step in data['steps']:
        io._require(io._fields(step,{'prompt','oracle','new_cases'}) and trial._text(step['prompt'],8000)
                    and bool(step['prompt'].strip()) and trial._text(step['oracle'],60_000)
                    and step['oracle'] not in sources and isinstance(step['new_cases'],dict)
                    and not cases.keys() & step['new_cases'].keys()
                    and all(io._fields(case,{'input','expected'}) for case in step['new_cases'].values())
                    and io._case_map({k:[v['input'],v['expected']] for k,v in step['new_cases'].items()}),
                    'invalid_checkpoint_step')
        cases.update(step['new_cases'])
        sources.add(step['oracle'])
    io._require(len(cases)<=8 and data['known_wrong_final'] not in sources,'invalid_checkpoint_controls')
    return data


def _quality(artifact):
    """Observed static measures; neither a SlopCodeBench score nor a gate."""
    try:
        code = artifact.decode('utf-8')
        tree = ast.parse(code)
    except (UnicodeError, SyntaxError, RecursionError, ValueError):
        return {'status':'unavailable','method':'python-ast-observation/v1'}
    nodes = list(ast.walk(tree))
    return dict(status='observed',method='python-ast-observation/v1',
                nonblank_lines=sum(bool(line.strip()) for line in code.splitlines()),
                functions=sum(isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef)) for node in nodes),
                branch_loop_nodes=sum(isinstance(node,(ast.If,ast.IfExp,ast.For,ast.AsyncFor,ast.While,
                                                       ast.ExceptHandler,ast.Match)) for node in nodes))


def calibrate(out_dir, *, solo_root, image_id, run_id, case_id='lab-duration-cli'):
    """Admit this one synthetic family for Dev only, not for a model score."""
    registry_raw = trial._read_file(REGISTRY,64*1024)
    pools = validate_registry(io._decode(registry_raw,'invalid_pool_registry'))
    rows = [row for row in pools['dev']['entries'] if row['case_id']==case_id]
    io._require(len(rows)==1 and io._matches(io._ID,run_id) and len(run_id)<=42
                and io._matches(re.compile(r'sha256:[a-f0-9]{64}'),image_id),'unregistered_case_or_run')
    enrollment = rows[0]
    dev_prefix = (ASSETS/'dev_expansion').relative_to(ROOT).as_posix()+'/'
    io._require(enrollment['path'].startswith(dev_prefix),'outside_development_assets')
    for guard in pools['regression']['entries']:
        guard_raw = trial._read_file(ROOT/guard['path'],trial.MAX_REQUEST)
        # This enrollment hashes LF-normalized source text across checkouts.
        io._require(trial._digest(guard_raw.replace(b'\r\n',b'\n'))==guard['sha256'],
                    'regression_source_sha256_mismatch')
    raw = trial._read_file(ROOT/enrollment['path'],trial.MAX_REQUEST)
    io._require(trial._digest(raw)==enrollment['sha256'],'campaign_sha256_mismatch')
    data = _campaign(raw,enrollment)
    solo_root = io._absolute_path(solo_root)
    source_pin = trial._candidate_digest(solo_root)
    out = io._absolute_path(out_dir)
    io._check_new_output(out)
    out.mkdir(mode=0o700)
    pins = dict(registry_sha256=trial._digest(registry_raw),task_sha256=enrollment['sha256'],
                solo_source_sha256=source_pin,image_id=image_id,
                campaign_sha256=trial._digest(Path(__file__).read_bytes()),
                scorer_files={p.name:trial._digest(p.read_bytes()) for p in
                              (Path(trial.__file__),Path(io.__file__))},
                python=sys.version.split()[0])
    trial._json(out,'intent.json',dict(schema='solo-campaign-intent/v1',run_id=run_id,pins=pins))
    report = dict(schema='solo-campaign-admission/v1',run_id=run_id,case_id=case_id,
                  source_family=data['source_family'],split='development-only',pins=pins,
                  admission='denied',h0_status='not_frozen',model_api_requests=0,rows=[])
    entry = data['entry']
    cases, previous = {}, None

    def phase(name,index,source,base,cases_now,new_ids):
        step = data['steps'][index]
        baseline = {} if base is None else {entry:base.decode('utf-8')}
        request = dict(schema=trial.TASK_SCHEMA,split=trial.SPLIT,case_id=f'{case_id}-c{index+1}',
                       source_family=data['source_family'],prompt=step['prompt'],entry=entry,
                       baseline=baseline,cases=cases_now)
        task = trial._json(out,name+'.task.json',request)
        directory = out/name
        io._require(trial._candidate_digest(solo_root)==source_pin,'campaign_source_drift')
        result = trial.run_trial(out/task['path'],task['sha256'],directory,solo_root=solo_root,
                                 candidate_source=source,candidate_revision='solo-local-r5',
                                 repeat_id=1,image_id=image_id,run_id=f'{run_id}-{name}')
        checks = {row['case_id']:row['status'] for row in result['checks']}
        ref = result['artifact']
        artifact = None
        if ref is not None:
            io._require(ref['path']=='artifact.bin','unexpected_campaign_artifact_path')
            artifact = trial._read_file(directory/ref['path'],240*1024)
            io._require(len(artifact)==ref['size_bytes'] and trial._digest(artifact)==ref['sha256'],
                        'campaign_artifact_hash_mismatch')
        receipt = trial._read_file(directory/'receipt.json',128*1024)
        io._require(result['identity']['source_sha256']==source_pin,'campaign_source_drift')
        row = dict(role=name,checkpoint=index+1,status=result['status'],reason=result['reason'],
                   cleanup_confirmed=result['cleanup_confirmed'],
                   predecessor_sha256=trial._digest(base) if base is not None else None,
                   artifact_sha256=ref['sha256'] if ref is not None else None,
                   receipt=dict(path=f'{name}/receipt.json',sha256=trial._digest(receipt)),
                   new_feature={k:checks.get(k,'not_run') for k in sorted(new_ids)},
                   regression={k:checks.get(k,'not_run') for k in sorted(cases_now.keys()-new_ids)},
                   static_quality=_quality(artifact) if artifact is not None else None)
        report['rows'].append(row)
        return row,artifact

    def finish(reason, admitted=False):
        return trial._result(out,report,reason=reason,admission='admitted_dev' if admitted else 'denied')

    try:
        final_seed = None
        for index,step in enumerate(data['steps']):
            new_ids = set(step['new_cases'])
            cases.update(step['new_cases'])
            if index==2:
                final_seed = previous
            row,previous = phase(f'oracle-{index+1}',index,step['oracle'],previous,cases,new_ids)
            if row['status']!='PASS' or not row['cleanup_confirmed'] or previous is None:
                return finish('oracle_not_confirmed')
        null_row,_ = phase('null',0,None,None,data['steps'][0]['new_cases'],set(data['steps'][0]['new_cases']))
        if (null_row['status'],null_row['reason'],null_row['cleanup_confirmed'])!=('AGENT_FAIL','missing_artifact',True):
            return finish('null_not_confirmed')
        wrong,_ = phase('known-wrong',2,data['known_wrong_final'],final_seed,cases,new_ids)
        if (wrong['status']!='AGENT_FAIL' or wrong['reason']!='independent_check_failed'
                or not wrong['cleanup_confirmed']
                or any(v!='pass' for v in wrong['new_feature'].values())
                or 'wrong_result' not in wrong['regression'].values()):
            return finish('historical_regression_not_confirmed')
    except (trial.TrialError,OSError) as exc:
        return finish(str(exc) if isinstance(exc,trial.TrialError) else 'campaign_io_error')
    return finish('oracle_null_and_regression_controls_confirmed',admitted=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for opt in ('out','solo-root','image-id','run-id'):
        parser.add_argument('--'+opt,required=True)
    args = parser.parse_args(argv)
    try:
        report = calibrate(args.out,solo_root=args.solo_root,image_id=args.image_id,run_id=args.run_id)
    except (ValueError,OSError):
        parser.exit(2,'Campaign input or registry rejected.\n')
    print(report['admission'],report['reason'])
    return 0 if report['admission']=='admitted_dev' else 1


if __name__=='__main__':
    raise SystemExit(main())
