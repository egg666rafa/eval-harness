"""Trusted control plane for a narrow policy-only Git experiment.

Proposals are patch bytes, never host commands. The evaluator interface in this
module is exercised with an offline substitute; there is no paid CLI here.
"""
import ast
from dataclasses import dataclass
from pathlib import Path
import os
import re
import subprocess
import sys
import uuid
import xml.etree.ElementTree as ET

from .evidence import atomic_json, read

ALLOW = {
    'src/agentharness/tasks.py': frozenset({'TASK', 'AUDIT_PROMPT'}),
    'src/agentharness/pre_delivery.py': frozenset({'SPEC_FIRST_SYSTEM'}),
}
TESTS = ('tests/test_eval_harness_formal.py', 'tests/test_eval_harness_pilot.py')
CANDIDATE = 'refs/heads/rsi/candidate'
MAX_ROUNDS = 3
MAX_MICRO_USD = 500_000
KINDS = ('containers', 'networks', 'volumes')


class Rejected(ValueError):
    def __init__(self, status, reason):
        self.status = status
        super().__init__(reason)


def git(repo, *args, data=None, check=True):
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith('GIT_')}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT='0')
    return subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false',
                           '-c', 'core.autocrlf=false', '-c', 'gc.auto=0', '-C', str(repo), *args],
                          input=data, capture_output=True, check=check, timeout=60, env=env)


def immutable_baseline(repo, base):
    top = git(repo, 'rev-parse', '--show-toplevel', check=False)
    if top.returncode or Path(os.fsdecode(top.stdout.strip())).resolve() != repo:
        raise Rejected('BLOCKED', 'trusted_git_checkout_required')
    if not re.fullmatch(r'([0-9a-f]{40}|[0-9a-f]{64})', base or ''):
        raise Rejected('BLOCKED', 'explicit_baseline_commit_required')
    head = git(repo, 'rev-parse', '--verify', base + '^{commit}', check=False)
    if head.returncode or head.stdout.decode().strip() != base:
        raise Rejected('BLOCKED', 'baseline_commit_not_found')
    return base


def mask_policy(text, allowed):
    node = ast.parse(text)
    seen = set()
    for stmt in node.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            name = stmt.targets[0].id
            if name in allowed:
                if name in seen or not isinstance(stmt.value, ast.Constant) or type(stmt.value.value) is not str:
                    raise Rejected('VIOLATION', 'policy_must_remain_a_literal_string')
                if not stmt.value.value.strip():
                    raise Rejected('VIOLATION', 'empty_policy')
                seen.add(name)
                stmt.value.value = ''
    return ast.dump(node), seen


def audit(work, base):
    opts = ('--cached', '--no-ext-diff', '--no-textconv', '--no-renames', base, '--')
    names = git(work, 'diff', '--name-only', '-z', *opts).stdout.decode('utf-8').split('\0')[:-1]
    if not (1 <= len(names) <= 2) or set(names) - ALLOW.keys():
        raise Rejected('VIOLATION', 'path_whitelist_or_file_limit')
    if git(work, 'diff', '--summary', *opts).stdout:
        raise Rejected('VIOLATION', 'new_deleted_or_mode_changed_file')
    stats = git(work, 'diff', '--numstat', '-z', *opts).stdout.split(b'\0')[:-1]
    changes = 0
    for row in stats:
        added, deleted, _ = row.split(b'\t', 2)
        if not added.isdigit() or not deleted.isdigit():
            raise Rejected('VIOLATION', 'non_text_patch')
        changes += int(added) + int(deleted)
    if not 1 <= changes <= 80:
        raise Rejected('VIOLATION', 'line_limit')
    for path in names:
        prev = git(work, 'show', f'{base}:{path}').stdout.decode('utf-8')
        new = git(work, 'show', f':{path}').stdout.decode('utf-8')
        try:
            compile(new, path, 'exec')
        except SyntaxError as exc:
            raise Rejected('GUARD_FAILED', 'syntax_error') from exc
        if mask_policy(prev, ALLOW[path]) != mask_policy(new, ALLOW[path]):
            raise Rejected('VIOLATION', 'non_policy_code_changed')
    return {'paths': names, 'added_plus_deleted': changes}


def offline(work, command, receipt_dir):
    # Run the isolated Runtime smoke by configured CLI; run immutable grader
    # tests from the evaluator checkout, never from the candidate worktree.
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        'SYSTEMROOT', 'WINDIR', 'PATH', 'PATHEXT', 'COMSPEC', 'TEMP', 'TMP', 'SYSTEMDRIVE'}}
    home = receipt_dir / 'home'
    home.mkdir()
    env.update(HOME=str(home), USERPROFILE=str(home), PYTEST_DISABLE_PLUGIN_AUTOLOAD='1')
    from harbor_bridge.cli import invoke
    result = invoke(command, work, env=env, timeout=60)
    (receipt_dir / 'import.log').write_bytes(result.stdout + result.stderr)
    if result.returncode:
        raise Rejected('GUARD_FAILED', 'runtime_cli_smoke')
    root = Path(__file__).resolve().parents[1]
    prelude = 'import pathlib, sys; sys.path.insert(0, str(pathlib.Path.cwd())); '
    prefix = [sys.executable, '-X', 'utf8', '-I', '-B', '-c']
    program = prelude + 'import pytest; raise SystemExit(pytest.main(sys.argv[1:]))'
    junit = receipt_dir / 'offline.xml'
    # Python -I also ignores PYTHONPATH; only the snapshot roots supplied above are added.
    test = subprocess.run([*prefix, program, '-q', '-o', 'addopts=', '-p', 'no:cacheprovider',
                           '--confcutdir', str(root), '--basetemp', str(receipt_dir / 'pytest-temp'),
                           '--junitxml', str(junit), *TESTS], cwd=root, env=env, capture_output=True, timeout=180)
    (receipt_dir / 'offline.log').write_bytes(test.stdout + test.stderr)
    if test.returncode or not junit.is_file():
        raise Rejected('GUARD_FAILED', 'offline_pytest_failed')
    suites = list(ET.parse(junit).iter('testsuite'))
    count = sum(int(s.attrib['tests']) for s in suites)
    if count != 41 or any(int(s.attrib[k]) for s in suites for k in ('errors', 'failures', 'skipped')):
        raise Rejected('GUARD_FAILED', 'offline_suite_coverage_changed')
    return count


@dataclass(frozen=True)
class TaskResult:
    score: int
    steps: int
    micro_usd: int


class NightBudget:
    """Hold the worst case before dispatch; unresolved/error spend stays reserved.

    A trusted paid transport must enforce each reservation BEFORE sending any
    request. Comparing reported costs after a request is not a hard cap.
    The caller must serialize access to one owner-held nightly directory.
    """
    def __init__(self, directory):
        self.path = directory / 'night-budget.json'
        self.rows = read(self.path) if self.path.exists() else []

    def reserve(self, maximum):
        if (type(maximum) is not int or maximum < 0 or len(self.rows) >= MAX_ROUNDS
                or sum(row['reserved_micro_usd'] for row in self.rows) + maximum > MAX_MICRO_USD):
            raise Rejected('BUDGET_STOPPED', 'night_round_or_cost_limit')
        self.rows.append({'reserved_micro_usd': maximum})
        atomic_json(self.path, self.rows)


def compare(target, guards, results, reserve):
    selected = (target, *guards)
    if not guards or len(set(selected)) != len(selected):
        raise Rejected('BLOCKED', 'target_and_distinct_guards_required')
    base, candidate, spend, residue = results
    if type(spend) is not int or not 0 <= spend <= reserve or set(residue) != set(KINDS) or any(
            type(residue[k]) is not int or residue[k] < 0 for k in KINDS):
        raise Rejected('BLOCKED', 'invalid_cost_or_cleanup_receipt')
    for arm in (base, candidate):
        if set(arm) != set(selected) or any(
                type(r) is not TaskResult or type(r.score) is not int or r.score not in (0, 1) or
                type(r.steps) is not int or r.steps < 0 or type(r.micro_usd) is not int or r.micro_usd < 0
                for r in arm.values()):
            raise Rejected('BLOCKED', 'invalid_or_missing_paired_score_or_cost')
    if sum(r.micro_usd for arm in (base, candidate) for r in arm.values()) > spend:
        raise Rejected('BLOCKED', 'inconsistent_cost_receipt')
    data = {'model_cost_micro_usd': spend, 'docker_residual': residue,
            'pairs': {k: {'baseline': vars(base[k]), 'candidate': vars(candidate[k]),
                          'delta_steps': candidate[k].steps - base[k].steps,
                          'delta_micro_usd': candidate[k].micro_usd - base[k].micro_usd} for k in selected}}
    qualify = (not any(residue.values()) and candidate[target].score > base[target].score and
               all(candidate[k].score >= base[k].score and candidate[k].micro_usd <= base[k].micro_usd for k in selected))
    return data, qualify


def ref(repo, name):
    got = git(repo, 'rev-parse', '--verify', '-q', name, check=False)
    if got.returncode not in (0, 1):
        got.check_returncode()
    return got.stdout.decode().strip() if got.returncode == 0 else None


def run_trial(repo, base, night, patch, target, guards, evaluate, *, runtime_cli=(), reserve=0):
    """Offline injection seam. No credential loading or real provider in this runner."""
    repo, night = Path(repo).resolve(strict=True), Path(night).resolve(strict=True)
    if night.is_relative_to(repo) or repo.is_relative_to(night):
        raise Rejected('BLOCKED', 'external_nightly_directory_required')
    # Exclusive directory is deliberately left on hard process interruption.
    lock = night / '.control-lock'
    lock.mkdir()
    try:
        trial_id = uuid.uuid4().hex[:12]
        branch = f'rsi/trial-{trial_id}'
        branch_ref = f'refs/heads/{branch}'
        out = night / trial_id
        out.mkdir()
        work = out / 'worktree'
        receipt = {'mode': 'offline_fixture', 'baseline_commit': base, 'trial_branch': branch,
                   'candidate_ref': CANDIDATE, 'status': 'BLOCKED', 'model_api_requests': 0,
                   'offline_pytest_passed': 0, 'evaluation_started': False}
        created = False
        child = None
        try:
            immutable_baseline(repo, base)
            before = ref(repo, CANDIDATE)
            receipt['candidate_before'] = before
            if before is not None and before != base:
                raise Rejected('BLOCKED', 'candidate_tip_is_not_explicit_baseline')
            if type(reserve) is not int or reserve != 0:
                raise Rejected('BLOCKED', 'paid_transport_not_wired')
            if type(patch) is not bytes or not (1 <= len(patch) <= 65_536):
                raise Rejected('VIOLATION', 'patch_envelope_limit')
            NightBudget(night).reserve(reserve)
            if ref(repo, branch_ref) is not None or work.exists():
                raise Rejected('BLOCKED', 'trial_namespace_collision')
            created = True
            git(repo, 'worktree', 'add', '-b', branch, str(work), base)
            apply = git(work, 'apply', '--index', '--whitespace=nowarn', '-', data=patch, check=False)
            if apply.returncode:
                raise Rejected('VIOLATION', 'patch_not_applicable')
            receipt['diff'] = audit(work, base)
            receipt['offline_pytest_passed'] = offline(work, runtime_cli, out)
            if git(work, 'diff', '--no-ext-diff', '--').stdout or git(work, 'ls-files', '--others', '--exclude-standard', '-z').stdout:
                raise Rejected('VIOLATION', 'unexpected_worktree_drift')
            git(work, '-c', 'user.name=RSI Control', '-c', 'user.email=rsi@localhost', '-c', 'commit.gpgSign=false',
                'commit', '-m', f'RSI policy trial {trial_id}')
            child = ref(repo, branch_ref)
            receipt['trial_commit'] = child
            if evaluate is None:
                receipt['status'] = 'DRY_RUN_PASSED'
            else:
                receipt['evaluation_started'] = True
                data, qualify = compare(target, guards, evaluate(base, child), reserve)
                receipt.update(data)
                receipt['status'] = 'QUALIFIED' if qualify else 'REJECTED'
        except Rejected as exc:
            receipt.update(status=exc.status, reason=str(exc))
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            receipt.update(status='CONTROL_ERROR', reason=type(exc).__name__)
        finally:
            if created:
                try:
                    listed = git(repo, 'worktree', 'list', '--porcelain', '-z').stdout
                    entry = ('worktree ' + work.as_posix()).encode('utf-8')
                    if entry in listed.split(b'\0') or work.exists():
                        git(repo, 'worktree', 'remove', '--force', str(work))
                    tip = ref(repo, branch_ref)
                    if tip:
                        git(repo, 'update-ref', '-d', branch_ref, tip)
                    remaining = git(repo, 'worktree', 'list', '--porcelain', '-z').stdout.split(b'\0')
                    if entry in remaining or work.exists() or ref(repo, branch_ref) is not None:
                        raise Rejected('CLEANUP_ERROR', 'worktree_or_trial_ref_remained')
                    receipt['git_cleanup'] = {'worktrees': 0, 'trial_branches': 0}
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    receipt.update(status='CLEANUP_ERROR', reason=type(exc).__name__)
            if receipt['status'] == 'QUALIFIED':
                try:
                    # The trial has exactly one commit on base; publish by
                    # compare-and-swap fast-forward, never checkout or merge main.
                    if b'branch ' + CANDIDATE.encode() in remaining:
                        raise Rejected('BLOCKED', 'candidate_is_checked_out')
                    git(repo, 'update-ref', CANDIDATE, child, before or '0' * len(base))
                    receipt['status'] = 'PROMOTED'
                except (Rejected, OSError, subprocess.SubprocessError) as exc:
                    receipt.update(status='PROMOTION_BLOCKED', reason=str(exc) if isinstance(exc, Rejected) else type(exc).__name__)
            if 'candidate_before' in receipt:
                receipt['candidate_after'] = ref(repo, CANDIDATE)
            atomic_json(out / 'rsi-receipt.json', receipt)
        return out, receipt
    finally:
        lock.rmdir()
