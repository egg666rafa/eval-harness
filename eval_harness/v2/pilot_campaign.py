"""Drive a registered three-checkpoint Dev slot over an external generator."""
from pathlib import Path
import re
import uuid

from . import file_delivery as io
from . import pilot_intake as intake
from . import solo_campaign as campaign
from . import solo_trial as trial


def run(out_dir, *, solo_root, image_id, run_id, repeat_id, task_sha256, source_sha256,
        max_calls, max_output, daily_tokens, generate):
    """The trusted operator injects generation bound to the same batch wallet.

    generate(request, checkpoint_dir) returns the raw Solo delivery receipt.
    Only the request crosses into generation; the scoring directory is Eval-owned.
    """
    io._require(io._matches(io._ID, run_id) and type(repeat_id) is int and 1 <= repeat_id <= 3
                and io._matches(re.compile(r'sha256:[a-f0-9]{64}'), image_id)
                and all(type(n) is int and low <= n <= high for n, low, high in (
                    (max_calls, 1, 27), (max_output, 256, 16384), (daily_tokens, 1, 100000000)))
                and callable(generate), 'invalid_pilot_campaign_options')
    registry = campaign.validate_registry(io._decode(
        trial._read_file(campaign.REGISTRY, 64*1024), 'invalid_pool_registry'))
    enrollment = next(row for row in registry['dev']['entries'] if row['case_id'] == 'lab-duration-cli')
    raw = trial._read_file(campaign.ROOT/enrollment['path'], trial.MAX_REQUEST)
    io._require(trial._digest(raw) == enrollment['sha256'] == task_sha256, 'campaign_sha256_mismatch')
    data = campaign._campaign(raw, enrollment)
    root = io._absolute_path(solo_root)
    io._require(trial._candidate_digest(root) == source_sha256, 'campaign_source_drift')
    out = io._absolute_path(out_dir)
    io._check_new_output(out)
    out.mkdir(mode=0o700)
    checkpoints = [dict(checkpoint=n, status='NOT_RUN') for n in range(1, 4)]
    report = dict(schema='solo-pilot-campaign/v1', run_id=run_id, repeat_id=repeat_id,
                  case_id=data['case_id'], source_family=data['source_family'], task_sha256=task_sha256,
                  source_sha256=source_sha256, image_id=image_id, checkpoints=checkpoints,
                  campaign_driver_sha256=trial._digest(Path(__file__).read_bytes()),
                  usage=dict(attempted=0, reported=0, unknown=0, input=0, output=0),
                  score=None)
    trial._json(out, 'intent.json', {k: v for k, v in report.items() if k not in {'checkpoints', 'usage', 'score'}}
                | dict(max_calls=max_calls, max_output=max_output, daily_tokens=daily_tokens))
    entry = data['entry']
    previous, previous_sha, cases = None, None, {}
    for index, step in enumerate(data['steps'], 1):
        row = checkpoints[index-1]
        new_cases = step['new_cases']
        cases.update(new_cases)
        baseline = {} if previous is None else {entry: previous}
        task = dict(schema=trial.TASK_SCHEMA, split=trial.SPLIT, case_id=f"{data['case_id']}-c{index}",
                    source_family=data['source_family'], prompt=step['prompt'], entry=entry,
                    baseline=baseline, cases=cases)
        if trial._candidate_digest(root) != source_sha256:
            return trial._result(out, report, status='ENV_OR_GRADER_ERROR', reason='campaign_source_drift')
        task_ref = trial._json(out, f'c{index}.task.json', task)
        request = {k: task[k] for k in ('case_id', 'source_family', 'prompt', 'entry', 'baseline')} | dict(
            schema='solo-pilot-request/v1', run_id=run_id, repeat_id=repeat_id,
            task_sha256=task_ref['sha256'], source_sha256=source_sha256, image_id=image_id,
            nonce=uuid.uuid4().hex, max_calls=max_calls, max_output=max_output, daily_tokens=daily_tokens)
        trial._save(out, f'c{index}.request.json', io._canonical(request))
        row.update(predecessor_sha256=previous_sha, task_sha256=task_ref['sha256'])
        try:
            delivery = generate(request, out/f'c{index}-generation')
            io._require(isinstance(delivery, bytes), 'invalid_pilot_delivery')
            delivery_sha = trial._digest(delivery)
            payload = intake.validate_delivery(request, delivery, delivery_sha)
            row.update(delivery_sha256=delivery_sha, artifact_sha256=payload['artifact_sha256'],
                       generation_cleanup_confirmed=payload['cleanup_confirmed'], usage=payload['usage'])
            for key, value in payload['usage'].items():
                report['usage'][key] += value
            scored = intake.score(out/task_ref['path'], task_ref['sha256'], request, delivery, delivery_sha,
                                  out/f'c{index}-score', solo_root=root)
        except (trial.TrialError, OSError) as exc:
            # An absent or invalid receipt cannot establish usage or safe re-dispatch.
            reason = str(exc) if isinstance(exc, trial.TrialError) else 'campaign_io_error'
            row.update(status='ENV_OR_GRADER_ERROR', reason=reason)
            return trial._result(out, report, status=row['status'], reason=reason)
        status = scored['status']
        if status == 'ENV_OR_GRADER_ERROR' and payload['cleanup_confirmed']:
            code = payload['runtime_code']
            if code == 'budget_stopped':
                status = 'BUDGET_STOPPED'
            elif code.startswith(('provider_', 'network_')) or payload['usage']['unknown']:
                status = 'PROVIDER_ERROR'
        checks = {check['case_id']: check['status'] for check in scored['checks']}
        row.update(status=status, reason=scored['reason'],
                   score_receipt_sha256=trial._digest(trial._read_file(out/f'c{index}-score'/'receipt.json', 128*1024)),
                   new_feature={k: checks.get(k, 'not_run') for k in new_cases},
                   regression={k: checks.get(k, 'not_run') for k in cases.keys()-new_cases.keys()})
        if status != 'PASS':
            return trial._result(out, report, status=status, reason=row['reason'], score=scored['score'])
        previous = trial._blob(payload['artifact'], 240*1024).decode('utf-8')
        previous_sha = payload['artifact_sha256']
    return trial._result(out, report, status='PASS', reason='all_checkpoints_passed', score=1)
