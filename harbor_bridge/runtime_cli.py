"""Stdio model/tool broker for a separately launched benchmark Runtime CLI."""
import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import shlex
import time

from eval_harness.evidence import atomic_json
from eval_harness.reference_agent import (BudgetStop, LIMITS, LOOP_REASON, LOOP_THRESHOLD, PROFILES,
                              ProviderError, ReferenceAgent, SHELL_EXIT, error_signature)

MAX_FRAME = 4 * 1024 * 1024
TOOL_NAMES = {'run_command', 'update_plan', 'read_context'}


class BrokerError(RuntimeError):
    pass


async def run_worker(command, cwd, instruction, *, mode, model, terminal=None, trace=None):
    if mode not in ('proposal', 'terminal') or (terminal is None) != (mode == 'proposal'):
        raise BrokerError('invalid_worker_mode')
    env = {name: value for name, value in os.environ.items() if name.upper() in {
        'PATH', 'HOME', 'SYSTEMROOT', 'SYSTEMDRIVE', 'TEMP', 'TMP', 'TMPDIR'}}
    proc = await asyncio.create_subprocess_exec(*command, cwd=cwd, env=env, limit=MAX_FRAME,
                                                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.DEVNULL)
    evidence = Path(trace) if trace else None
    deadline = time.monotonic() + LIMITS['task_seconds']
    calls = tools = 0
    limit = 1 if mode == 'proposal' else PROFILES['standard'].calls_per_stage

    def record(direction, frame):
        if evidence:
            with evidence.open('a', encoding='utf-8') as fp:
                fp.write(json.dumps({'direction': direction, 'frame': frame}, ensure_ascii=False) + '\n')

    async def send(frame):
        data = json.dumps(frame, ensure_ascii=False).encode('utf-8') + b'\n'
        if len(data) > MAX_FRAME:
            raise BrokerError('oversized_broker_frame')
        record('to_worker', frame)
        proc.stdin.write(data)
        await proc.stdin.drain()

    try:
        async with asyncio.timeout_at(asyncio.get_running_loop().time() + LIMITS['task_seconds']):
            await send({'type': 'start', 'mode': mode, 'instruction': instruction})
            while True:
                try:
                    raw = await proc.stdout.readline()
                    if not raw or len(raw) > MAX_FRAME:
                        raise BrokerError('worker_eof_or_oversized_frame')
                    frame = json.loads(raw)
                    if not isinstance(frame, dict):
                        raise BrokerError('invalid_worker_frame')
                    record('from_worker', frame)
                    kind = frame['type']
                except (ValueError, KeyError) as exc:
                    raise BrokerError('invalid_worker_frame') from exc
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise BudgetStop('agent_wall_clock')
                if kind == 'model':
                    if calls >= limit:
                        raise BudgetStop('model_call_limit')
                    supplied = frame.get('tools')
                    if not isinstance(supplied, list) or len(supplied) > len(TOOL_NAMES):
                        raise BrokerError('invalid_tool_schema')
                    try:
                        names = {t['function']['name'] for t in supplied}
                    except (TypeError, KeyError) as exc:
                        raise BrokerError('invalid_tool_schema') from exc
                    if names - TOOL_NAMES or len(names) != len(supplied) or (supplied and mode == 'proposal'):
                        raise BrokerError('unexpected_tool_schema')
                    if frame.get('max_tokens') != PROFILES['standard'].output_tokens:
                        raise BrokerError('output_limit_drift')
                    calls += 1
                    message, _, usage, finish, returned_model = await model(frame['messages'], supplied, remaining)
                    await send({'type': 'model', 'message': message, 'finish': finish, 'usage': usage, 'model': returned_model})
                elif kind == 'tool':
                    if terminal is None:
                        raise BrokerError('proposal_tool_denied')
                    if tools >= LIMITS['tool_calls_per_task']:
                        raise BudgetStop('tool_call_limit')
                    text, timeout = frame.get('command'), frame.get('timeout')
                    if not isinstance(text, str) or not text or len(text.encode('utf-8')) > 32_768 or '\0' in text or type(timeout) not in (int, float) or not 0 < timeout <= 330:
                        raise BrokerError('invalid_command_port_request')
                    tools += 1
                    result = await terminal(text, min(timeout, remaining))
                    await send({'type': 'tool', 'result': result})
                elif kind == 'done':
                    proc.stdin.close()
                    if frame.get('model_calls') != calls or await proc.wait():
                        raise BrokerError('worker_exit_or_accounting_mismatch')
                    return frame
                else:
                    raise BrokerError('unexpected_worker_frame')
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            # Drain the pipe concurrently with wait, including a buffered frame.
            await proc.communicate()


class RuntimeAgent(ReferenceAgent):
    """Only the paired Terminal-Bench RSI lane; not an SCB adapter."""

    @staticmethod
    def name():
        return 'evalharness-runtime-cli'

    def __init__(self, *args, worker_command, worker_cwd, role, **kwargs):
        super().__init__(*args, **kwargs)
        if role not in ('baseline', 'candidate') or self.meter.wallet is None:
            raise ValueError('Runtime RSI requires the shared request gate')
        self.worker_command = tuple(worker_command)
        self.worker_cwd = Path(worker_cwd)
        self.role = role

    async def run(self, instruction, environment, context):
        slot = self.logs_dir.parent.name
        tier = self.task_tiers[self.task_dir.name]
        if tier != 'standard':
            raise BrokerError('Runtime RSI supports standard tasks only')
        self.evidence.mkdir(exist_ok=True, parents=True)
        invalid, last_error, streak = None, None, 0

        async def model(messages, tools, remaining):
            profile = replace(PROFILES['standard'], request_total_seconds=min(remaining, 180))
            return await self.meter.call(messages, slot, profile=profile, role=self.role, tools=tools)

        async def terminal(command, remaining):
            nonlocal last_error, streak
            seconds = min(remaining, LIMITS['tool_seconds'])
            if seconds <= 1:
                raise BudgetStop('agent_wall_clock')
            limit = LIMITS['tool_output_bytes']
            body = f'timeout -k 2s {max(1,int(seconds)-1)}s bash -c {shlex.quote(command)} 2>&1 | {{ head -c {limit + 1}; cat >/dev/null; }}; rc=${{PIPESTATUS[0]}}; printf "\\n[EVAL_EXIT:%s]" "$rc"'
            result = await environment.exec('bash -c ' + shlex.quote(body), timeout_sec=min(remaining, seconds + 6))
            raw = (result.stdout or '').encode('utf-8')
            text = raw.decode('utf-8', errors='replace')
            match = SHELL_EXIT.search(text)
            if result.return_code != 0 or not match:
                raise BrokerError('command_port_transport')
            output = text[:match.start()].encode('utf-8')
            truncated = len(output) > limit
            sig = error_signature(command, {'output': text, 'truncated': truncated,
                                            'transport_exit': result.return_code})
            streak = 0 if sig is None else streak + 1 if sig == last_error else 1
            last_error = sig
            if streak == LOOP_THRESHOLD:
                raise LoopStopped
            return {'output': output[:limit].decode('utf-8', errors='replace'), 'exit_code': int(match[1]),
                    'truncated': truncated, 'output_bytes': len(output), 'container_cleanup_confirmed': True}

        try:
            result = await run_worker(self.worker_command, self.worker_cwd, instruction, mode='terminal', model=model,
                                      terminal=terminal, trace=self.evidence / f'{slot}-runtime.jsonl')
            atomic_json(self.logs_dir.parent / 'runtime-summary.json', result)
            if result['state'] == 'LIMITED':
                raise BudgetStop(result['reason'])
            if result['state'] != 'COMPLETED':
                raise BrokerError('runtime_did_not_complete')
        except LoopStopped:
            atomic_json(self.logs_dir.parent / 'agent-stop.json', {'reason': LOOP_REASON, 'consecutive_failures': LOOP_THRESHOLD})
        except (BudgetStop, TimeoutError) as exc:
            invalid = {'invalid': 'BUDGET_STOPPED', 'reason': str(exc) or 'agent_wall_clock'}
        except ProviderError as exc:
            invalid = {'invalid': 'PROVIDER_ERROR', 'reason': str(exc)}
        except (BrokerError, OSError) as exc:
            invalid = {'invalid': 'ENV_OR_GRADER_ERROR', 'reason': str(exc) if isinstance(exc, BrokerError) else type(exc).__name__}
        if invalid:
            context.metadata = invalid
            atomic_json(self.logs_dir.parent / 'invalid.json', invalid)


class LoopStopped(Exception):
    pass
