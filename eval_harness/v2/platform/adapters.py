"""Neutral target harness boundary for pre-normalized development traces.

Replay is offline: it neither executes a target nor earns a qualification.
``sanitized: true`` is an upstream assertion; schema checks are not redaction.
The shared trace parser enforces the evidence vocabulary; triage owns its meaning.

Future process adapters (design only): a Codex CLI adapter would invoke a trusted,
configured executable as a child and normalize its output at the boundary. An
AgentHarnessRuntime adapter would exchange bounded JSON/JSONL with a separate
Runtime CLI process, never import Runtime source, and treat any ATIF export as
an artifact reference, not as the invocation protocol. Both would enforce the
request timeout and I/O limits, keep stderr out of the returned trace, and reap
children on timeout. Neither adapter is implemented or registered here.
"""

from dataclasses import dataclass
import math
import re
from typing import Protocol

from .trace import ID, MAX_TRACE_BYTES, parse_trace

MAX_REFERENCES = 32
_MAX_PATH_CHARS = 1024
_ID_FIELDS = ('run_id', 'harness_id', 'case_id', 'source_family')


def _text(value, limit):
    return isinstance(value, str) and 0 < len(value) <= limit and bool(value.strip())


def _byte_count(value):
    return type(value) is int and value >= 0


@dataclass(frozen=True, slots=True, kw_only=True)
class ArtifactRef:
    """Opaque file metadata. This module does not resolve, read or verify it."""

    path: str
    size_bytes: int
    sha256: str | None = None

    def __post_init__(self):
        if not _text(self.path, _MAX_PATH_CHARS) or not _byte_count(self.size_bytes):
            raise ValueError('artifact ref requires a bounded path and nonnegative size_bytes')
        if self.sha256 is not None and (
            not isinstance(self.sha256, str) or not re.fullmatch(r'[0-9a-f]{64}', self.sha256)
        ):
            raise ValueError('artifact ref sha256 must be lowercase hex')


def _check_refs(refs):
    if not isinstance(refs, tuple) or len(refs) > MAX_REFERENCES or not all(
        isinstance(ref, ArtifactRef) for ref in refs
    ):
        raise ValueError(f'expected a tuple of at most {MAX_REFERENCES} artifact refs')


@dataclass(frozen=True, slots=True, kw_only=True)
class TargetRequest:
    """One explicit case; no implicit inputs, execution timeout or byte budgets.

    Input bytes are the sum of the reference metadata sizes. A future executing
    adapter must enforce the actual I/O bounds before consuming any input files.
    """

    run_id: str
    harness_id: str
    case_id: str
    source_family: str
    inputs: tuple[ArtifactRef, ...]
    timeout_seconds: float
    max_input_bytes: int
    max_trace_bytes: int

    def __post_init__(self):
        for field in _ID_FIELDS:
            value = getattr(self, field)
            if not isinstance(value, str) or not ID.fullmatch(value):
                raise ValueError(f'{field} must match the trace ID pattern: {ID.pattern}')
        if type(self.timeout_seconds) not in (int, float) or not 0 < self.timeout_seconds < math.inf:
            raise ValueError('timeout_seconds must be positive and finite')
        _check_refs(self.inputs)
        if not _byte_count(self.max_input_bytes) or sum(ref.size_bytes for ref in self.inputs) > self.max_input_bytes:
            raise ValueError('inputs exceed max_input_bytes or max_input_bytes is invalid')
        if type(self.max_trace_bytes) is not int or not 1 <= self.max_trace_bytes <= MAX_TRACE_BYTES:
            raise ValueError(f'max_trace_bytes must be an integer from 1 to {MAX_TRACE_BYTES}')


@dataclass(frozen=True, slots=True, kw_only=True)
class TargetOutput:
    """Normalized trace bytes within the request limit, plus optional refs."""

    trace_jsonl: bytes
    artifacts: tuple[ArtifactRef, ...] = ()

    def __post_init__(self):
        if not isinstance(self.trace_jsonl, bytes):
            raise ValueError('trace_jsonl must be bytes')
        _check_refs(self.artifacts)


class TargetHarnessAdapter(Protocol):
    """Implementations must honor the request's bounds and return a complete trace."""

    def run(self, request: TargetRequest, /) -> TargetOutput: ...


def validate_target_output(request: TargetRequest, output: TargetOutput) -> None:
    """Apply the shared trace contract and bind its identity to this request."""
    if len(output.trace_jsonl) > request.max_trace_bytes:
        raise ValueError('trace exceeds max_trace_bytes')
    trace = parse_trace(output.trace_jsonl)
    for field in _ID_FIELDS:
        if getattr(trace, field) != getattr(request, field):
            raise ValueError(f'trace metadata {field} does not match the request')


@dataclass(frozen=True, slots=True, kw_only=True)
class ReplayAdapter:
    """Return the supplied bytes unchanged. No target, filesystem or model I/O."""

    trace_jsonl: bytes
    artifacts: tuple[ArtifactRef, ...] = ()

    def run(self, request: TargetRequest, /) -> TargetOutput:
        output = TargetOutput(trace_jsonl=self.trace_jsonl, artifacts=self.artifacts)
        validate_target_output(request, output)
        return output
