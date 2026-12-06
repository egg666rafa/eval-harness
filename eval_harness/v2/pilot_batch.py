"""Offline R6 schedule and scoring process. Generation is an external peer."""
import argparse
import json
from pathlib import Path
import sys
from uuid import uuid4

from . import file_delivery as io
from . import pilot_campaign as campaign
from . import pilot_intake as intake
from . import pilot_preflight as preflight
from . import solo_trial as trial


CHECKPOINT_CASE = 'lab-duration-cli'
MAX_CALLS, MAX_OUTPUT, DAILY_TOKENS = 4, 3072, 100_000
VALID = {'PASS', 'AGENT_FAIL'}


def slot_limit(result):
    if result['status'] != 'BUDGET_STOPPED':
        return False
    usage = result['usage']
    if 'checkpoints' in result:
        usage = next(row['usage'] for row in result['checkpoints'] if row['status'] == 'BUDGET_STOPPED')
    return usage['attempted'] == usage['reported'] == MAX_CALLS


def load_panel(panel_dir, solo_root, *, custody_path=preflight.CUSTODY):
    readiness = preflight.check(panel_dir, solo_root, custody_path=custody_path)
    io._require('panel_pins_need_recalibration' not in readiness['blockers'], 'batch_panel_pin_drift')
    io._require(readiness['custody']['status'] != 'not_configured', 'batch_custody_not_configured')
    io._require(readiness['custody']['status'] == 'declared_pending_verification', 'batch_custody_schedule_mismatch')
    raw = trial._read_file(panel_dir/'schedule.draft.json', 128*1024)
    io._require(trial._digest(raw) == readiness['draft_sha256'], 'batch_schedule_drift')
    draft = io._decode(raw, 'invalid_batch_schedule')
    for row in draft['slots']:
        if row['case_id'] == CHECKPOINT_CASE:
            continue
        task = trial._task(panel_dir/row['case_id']/'task.json', row['task_sha256'])
        io._require(all(task[k] == row[k] for k in ('case_id', 'source_family')), 'batch_task_identity_drift')
    code = {p.name: trial._digest(p.read_bytes()) for p in map(Path, (
        __file__, preflight.__file__, campaign.__file__, intake.__file__))}
    proposal = dict(schedule_sha256=readiness['draft_sha256'], custody_sha256=readiness['custody']['sha256'],
                    pins=draft['pins'], scoring_sources=code, python=sys.version.split()[0], slots=len(draft['slots']),
                    max_calls_per_checkpoint=MAX_CALLS, max_output_per_checkpoint=MAX_OUTPUT,
                    daily_tokens_per_checkpoint=DAILY_TOKENS)
    return proposal, draft['slots']


def run(out, *, panel_dir, solo_root, contract, slots, generate):
    out = io._absolute_path(out)
    io._check_new_output(out)
    out.mkdir(mode=0o700)
    trial._json(out, 'intent.json', contract)
    run_id = contract['run_id']
    pins = contract['evaluation']['pins']
    rows = [row | dict(status='NOT_RUN', score=None) for row in slots]
    resume_after = contract.get('resume_after', 0)
    for index, row in enumerate(rows, 1):
        if index <= resume_after:
            row['status'] = 'PRIOR_SEGMENT'
            continue
        path = out/f'{index:02}-{row["case_id"]}'
        try:
            if row['case_id'] == CHECKPOINT_CASE:
                result = campaign.run(path, solo_root=solo_root, run_id=run_id, repeat_id=row['repeat_id'],
                                      image_id=pins['image_id'], source_sha256=pins['solo_source_sha256'],
                                      task_sha256=row['task_sha256'], max_calls=MAX_CALLS, max_output=MAX_OUTPUT,
                                      daily_tokens=DAILY_TOKENS, generate=generate)
                receipt = path/'receipt.json'
            else:
                path.mkdir()
                task_path = panel_dir/row['case_id']/'task.json'
                task = trial._task(task_path, row['task_sha256'])
                request = {k: task[k] for k in ('case_id', 'source_family', 'prompt', 'entry', 'baseline')} | dict(
                    schema='solo-pilot-request/v1', run_id=run_id, repeat_id=row['repeat_id'],
                    task_sha256=row['task_sha256'], source_sha256=pins['solo_source_sha256'],
                    image_id=pins['image_id'], max_calls=MAX_CALLS, max_output=MAX_OUTPUT,
                    daily_tokens=DAILY_TOKENS, nonce=uuid4().hex)
                trial._json(path, 'request.json', request)
                raw = generate(request, path/'generation')
                delivery_sha = trial._digest(raw)
                delivery = intake.validate_delivery(request, raw, delivery_sha)
                result = intake.score(task_path, row['task_sha256'], request, raw, delivery_sha,
                                      path/'score', solo_root=solo_root)
                if result['status'] == 'ENV_OR_GRADER_ERROR' and delivery['cleanup_confirmed']:
                    if delivery['runtime_code'] == 'budget_stopped':
                        result['status'] = 'BUDGET_STOPPED'
                    elif (delivery['runtime_code'].startswith(('provider_', 'network_'))
                          or delivery['usage']['unknown']):
                        result['status'] = 'PROVIDER_ERROR'
                receipt = path/'score'/'receipt.json'
            score_ref = trial._read_file(receipt, 128*1024)
            row.update(status=result['status'], score=result['score'], reason=result['reason'],
                       usage=result['usage'], receipt=str(receipt.relative_to(out)),
                       receipt_sha256=trial._digest(score_ref))
            if slot_limit(result):
                row['status'] = 'SLOT_REQUEST_LIMIT'
        except (trial.TrialError, OSError):
            row.update(status='ENV_OR_GRADER_ERROR', reason='batch_slot_receipt_or_io_error')
        trial._json(path if path.is_dir() else out, f'slot-{index:02}.json', row)
        if row['status'] not in VALID | {'SLOT_REQUEST_LIMIT'}:
            break
    valid = sum(row['status'] in VALID for row in rows)
    return trial._result(out, dict(schema='solo-r6-batch-score/v1', run_id=run_id, rows=rows,
                                  status='completed' if all(row['status'] in VALID | {
                                      'SLOT_REQUEST_LIMIT', 'PRIOR_SEGMENT'} for row in rows) else 'stopped',
                                  valid=valid,
                                  passed=sum(row['status'] == 'PASS' for row in rows)))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('panel-dir', 'solo-root', 'out'):
        parser.add_argument('--'+name, required=True, type=Path)
    parser.add_argument('--one-repeat', action='store_true')
    parser.add_argument('--custody', type=Path, default=preflight.CUSTODY,
                        help='Operator-held metadata; not provided by this repository')
    args = parser.parse_args(argv)
    proposal, slots = load_panel(args.panel_dir, args.solo_root, custody_path=args.custody)
    if args.one_repeat:
        slots = [slot for slot in slots if slot['repeat_id'] == 1]
        proposal = proposal | dict(slots=len(slots), repeat_ids=[1])
    print(json.dumps(proposal), flush=True)
    first = sys.stdin.buffer.readline(64*1024)
    if not first:
        return
    contract = io._decode(first, 'invalid_batch_contract')
    io._require(isinstance(contract, dict) and contract.get('evaluation') == proposal
                and io._matches(io._ID, contract.get('run_id')), 'batch_contract_drift')
    resume_after = contract.get('resume_after', 0)
    io._require(type(resume_after) is int and 0 <= resume_after < len(slots), 'invalid_batch_resume_position')

    def generate(request, _generation_dir):
        print(json.dumps(dict(request=request), ensure_ascii=True), flush=True)
        raw = sys.stdin.buffer.readline(trial.MAX_REQUEST+2)
        io._require(raw.endswith(b'\n') and len(raw) <= trial.MAX_REQUEST+1, 'invalid_generation_frame')
        return raw[:-1]

    run(args.out, panel_dir=args.panel_dir, solo_root=args.solo_root, contract=contract, slots=slots, generate=generate)


if __name__ == '__main__':
    main()
