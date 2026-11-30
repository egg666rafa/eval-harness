"""Measure local ranked Chunk retrieval against a golden JSONL, without a model."""
from collections.abc import Mapping, Sequence
import hashlib
import json
import math
from pathlib import Path, PureWindowsPath
from statistics import mean
from time import perf_counter_ns

from ._io import write_new

_CUTOFF = 5
_FIELDS = ('chunk_id', 'file_path', 'heading_path', 'line_range', 'score', 'snippet')


def _nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def _relative(value):
    if not _nonempty(value) or '\0' in value or PureWindowsPath(value).drive:
        raise ValueError('file_path must be a vault-relative path')
    path = value.replace('\\', '/')
    if any(part in ('', '.', '..') for part in path.split('/')):
        raise ValueError('file_path must be a vault-relative path without dot segments')
    return path


def _heading(value):
    if not _nonempty(value):
        raise ValueError('heading_path must be a nonempty breadcrumb')
    return value


def _golden_row(raw):
    if not isinstance(raw, dict) or not _nonempty(raw.get('query')):
        raise ValueError('query must be nonempty')
    fields = set(raw) & {'expected_files', 'expected_headings'}
    if len(fields) != 1:
        raise ValueError('use exactly one of expected_files or expected_headings')
    mode = fields.pop()
    values = raw[mode]
    if not isinstance(values, list) or not values:
        raise ValueError(f'{mode} must be a nonempty array')
    if mode == 'expected_files':
        targets = [(_relative(path), None) for path in values]
    else:
        if not all(isinstance(target, dict) and set(target) == {'file_path', 'heading_path'} for target in values):
            raise ValueError('expected_headings entries require file_path and heading_path')
        targets = [(_relative(target['file_path']), _heading(target['heading_path'])) for target in values]
    if len(set(targets)) != len(targets):
        raise ValueError(f'{mode} contains duplicate targets')
    return raw['query'], mode, targets


def _read_golden(path):
    raw = Path(path).read_bytes()
    rows = []
    for line, text in enumerate(raw.decode('utf-8').split('\n'), 1):
        if not text.strip():
            continue
        try:
            rows.append((line, *_golden_row(json.loads(text))))
        except ValueError as exc:
            raise ValueError(f'{path}:{line}: {exc}') from exc
    if not rows:
        raise ValueError(f'{path}: golden dataset is empty')
    return rows, hashlib.sha256(raw).hexdigest()


def _chunk(raw):
    if isinstance(raw, Mapping):
        if set(raw) != set(_FIELDS):
            raise ValueError('Chunk must have exactly the six contract fields')
        values = (raw[key] for key in _FIELDS)
    else:
        values = (getattr(raw, key, None) for key in _FIELDS)
    chunk_id, file_path, heading_path, line_range, score, snippet = values
    if not _nonempty(chunk_id) or not isinstance(snippet, str):
        raise ValueError('Chunk requires chunk_id and snippet strings')
    if (not isinstance(line_range, (list, tuple)) or len(line_range) != 2
            or not all(type(line) is int for line in line_range) or not 1 <= line_range[0] <= line_range[1]):
        raise ValueError('Chunk line_range must be a 1-based inclusive pair')
    if type(score) not in (int, float) or not -math.inf < score < math.inf:
        raise ValueError('Chunk score must be finite')
    return chunk_id, _relative(file_path), _heading(heading_path)


def evaluate(golden_path, search):
    """Call local search once per query. Returned order, not the score value, determines rank."""
    golden, digest = _read_golden(golden_path)
    queries = []
    for line, query, mode, targets in golden:
        start = perf_counter_ns()
        ranked = search(query, limit=_CUTOFF)
        latency_ms = (perf_counter_ns() - start) / 1_000_000
        if not isinstance(ranked, Sequence) or isinstance(ranked, (str, bytes, bytearray)):
            raise ValueError(f'{golden_path}:{line}: search must return an ordered Chunk sequence')
        expected = set(targets)
        found = {}
        for rank, raw in enumerate(ranked[:_CUTOFF], 1):
            try:
                _, path, heading = _chunk(raw)
            except ValueError as exc:
                raise ValueError(f'{golden_path}:{line}: invalid Chunk at rank {rank}: {exc}') from exc
            key = path, heading if mode == 'expected_headings' else None
            if key in expected:
                found.setdefault(key, rank)
        hits_at_1 = sum(rank == 1 for rank in found.values())
        first_rank = min(found.values(), default=None)
        queries.append({'line': line, 'query': query, 'target_type': mode,
                        'targets': [{'file_path': path, **({'heading_path': heading} if heading is not None else {}),
                                     'first_rank': found.get((path, heading))} for path, heading in targets],
                        'retrieved_at_5': min(len(ranked), _CUTOFF), 'first_hit_rank': first_rank,
                        'recall_at_1': hits_at_1 / len(targets), 'recall_at_5': len(found) / len(targets),
                        'reciprocal_rank_at_5': 0 if first_rank is None else 1 / first_rank,
                        'search_ms': latency_ms})
    return {'schema_version': 'evalharness-recall-v1', 'golden_sha256': digest, 'query_count': len(queries),
            'mrr_cutoff': _CUTOFF, 'recall_at_1': mean(row['recall_at_1'] for row in queries),
            'recall_at_5': mean(row['recall_at_5'] for row in queries),
            'mrr_at_5': mean(row['reciprocal_rank_at_5'] for row in queries),
            'mean_search_ms': mean(row['search_ms'] for row in queries), 'queries': queries}


def write_recall_report(golden_path, search, out_dir):
    report = evaluate(golden_path, search)
    lines = ['# EvalHarness · Offline retrieval', '', f"- Golden queries: {report['query_count']}",
             f"- Golden SHA-256: `{report['golden_sha256']}`",
             f"- Recall@1: {report['recall_at_1']:.2%}", f"- Recall@5: {report['recall_at_5']:.2%}",
             f"- MRR@5: {report['mrr_at_5']:.4f} (no hit in the top 5 contributes 0)",
             f"- Mean search time: {report['mean_search_ms']:.3f} ms (search call only)",
             '', 'Per-query details: `recall.json`.', '']
    write_new(out_dir, json_name='recall.json', data=report, markdown='\n'.join(lines))
    return report
