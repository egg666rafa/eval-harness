"""Read-only readiness checks for the R6 pilot; not a freeze or launch command."""
import argparse
import json
from pathlib import Path

from . import file_delivery as io
from . import solo_campaign as campaign
from . import solo_panel as panel
from . import solo_trial as trial


CUSTODY = campaign.ASSETS/'r6_custody.json'
BLIND_POOLS = {'validation_id': 'before_merge', 'heldout_ood': 'milestone'}
SUMMARY = ['total', 'valid', 'passed', 'verdict']


def custody_status(raw, draft_sha):
    data = io._decode(raw, 'invalid_r6_custody')
    io._require(io._fields(data, {'schema', 'dev_schedule_sha256', 'pools'})
                and data['schema'] == 'solo-r6-custody/v1'
                and io._is_digest(data['dev_schedule_sha256'])
                and io._fields(data['pools'], set(BLIND_POOLS)), 'invalid_r6_custody')
    for key, timing in BLIND_POOLS.items():
        row = data['pools'][key]
        io._require(io._fields(row, {'version', 'count', 'material_sha256', 'scorer_sha256',
                                    'overlap_review', 'acl', 'read_denial', 'timing', 'run_limit', 'summary'})
                    and io._matches(io._ID, row['version']) and type(row['count']) is int and row['count'] > 0
                    and all(io._is_digest(row[field]) for field in ('material_sha256', 'scorer_sha256'))
                    and row['overlap_review'] == 'case_ids_and_source_family_labels_only'
                    and row['acl'] == 'custodian_and_system_reported' and row['read_denial'] == 'pending'
                    and row['timing'] == timing and row['run_limit'] is None and row['summary'] == SUMMARY,
                    'invalid_r6_custody_pool')
    return dict(status='declared_pending_verification' if data['dev_schedule_sha256'] == draft_sha
                else 'dev_schedule_mismatch', sha256=trial._digest(raw), pools=data['pools'])


def _custody_readiness(path, draft_sha):
    path = io._absolute_path(path)
    if io._unlinked_stat(path) is None:
        return {'status': 'not_configured'}
    return custody_status(trial._read_file(path, 16*1024), draft_sha)


def check(panel_dir, solo_root, *, custody_path=CUSTODY):
    root = io._absolute_path(panel_dir)
    admission = io._decode(trial._read_file(root/'receipt.json',128*1024),'invalid_panel_receipt')
    ref = admission['schedule']
    io._require(admission['schema']=='solo-panel-admission/v1'
                and admission['admission']=='admitted_dev_panel'
                and admission['model_api_requests']==0 and ref['path']=='schedule.draft.json',
                'pilot_panel_not_admitted')
    raw = trial._read_file(root/ref['path'],128*1024)
    io._require(trial._digest(raw)==ref['sha256'] and len(raw)==ref['size_bytes'],'pilot_schedule_drift')
    draft = io._decode(raw,'invalid_pilot_schedule')
    io._require(draft['schema']=='solo-pilot-schedule-draft/v1' and draft['status']=='not_authorized'
                and draft['pins']==admission['pins'],'invalid_pilot_schedule')
    tasks = admission['tasks']
    expected = [{key:row[key] for key in ('case_id','source_family','task_sha256')} | {'repeat_id':n}
                for n in range(1,4) for row in tasks]
    io._require(len(tasks)==12 and all(row['admitted'] is True for row in tasks)
                and len({row['case_id'] for row in tasks})==12
                and len({row['source_family'] for row in tasks})>=8
                and draft['slots']==expected,'pilot_schedule_shape_mismatch')
    registry = trial._read_file(campaign.REGISTRY,64*1024)
    pools = campaign.validate_registry(io._decode(registry,'invalid_pool_registry'))
    pins = draft['pins']
    actual_source = trial._candidate_digest(io._absolute_path(solo_root))
    actual_eval = {p.name:trial._digest(p.read_bytes()) for p in
                   map(Path,(panel.__file__,campaign.__file__,trial.__file__,io.__file__))}
    blockers = []
    if (pins['registry_sha256']!=trial._digest(registry)
            or pins['pack_sha256']!=trial._digest(trial._read_file(panel.PACK,trial.MAX_REQUEST))
            or pins['solo_source_sha256']!=actual_source or pins['eval_sources']!=actual_eval):
        blockers.append('panel_pins_need_recalibration')
    for key in ('validation_id','heldout_ood'):
        if pools[key]['status']=='unbound':
            blockers.append(key+'_custody_unbound')
    draft_sha = trial._digest(raw)
    custody = _custody_readiness(custody_path, draft_sha)
    if custody['status'] == 'not_configured':
        blockers.append('custody_not_configured')
    # No credentials, authority documents or external custody read path in this tool.
    # A separate authorized operator must review real execution and spending.
    blockers.extend(('external_operator_and_batch_budget_not_admitted','r6_not_authorized'))
    return dict(schema='solo-pilot-preflight/v1',status='blocked',h0_frozen=False,
                model_api_requests=0,scheduled_slots=len(expected),blockers=blockers,
                draft_sha256=draft_sha,solo_source_sha256=actual_source,custody=custody)


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--panel-dir',required=True)
    p.add_argument('--solo-root',required=True)
    p.add_argument('--custody',default=CUSTODY,help='Metadata-only custody declaration')
    args=p.parse_args(argv)
    try:
        result=check(args.panel_dir,args.solo_root,custody_path=args.custody)
    except (OSError,ValueError,TypeError,KeyError):
        p.exit(2,'Invalid or unreadable preflight inputs.\n')
    print(json.dumps(result,sort_keys=True))
    return 1


if __name__=='__main__':
    raise SystemExit(main())
