"""Zero-model acceptance CLI for the independent evaluation harness."""
import argparse
import asyncio
from collections import Counter
import hashlib
from importlib.metadata import version
import json
import locale
import os
from pathlib import Path
import re
import shutil
from statistics import mean
import time
import sys

from .evidence import atomic_json, docker, files, inventory
from .fixture_agent import freeze, open_snapshot

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).with_name('fixtures')
IMAGE = 'python@sha256:78387bc3881b8273120a12ebe6c1ab22b018ccc2c9adf565ae1ac9b536e184ea'
TASKS = ('file-delivery', 'live-service')
ADAPTER = 'eval_harness.fixture_agent:FixtureAgent'
LEVELS = (1, 2, 4, 8)
JOB_WALL_SECONDS = 600
SUBMISSION = Path('logs/artifacts/submission.txt')


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def classify(*, reward_valid, rewards, failure_cause):
    """Do not silently convert a missing or invalid grade to zero."""
    if failure_cause == 'cancelled':
        return 'CANCELLED', None
    if reward_valid and rewards and set(rewards) == {'reward'}:
        score = rewards['reward']
        if type(score) in (int, float) and score in (0, 1):
            return ('PASS' if score else 'FAIL'), float(score)
    return 'UNSCORED', None


def project_names(trial_name):
    from harbor.environments.docker.docker import _sanitize_docker_compose_project_name

    # 0.25.0, single-step trusted fixtures only. Do not guess ownership of
    # truncated verifier sessions or scan/remove resources by a fuzzy prefix.
    names = [trial_name + '__env', trial_name + '__verifier__trial']
    require(all(re.fullmatch(r'[a-zA-Z0-9_.-]{1,63}', name) for name in names),
            'Unsupported fixture project name')
    return [_sanitize_docker_compose_project_name(name) for name in names]


class Pilot:
    def __init__(self, folder):
        self.folder = folder
        self.fixtures = folder / 'frozen-tasks'
        self.receipt = {
            'format': 'eval-harness-pilot-v1', 'mode': 'fixed-offline-fixtures',
            'model_api_requests': 0, 'jobs': {}, 'status': 'INCOMPLETE',
        }

    def save(self):
        atomic_json(self.folder / 'receipt.json', self.receipt)

    async def prepare(self):
        require(version('harbor') == '0.25.0', 'Requires the locked Harbor 0.25.0 environment')
        engine = await docker('version', '--format', '{{.Server.Version}}')
        image = await docker('image', 'inspect', IMAGE, '--format', '{{.Id}} {{.Os}}')
        require(image.endswith(' linux'), 'Preloaded Linux fixture image required')
        shutil.copytree(FIXTURES, self.fixtures)
        self.receipt['contract'] = {
            'harbor': version('harbor'), 'docker': engine,
            'compose': await docker('compose', 'version', '--short'),
            'docker_capacity': json.loads(await docker('info', '--format',
                                                       '{"cpus":{{.NCPU}},"bytes":{{.MemTotal}}}')),
            'image': IMAGE, 'local_image': image.split()[0], 'task_sha256': files(self.fixtures),
            'source_sha256': {path: hashlib.sha256((ROOT / path).read_bytes()).hexdigest() for path in (
                'eval_harness/__main__.py', 'eval_harness/fixture_agent.py',
                'eval_harness/evidence.py')},
            'trial_retries': 0, 'job_wall_seconds': JOB_WALL_SECONDS,
        }
        self.save()

    def scripted(self, task):
        return {'import_path': ADAPTER, 'kwargs': {
            'readiness_command': (self.fixtures / task / 'solution/solve.sh').read_text(
                encoding='utf-8'), 
        }}

    async def job(self, name, task_names, agents=(), *, concurrency=1, attempts=1,
                  cancel_one=False, source=None):
        from harbor.job import Job
        from harbor.models.job.config import JobConfig

        inputs = {
            'job_name': name, 'jobs_dir': self.folder / 'jobs', 'quiet': True,
            'environment': {'type': 'docker', 'delete': True}, 'retry': {'max_retries': 0},
            'n_concurrent_trials': concurrency, 'n_attempts': attempts,
            'tasks': [{'path': self.fixtures / task} for task in task_names],
        }
        if source is not None:
            inputs['source_jobs'] = [{'action': 'regrade', 'type': 'local', 'path': source}]
        else:
            inputs['agents'] = agents
        entry = self.receipt['jobs'][name] = {'status': 'INCOMPLETE', 'concurrency': concurrency}
        self.save()
        job = await Job.create(JobConfig.model_validate(inputs))
        started = time.monotonic()
        active, trace, scopes = {}, [], set()
        queue_seconds, finished, agent_bodies_started = [], {}, set()
        cancel_barrier, victim_done = asyncio.Event(), asyncio.Event()
        at_agent_start, cancel_scope = [], {}
        peak = 0

        async def record_start(e):
            nonlocal peak
            tick = time.monotonic()
            trial = e.trial_name
            active[trial] = tick
            queue_seconds.append(tick - started)
            scopes.update(project_names(trial))
            peak = max(peak, len(active))
            trace.append({'event': 'start', 'trial': trial, 's': tick - started})

        async def record_end(e):
            trial = e.trial_name
            finished[trial] = e.result
            active.pop(trial)
            trace.append({'event': 'end', 'trial': trial, 's': time.monotonic() - started})
            if cancel_one and at_agent_start and trial == at_agent_start[0]:
                victim_done.set()

        async def record_cancel(e):
            trace.append({'event': 'cancel', 'trial': e.trial_name, 's': time.monotonic() - started})

        async def before_agent(e):
            if cancel_one:
                at_agent_start.append(e.trial_name)
                if len(at_agent_start) == 2:
                    cancel_barrier.set()
                await asyncio.wait_for(cancel_barrier.wait(), 60)
                victim, peer = at_agent_start
                victim_project, peer_project = project_names(victim)[0], project_names(peer)[0]
                if e.trial_name == victim:
                    v, p = await asyncio.gather(*(inventory({project})
                                                 for project in (victim_project, peer_project)))
                    cancel_scope['before'] = {victim: v, peer: p}
                    require(v['containers'] and p['containers'], 'Cancellation needs two existing sandboxes')
                    # The hook runs in Harbor's own per-trial task (not the Job task).
                    asyncio.current_task().cancel()
                    await asyncio.sleep(0)
                else:
                    await asyncio.wait_for(victim_done.wait(), 60)
                    v, p = await asyncio.gather(*(inventory({project})
                                                 for project in (victim_project, peer_project)))
                    cancel_scope['after_victim_end'] = {victim: v, peer: p}
                    require(not any(v.values()) and p['containers'], 'Victim teardown affected the peer or leaked resources')
            agent_bodies_started.add(e.trial_name)

        job.on_trial_started(record_start).on_trial_ended(record_end)
        job.on_trial_cancelled(record_cancel).on_agent_started(before_agent)
        try:
            async with asyncio.timeout(JOB_WALL_SECONDS):
                native_result = await job.run()
            require(native_result.n_total_trials == len(finished), 'Incomplete trial receipts')
            entry['status'] = 'ENDED'
        except asyncio.CancelledError:
            # Harbor 0.25.0 waits for peers in its TaskGroup, then calls
            # t.result() on the cancelled child. Accept only that planned
            # cancellation, never a parent cancel or a partially ended job.
            if (not cancel_one or asyncio.current_task().cancelling()
                    or len(finished) != 2 or sum(e['event'] == 'cancel' for e in trace) != 1):
                raise
            entry['status'] = 'ENDED_WITH_INJECTED_CANCELLATION'
        finally:
            elapsed = time.monotonic() - started
            rows = []
            for trial, result in sorted(finished.items()):
                rewards = (result.verifier_result.rewards or {}) if result.verifier_result else {}
                outcome, score = classify(reward_valid=result.reward_valid, rewards=rewards,
                                          failure_cause=result.failure_cause)
                rows.append({'trial': trial, 'task': result.task_name, 'agent': result.agent_info.name,
                             'outcome': outcome, 'score': score, 'exception': result.exception_info.exception_type
                             if result.exception_info else None, 'verifier': result.verifier_environment_mode,
                             'agent_phase_entered': trial in agent_bodies_started,
                             'result': str(job.job_dir / trial / 'result.json')})
            counts = Counter(row['outcome'] for row in rows)
            entry.update({'seconds': elapsed, 'trials_per_minute': len(rows)*60/elapsed,
                          'start_offset_seconds_mean': mean(queue_seconds) if queue_seconds else None,
                          'start_offset_seconds_max': max(queue_seconds, default=None),
                          'peak_active': peak, 'counts': dict(counts),
                          'unscored_rate': (counts['UNSCORED'] + len(active)) / (len(rows) + len(active))
                          if rows or active else None, 'trials': rows, 'events': trace,
                          'projects_checked': sorted(scopes), 'cancel_scope': cancel_scope,
                          'harbor_job': str(job.job_dir)})
            self.save()
            entry['residual_resources'] = await inventory(scopes)
            self.save()
        require(not any(entry['residual_resources'].values()), f'{name}: unclean Docker teardown')
        return entry

    async def run(self, load=True):
        await self.prepare()
        cal = await self.job('calibration', TASKS, [{'name': 'oracle'}, {'name': 'nop'}], concurrency=2)
        observed = {(r['task'], r['agent']): r['outcome'] for r in cal['trials']}
        require(len(cal['trials']) == 4 and observed == {(task, agent): expected for task in TASKS
                for agent, expected in (('oracle', 'PASS'), ('nop', 'FAIL'))}, 'Oracle/Null admission failed')
        self.receipt['admitted'] = list(TASKS)
        self.save()

        file_run = await self.job('runtime-file', [TASKS[0]], [self.scripted(TASKS[0])])
        live_run = await self.job('runtime-live', [TASKS[1]], [self.scripted(TASKS[1])])
        for entry, mode in ((file_run, 'separate'), (live_run, 'shared')):
            require(entry['counts'] == {'PASS': 1} and entry['trials'][0]['verifier'] == mode,
                    f'Runtime compatibility failed for {mode} verifier')
        trial_path = Path(file_run['trials'][0]['result']).parent
        live_evidence = Path(live_run['trials'][0]['result']).parent / 'verifier' / 'service-check.json'
        service = json.loads(live_evidence.read_text(encoding='utf-8'))
        require(service['service'] == service['verifier'] and bool(service['service']),
                'Live service was not scored in its originating container')

        source = trial_path / 'artifacts'
        require((source / SUBMISSION).is_file(), 'Missing file delivery evidence')
        snapshot_scope = self.folder / 'snapshot'
        snapshot_scope.mkdir()
        contract = {'task': TASKS[0], 'task_sha256': files(self.fixtures / TASKS[0]), 'image': IMAGE}
        frozen = freeze(snapshot_scope, source, file_run['trials'][0], contract)
        frozen_hashes = files(frozen)
        require(frozen_hashes == files(source), 'Harbor source drift before regrade')
        # Harbor's native regrade reads the sealed source Job's artifact tree.
        # Compare its recorded bytes to the separate immutable manifest before/after.
        regrade = await self.job('regrade-file', [TASKS[0]], source=Path(file_run['harbor_job']))
        require(regrade['counts'] == {'PASS': 1} and regrade['trials'][0]['verifier'] == 'separate'
                and not regrade['trials'][0]['agent_phase_entered'], 'Native regrade was not agent-free or lost parity')
        require(files(open_snapshot(snapshot_scope, contract)) == files(source) == frozen_hashes,
                'Harbor source or snapshot drift after regrade')
        verifier_identities = [(Path(entry['trials'][0]['result']).parent / 'verifier' / 'container-hostname.txt')
                               .read_text(encoding='utf-8').strip() for entry in (file_run, regrade)]
        solver_identity = (frozen / SUBMISSION).read_text(encoding='utf-8').strip()
        require(all((solver_identity, *verifier_identities)) and len({solver_identity, *verifier_identities}) == 3,
                'Expected distinct Solver, Verifier and regrade containers')
        self.receipt['regrade'] = {'source': str(source), 'snapshot': str(snapshot_scope),
                                   'artifact_hashes': frozen_hashes, 'solver': solver_identity,
                                   'verifiers': verifier_identities, 'live_service': service}
        failure = await self.job('cancel-peer', [TASKS[0]], [self.scripted(TASKS[0])],
                                 concurrency=2, attempts=2, cancel_one=True)
        require(failure['counts'] == {'PASS': 1, 'CANCELLED': 1} and failure['peak_active'] == 2
                and bool(failure['cancel_scope'].get('after_victim_end')), 'Targeted trial cancellation failed')

        if load:
            for level in LEVELS:
                load_run = await self.job(f'load-{level}', [TASKS[0]], [self.scripted(TASKS[0])],
                                          concurrency=level, attempts=8)
                origins = [Path(r['result']).parent / 'artifacts' / SUBMISSION for r in load_run['trials']]
                require(load_run['counts'] == {'PASS': 8} and load_run['peak_active'] == level
                        and len({p.read_text(encoding='utf-8').strip() for p in origins}) == 8,
                        f'Parallel isolation or execution failed at concurrency {level}')
        require(files(self.fixtures) == self.receipt['contract']['task_sha256'], 'Frozen task bytes changed')
        self.receipt['status'] = 'PASSED'
        self.save()


def main():
    if len(sys.argv) > 1 and sys.argv[1] in ('calibrate', 'admit', 'live'):
        from .round1 import main as batch_main
        return batch_main(sys.argv[1:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-name', required=True, help='New run directory name, never reused')
    parser.add_argument('--skip-load', action='store_true', help='Lifecycle smoke only; omit 1/2/4/8 load ladder')
    args = parser.parse_args()
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,39}', args.run_name):
        parser.error('run-name must have 1..40 lowercase ASCII letters, digits or hyphens')
    if locale.getpreferredencoding(False).lower() != 'utf-8':
        parser.error('Harbor 0.25.0 requires UTF-8 for trajectories; rerun with python -X utf8')
    # No provider selection, credential loading or arbitrary task path in this entry point.
    os.environ['HARBOR_TELEMETRY'] = 'off'
    parent = ROOT / 'tmp' / 'eval-harness'
    parent.mkdir(parents=True, exist_ok=True)
    directory = parent / args.run_name
    directory.mkdir(exist_ok=False)
    pilot = Pilot(directory)
    try:
        asyncio.run(pilot.run(load=not args.skip_load))
    except BaseException as exc:
        pilot.receipt.update(status='FAILED', error={'type': type(exc).__name__, 'message': str(exc)})
        pilot.save()
        raise
    finally:
        print(directory / 'receipt.json')


if __name__ == '__main__':
    main()

