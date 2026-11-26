"""Frozen official Chat Completions/SSE gateway and a Harbor reference adapter."""
import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import shlex
import time
from types import MappingProxyType

import httpx
from harbor.agents.base import BaseAgent

from .evidence import atomic_json, read
from .spend_wallet import SpendDenied

ROUTE = {'base_url': 'https://api.deepseek.com', 'model': 'deepseek-flash', 'endpoint': '/chat/completions', 'thinking': {'type': 'enabled'}, 'reasoning_effort': 'low', 'transport': 'SSE'}
LIMITS = {'task_seconds': 330, 'read_idle_seconds': 60, 'tool_seconds': 25,
          'tool_calls_per_task': 40, 'tool_output_bytes': 6144, 'prompt_bytes': 180000,
          'usd_peak_ceiling': 2.0, 'sse_wire_bytes': 16 * 1024 * 1024,
          'sse_line_bytes': 512 * 1024, 'sse_content_bytes': 1024 * 1024}


@dataclass(frozen=True)
class TaskProfile:
    request_total_seconds: int
    calls_per_stage: int
    stages: int
    output_tokens: int


PROFILE_VERSION = 'task-tiered-v1'
PROFILES = MappingProxyType({
    'standard': TaskProfile(request_total_seconds=180, calls_per_stage=24, stages=1, output_tokens=16384),
    'incremental': TaskProfile(request_total_seconds=180, calls_per_stage=20, stages=2, output_tokens=16384),
})
LOOP_THRESHOLD = 3
LOOP_REASON = 'repeated_identical_tool_error'
SHELL_EXIT = re.compile(r'\n\[EVAL_EXIT:([0-9]+)\]\Z')

PRICE = {'cache_hit': 0.006, 'cache_miss': 0.30, 'output': 1.20}
TOOL = {'type': 'function', 'function': {'name': 'terminal', 'description': 'Run Bash in this task container. No external network.',
        'parameters': {'type': 'object', 'properties': {'command': {'type': 'string'}}, 'required': ['command'],
                       'additionalProperties': False}}}


class ProviderError(Exception):
    pass


class BudgetStop(Exception):
    pass


class RepeatedToolError(Exception):
    pass


def error_signature(command, output):
    """Only compare proven shell failures with complete outputs, not Docker errors."""
    if command is None or output['truncated'] or output['transport_exit'] != 0:
        return None
    match = SHELL_EXIT.search(output['output'])
    if match and int(match[1]) != 0:
        return command, output['output']
    return None


def pricing(usage):
    try:
        p, c, h, m = (usage[key] for key in ('prompt_tokens', 'completion_tokens',
                                             'prompt_cache_hit_tokens', 'prompt_cache_miss_tokens'))
        if any(type(n) is not int or n < 0 for n in (p, c, h, m)) or h + m != p:
            return None
    except (KeyError, TypeError):
        return None
    return (h * PRICE['cache_hit'] + m * PRICE['cache_miss'] + c * PRICE['output']) / 1e6


async def bounded_sse_lines(chunks):
    """Frame raw bytes without first buffering an unbounded line in HTTPX."""
    line = bytearray()
    wire_bytes = 0
    async for chunk in chunks:
        wire_bytes += len(chunk)
        if wire_bytes > LIMITS['sse_wire_bytes']:
            raise ProviderError('response_size_limit')
        start = 0
        while start < len(chunk):
            end = chunk.find(b'\n', start)
            stop = len(chunk) if end == -1 else end
            if len(line) + stop - start > LIMITS['sse_line_bytes']:
                raise ProviderError('response_line_limit')
            line.extend(chunk[start:stop])
            if end == -1:
                break
            text = line.decode('utf-8').removesuffix('\r')
            line.clear()
            yield text
            start = stop + 1
    if line:
        yield line.decode('utf-8').removesuffix('\r')


async def parse_sse(lines):
    tool = {}
    fragments, reasoning = [], []
    usage = finish = model = None
    done = saw_reasoning = False
    content_bytes = 0

    def retain(target, value):
        nonlocal content_bytes
        if not value:
            return
        if not isinstance(value, str):
            raise ProviderError('invalid_sse_delta')
        content_bytes += len(value.encode('utf-8'))
        if content_bytes > LIMITS['sse_content_bytes']:
            raise ProviderError('response_content_limit')
        target.append(value)

    async for line in lines:
        if not line.startswith('data:'):
            continue
        payload = line[5:].strip()
        if payload == '[DONE]':
            done = True
            break
        event = json.loads(payload)
        if 'error' in event:
            raise ProviderError('sse_error_event')
        model = event.get('model') or model
        usage = event.get('usage') or usage
        for choice in event.get('choices', []):
            delta = choice.get('delta') or {}
            finish = choice.get('finish_reason') or finish
            retain(fragments, delta.get('content'))
            saw_reasoning |= 'reasoning_content' in delta and isinstance(delta['reasoning_content'], str)
            retain(reasoning, delta.get('reasoning_content'))
            for call in delta.get('tool_calls') or []:
                idx = call['index']
                if type(idx) is not int or not 0 <= idx < LIMITS['tool_calls_per_task']:
                    raise ProviderError('invalid_tool_call_index')
                target = tool.setdefault(idx, {'id': [], 'name': [], 'arguments': []})
                retain(target['id'], call.get('id'))
                function = call.get('function') or {}
                retain(target['name'], function.get('name'))
                retain(target['arguments'], function.get('arguments'))
    if not done or finish not in ('tool_calls', 'stop', 'length') or not model:
        raise ProviderError('incomplete_sse')
    if finish == 'tool_calls' and (not tool or any(not t['id'] for t in tool.values())):
        raise ProviderError('incomplete_tool_calls')
    thought = ''.join(reasoning)
    message = {'role': 'assistant', 'content': ''.join(fragments)}
    if saw_reasoning:
        message['reasoning_content'] = thought
    if tool:
        message['tool_calls'] = [{'id': ''.join(t['id']), 'type': 'function',
                                  'function': {key: ''.join(t[key]) for key in ('name', 'arguments')}}
                                 for _, t in sorted(tool.items())]
    return message, thought, usage, finish, model


class Meter:
    def __init__(self, path, credential, *, wallet=None):
        self.path = Path(path)
        self.wallet = wallet
        cfg = read(credential)
        if any(cfg[key].rstrip('/') != ROUTE[key] for key in ('base_url', 'model')) or not cfg.get('api_key'):
            raise ValueError('Official route credential mismatch')
        self.client = httpx.AsyncClient(headers={'Authorization': 'Bearer ' + cfg['api_key'], 'Accept-Encoding': 'identity'}, timeout=LIMITS['read_idle_seconds'],
                                        follow_redirects=False, trust_env=False)
        self.journal = []
        self.model_reported = None

    def save(self):
        atomic_json(self.path, self.journal)

    async def call(self, messages, slot, *, profile, role=None, tools=None):
        data = {'model': ROUTE['model'], 'messages': messages, 'stream': True,
                'stream_options': {'include_usage': True}, 'thinking': ROUTE['thinking'],
                'reasoning_effort': ROUTE['reasoning_effort'], 'max_tokens': profile.output_tokens}
        if tools is None:
            tools = [TOOL]
        if tools:
            data['tools'] = tools
        size = len(json.dumps(data, ensure_ascii=False).encode())
        reserve = (size * PRICE['cache_miss'] + profile.output_tokens * PRICE['output']) / 1e6
        if size > LIMITS['prompt_bytes'] or sum(r['held_peak_usd'] for r in self.journal) + reserve > LIMITS['usd_peak_ceiling']:
            raise BudgetStop('prompt_or_batch_cost')
        r = {'slot': slot, 'utc': datetime.now(timezone.utc).isoformat(), 'state': 'IN_FLIGHT',
             'request_bytes': size, 'held_peak_usd': reserve, 'usage': None, 'model_reported': None}
        if self.wallet is not None:
            try:
                r['wallet_request_id'] = self.wallet.reserve(role, profile.output_tokens)
                r['wallet_role'] = role
            except SpendDenied as exc:
                raise BudgetStop(str(exc)) from None
        elif role is not None:
            raise BudgetStop('rsi_role_requires_shared_wallet')
        self.journal.append(r)
        self.save()
        start = time.monotonic()
        try:
            async with asyncio.timeout(profile.request_total_seconds):
                async with self.client.stream('POST', ROUTE['base_url'] + ROUTE['endpoint'], json=data) as resp:
                    r['http_status'] = resp.status_code
                    if resp.status_code != 200:
                        raise ProviderError(f'http_{resp.status_code}')
                    if 'text/event-stream' not in resp.headers.get('content-type', ''):
                        raise ProviderError('not_sse')
                    if resp.headers.get('content-encoding', 'identity').lower() != 'identity':
                        raise ProviderError('unexpected_sse_content_encoding')
                    parsed = await parse_sse(bounded_sse_lines(resp.aiter_raw()))
            r['usage'], r['model_reported'] = parsed[2], parsed[4]
            if self.wallet is not None:
                if r['model_reported'] != ROUTE['model']:
                    raise ProviderError('wallet_route_mismatch')
                try:
                    settled = self.wallet.settle(r['wallet_request_id'], r['usage'])
                except SpendDenied as exc:
                    raise ProviderError(str(exc)) from None
                if settled is None:
                    raise ProviderError('wallet_usage_incomplete')
            if self.model_reported is None:
                self.model_reported = parsed[4]
            route_drift = parsed[4] != self.model_reported
            cost = pricing(r['usage'])
            if cost is not None:
                r['held_peak_usd'] = r['peak_usd'] = cost
                dt = datetime.fromisoformat(r['utc'])
                off_peak = dt.weekday() >= 5 or not (1 <= dt.hour < 4 or 6 <= dt.hour < 10)
                r['published_window_estimate_usd'] = cost / 2 if off_peak else cost
                r['price_window'] = 'off_peak' if off_peak else 'peak_assumed' 
            if route_drift:
                raise ProviderError('reported_model_or_thinking_drift')
            r['state'] = 'OK'
            return parsed
        except (httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError, ProviderError) as exc:
            r['state'] = 'PROVIDER_ERROR'
            r['reason'] = ('request_total_timeout' if isinstance(exc, TimeoutError) else
                           str(exc) if isinstance(exc, ProviderError) else type(exc).__name__)
            raise ProviderError(r['reason']) from None
        finally:
            r['elapsed_seconds'] = time.monotonic() - start
            self.save()


# Harbor adapter instances share one host-side gateway for each CLI process.
METERS = {}


class ReferenceAgent(BaseAgent):
    @staticmethod
    def name():
        return 'evalharness-reference'

    def version(self):
        return PROFILE_VERSION

    def __init__(self, *args, ledger, evidence, task_tiers, task_dir=None, **kwargs):
        kwargs.pop('skip_model_parsing', None)
        super().__init__(*args, skip_model_parsing=True, **kwargs)
        self.meter = METERS[ledger]
        self.evidence = Path(evidence)
        self.task_tiers = MappingProxyType(dict(task_tiers))
        self.task_dir = Path(task_dir) if task_dir else None

    async def setup(self, environment):
        from .grading import prepare_solver
        self.task_dir = environment.environment_dir.parent
        await prepare_solver(environment, self.task_dir, self.logs_dir)

    async def run(self, instruction, environment, context):
        slot = self.logs_dir.parent.name
        trace = self.evidence / f'{slot}.jsonl'
        tier = self.task_tiers[self.task_dir.name]
        profile = PROFILES[tier]
        limit = LIMITS['tool_output_bytes']
        def record(event, **data):
            with trace.open('a', encoding='utf-8') as f:
                f.write(json.dumps({'event': event, **data}, ensure_ascii=False) + '\n')

        tool_count = 0

        async def solve(prompt):
            nonlocal tool_count
            last_error, streak = None, 0
            messages = [{'role': 'system', 'content': 'Solve the user task using the terminal. Only the resulting deliverable is graded. Verify it locally and stop when done. No external services or scoring assets are available.'},
                        {'role': 'user', 'content': prompt}]
            record('start', messages=messages, tier=tier, contract_version=PROFILE_VERSION)
            for _ in range(profile.calls_per_stage):
                message, reasoning, usage, finish, model = await self.meter.call(messages, slot, profile=profile)
                record('model', message=message, reasoning=reasoning, usage=usage, finish=finish, model=model)
                if finish == 'length':
                    raise BudgetStop('completion_token_limit')
                if not message.get('tool_calls'):
                    return
                messages.append(message)
                for call in message['tool_calls']:
                    if tool_count >= LIMITS['tool_calls_per_task']:
                        raise BudgetStop('tool_step_limit')
                    tool_count += 1
                    try:
                        args = json.loads(call['function']['arguments'])
                        command = args['command']
                        if call['function']['name'] != 'terminal' or not isinstance(command, str) or len(command.encode()) > 48000 or '\0' in command:
                            raise ValueError()
                    except (KeyError, ValueError, TypeError):
                        command = None
                        output = {'error': 'invalid tool arguments'}
                    else:
                        cmd = (f'{{ timeout -k 2 {LIMITS["tool_seconds"]} bash -c {shlex.quote(command)} 2>&1; '
                               f'printf "\\n[EVAL_EXIT:%s]" "$?"; }} | head -c {limit + 1}')
                        result = await environment.exec(cmd, timeout_sec=LIMITS['tool_seconds'] + 6)
                        raw = (result.stdout or '').encode()
                        output = {'output': raw[:limit].decode(errors='replace'), 'truncated': len(raw) > limit,
                                  'transport_exit': result.return_code}
                    record('tool', call=call, result=output)
                    signature = error_signature(command, output)
                    streak = 0 if signature is None else streak + 1 if signature == last_error else 1
                    last_error = signature
                    if streak >= LOOP_THRESHOLD:
                        raise RepeatedToolError(LOOP_REASON)
                    messages.append({'role': 'tool', 'tool_call_id': call['id'], 'content': json.dumps(output, ensure_ascii=False)})
            raise BudgetStop('model_call_limit')

        async def capture(entry, cp):
            path = '/eval-submission/' + entry
            quoted = shlex.quote(path)
            result = await environment.exec(f'test ! -L /eval-submission && test -f {quoted} && test ! -L {quoted} && test "$(stat -c %s {quoted})" -le 262144', timeout_sec=8)
            if result.return_code:
                record('checkpoint_missing', checkpoint=cp)
                return False
            target = self.evidence.parent / 'snapshots' / slot / f'cp{cp}'
            target.mkdir(parents=True)
            await environment.download_file(path, target / entry)
            from .evidence import sha
            record('checkpoint_saved', checkpoint=cp, sha256=sha(target / entry))
            return True

        status = None
        try:
            async with asyncio.timeout(LIMITS['task_seconds']):
                if profile.stages == 2:
                    descriptor = read(self.evidence.parent / 'scb-index.json')[self.task_dir.name]
                    entry = descriptor['entry']
                    directive = f'\nSubmit one self-contained file at /eval-submission/{entry}; other files are not graded. Create the directory if needed.'
                    await solve(instruction + directive)
                    if await capture(entry, 1):
                        await solve(descriptor['cp2_instruction'] + directive + '\nBuild on your own checkpoint 1 file, preserving its existing behavior.')
                        await capture(entry, 2)
                else:
                    await solve(instruction)
        except RepeatedToolError as exc:
            stop = {'reason': str(exc), 'consecutive_failures': LOOP_THRESHOLD}
            atomic_json(self.logs_dir.parent / 'agent-stop.json', stop)
            record('agent_stop', **stop)
        except (BudgetStop, TimeoutError) as exc:
            status = {'invalid': 'BUDGET_STOPPED', 'reason': str(exc) or 'agent_wall_clock'}
        except ProviderError as exc:
            status = {'invalid': 'PROVIDER_ERROR', 'reason': str(exc)}
        finally:
            if status:
                context.metadata = status
                atomic_json(self.logs_dir.parent / 'invalid.json', status)
                record('stop', **status)




