"""Independent Harbor batch CLI. Input material is staged by an external importer."""
import argparse
import asyncio
from collections import Counter
from dataclasses import asdict
from importlib.metadata import version
import os
from pathlib import Path
import shutil
import sys
import time

from harbor.job import Job
from harbor.models.job.config import JobConfig

from .cache import verifier_env
from .evidence import atomic_json, docker_sync, files, inventory, project_names, read, require, sha
from .grading import compare_scb, ctrf, scb_grade
from .reference_agent import LIMITS, LOOP_REASON, LOOP_THRESHOLD, METERS, PRICE, PROFILE_VERSION, PROFILES, ROUTE, Meter

ADAPTER = 'eval_harness.reference_agent:ReferenceAgent'
GRADE = 'eval_harness.grading:Grade'
ORACLE = 'eval_harness.grading:OfflineOracle'
NULL = 'eval_harness.grading:OfflineNull'
VALID = {'PASS', 'AGENT_FAIL'}
WIDTH = 3
SERVICES = frozenset({'nginx-request-logging'})
REPEATS = ('regex-log', 'nginx-request-logging', 'scb-code_search')


def classify_trial(directory, case, reward, error):
    invalid_path = directory / 'invalid.json'
    if invalid_path.exists():
        invalid = read(invalid_path)
        return invalid['invalid'], None, invalid['reason'], None
    if error or type(reward) not in (int, float) or reward not in (0, 1):
        return 'ENV_OR_GRADER_ERROR', None, error or 'missing_or_invalid_reward', None
    try:
        if case.startswith('scb-'):
            tests = read(directory / 'verifier/checkpoints.json')
        else:
            tests = ctrf(directory / 'verifier/ctrf.json')
            require((tests['summary']['failed'] == 0) == bool(reward), 'Reward inconsistent with CTRF')
        stopped = directory / 'agent-stop.json'
        if stopped.exists():
            require(read(stopped) == {'reason': LOOP_REASON, 'consecutive_failures': LOOP_THRESHOLD}, 'Invalid loop stop evidence')
            return 'AGENT_FAIL', 0.0, LOOP_REASON, tests
        return ('PASS' if reward else 'AGENT_FAIL'), float(reward), None, tests
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return 'ENV_OR_GRADER_ERROR', None, 'invalid_grader_evidence:' + type(exc).__name__, None


async def job(root, name, task_paths, agents, *, width=WIDTH):
    scopes, rows = set(), []
    h = await Job.create(JobConfig.model_validate({
        'job_name': name, 'jobs_dir': root / 'jobs', 'quiet': True,
        'environment': {'type': 'docker', 'delete': True}, 'retry': {'max_retries': 0},
        'n_concurrent_trials': width, 'tasks': [{'path': str(path)} for path in task_paths], 'agents': agents,
        'verifier': {'import_path': GRADE, 'env': verifier_env()},
    }))
    async def started(event):
        scopes.update(project_names(event.trial_name))
        atomic_json(root / f'{name}-owned.json', sorted(scopes))

    async def ended(event):
        result = event.result
        directory = h.job_dir / result.trial_name
        data = result.model_dump(mode='json')
        reward = ((data.get('verifier_result') or {}).get('rewards') or {}).get('reward')
        error = (data.get('exception_info') or {}).get('exception_type')
        case = result.task_name.split('/')[-1]
        label, score, reason, tests = classify_trial(directory, case, reward, error)
        rows.append({'case': case, 'slot': result.trial_name, 'adapter': result.agent_info.name, 'status': label,
                     'score': score, 'reason': reason, 'raw_reward': reward, 'tests': tests,
                     'receipt': str(directory / 'result.json')})
        atomic_json(root / f'{name}-progress.json', rows)

    h.on_trial_started(started).on_trial_ended(ended)
    start = time.monotonic()
    completed = False
    try:
        async with asyncio.timeout(2700):
            result = await h.run()
        completed = result.n_total_trials == len(rows) == len(task_paths) * len(agents)
    finally:
        residual = await inventory(scopes)
        if any(residual.values()):
            for row in rows:
                row.update(status='ENV_OR_GRADER_ERROR', score=None, reason='owned_docker_residue')
        report = {'completed': completed, 'concurrency': width, 'elapsed_seconds': time.monotonic() - start,
                  'expected': len(task_paths) * len(agents), 'rows': rows, 'residual': residual}
        atomic_json(root / f'{name}.json', report)
    require(completed and not any(residual.values()), f'{name} incomplete or owned Docker residue')
    return report


def validate_materials(root):
    lock = read(root / 'manifest.json')
    require(lock['format'] == 'evalharness-import-v1' and lock['split'] == 'development-only', 'Only an explicit development material import is supported')
    if 'isolated-images.json' in lock['frozen_files']:
        proof_path = root / 'isolated-images.json'
        require(sha(proof_path) == lock['frozen_files'][proof_path.name], 'Isolated image receipt drift')
        proof = read(proof_path)
        require(all(proof.get(tag, {}).get('original_digest') == digest for tag, digest in lock['images'].items()),
                'Isolated image receipt does not match development lock')
        expected_images = {tag: row['config_digest'] for tag, row in proof.items()}
    else:
        expected_images = lock['images']
    if (root / 'support-images.json').is_file():
        expected_images = {**expected_images, **read(root / 'support-images.json')}
    for reference, image in expected_images.items():
        require(docker_sync('image', 'inspect', reference, '--format', '{{.Id}}') == image, 'Frozen Docker image drift: ' + reference)
    for name, wanted in lock['material_sha256'].items():
        require(files(root / name) == wanted, 'Frozen material drift: ' + name)
    for name, wanted in lock['frozen_files'].items():
        require(sha(root / name) == wanted, 'Frozen index drift: ' + name)
    return lock


async def terminal_controls(root, lock):
    tasks = root / 'tasks'
    references = read(root / 'terminal-index.json')
    controls = await job(root, 'terminal-controls', [tasks / case for case in references],
                         [{'import_path': ORACLE}, {'import_path': NULL}], width=4)
    candidates = {}
    for row in controls['rows']:
        case = row['case']
        arm = 'oracle' if row['adapter'] == 'oracle' else 'null'
        expected = references[case][arm]
        row['equivalent'] = row['score'] == expected['score'] and row['tests'] == ctrf(root / expected['ctrf'])
        candidates.setdefault(case, {})[arm] = row
    atomic_json(root / 'terminal-parity.json', candidates)
    require(all(all(arm in candidates.get(case, {}) for arm in ('oracle', 'null')) for case in references), 'Incomplete calibration')
    return candidates


async def incremental_controls(root):
    task = 'scb-code_search'
    index = read(root / 'scb-index.json')[task]
    work = root / 'incremental-controls'
    work.mkdir()
    async def arm(which):
        evidence = work / which
        evidence.mkdir()
        rows = await scb_grade(root / 'scb-graders' / task, root / 'scb-controls' / task / which, evidence, index)
        return {'checkpoints': rows, 'equivalent': all(compare_scb(rows[cp], index['legacy'][cp][which]) for cp in ('1', '2'))}
    # Arm paths are separate, including all pytest and fixture-writing scopes.
    oracle, null = await asyncio.gather(arm('oracle'), arm('null'))
    replay = work / 'regrade'
    replay.mkdir()
    frozen = root / 'scb-controls' / task / 'oracle'
    rows = await scb_grade(root / 'scb-graders' / task, frozen, replay, index)
    result = {'case': task, 'oracle': oracle, 'null': null,
              'offline_regrade_equivalent': all(compare_scb(rows[cp], index['legacy'][cp]['oracle']) for cp in ('1', '2'))}
    atomic_json(root / 'incremental-parity.json', result)
    return result


async def calibration(root, lock):
    terminal_task = asyncio.create_task(terminal_controls(root, lock))
    incremental_task = asyncio.create_task(incremental_controls(root))
    terminal = await terminal_task
    replay = []
    for arm in ('oracle', 'null'):
        snapshot = root / 'snapshots' / terminal['regex-log'][arm]['slot']
        if not (snapshot / 'manifest.json').is_file():
            continue
        manifest = read(snapshot / 'manifest.json')
        source = snapshot / 'regex.txt'
        require((not source.is_file() and not manifest['files']) or
                (source.is_file() and manifest['files'] == {'regex.txt': sha(source)}), 'Regex snapshot drift')
        staged = root / 'replay-input'
        staged.mkdir(exist_ok=True)
        target = staged / 'regex.txt'
        target.unlink(missing_ok=True)
        if source.is_file():
            shutil.copyfile(source, target)
        outcome = await job(root, f'regex-regrade-{arm}', [root / 'tasks/regex-replay'], [{'import_path': NULL}], width=1)
        row = outcome['rows'][0]
        replay.append({'arm': arm, 'equivalent': row['score'] == terminal['regex-log'][arm]['score'] and
                       row['tests'] == terminal['regex-log'][arm]['tests'], 'evidence': row['receipt']})
    incremental = await incremental_task
    admitted = [case for case, controls in terminal.items() if all(v['equivalent'] for v in controls.values())]
    passed = (all(case in admitted for case in ('regex-log', 'nginx-request-logging')) and len(replay) == 2 and
              all(r['equivalent'] for r in replay) and incremental['oracle']['equivalent'] and
              incremental['null']['equivalent'] and incremental['offline_regrade_equivalent'])
    residual = await inventory(set(), scope=root.name)
    passed = passed and not any(residual.values())
    validate_materials(root)
    result = {'scb_residual': residual, 'status': 'PASS' if passed else 'FAIL', 'model_api_requests': 0, 'terminal_admitted': admitted,
              'regex_regrade': replay, 'nginx_regrade': 'NOT_APPLICABLE_LIVE_PROCESS', 'incremental': incremental}
    atomic_json(root / 'parity.json', result)
    return result


def metrics(first, repeated, ledger, selected):
    rows = first['rows']
    distribution = Counter(row['status'] for row in rows)
    valid = sum(distribution[s] for s in VALID)
    n = len(selected)
    costs = [r['peak_usd'] for r in ledger if 'peak_usd' in r]
    first_ids = {r['slot'] for r in rows}
    primary = [r for r in ledger if r['slot'] in first_ids]
    primary_costs = [r['peak_usd'] for r in primary if 'peak_usd' in r]
    primary_window_costs = [r['published_window_estimate_usd'] for r in primary if 'published_window_estimate_usd' in r]
    window_costs = [r['published_window_estimate_usd'] for r in ledger if 'published_window_estimate_usd' in r]
    usage_known = [r for r in primary if isinstance(r['usage'], dict) and type(r['usage'].get('prompt_tokens')) is int and type(r['usage'].get('completion_tokens')) is int]
    sums = {key: sum(r['usage'][key] for r in usage_known) for key in ('prompt_tokens', 'completion_tokens')}
    pairs = []
    if repeated:
        for r in repeated['rows']:
            original = next((p for p in rows if p['case'] == r['case']), None)
            if original and all(p['status'] in VALID for p in (original, r)):
                pairs.append([original['score'], r['score']])
    m = len(pairs)
    a, b = (sum(p[i] for p in pairs) / m for i in (0, 1)) if m else (None, None)
    return {'tasks': n, 'disposition': {k: distribution[k] for k in ('PASS', 'AGENT_FAIL', 'PROVIDER_ERROR', 'ENV_OR_GRADER_ERROR', 'BUDGET_STOPPED')},
            'missing_receipts': n - len(rows), 'valid_score_rate': valid / n, 'success_rate_among_valid': distribution['PASS'] / valid if valid else None,
            'throughput_tasks_per_minute': len(rows) * 60 / first['elapsed_seconds'], 'concurrency': first['concurrency'],
            'elapsed_seconds': first['elapsed_seconds'], 'primary_model_requests': len(primary), 'primary_usage_known_requests': len(usage_known),
            'avg_known_tokens_per_scheduled_task': {k: v / n for k, v in sums.items()}, 'token_totals_complete': len(usage_known) == len(primary),
            'avg_peak_cost_per_scheduled_task_usd': sum(primary_costs) / n if len(primary_costs) == len(primary) else None,
            'avg_window_cost_per_scheduled_task_usd': sum(primary_window_costs) / n if len(primary_window_costs) == len(primary) else None,
            'total_known_window_cost_usd': sum(window_costs), 'primary_known_window_cost_usd': sum(primary_window_costs),
            'primary_known_peak_cost_usd': sum(primary_costs), 'total_known_peak_cost_usd': sum(costs),
            'total_unknown_charge_requests': len(ledger) - len(costs), 'held_peak_usd_verifiable_bound_estimate': sum(r['held_peak_usd'] for r in ledger),
            'billing_receipt': None, 'primary_residual': first['residual'], 'repeat_residual': repeated['residual'] if repeated else None,
            'repeats': {'usable_pairs': m, 'planned_pairs': repeated['expected'] if repeated else 0,
                        'pass_at_2': sum(any(p) for p in pairs) / m if m else None, 'pass_all_2': sum(all(p) for p in pairs) / m if m else None,
                        'paired_disagreement': sum(p[0] != p[1] for p in pairs) / m if m else None,
                        'observed_abs_mean_delta': abs(a - b) if m else None, 'certified_noise_band': None,
                        'gain_decision': 'INSUFFICIENT_CONTROL_REPEATS'}}


def separate_scores(first, follow, selected):
    unified = [r for r in first['rows'] if r['case'] not in SERVICES]
    valid = [r for r in unified if r['status'] in VALID]
    scheduled = sum(case not in SERVICES for case in selected)
    service_rows = [r for phase in (first, follow) for r in phase['rows'] if r['case'] in SERVICES]
    pairs = []
    service_repeats = []
    for r in follow['rows']:
        prior = next((x for x in first['rows'] if x['case'] == r['case']), None)
        pair = {'case': r['case'], 'primary': prior['status'] if prior else None, 'repeat': r['status'],
                'primary_score': prior['score'] if prior else None, 'repeat_score': r['score']}
        (service_repeats if r['case'] in SERVICES else pairs).append(pair)
    both = [(r['primary_score'], r['repeat_score']) for r in pairs
            if r['primary'] in VALID and r['repeat'] in VALID]
    m = len(both)
    passed = sum(r['score'] for r in valid)
    return {'unified_score': {'scheduled': scheduled, 'valid': len(valid), 'passed': int(passed),
                               'score_among_valid': passed / len(valid) if valid else None},
            'service_rows': service_rows, 'service_repeats': service_repeats,
            'unified_repeats': {'pairs': pairs, 'usable_pairs': m,
                                'pass_at_2': sum(any(r) for r in both) / m if m else None,
                                'pass_all_2': sum(all(r) for r in both) / m if m else None,
                                'paired_disagreement': sum(a != b for a, b in both) / m if m else None,
                                'observed_abs_mean_delta': abs(sum(a - b for a, b in both) / m) if m else None,
                                'certified_noise_band': None}}


def verdict(result, first, follow):
    if not first['completed'] or not follow['completed'] or any(result['all_docker_residual'].values()):
        return 'FAIL'
    if result['unified_score']['valid'] == 0 or result['valid_score_rate'] < .5:
        return 'FAIL'
    if result['valid_score_rate'] < .9 or result['repeats']['usable_pairs'] != 3:
        return 'CONDITIONAL_PASS'
    return 'PASS'


async def zero_token_admission(root, selected):
    """Exercise all locked inputs and the real sandbox before opening a model client."""
    require(not (root / 'isolated-admission.json').exists(), 'Use a fresh directory for isolated admission')
    preflight = await job(root, 'isolated-admission', [root / 'tasks' / case for case in selected],
                          [{'import_path': NULL}])
    require(sorted(row['case'] for row in preflight['rows']) == sorted(selected)
            and all(row['status'] == 'AGENT_FAIL' and row['score'] == 0.0 for row in preflight['rows']),
            'Zero-token admission requires valid Null=0 for every selected case')


def isolated_contract(root, lock, selected):
    return {'selected': sorted(selected), 'task_profile_contract': task_profile_contract(root, selected),
            'materials': {key: lock['material_sha256'][key]
            for key in ('tasks', 'scb-graders', 'verifier-cache', 'nginx-packages')},
            'image_ids': lock['images'], 'support_images': read(root / 'support-images.json'),
            'indices': {key: sha(root / key) for key in ('parity.json', 'scb-index.json')},
            'source': {p.name: sha(p) for p in Path(__file__).parent.glob('*.py')},
            'engines': {k: sha(root / k) for k in ('isolated-docker-version.txt', 'isolated-compose-version.txt',
                                                  'executor-dependencies.lock.txt')},
            'runtime_images': {k: read(root / 'physical-isolation.json')[k] for k in ('executor_image', 'daemon_image')}}


def selected_cases(root):
    parity = read(root / 'parity.json')
    require(parity['status'] == 'PASS', 'Zero-token representative parity is mandatory before paid scoring')
    terminal = sorted(parity['terminal_admitted'])
    incremental = sorted(read(root / 'scb-index.json'))
    selected = terminal + incremental
    require(len(terminal) == 8 and len(incremental) == 4 and len(set(selected)) == 12
            and SERVICES.issubset(terminal), 'Expected 8 terminal and 4 incremental cases including the service')
    return selected


def task_profile_contract(root, selected):
    # Use the staged, hash-locked suite index, not model output or trial feedback.
    incremental = set(read(root / 'scb-index.json'))
    return {'version': PROFILE_VERSION, 'profiles': {tier: asdict(profile) for tier, profile in PROFILES.items()},
            'task_tiers': {case: 'incremental' if case in incremental else 'standard' for case in selected},
            'shared_limits': dict(LIMITS),
            'repeated_tool_error': {'consecutive_failures': LOOP_THRESHOLD, 'scope': 'stage',
                                    'match': 'same_command_and_complete_nonzero_shell_output',
                                    'status': 'AGENT_FAIL', 'reason': LOOP_REASON}}


def isolated_residue():
    return {'containers': docker_sync('ps', '-aq').splitlines(),
            'networks': [name for name in docker_sync('network', 'ls', '--format', '{{.Name}}').splitlines()
                         if name not in ('bridge', 'host', 'none')],
            'volumes': docker_sync('volume', 'ls', '-q').splitlines()}


def scb_null_parity(case, current, expected):
    if compare_scb(current, expected):
        return 'exact'
    # The frozen legacy circuit CLI called parse_known_args without an end-of-options
    # marker. Its own --help won over the absent submission, causing one false
    # positive in each run of the retained suite. Require just that exact delta.
    group = 'retained_cp1'
    node = 'tests.test_checkpoint_1::test_help_ignores_json_flag'
    if case != 'scb-circuit_eval' or group not in current['checks'] or group not in expected['checks']:
        return None
    checks = current['checks'][group]
    if node not in checks['failed_nodeids'] or node in expected['checks'][group]['failed_nodeids']:
        return None
    adjusted = {**checks, 'failed_nodeids': [x for x in checks['failed_nodeids'] if x != node], 'failures': checks['failures'] - 1}
    only_expected_difference = {**current, 'checks': {**current['checks'], group: adjusted}}
    if compare_scb(only_expected_difference, expected):
        return 'binary_and_suite_equivalent_legacy_help_false_positive_removed'
    return None


async def admit(root, lock):
    selected = selected_cases(root)
    require((root / 'physical-isolation.json').is_file() and lock['terminal_oracle_bytes_mounted'], 'Controls must run in the isolated admission directory')
    require(not any(isolated_residue().values()), 'Dedicated engine was not clean at admission start')
    await zero_token_admission(root, selected)
    stages = read(root / 'isolated-admission.json')['rows']
    require(all((Path(row['receipt']).parent / 'agent/egress.json').is_file() for row in stages),
            'Missing per-solver egress enforcement receipt')
    controls = read(root / 'control-index.json')
    nulls = {row['case']: row for row in read(root / 'isolated-admission.json')['rows']}
    parity = {}
    for case, expected in controls['incremental_legacy'].items():
        parity[case] = {cp: scb_null_parity(case, nulls[case]['tests'][cp], expected[cp]['null']) for cp in ('1', '2')}
        require(all(parity[case].values()), 'Incremental Null mismatches legacy: ' + case)
    terminal = await job(root, 'representative-oracle', [root / 'oracle-tasks' / case for case in controls['terminal']],
                         [{'import_path': ORACLE}], width=2)
    for row in terminal['rows']:
        case = row['case']
        require(row['score'] == 1.0 and row['tests'] == ctrf(root / controls['terminal'][case]['oracle']['ctrf']),
                'Representative Terminal-Bench Oracle changed: ' + case)
        require(nulls[case]['tests'] == ctrf(root / controls['terminal'][case]['null']['ctrf']),
                'Representative Terminal-Bench Null changed: ' + case)
    scb = 'scb-code_search'
    index = read(root / 'scb-index.json')[scb]
    rows = await scb_grade(root / 'scb-graders' / scb, root / 'scb-controls' / scb / 'oracle', root / 'scb-representative-oracle', index)
    require(all(rows[cp]['score'] == 1.0 and compare_scb(rows[cp], controls['incremental_legacy'][scb][cp]['oracle'])
                for cp in ('1', '2')), 'Representative SCB Oracle changed')
    residual = isolated_residue()
    require(not any(residual.values()), 'Dedicated engine leaked resources during admission')
    validate_materials(root)
    atomic_json(root / 'admission-pass.json', {'status': 'PASS', 'model_api_requests': 0, 'null_valid': 12,
                'oracle': [*controls['terminal'], scb], 'scb_null_parity': parity,
                'residual': residual, 'contract': isolated_contract(root, lock, selected)})


def require_isolated_admission(root, lock, selected):
    path = root / 'isolated-admission-receipt.json'
    require(path.is_file() and not lock['terminal_oracle_bytes_mounted'], 'A separate passed admission is required; do not mount Oracle inputs')
    evidence = read(path)
    require(evidence['status'] == 'PASS' and evidence['model_api_requests'] == 0 and evidence['null_valid'] == 12
            and len(evidence['oracle']) == 3 and len(evidence['scb_null_parity']) == 4 and not any(evidence['residual'].values())
            and evidence['contract'] == isolated_contract(root, lock, selected) and not any(isolated_residue().values()),
            'Zero-token admission missing, incompatible, or dedicated engine is not clean')
    return sha(path)


async def live(root, lock, credential, adapter):
    require(not (root / 'live-blocked.json').exists(), 'This run is barred: see live-blocked.json')
    selected = selected_cases(root)
    ledger = root / 'usage.json'
    require(not ledger.exists() and not (root / 'live-manifest.json').exists(), 'No implicit replay of a paid batch')
    require((root / 'physical-isolation.json').is_file(), 'Paid execution requires an isolated executor')
    admission_sha256 = require_isolated_admission(root, lock, selected)
    traces = root / 'traces'
    traces.mkdir()
    profile_contract = task_profile_contract(root, selected)
    repeat = list(REPEATS)
    require(set(repeat).issubset(selected), 'Repeat selection outside frozen primary')
    atomic_json(root / 'live-manifest.json', {'route': ROUTE, 'pricing_peak_usd_per_million': PRICE,
                'task_profile_contract': profile_contract,
                'adapter': adapter, 'primary_tasks': selected, 'repeated_tasks': repeat, 'retry_attempts': 0,
                'unified_tasks': [case for case in selected if case not in SERVICES], 'separately_reported_services': sorted(SERVICES),
                'concurrency': WIDTH, 'harbor': version('harbor'),
                'physical_isolation_sha256': sha(root / 'physical-isolation.json') if (root / 'physical-isolation.json').is_file() else None,
                'verdict_contract': {'pass_min_valid_rate': .9, 'fail_below_valid_rate': .5, 'required_valid_repeat_pairs': 3},
                'zero_token_admission_sha256': admission_sha256,
                'input_manifest_sha256': sha(root / 'manifest.json'),
                'parity_sha256': sha(root / 'parity.json'), 'source_sha256': {p.name: sha(p) for p in Path(__file__).parent.glob('*.py')}})
    cfg = [{'import_path': adapter, 'override_timeout_sec': LIMITS['task_seconds'] + 15,
            'kwargs': {'ledger': str(ledger), 'evidence': str(traces), 'task_tiers': profile_contract['task_tiers']}}]
    meter = Meter(ledger, credential)
    METERS[str(ledger)] = meter
    try:
        # One bounded official transport/tool probe is metered separately, with no fallback.
        from .reference_agent import TOOL
        probe = await meter.call([{'role': 'user', 'content': 'Work out which of 5*4-2, 8*3-7, and 6*3+4 equals 17. Call the terminal tool with a printf command that prints the value of the correct expression. Do not answer in prose.'}], 'transport-probe', profile=PROFILES['standard'])
        require(probe[3] == 'tool_calls' and probe[0]['tool_calls'][0]['function']['name'] == TOOL['function']['name'] and bool(probe[2]) and 'reasoning_content' in probe[0], 'Official low-thinking/tool/SSE preflight failed')
        atomic_json(root / 'transport-probe.json', {'status': 'PASS', 'reported_model': meter.model_reported, 'route': ROUTE, 'tool_calls': len(probe[0]['tool_calls']), 'reasoning_field_present': True})
        first = await job(root, 'official-primary', [root / 'tasks' / x for x in selected], cfg)
        follow = await job(root, 'official-repeat', [root / 'tasks' / x for x in repeat], cfg)
        result = metrics(first, follow, meter.journal, selected)
        result.update(separate_scores(first, follow, selected))
        result['provider_model_reported'] = meter.model_reported
        result['all_docker_residual'] = await inventory(set(), scope=root.name)
        validate_materials(root)
        manifest = read(root / 'live-manifest.json')
        require(manifest['source_sha256'] == {p.name: sha(p) for p in Path(__file__).parent.glob('*.py')}, 'Live source drift')
        require(manifest['task_profile_contract'] == profile_contract == task_profile_contract(root, selected), 'Task profile drift')
        result['verdict'] = verdict(result, first, follow)
        atomic_json(root / 'report.json', result)
        from .report import write_report
        write_report(root, result)
    except BaseException as exc:
        atomic_json(root / 'live-interrupted.json', {'error_type': type(exc).__name__, 'stage': 'jobs' if (root / 'transport-probe.json').exists() else 'transport_probe', 'request_count': len(meter.journal)})
        raise
    finally:
        meter.save()
        await meter.client.aclose()
        METERS.pop(str(ledger), None)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('phase', choices=('calibrate', 'admit', 'live'))
    p.add_argument('--run-dir', required=True, type=Path)
    p.add_argument('--allow-paid', action='store_true')
    p.add_argument('--credential', type=Path)
    p.add_argument('--adapter', default=ADAPTER)
    a = p.parse_args(argv)
    if not sys.flags.utf8_mode or version('harbor') != '0.25.0':
        p.error('Requires python -X utf8 and Harbor 0.25.0')
    root = a.run_dir.resolve(strict=True)
    os.environ['HARBOR_TELEMETRY'] = 'off'
    os.environ['EVALHARNESS_SCOPE'] = root.name
    os.environ['TEMP'] = os.environ['TMP'] = str(root)
    lock = validate_materials(root)
    if a.phase == 'calibrate':
        require(not (root / 'jobs').exists(), 'Calibration output must be new')
        require(asyncio.run(calibration(root, lock))['status'] == 'PASS', 'Representative parity failed; see parity.json')
    elif a.phase == 'admit':
        require(not a.allow_paid and a.credential is None, 'Admission cannot accept paid access')
        asyncio.run(admit(root, lock))
    else:
        require(a.allow_paid and a.credential, 'Live requires explicit paid authorization and credential file')
        asyncio.run(live(root, lock, a.credential.resolve(strict=True), a.adapter))


if __name__ == '__main__':
    main()






