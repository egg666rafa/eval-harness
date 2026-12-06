"""Offline development release gate: VDD, calibrated tasks, smoke, then frozen pairs."""
import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import re

from ._io import write_new

DEV = 'development-only'
PLAN = 'evalharness-release-plan-v1'
VDD = 'evalharness-vdd-v1'
SMOKE = 'evalharness-smoke-v1'
PAIRED = 'evalharness-paired-v1'
ADMISSION = 'evalharness-admission-v1'
CONTRACT_DIGESTS = {'dataset_sha256', 'scoring_contract_sha256', 'image_sha256', 'budget_sha256', 'route_sha256'}
SCORES = {'PASS': 1, 'AGENT_FAIL': 0, 'PROVIDER_ERROR': None, 'ENV_OR_GRADER_ERROR': None, 'BUDGET_STOPPED': None}
_ID = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}')
_SHA = re.compile(r'[0-9a-f]{64}')


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _match(pattern, value):
    return isinstance(value, str) and bool(pattern.fullmatch(value))


def _schema(value, schema):
    return isinstance(value, dict) and value.get('schema') == schema


def _fields(value, fields):
    return isinstance(value, dict) and value.keys() == fields


def _zero(receipt):
    return type(receipt.get('model_api_requests')) is int and receipt['model_api_requests'] == 0


def _parse(data):
    def unique(pairs):
        doc = {}
        for key, value in pairs:
            _require(key not in doc, f'Duplicate JSON key: {key}')
            doc[key] = value
        return doc

    def invalid_number(value):
        raise ValueError(f'Invalid JSON number: {value}')

    return json.loads(data.decode('utf-8'), object_pairs_hook=unique, parse_constant=invalid_number)


def _task(row):
    _require(all(_match(_ID, row.get(field)) for field in ('case_id', 'variant_id')), 'Invalid case_id or variant_id')
    return row['case_id'], row['variant_id']


def _slot(row):
    repeat = row.get('repeat_id')
    _require(type(repeat) is int and repeat > 0, 'repeat_id must be a positive integer')
    return (*_task(row), repeat)


def _plan(plan):
    _require(_schema(plan, PLAN) and plan.get('split') == DEV, 'Only a development-only V2 release plan is supported')
    _require(all(_match(_ID, plan.get(f'{role}_revision')) for role in ('baseline', 'candidate'))
             and plan['baseline_revision'] != plan['candidate_revision'], 'Two distinct revisions are required')
    checks = plan.get('vdd_checks')
    _require(isinstance(checks, list) and checks and all(_match(_ID, check) for check in checks)
             and len(set(checks)) == len(checks), 'vdd_checks must contain unique named checks')
    contract = plan.get('run_contract')
    _require(_fields(contract, CONTRACT_DIGESTS | {'provider_profile', 'billing_mode'})
             and all(_match(_SHA, contract[key]) for key in CONTRACT_DIGESTS)
             and _match(_ID, contract['provider_profile']) and contract['provider_profile'] != 'unknown'
             and contract['billing_mode'] in ('strict_reported', 'estimated_or_relay'), 'Invalid frozen run contract')
    schedule, admitted = {}, {}
    for field in ('schedule', 'admissions'):
        _require(isinstance(plan.get(field), list) and plan[field], f'{field} must be a nonempty array')
    for row in plan['schedule']:
        _require(_fields(row, {'case_id', 'variant_id', 'repeat_id', 'critical'}) and type(row['critical']) is bool,
                 'Invalid scheduled pair')
        key = _slot(row)
        _require(key not in schedule, 'Duplicate scheduled pair')
        schedule[key] = row['critical']
    for row in plan['admissions']:
        _require(_fields(row, {'case_id', 'variant_id', 'sha256'}) and _match(_SHA, row['sha256']), 'Invalid admission pin')
        key = _task(row)
        _require(key not in admitted, 'Duplicate admission pin')
        admitted[key] = row['sha256']
    _require(admitted.keys() == {key[:2] for key in schedule}, 'Admission pins must cover exactly the scheduled tasks')
    limit = plan.get('min_valid_pairs')
    _require(type(limit) is int and 1 <= limit <= len(schedule), 'Invalid min_valid_pairs')
    return schedule, admitted


def _vdd_green(plan, receipt):
    revision = plan['candidate_revision']
    _require(_schema(receipt, VDD) and receipt.get('candidate_revision') == revision and _zero(receipt),
             'Invalid VDD receipt or candidate revision')
    results = receipt.get('checks')
    _require(isinstance(results, dict) and results.keys() == set(plan['vdd_checks'])
             and all(value in ('PASS', 'FAIL') for value in results.values()), 'VDD receipt does not cover required checks')
    return all(status == 'PASS' for status in results.values())


def _admission_valid(raw, key, pin):
    _require(isinstance(raw, bytes) and sha256(raw).hexdigest() == pin, 'Admission receipt SHA-256 mismatch')
    receipt = _parse(raw)
    _require(_schema(receipt, ADMISSION) and (receipt.get('case_id'), receipt.get('variant_id')) == key
             and receipt.get('split') == DEV and type(receipt.get('admitted')) is bool
             and _match(_SHA, receipt.get('bundle_sha256')), 'Invalid development admission receipt')
    return receipt['admitted']


def _arm_rows(document, plan, schedule, role):
    arm = document.get(role)
    _require(isinstance(arm, dict) and arm.get('revision') == plan[f'{role}_revision']
             and arm.get('run_contract') == plan['run_contract'] and _zero(arm)
             and arm.get('cleanup_verified') is True, f'{role} receipt differs from frozen run contract or lacks cleanup')
    _require(isinstance(arm.get('rows'), list), f'{role} rows must be an array')
    by_slot = {}
    for row in arm['rows']:
        _require(isinstance(row, dict), f'Invalid {role} row')
        slot = _slot(row)
        _require(slot in schedule and slot not in by_slot, f'Duplicate or unexpected {role} pair slot: {slot}')
        status, score = row.get('status'), row.get('score')
        _require(isinstance(status, str) and status in SCORES and 'score' in row
                 and type(score) is type(SCORES[status]) and score == SCORES[status], f'Invalid {role} status/score at {slot}')
        by_slot[slot] = {'status': status, 'score': score}
    return by_slot


def _outcomes(document, plan, schedule):
    _require(_schema(document, PAIRED) and document.get('split') == DEV, 'Invalid development paired receipt')
    baseline = _arm_rows(document, plan, schedule, 'baseline')
    candidate = _arm_rows(document, plan, schedule, 'candidate')
    counts = Counter(dict.fromkeys(('wins', 'losses', 'both_pass', 'both_fail', 'invalid'), 0))
    missing = {'baseline': 0, 'candidate': 0}
    pairs = []
    for (case, variant, repeat), critical in schedule.items():
        key = (case, variant, repeat)
        left, right = baseline.get(key), candidate.get(key)
        a, b = (row['score'] if row else None for row in (left, right))
        missing['baseline'] += a is None
        missing['candidate'] += b is None
        if a is None or b is None:
            outcome = 'invalid'
        else:
            outcome = {(0, 1): 'wins', (1, 0): 'losses', (1, 1): 'both_pass', (0, 0): 'both_fail'}[a, b]
        counts[outcome] += 1
        pairs.append({'case_id': case, 'variant_id': variant, 'repeat_id': repeat, 'critical': critical,
                      'baseline': left, 'candidate': right, 'outcome': outcome})
    counts['scheduled'] = len(schedule)
    counts['valid'] = counts['scheduled'] - counts['invalid']
    return pairs, dict(counts), missing


def run_release(plan, vdd, *, load_admission, run_smoke, load_pairs):
    """Apply one trusted, offline plan. Later-stage evidence is not requested after a block."""
    schedule, admissions = _plan(plan)
    report = {'schema': 'evalharness-release-report-v1', 'split': DEV, 'baseline_revision': plan['baseline_revision'],
              'candidate_revision': plan['candidate_revision'], 'run_contract': plan['run_contract'],
              'min_valid_pairs': plan['min_valid_pairs'], 'model_api_requests': 0,
              'counts': None, 'pairs': []}

    def finish(decision, *reasons):
        return dict(report, decision=decision, reasons=list(reasons))

    if not _vdd_green(plan, vdd):
        report['failed_vdd_checks'] = [key for key in plan['vdd_checks'] if vdd['checks'][key] == 'FAIL']
        return finish('BLOCKED_VDD', 'vdd_check_failed')
    for key, pin in admissions.items():
        if not _admission_valid(load_admission(*key), key, pin):
            report['rejected_admission'] = dict(zip(('case_id', 'variant_id'), key, strict=True))
            return finish('BLOCKED_ADMISSION', 'calibration_rejected')
    smoke = run_smoke()
    _require(_schema(smoke, SMOKE) and smoke.get('candidate_revision') == plan['candidate_revision']
             and smoke.get('split') == DEV and smoke.get('status') in ('PASS', 'FAIL') and _zero(smoke), 'Invalid smoke receipt')
    if smoke['status'] == 'FAIL':
        return finish('BLOCKED_SMOKE', 'smoke_failed')
    pairs, counts, missing = _outcomes(load_pairs(), plan, schedule)
    report.update(pairs=pairs, counts=counts, unscored_by_arm=missing)
    if any(row['critical'] and row['outcome'] == 'losses' for row in pairs):
        return finish('BLOCKED_REGRESSION', 'critical_regression')
    evidence = []
    if any(row['critical'] and row['outcome'] == 'invalid' for row in pairs):
        evidence.append('critical_pair_unscored')
    if counts['valid'] < plan['min_valid_pairs']:
        evidence.append('too_few_valid_pairs')
    if missing['candidate'] > missing['baseline']:
        evidence.append('candidate_unscored_increase')
    if evidence:
        return finish('INSUFFICIENT_EVIDENCE', *evidence)
    if counts['losses'] and counts['losses'] >= counts['wins']:
        return finish('BLOCKED_REGRESSION', 'non_positive_tradeoff')
    return finish('PASS')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ('plan', 'vdd', 'admissions-dir', 'smoke', 'pairs', 'out-dir'):
        parser.add_argument(f'--{option}', type=Path, required=True)
    args = parser.parse_args(argv)
    evidence = {}

    def read(name, path):
        raw = path.read_bytes()
        evidence[name] = sha256(raw).hexdigest()
        return raw

    try:
        if args.out_dir.exists():
            raise FileExistsError(f'Output directory already exists: {args.out_dir}')
        report = run_release(_parse(read('plan', args.plan)), _parse(read('vdd', args.vdd)),
            load_admission=lambda case, variant: read(f'admission:{case}/{variant}',
                                                       args.admissions_dir / case / variant / 'admission.json'),
            run_smoke=lambda: _parse(read('smoke', args.smoke)), load_pairs=lambda: _parse(read('pairs', args.pairs)))
        write_new(args.out_dir, json_name='release-gate.json', data=dict(report, evidence_sha256=evidence))
    except (ValueError, OSError) as exc:
        parser.exit(2, f'{exc}\n')
    print(report['decision'])
    return 0 if report['decision'] == 'PASS' else 1


if __name__ == '__main__':
    raise SystemExit(main())
