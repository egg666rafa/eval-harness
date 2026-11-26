"""Isolated Harbor phase for a fixed, two-case Runtime policy comparison."""
import argparse
import asyncio
import json
from pathlib import Path

from eval_harness.evidence import atomic_json, read, require, sha
from eval_harness.reference_agent import METERS, PRICE, ROUTE, Meter
from eval_harness.round1 import isolated_residue, job, require_isolated_admission, selected_cases, task_profile_contract, validate_materials
from eval_harness.spend_wallet import CAP, SpendWallet

CASES = ('large-scale-text-editing', 'regex-log')
WORKER = ['python', '-X', 'utf8', '-B', '-I', '-c',
          "import sys,runpy; sys.path.insert(0,'src'); runpy.run_module('agentharness.benchmark_worker',run_name='__main__')"]


class FixtureMeter:
    wallet = True  # Typed fixture gateway: no HTTP client and no credentials.
    journal = ()

    def __init__(self):
        self.slots = set()

    async def call(self, messages, slot, *, profile, role, tools):
        if slot not in self.slots:
            self.slots.add(slot)
            call = {'id': 'fixture-readiness-' + slot, 'type': 'function', 'function': {'name': 'run_command',
                    'arguments': json.dumps({'command': 'printf evalharness_fixture', 'timeout_seconds': 8})}}
            require(any(tool['function']['name'] == 'run_command' for tool in tools), 'Real Runtime tool schema missing')
            return {'role': 'assistant', 'content': '', 'reasoning_content': 'fixture', 'tool_calls': [call]}, 'fixture', None, 'tool_calls', ROUTE['model']
        require(any(m.get('role') == 'tool' and 'evalharness_fixture' in m.get('content', '') for m in messages), 'Real Runtime did not get sandbox output')
        return {'role': 'assistant', 'content': 'Protocol fixture complete. No task solution submitted.'}, '', None, 'stop', ROUTE['model']


async def run(root, payload, wallet_path, credential, fixture):
    lock = validate_materials(root)
    selected = selected_cases(root)
    tiers = task_profile_contract(root, selected)
    require(all(tiers['task_tiers'].get(case) == 'standard' for case in CASES), 'Paired cases changed')
    admission = require_isolated_admission(root, lock, selected)
    iso = read(root / 'physical-isolation.json')
    require(iso['phase'] == ('rsi-fixture' if fixture else 'rsi-paired') and iso['dedicated_nested_engine']
            and (not fixture or iso['executor_network'] == 'none'), 'Wrong RSI sandbox phase')
    request = read(payload / 'request.json')
    require((fixture and request.get('baseline') == request.get('candidate') and request.get('offline_pytest_passed') == 0)
            or (not fixture and request.get('baseline') != request.get('candidate') and request.get('offline_pytest_passed') == 41),
            'Wrong Runtime snapshot gate evidence')
    from eval_harness.evidence import files
    require(set(request.get('sha256', {})) == {'baseline', 'candidate'}
            and all(files(payload / role) == request['sha256'][role] for role in request['sha256']), 'Runtime snapshot drift')
    ledger = root / 'rsi-model-usage.json'
    manifest = root / 'live-manifest.json'
    require(not ledger.exists() and not manifest.exists() and (fixture or wallet_path.is_file()), 'Never replay a paired run or reset its wallet')
    atomic_json(manifest, {'type': 'rsi-fixture' if fixture else 'rsi-paired', 'route': ROUTE, 'limits': tiers,
                          'cases': list(CASES), 'concurrency': 1, 'runtime': request, 'retries': 0,
                          'peak_price_per_million': PRICE, 'global_wallet_cap_usd_nano': CAP, 'admission_sha256': admission,
                          'broker_sha256': sha(Path(__file__).with_name('runtime_cli.py'))})
    meter = FixtureMeter() if fixture else Meter(ledger, credential, wallet=SpendWallet(wallet_path))
    METERS[str(ledger)] = meter
    arms = {}
    try:
        for role in ('baseline', 'candidate'):
            require(not any(isolated_residue().values()), 'Dedicated Docker engine must be empty between arms')
            kwargs = {'ledger': str(ledger), 'evidence': str(root / 'traces' / role), 'task_tiers': tiers['task_tiers'],
                      'worker_command': WORKER, 'worker_cwd': str(payload / role), 'role': role}
            config = {'import_path': 'harbor_bridge.runtime_cli:RuntimeAgent', 'override_timeout_sec': 345, 'kwargs': kwargs}
            arms[role] = await job(root, 'rsi-' + role, [root / 'tasks' / case for case in CASES], [config], width=1)
        require(not any(isolated_residue().values()), 'Dedicated Docker engine leaked resources')
        validate_materials(root)
        if fixture:
            require(all(row['status'] == 'AGENT_FAIL' and row['score'] == 0
                        for report in arms.values() for row in report['rows']), 'Fixture should run the official Null verifier')
            require(len(meter.slots) == len(CASES) * 2, 'Fixture did not exercise all four Runtime invocations')
    finally:
        METERS.pop(str(ledger), None)
        if not fixture:
            meter.save()
            await meter.client.aclose()
        atomic_json(root / 'rsi-paired.json', {'fixture': fixture, 'arms': arms, 'wallet': [] if fixture else meter.wallet.snapshot(),
                                              'model_api_requests': len(meter.journal), 'engine_after': isolated_residue()})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', required=True, type=Path)
    parser.add_argument('--payload', default=Path('/opt/rsi-runtime'), type=Path)
    parser.add_argument('--wallet', default=Path('/rsi-budget/spend.sqlite'), type=Path)
    parser.add_argument('--credential', type=Path)
    parser.add_argument('--fixture', action='store_true')
    a = parser.parse_args()
    if a.fixture == (a.credential is not None):
        parser.error('Fixture cannot mount credentials; paired live requires them')
    asyncio.run(run(a.root, a.payload, a.wallet, a.credential, a.fixture))
