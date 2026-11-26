"""Harbor grading; legacy evidence enters only as explicit calibration data."""
import asyncio
from pathlib import Path
import shlex
import shutil
from types import SimpleNamespace

from harbor.agents.nop import NopAgent
from harbor.agents.oracle import OracleAgent
from harbor.models.verifier.result import VerifierResult
from harbor.trial.hooks import TrialEvent
from harbor.verifier.verifier import Verifier

from .cache import preparation_hook
from .evidence import atomic_json, files, read, require, sha
from .scb import grade

PREFLIGHT = r'''set -e; test ! -e /tests; test ! -e /solution; test ! -S /var/run/docker.sock
for x in /app/.git "$HOME/.git" /workspace/.git; do if test -e "$x"; then rm -rf -- "$x"; fi; done
printf 'Acquire::Retries "0";\nAcquire::http::Timeout "1";\nAcquire::https::Timeout "1";\n' > /etc/apt/apt.conf.d/99-evalharness-timeouts
'''


def run_root(task_path):
    return Path(task_path).parent.parent


async def prepare_solver(environment, task_path, logs):
    p = await environment.exec(PREFLIGHT, timeout_sec=10)
    require(p.return_code == 0, 'Solver environment preflight failed')
    if Path(task_path).name == 'large-scale-text-editing':
        clean = await environment.exec('rm -f /app/expected.csv && test ! -e /app/expected.csv', timeout_sec=8)
        require(clean.return_code == 0, 'Cannot scrub baked expected output')
    if Path(task_path).name == 'nginx-request-logging':
        root = run_root(task_path)
        await environment.upload_dir(root / 'nginx-packages', '/opt/eval-deps/nginx')
        command = '''set -e
rm -f /etc/apt/sources.list.d/debian.sources
printf 'deb [trusted=yes] file:/opt/eval-deps/nginx ./\n' > /etc/apt/sources.list
apt-get update >/tmp/eval-nginx-apt.log 2>&1
! command -v nginx
'''
        p = await environment.exec(command, timeout_sec=40)
        require(p.return_code == 0, 'Locked offline nginx prerequisite failed')
    if (run_root(task_path) / 'physical-isolation.json').is_file():
        # Harbor 0.25.0 puts the solver in this sidecar's namespace. The dedicated
        # daemon itself also has no external NIC, including for DNS/ICMP.
        proof = await environment._compose_exec(
            'test -f /tmp/harbor-docker-egress-control-sidecar.ready && network-policy show',
            service='harbor-docker-egress-control-sidecar', cwd=None, env=None, timeout_sec=8, user=None)
        require(proof.return_code == 0 and '(empty: deny all controlled TCP egress)' in proof.stdout,
                'Harbor egress rule not installed in the solver namespace')
        atomic_json(Path(logs) / 'egress.json', {'deny_all_controlled_tcp': True, 'engine_network': 'none'})
    atomic_json(Path(logs) / 'isolation.json', {'initial_tests_solution_socket_absent': True,
                                               'git_roots_scrubbed': ['/app', '$HOME', '/workspace'],
                                               'nginx_prerequisite': Path(task_path).name == 'nginx-request-logging'})


class OfflineNull(NopAgent):
    async def setup(self, environment):
        self.task_dir = environment.environment_dir.parent
        await prepare_solver(environment, self.task_dir, self.logs_dir)

    async def run(self, instruction, environment, context):
        if self.task_dir.name == 'regex-replay':
            snapshot = run_root(self.task_dir) / 'replay-input' / 'regex.txt'
            if snapshot.is_file():
                await environment.upload_file(snapshot, '/app/regex.txt')


class OfflineOracle(OfflineNull):
    @staticmethod
    def name():
        return 'oracle'

    async def run(self, instruction, environment, context):
        from harbor.models.trial.paths import TrialPaths
        agent = OracleAgent(logs_dir=self.logs_dir, task_dir=self.task_dir,
                            trial_paths=TrialPaths(self.logs_dir.parent))
        await agent.run(instruction, environment, context)


async def scb_grade(home, submissions, dest, descriptor):
    dest.mkdir(parents=True, exist_ok=True)
    rows = {}
    for cp in (1, 2):
        snapshot = submissions / f'cp{cp}'
        groups = ('retained_cp1',) if cp == 1 else ('retained_cp1', 'new_cp2')
        if not snapshot.is_dir():
            rows[str(cp)] = {'score': 0.0, 'checks': None, 'grader_ran': False,
                             'reason': 'missing_deliverable' if cp == 1 or (submissions / 'cp1').is_dir() else 'missing_cp1_prerequisite'}
            continue
        before = files(snapshot)
        checks = await asyncio.to_thread(grade, descriptor['entry'], home, snapshot, dest / f'cp{cp}',
                                         groups, descriptor['counts'][str(cp)], descriptor['image'])
        require(before == files(snapshot), 'Frozen submission changed during scoring')
        rows[str(cp)] = {'score': float(all(v['passed'] for v in checks.values())), 'checks': checks,
                         'grader_ran': True, 'submission_hashes': before}
    atomic_json(dest / 'checkpoints.json', rows)
    return rows


class Grade(Verifier):
    async def verify(self):
        task_path = self.task.paths.task_dir
        name = task_path.name
        root = run_root(task_path)
        directory = self.trial_paths.verifier_dir
        stop_reason = read(self.trial_paths.trial_dir / 'invalid.json') if (self.trial_paths.trial_dir / 'invalid.json').exists() else None
        if stop_reason:
            return VerifierResult()
        if name.startswith('scb-'):
            descriptor = read(root / 'scb-index.json')[name]
            bridge = root / 'isolated-images.json'
            if bridge.exists():
                verified = read(bridge)[descriptor['image_reference']]
                require(verified['original_digest'] == descriptor['image'], 'SCB grader image mismatch')
                descriptor['image'] = verified['config_digest']
            snapshot = root / 'snapshots' / self.trial_paths.trial_dir.name
            if self.trial_paths.trial_dir.parent.name == 'isolated-admission':
                # Match the old Null control: empty checkpoint directories run the
                # unchanged assertions against an absent entrypoint, not an absent grade.
                for cp in ('cp1', 'cp2'):
                    (snapshot / cp).mkdir(parents=True)
            rows = await scb_grade(root / 'scb-graders' / name, snapshot, directory, descriptor)
            return VerifierResult(rewards={'reward': min(row['score'] for row in rows.values())})
        if name in ('regex-log', 'regex-replay'):
            snapshot = root / 'snapshots' / self.trial_paths.trial_dir.name
            snapshot.mkdir(parents=True, exist_ok=True)
            probe = await self.environment.exec('test -f /app/regex.txt && test ! -L /app/regex.txt && test "$(stat -c %s /app/regex.txt)" -le 1048576', timeout_sec=8)
            if probe.return_code == 0:
                await self.environment.download_file('/app/regex.txt', snapshot / 'regex.txt')
            atomic_json(snapshot / 'manifest.json', {'files': files(snapshot), 'capture': 'declared_file_before_verification'})
        await preparation_hook(self.environment, root / 'verifier-cache', directory / 'cache.json')(
            SimpleNamespace(event=TrialEvent.VERIFICATION_START))
        return await super().verify()


def ctrf(path):
    doc = read(path)['results']
    summary = {key: doc['summary'][key] for key in ('tests', 'passed', 'failed', 'skipped', 'pending', 'other')}
    tests = sorted([t['name'], t['status']] for t in doc['tests'])
    require(summary['tests'] == len(tests) == summary['passed'] + summary['failed'] and bool(tests)
            and sum(s == 'passed' for _, s in tests) == summary['passed']
            and sum(s == 'failed' for _, s in tests) == summary['failed'], 'Incomplete CTRF')
    return {'summary': summary, 'tests': tests}


def compare_scb(current, expected):
    if current['score'] != expected['score'] or current['checks'].keys() != expected['checks'].keys():
        return False
    return all({k: v for k, v in checks.items() if k not in ('junit_sha256', 'status')} ==
               {k: v for k, v in expected['checks'][group].items() if k not in ('junit_sha256', 'status')}
               for group, checks in current['checks'].items())


