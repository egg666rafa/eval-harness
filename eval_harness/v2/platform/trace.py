"""Validate the sanitized, target-neutral JSONL boundary; never execute trace text."""
from dataclasses import dataclass
from hashlib import sha256
import json
import re

TRACE_SCHEMA = 'evalharness-trace-v1'
DEV = 'dev_expansion'
MAX_TRACE_BYTES = 64 * 1024
MAX_EVENTS = 64
MAX_DETAIL = 600
ID = re.compile(r'[a-z0-9][a-z0-9_-]{0,95}')
RESULTS = frozenset({'PASS', 'AGENT_FAIL', 'NETWORK_TIMEOUT', 'PROVIDER_ERROR',
                     'ENV_OR_GRADER_ERROR', 'BUDGET_STOPPED'})
# Host/adapter-normalized signals, not words inferred from agent-authored free text.
NETWORK_CODES = frozenset({'network_timeout', 'network_retry'})
SIGNALS = {
    'wrong_order': ('ordering', 'sorted_output'),
    'bad_tool_arguments': ('tool_arguments', 'schema_rejection_without_dispatch'),
    'missing_artifact': ('missing_artifact', 'required_artifact_exists'),
    'invalid_output_format': ('output_format', 'output_schema_valid'),
    'state_recovery_error': ('recovery', 'no_duplicate_effect'),
}
EVIDENCE_CODES = NETWORK_CODES | SIGNALS.keys() | {'observed_context'}


def stable_bytes(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False,
                      separators=(',', ':')).encode('ascii')


def fingerprint(value):
    return sha256(stable_bytes(value)).hexdigest()


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f'Duplicate JSON property: {key}')
        value[key] = item
    return value


def _illegal_number(value):
    raise ValueError(f'Non-finite JSON number: {value}')


def read_json(raw):
    return json.loads(raw.decode('utf-8'), object_pairs_hook=_unique, parse_constant=_illegal_number)


@dataclass(frozen=True)
class Event:
    seq: int
    kind: str
    code: str
    detail: str


@dataclass(frozen=True)
class Trace:
    run_id: str
    harness_id: str
    case_id: str
    source_family: str
    events: tuple[Event, ...]

    @property
    def status(self):
        return self.events[-1].code

    @property
    def incident_id(self):
        # Ignore run/target identity, incidental context and timeout/retry noise.
        # This is exact normalized symptom dedup, not semantic clustering.
        return fingerprint({'case_id': self.case_id, 'source_family': self.source_family, 'status': self.status,
                            'signals': sorted({(event.code, ' '.join(event.detail.split()))
                                               for event in self.events if event.kind == 'evidence'
                                               and event.code in SIGNALS})})


def parse_trace(raw):
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_TRACE_BYTES:
        raise ValueError('Trace must be nonempty JSONL bytes within the byte limit')
    lines = raw.split(b'\n')
    if not lines[-1].strip():
        lines.pop()
    if not 2 <= len(lines) <= MAX_EVENTS + 1:
        raise ValueError('Trace needs one header and at least one event, within event limit')
    meta = read_json(lines[0])
    ids = ('run_id', 'harness_id', 'case_id', 'source_family')
    if (not isinstance(meta, dict) or meta.keys() != {*ids, 'schema', 'split', 'sanitized'}
            or meta['schema'] != TRACE_SCHEMA or meta['split'] != DEV or meta['sanitized'] is not True
            or not all(isinstance(meta[name], str) and ID.fullmatch(meta[name]) for name in ids)):
        raise ValueError('Expected explicitly sanitized dev_expansion trace header')
    events = []
    for seq, line in enumerate(lines[1:], 1):
        row = read_json(line)
        kind = 'terminal' if seq == len(lines) - 1 else 'evidence'
        if (not isinstance(row, dict) or row.keys() != {'seq', 'kind', 'code', 'detail'} or row['kind'] != kind
                or type(row['seq']) is not int or row['seq'] != seq or not isinstance(row['code'], str)
                or row['code'] not in (RESULTS if kind == 'terminal' else EVIDENCE_CODES)
                or not isinstance(row['detail'], str) or len(row['detail']) > MAX_DETAIL
                or any(not char.isprintable() for char in row['detail'])):
            raise ValueError(f'Invalid trace event at seq {seq}')
        events.append(Event(**row))
    return Trace(*(meta[name] for name in ids), tuple(events))
