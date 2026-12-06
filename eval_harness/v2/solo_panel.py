"""Calibrate the explicitly pinned synthetic Solo Dev panel; no live model."""
import argparse
from pathlib import Path
import re

from . import file_delivery as io
from . import solo_campaign as campaign
from . import solo_trial as trial


PACK = campaign.ASSETS/'dev_expansion'/'solo_pilot_tasks.json'
CONTROLS = (('oracle','PASS',1),('null','AGENT_FAIL',0),('known-wrong','AGENT_FAIL',0))


def load_pack(raw, expected_sha, reserved):
    io._require(trial._digest(raw)==expected_sha,'pilot_pack_sha256_mismatch')
    pack = io._decode(raw,'invalid_pilot_pack')
    io._require(io._fields(pack,{'schema','fixtures'}) and pack['schema']=='solo-pilot-fixtures/v1'
                and isinstance(pack['fixtures'],list) and len(pack['fixtures'])==11,'invalid_pilot_pack')
    case_ids = {row['case_id'] for row in reserved}
    reserved_families = {row['source_family'] for row in reserved}
    for fixture in pack['fixtures']:
        io._require(io._fields(fixture,{'task','oracle','known_wrong'}),'invalid_pilot_fixture')
        task = fixture['task']
        trial.validate_task(task)
        cid, family = task['case_id'],task['source_family']
        io._require(cid not in case_ids and len(cid)<=32 and family not in reserved_families,
                    'pilot_case_or_family_conflict')
        case_ids.add(cid)
        sources = (fixture['oracle'],fixture['known_wrong'],task['baseline'].get(task['entry']))
        io._require(all(trial._text(src,60_000) for src in sources[:2])
                    and len(set(sources))==3 and len(task['cases'])>=2,'invalid_pilot_controls')
    return pack['fixtures']


def confirmed(result, control, cases):
    if (result['status'],result['score'])!=control[1:] or not result['cleanup_confirmed']:
        return False
    if control[0]=='null':
        return result['artifact'] is None and not result['checks'] and result['reason']=='missing_artifact'
    checks = {row['case_id']:row['status'] for row in result['checks']}
    return (result['artifact'] is not None and set(checks)==set(cases)
            and len(result['checks'])==len(cases)
            and (all(v=='pass' for v in checks.values()) if control[0]=='oracle'
                 else set(checks.values())=={'pass','wrong_result'}))


def calibrate(out_dir, *, pack_sha256, solo_root, image_id, run_id):
    io._require(io._matches(io._ID,run_id) and len(run_id)<=16
                and io._matches(re.compile(r'sha256:[a-f0-9]{64}'),image_id),'invalid_panel_identity')
    raw_registry = trial._read_file(campaign.REGISTRY,64*1024)
    pools = campaign.validate_registry(io._decode(raw_registry,'invalid_pool_registry'))
    # This launcher deliberately has no access path for validation or OOD data.
    fixtures = load_pack(trial._read_file(PACK,trial.MAX_REQUEST),pack_sha256,
                         pools['regression']['entries']+pools['dev']['entries'])
    out = io._absolute_path(out_dir)
    io._check_new_output(out)
    root = io._absolute_path(solo_root)
    watched = (Path(__file__),Path(campaign.__file__),Path(trial.__file__),Path(io.__file__))
    source_pin = trial._candidate_digest(root)
    code = {p.name:trial._digest(p.read_bytes()) for p in watched}
    pins = dict(pack_sha256=pack_sha256,registry_sha256=trial._digest(raw_registry),
                eval_sources=code,solo_source_sha256=source_pin,image_id=image_id)
    out.mkdir(mode=0o700)
    trial._json(out,'intent.json',dict(schema='solo-panel-intent/v1',run_id=run_id,pins=pins,
                                     tasks=[f['task']['case_id'] for f in fixtures]))
    report = dict(schema='solo-panel-admission/v1',run_id=run_id,pins=pins,admission='denied',
                  model_api_requests=0,h0_status='not_frozen',tasks=[],schedule=None)
    def finish(reason):
        return trial._result(out,report,reason=reason)
    try:
        long = campaign.calibrate(out/'long',solo_root=root,image_id=image_id,
                                  run_id=run_id+'-long')
        if long['admission']!='admitted_dev' or long['pins']['solo_source_sha256']!=source_pin:
            return finish('checkpoint_campaign_not_confirmed')
        raw = trial._read_file(out/'long'/'receipt.json',128*1024)
        report['tasks'].append(dict(case_id=long['case_id'],source_family=long['source_family'],
                                    task_sha256=long['pins']['task_sha256'],admitted=True,
                                    receipt=dict(path='long/receipt.json',sha256=trial._digest(raw))))
        for fixture in fixtures:
            task = fixture['task']
            cid = task['case_id']
            folder = out/cid
            folder.mkdir()
            entry = trial._json(folder,'task.json',task)
            row = dict(case_id=cid,source_family=task['source_family'],task_sha256=entry['sha256'],
                       admitted=False,controls=[])
            report['tasks'].append(row)
            for control, src in zip(CONTROLS,(fixture['oracle'],None,fixture['known_wrong'])):
                role = control[0]
                io._require(trial._candidate_digest(root)==source_pin,'panel_source_drift')
                result = trial.run_trial(folder/entry['path'],entry['sha256'],folder/role,solo_root=root,
                                         image_id=image_id,run_id=f'{run_id}-{cid}-{role}',repeat_id=1,
                                         candidate_source=src,candidate_revision='solo-local-r5')
                raw = trial._read_file(folder/role/'receipt.json',128*1024)
                accepted = confirmed(result,control,task['cases'])
                row['controls'].append(dict(role=role,status=result['status'],accepted=accepted,
                                            receipt=dict(path=f'{cid}/{role}/receipt.json',sha256=trial._digest(raw))))
                if not accepted:
                    return finish('control_not_confirmed')
            row['admitted'] = True
        io._require(trial._candidate_digest(root)==source_pin
                    and all(trial._digest(p.read_bytes())==code[p.name] for p in watched)
                    and trial._digest(trial._read_file(PACK,trial.MAX_REQUEST))==pack_sha256
                    and trial._read_file(campaign.REGISTRY,64*1024)==raw_registry,'panel_source_drift')
        families = {row['source_family'] for row in report['tasks']}
        if len(report['tasks'])!=12 or len(families)<8:
            return finish('panel_coverage_insufficient')
        schedule = dict(schema='solo-pilot-schedule-draft/v1',status='not_authorized',
                        pins=pins,slots=[{k:row[k] for k in ('case_id','source_family','task_sha256')}
                                        | {'repeat_id':repeat}
                                        for repeat in range(1,4) for row in report['tasks']])
        report['schedule'] = trial._json(out,'schedule.draft.json',schedule)
        report.update(admission='admitted_dev_panel',families=len(families))
    except (ValueError,OSError) as exc:
        return finish(str(exc) if isinstance(exc,trial.TrialError) else 'panel_io_or_schema_error')
    return finish('all_controls_confirmed')


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    for field in ('out','pack-sha256','solo-root','image-id','run-id'):
        p.add_argument('--'+field,required=True)
    args = p.parse_args(argv)
    try:
        report = calibrate(args.out,pack_sha256=args.pack_sha256,solo_root=args.solo_root,
                           image_id=args.image_id,run_id=args.run_id)
    except (ValueError,OSError):
        p.exit(2,'Panel input rejected.\n')
    print(report['admission'],report['reason'])
    return 0 if report['admission']=='admitted_dev_panel' else 1


if __name__=='__main__':
    raise SystemExit(main())
