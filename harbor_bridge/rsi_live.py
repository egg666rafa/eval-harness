"""Cross-repository driver for the single, development-only text-editing RSI pair."""
import argparse
import ast
import asyncio
from datetime import datetime, timedelta, timezone
import difflib
import io
import os
from pathlib import Path
import sqlite3
import subprocess
import tarfile
import uuid

from eval_harness import rsi_runner as control
from eval_harness.evidence import atomic_json, docker_sync, files, read, require, sha
from eval_harness.reference_agent import BudgetStop, PROFILES, ProviderError, ROUTE, Meter
from eval_harness.spend_wallet import CAP, SpendWallet
from .rsi_phase import CASES, WORKER
from .runtime_cli import run_worker

ROOT = Path(__file__).resolve().parents[1]
STAGES = ROOT / 'tmp/eval-harness'
POLICY = 'src/agentharness/benchmark_worker.py'
SYMBOL = 'BENCHMARK_POLICY'
DIAGNOSIS = ('In a public large-file editing validation, the agent built a temporary result and found it matched its own checks '
             'on call 22 of 24, but did not write it to the requested delivery path. It spent the final calls on unrelated '
             'environment searches. Improve general terminal-workflow guidance, not task-specific answers. '
             'Preserve tool access, external verification, and restrictions against reading grader assets.')


FIXTURE_SOURCES = ('harbor_bridge/rsi_phase.py', 'harbor_bridge/runtime_cli.py',
                   'eval_harness/run_isolated.sh', 'run_eval_harness_admit_then_live.ps1', 'run_eval_harness_low_isolated.ps1')


def fixture_sources():
    return {n: sha(ROOT / n) for n in FIXTURE_SOURCES}


def check_clean(data):
    names = ('inner_before_disposal', 'outer_after_disposal')
    return all(data.get(name) == {kind: [] for kind in control.KINDS} for name in names)


def check_admission(stage):
    require(stage.parent == STAGES.resolve() and stage.name.startswith('official-low-r1-preflight-'), 'Explicit staged admission required')
    proof = read(stage / 'run/admission-pass.json')
    require(proof['status'] == 'PASS' and proof['model_api_requests'] == 0 and proof['null_valid'] == 12
            and len(proof['oracle']) == 3 and len(proof['scb_null_parity']) == 4 and not any(proof['residual'].values())
            and proof['contract']['source'] == {p.name: sha(p) for p in (ROOT / 'eval_harness').glob('*.py')}
            and check_clean(read(stage / 'cleanup-receipt.json')), 'Current zero-token admission or cleanup did not pass')


def export(repo, commit, dest):
    dest.mkdir()
    content = control.git(repo, 'archive', commit, '--', 'src/agentharness').stdout
    with tarfile.open(fileobj=io.BytesIO(content), mode='r:') as archive:
        require(all(row.isdir() or row.isfile() for row in archive.getmembers()), 'Runtime snapshot has non-regular assets')
        archive.extractall(dest, filter='data')
    return files(dest)


def payload(repo, baseline, candidate, out, *, pytest_passed=0):
    out.mkdir()
    hashes = {name: export(repo, commit, out / name) for name, commit in (('baseline', baseline), ('candidate', candidate))}
    atomic_json(out / 'request.json', {'baseline': baseline, 'candidate': candidate, 'sha256': hashes,
                                      'offline_pytest_passed': pytest_passed})


def check_base(repo, frozen, benchmark):
    for commit in (frozen, benchmark):
        control.immutable_baseline(repo, commit)
    require(control.ref(repo, 'refs/heads/main') == frozen, 'Frozen Runtime main moved')
    require(control.ref(repo, 'refs/heads/rsi/benchmark-base') == benchmark
            and control.git(repo, 'rev-parse', benchmark + '^').stdout.decode().strip() == frozen
            and control.git(repo, 'diff', '--name-only', frozen, benchmark).stdout.decode().splitlines() == [POLICY],
            'Benchmark setup must be a trusted one-file child of frozen main')


def launcher(stage, label, freeze, runtime_payload, *, credential=None, wallet_dir=None, stdout=None):
    phase = 'rsi-fixture' if credential is None else 'rsi-paired'
    args = ['pwsh', '-NoProfile', '-File', str(ROOT / 'run_eval_harness_admit_then_live.ps1'), '-Label', label,
            '-DevelopmentExport', str(freeze), '-AdmittedStage', str(stage), '-RsiPhase', phase, '-Payload', str(runtime_payload)]
    if credential:
        args += ['-Credential', str(credential), '-WalletDir', str(wallet_dir)]
    run = STAGES / ('official-low-r1-live-' + label)
    with (stdout.open('wb') if stdout else open(os.devnull, 'wb')) as log:
        result = subprocess.run(args, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, check=False)
    require(result.returncode == 0 and check_clean(read(run / 'cleanup-receipt.json')), 'RSI Harbor launcher or cleanup failed')
    return run


def proposal_patch(source, text):
    require(isinstance(text, str) and 10 <= len(text.strip()) <= 2400 and not text.lstrip().startswith('```')
            and text.count('\n') <= 20 and '\x00' not in text, 'Model proposal is outside policy envelope')
    lines = source.splitlines(keepends=True)
    matches = [node for node in ast.parse(source).body if isinstance(node, ast.Assign) and len(node.targets) == 1
               and isinstance(node.targets[0], ast.Name) and node.targets[0].id == SYMBOL]
    require(len(matches) == 1 and isinstance(matches[0].value, ast.Constant) and isinstance(matches[0].value.value, str),
            'Unexpected policy source')
    node = matches[0]
    new = lines[:node.lineno - 1] + [SYMBOL + ' = ' + repr(text.strip()) + '\n'] + lines[node.end_lineno:]
    require(node.value.value.strip() != text.strip(), 'Model returned the unchanged policy')
    return ''.join(difflib.unified_diff(lines, new, 'a/' + POLICY, 'b/' + POLICY)).encode('utf-8')


async def propose(command, work, out, credential, wallet):
    source = control.git(work, 'show', 'HEAD:' + POLICY).stdout.decode('utf-8')
    literal = next(stmt.value.value for stmt in ast.parse(source).body if isinstance(stmt, ast.Assign)
                   and isinstance(stmt.targets[0], ast.Name) and stmt.targets[0].id == SYMBOL)
    ledger = out / 'proposal-usage.json'
    meter = Meter(ledger, credential, wallet=wallet)

    async def gateway(messages, tools, remaining):
        return await meter.call(messages, 'proposal', profile=PROFILES['standard'], role='proposal', tools=tools)

    try:
        prompt = (DIAGNOSIS + '\n\nCurrent policy (replace with a concise, general-purpose policy):\n' + literal)
        result = await run_worker(command, work, prompt, mode='proposal', model=gateway, trace=out / 'proposal-trace.jsonl')
        atomic_json(out / 'proposal-summary.json', result)
        require(result['state'] == 'COMPLETED' and result['model_calls'] == 1, 'Runtime proposal was not completed')
        return proposal_patch(source, result['final'])
    finally:
        meter.save()
        await meter.client.aclose()


def arm_rows(document, ledger, usage_rows):
    costs = {row['id']: row for row in usage_rows}
    result = {}
    for role, arm in document['arms'].items():
        result[role] = {}
        for row in arm['rows']:
            journal = [j for j in ledger if j['slot'] == row['slot'] and j['wallet_role'] == role]
            settled = [costs[j['wallet_request_id']]['actual'] for j in journal]
            result[role][row['case']] = {'status': row['status'], 'score': row['score'], 'reason': row['reason'],
                                         'model_calls': len(journal), 'cost_nano_usd': sum(settled) if journal and None not in settled else None}
    return result


def qualifies(arms):
    if not isinstance(arms, dict) or set(arms) != {'baseline', 'candidate'} or any(set(arm) != set(CASES) for arm in arms.values()):
        return False
    left, right = arms['baseline'], arms['candidate']
    if any(r['status'] not in ('PASS', 'AGENT_FAIL') or r['score'] not in (0, 1) or r['cost_nano_usd'] is None
           for arm in arms.values() for r in arm.values()):
        return False
    target = CASES[0]
    return (right[target]['score'] > left[target]['score'] and
            all(right[case]['score'] >= left[case]['score'] and right[case]['cost_nano_usd'] <= left[case]['cost_nano_usd'] for case in CASES))


def promote(repo, base, child, before):
    path = ROOT / 'contracts/rsi-dynamic-guards.json'
    data = read(path) if path.exists() else {'version': 1, 'cases': []}
    require(data['version'] == 1 and isinstance(data['cases'], list), 'Unrecognized guard contract')
    target = CASES[0]
    cand = control.CANDIDATE
    empty = '0' * len(base)
    require(control.git(repo, 'rev-parse', child + '^').stdout.decode().strip() == base, 'Candidate not a one-commit fast-forward')
    listed = control.git(repo, 'worktree', 'list', '--porcelain').stdout.decode().splitlines()
    require('branch ' + cand not in listed, 'Candidate branch is checked out')
    control.git(repo, 'update-ref', cand, child, before or empty)
    try:
        if target not in data['cases']:
            atomic_json(path, {'version': 1, 'cases': [*data['cases'], target]})
    except BaseException:
        if before:
            control.git(repo, 'update-ref', cand, before, child)
        else:
            control.git(repo, 'update-ref', '-d', cand, child)
        raise


def run(args):
    repo, admission = args.runtime_repo.resolve(strict=True), args.admission.resolve(strict=True)
    check_base(repo, args.frozen, args.benchmark)
    check_admission(admission)
    nightly = ROOT / 'tmp/rsi' / datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    nightly.mkdir(parents=True, exist_ok=True)
    # A zero-token run never creates a wallet or touches the credential path.
    if not args.allow_paid:
        tag = 'fixture-' + uuid.uuid4().hex[:10]
        out = nightly / tag
        out.mkdir()
        payload(repo, args.benchmark, args.benchmark, out / 'payload')
        run_dir = launcher(admission, tag, args.development_export, out / 'payload', stdout=out / 'docker.log')
        artifact = read(run_dir / 'run/rsi-paired.json')
        require(artifact['fixture'] and artifact['model_api_requests'] == 0 and len(artifact['arms']) == 2, 'Fixture did not run both arms')
        proof = {'status': 'PASS', 'run': str(run_dir), 'artifact_sha256': sha(run_dir / 'run/rsi-paired.json'),
                 'benchmark': args.benchmark, 'admission_sha256': sha(admission / 'run/admission-pass.json'),
                 'bridge_sha256': fixture_sources()}
        atomic_json(out / 'rsi-fixture-pass.json', proof)
        print(out / 'rsi-fixture-pass.json')
        return
    require(not control.git(ROOT, 'status', '--porcelain', '--untracked-files=normal').stdout, 'The evaluator must be frozen before live RSI')
    credential = args.credential.resolve(strict=True)
    proof = read(args.fixture)
    require(proof['status'] == 'PASS' and proof['benchmark'] == args.benchmark
            and proof['admission_sha256'] == sha(admission / 'run/admission-pass.json')
            and proof['bridge_sha256'] == fixture_sources()
            and proof['artifact_sha256'] == sha(Path(proof['run']) / 'run/rsi-paired.json')
            and check_clean(read(Path(proof['run']) / 'cleanup-receipt.json')), 'Current no-credential Harbor fixture is required')
    lock = nightly / '.lock'
    lock.mkdir()
    try:
        paid_trial(args, repo, admission, nightly, credential)
    finally:
        lock.rmdir()


def paid_trial(args, repo, admission, night, credential):
    base = args.benchmark
    before = control.ref(repo, control.CANDIDATE)
    require(before in (None, base), 'Existing candidate tip does not match the frozen experiment base')
    tag = 'trial-' + uuid.uuid4().hex[:12]
    branch = 'rsi/' + tag
    trial_ref = 'refs/heads/' + branch
    out = night / tag
    out.mkdir()
    work = out / 'worktree'
    stage = STAGES / ('official-low-r1-live-' + tag)
    receipt = {'mode': 'live_official', 'status': 'BLOCKED', 'route': ROUTE,
               'initial_runtime_main_commit': args.frozen, 'baseline_commit': base,
               'eval_commit': control.git(ROOT, 'rev-parse', 'HEAD').stdout.decode().strip(),
               'candidate_before': before, 'candidate_after': before, 'trial_branch': branch, 'cap_nano_usd': CAP,
               'preflight': str(admission), 'diagnosis_source': 'frozen Runtime docs/DEVELOPMENT_PLAN.md: zero-token trace review', 'cases': list(CASES), 'pairs': None, 'model_api_requests': 0}
    wallet = child = None
    initial_requests = set()
    owns_trial = False
    try:
        require(control.ref(repo, trial_ref) is None, 'Trial ref collision')
        # The shared request wallet enforces spend; this counter enforces the nightly round limit.
        control.NightBudget(night).reserve(0)
        owns_trial = True
        control.git(repo, 'worktree', 'add', '-b', branch, str(work), base)
        python = repo / '.venv/Scripts/python.exe'
        worker = [str(python), *WORKER[1:]]
        smoke = [str(python), '-X', 'utf8', '-B', '-I', '-c',
                 "import sys,runpy; sys.path.insert(0,'src'); runpy.run_module('agentharness.cli',run_name='__main__')", '--help']
        # Guard the original runtime import before creating a paid client; repeat the whole gate after the patch.
        baseline_guard = out / 'baseline-guard'
        baseline_guard.mkdir()
        receipt['baseline_offline_pytest_passed'] = control.offline(work, smoke, baseline_guard)
        wallet_dir = night / 'budget'
        if wallet_dir.exists():
            require((wallet_dir / 'spend.sqlite').is_file(), 'Existing nightly wallet is missing; refuse a budget reset')
        else:
            wallet_dir.mkdir()
        wallet = SpendWallet(wallet_dir / 'spend.sqlite')
        initial_requests = {row['id'] for row in wallet.snapshot()}
        patch = asyncio.run(propose(worker, work, out, credential, wallet))
        (out / 'proposal.patch').write_bytes(patch)
        applied = control.git(work, 'apply', '--index', '--whitespace=nowarn', '-', data=patch, check=False)
        if applied.returncode:
            raise control.Rejected('VIOLATION', 'proposal_patch_rejected')
        control.ALLOW = {POLICY: frozenset({SYMBOL})}
        receipt['diff'] = control.audit(work, base)
        receipt['candidate_offline_pytest_passed'] = control.offline(work, smoke, out)
        require(not control.git(work, 'diff', '--no-ext-diff', '--').stdout
                and not control.git(work, 'ls-files', '--others', '--exclude-standard', '-z').stdout,
                'Candidate worktree unexpectedly changed during guard')
        control.git(work, '-c', 'user.name=RSI Control', '-c', 'user.email=rsi@localhost', '-c', 'commit.gpgSign=false',
                    'commit', '-m', 'rsi: trial delivery-first benchmark policy')
        child = control.ref(repo, trial_ref)
        receipt['trial_commit'] = child
        payload(repo, base, child, out / 'payload', pytest_passed=receipt['candidate_offline_pytest_passed'])
        try:
            launcher(admission, tag, args.development_export, out / 'payload', credential=credential,
                     wallet_dir=wallet_dir, stdout=out / 'docker.log')
        finally:
            receipt['harbor_stage'] = str(stage)
            if (stage / 'cleanup-receipt.json').exists():
                receipt['docker_cleanup'] = read(stage / 'cleanup-receipt.json')
            if (stage / 'run/rsi-paired.json').exists() and (stage / 'run/rsi-model-usage.json').exists():
                report = read(stage / 'run/rsi-paired.json')
                ledger = read(stage / 'run/rsi-model-usage.json')
                receipt['pairs'] = arm_rows(report, ledger, wallet.snapshot())
                receipt['pair_deltas'] = {}
                for case in CASES:
                    if case in receipt['pairs'].get('baseline', {}) and case in receipt['pairs'].get('candidate', {}):
                        left, right = (receipt['pairs'][arm][case] for arm in ('baseline', 'candidate'))
                        receipt['pair_deltas'][case] = {field: None if left[field] is None or right[field] is None else right[field] - left[field]
                                                        for field in ('score', 'model_calls', 'cost_nano_usd')}
        receipt['status'] = 'QUALIFIED' if qualifies(receipt['pairs']) else 'REJECTED'
    except control.Rejected as exc:
        receipt.update(status=exc.status, reason=str(exc))
    except (BudgetStop, ProviderError) as exc:
        receipt.update(status='BUDGET_STOPPED' if isinstance(exc, BudgetStop) else 'PROVIDER_ERROR', reason=str(exc))
    except (OSError, RuntimeError, TypeError, KeyError, ValueError, subprocess.SubprocessError) as exc:
        receipt.update(status='BLOCKED', reason=type(exc).__name__ + ': ' + str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
    finally:
        try:
            if wallet is not None:
                rows = [row for row in wallet.snapshot() if row['id'] not in initial_requests]
                receipt.update(model_api_requests=len(rows), known_cost_nano_usd=sum(row['actual'] or 0 for row in rows),
                               unresolved_held_nano_usd=sum(row['held'] for row in rows if row['actual'] is None),
                               spend_by_role={role: {'requests': sum(row['role'] == role for row in rows),
                                   'known_cost_nano_usd': sum(row['actual'] or 0 for row in rows if row['role'] == role)}
                                   for role in ('proposal', 'baseline', 'candidate')})
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
            receipt.update(status='ACCOUNTING_BLOCKED', reason=type(exc).__name__)
        try:
            listing = control.git(repo, 'worktree', 'list', '--porcelain').stdout.decode('utf-8').splitlines()
            if owns_trial and ('worktree ' + work.as_posix() in listing or work.exists()):
                require(work.resolve().parent == out.resolve(), 'Unsafe worktree cleanup path')
                control.git(repo, 'worktree', 'remove', '--force', str(work))
            tip = control.ref(repo, trial_ref)
            if owns_trial and tip:
                control.git(repo, 'update-ref', '-d', trial_ref, tip)
            listing = control.git(repo, 'worktree', 'list', '--porcelain').stdout.decode('utf-8').splitlines()
            receipt['git_cleanup'] = {'worktrees': int('worktree ' + work.as_posix() in listing or work.exists()),
                                      'trial_branches': int(control.ref(repo, trial_ref) is not None)}
            label = 'label=evalharness.outer=' + stage.name
            receipt['docker_outer_after'] = {kind: docker_sync(*command, '-q', '--filter', label).splitlines()
                                  for kind, command in zip(control.KINDS, (('ps', '-a'), ('network', 'ls'), ('volume', 'ls')))}
            require(not any(receipt['git_cleanup'].values()) and not any(receipt['docker_outer_after'].values()), 'Trial ownership residue')
            require(control.ref(repo, 'refs/heads/main') == args.frozen, 'Frozen Runtime main drifted')
            if receipt['status'] == 'QUALIFIED':
                require(child and check_clean(receipt['docker_cleanup']) and receipt.get('unresolved_held_nano_usd') == 0, 'Incomplete promotion evidence')
                promote(repo, base, child, before)
                receipt['status'] = 'PROMOTED'
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            receipt.update(status='CLEANUP_OR_PROMOTION_BLOCKED', reason=type(exc).__name__)
        receipt['candidate_after'] = control.ref(repo, control.CANDIDATE)
        atomic_json(out / 'rsi-receipt.json', receipt)
        print(out / 'rsi-receipt.json')


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--runtime-repo', type=Path, required=True)
    p.add_argument('--frozen', required=True)
    p.add_argument('--benchmark', required=True)
    p.add_argument('--development-export', type=Path, required=True)
    p.add_argument('--admission', type=Path, required=True)
    p.add_argument('--fixture', type=Path)
    p.add_argument('--credential', type=Path)
    p.add_argument('--allow-paid', action='store_true')
    a = p.parse_args()
    if a.allow_paid != bool(a.fixture and a.credential) or (not a.allow_paid and (a.fixture or a.credential)):
        p.error('Paid execution requires explicit opt-in, fixture evidence and credential; fixtures forbid credentials')
    run(a)
