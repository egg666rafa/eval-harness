"""All roles use the same durable pre-dispatch budget in the actual SSE meter."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json

import httpx
import pytest

from eval_harness.evidence import atomic_json
from eval_harness.reference_agent import BudgetStop, Meter, PROFILES, ProviderError, ROUTE
from eval_harness.spend_wallet import CAP, SpendDenied, SpendWallet


USAGE = dict(prompt_tokens=2000, prompt_cache_miss_tokens=1800, prompt_cache_hit_tokens=200, completion_tokens=200)
RESPONSE = ['data: ' + json.dumps({'model': ROUTE['model'], 'choices': [{'delta': {'content': 'ok'}, 'finish_reason': 'stop'}]}),
            'data: ' + json.dumps({'usage': USAGE}), 'data: [DONE]']


class Replay(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield ('\n'.join(RESPONSE) + '\n').encode('utf-8')


async def ready(tmp, wallet, mock):
    credential = tmp / 'offline.json'
    atomic_json(credential, {'base_url': ROUTE['base_url'], 'model': ROUTE['model'], 'api_key': 'offline-fixture'})
    meter = Meter(tmp / 'usage.json', credential, wallet=wallet)
    await meter.client.aclose()
    meter.client = httpx.AsyncClient(transport=httpx.MockTransport(mock))
    return meter


def test_each_sse_role_reserves_in_shared_db_before_http_dispatch(tmp_path):
    store = tmp_path / 'wallet.sqlite'
    wallet = SpendWallet(store)
    ordered = ['proposal', 'baseline', 'candidate']
    seen = []

    def server(request):
        row = SpendWallet(store).snapshot()[-1]  # a separately opened connection
        assert row['actual'] is None
        assert row['role'] == ordered[len(seen)]
        assert row['max_output'] == json.loads(request.content)['max_tokens'] == 16384
        seen.append(row['id'])
        return httpx.Response(200, headers={'content-type': 'text/event-stream'}, stream=Replay())

    async def go():
        meter = await ready(tmp_path, wallet, server)
        try:
            for role in ordered:
                await meter.call([{'role': 'user', 'content': 'offline'}], role, profile=PROFILES['standard'], role=role)
        finally:
            await meter.client.aclose()

    asyncio.run(go())
    final = wallet.snapshot()
    assert seen == [r['id'] for r in final]
    assert all(row['actual'] == 781200 and not row['breach'] for row in final)


def test_unresolved_hold_blocks_next_role_without_http_send(tmp_path):
    wallet = SpendWallet(tmp_path / 'wallet.sqlite')
    sends = []

    def server(request):
        sends.append(request)
        raise httpx.ReadTimeout('mock timeout')

    async def go():
        meter = await ready(tmp_path, wallet, server)
        try:
            with pytest.raises(ProviderError, match='ReadTimeout'):
                await meter.call([], 'one', profile=PROFILES['standard'], role='proposal')
            with pytest.raises(BudgetStop, match='nightly_spend_limit'):
                await meter.call([], 'two', profile=PROFILES['standard'], role='baseline')
        finally:
            await meter.client.aclose()

    asyncio.run(go())
    assert len(sends) == 1
    row, = wallet.snapshot()
    assert row['actual'] is None and CAP / 2 < row['held'] < CAP


def test_wallet_competing_roles_cannot_overbook(tmp_path):
    wallet = SpendWallet(tmp_path / 'wallet.sqlite')

    def reserve(role):
        try:
            return wallet.reserve(role, 16384)
        except SpendDenied:
            return None

    with ThreadPoolExecutor() as pool:
        results = list(pool.map(reserve, ['proposal', 'candidate', 'baseline']))
    assert sum(value is not None for value in results) == 1
    assert len(wallet.snapshot()) == 1


def test_vendor_contract_breach_freezes_wallet(tmp_path):
    wallet = SpendWallet(tmp_path / 'wallet.sqlite')
    send = wallet.reserve('proposal', 16384)
    with pytest.raises(SpendDenied, match='provider_exceeded_request_cost_contract'):
        wallet.settle(send, {**USAGE, 'completion_tokens': 16385})
    with pytest.raises(SpendDenied, match='nightly_spend_limit'):
        wallet.reserve('candidate', 16384)
    assert wallet.snapshot()[0]['breach']
