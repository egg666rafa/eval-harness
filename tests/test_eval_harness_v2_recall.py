from dataclasses import asdict, dataclass
import hashlib
import json
import socket

import pytest

from eval_harness.v2 import recall


@dataclass
class Chunk:
    chunk_id: str
    file_path: str
    heading_path: str
    line_range: tuple[int, int] = (1, 3)
    score: float = 0.01
    snippet: str = 'not exported'


def golden(tmp_path, *rows):
    path = tmp_path / 'golden.jsonl'
    path.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows), encoding='utf-8')
    return path


def test_offline_recall_and_reports_on_synthetic_goldens(tmp_path, monkeypatch):
    def no_socket(*args, **kwargs):
        pytest.fail('Offline recall must not open a socket')

    monkeypatch.setattr(socket, 'socket', no_socket)
    rollback = 'deploy > 回滚 > 前置检查'
    expected = golden(tmp_path,
        {'query': '发布回滚', 'expected_files': ['ops\\deploy.md', 'ops/rollback.md']},
        {'query': '回滚前检查', 'expected_headings': [{'file_path': 'ops/deploy.md', 'heading_path': rollback}]},
        {'query': '无结果', 'expected_files': ['a.md']},
        {'query': '第五名以外', 'expected_files': ['a.md']})
    distractors = [Chunk(str(i), 'other.md', 'other') for i in range(5)]
    rankings = {
        '发布回滚': [Chunk('first', 'ops/deploy.md', 'deploy'), Chunk('second', 'ops/deploy.md', rollback),
                  *distractors[:2], Chunk('fifth', 'ops/rollback.md', 'rollback', score=100)],
        '回滚前检查': [Chunk('same-stem', 'archive/deploy.md', rollback, score=1000),
                    {**asdict(Chunk('picked', 'ops/deploy.md', rollback)), 'line_range': [3, 5]}],
        '无结果': [],
        '第五名以外': [*distractors, Chunk('sixth', 'a.md', 'a')],
    }
    calls = []

    def search(query, *, limit):
        calls.append((query, limit))
        return rankings[query]

    ticks = iter([0, 2_000_000, 10_000_000, 16_000_000, 20_000_000, 24_000_000, 30_000_000, 38_000_000])
    monkeypatch.setattr(recall, 'perf_counter_ns', lambda: next(ticks))
    output = tmp_path / 'recall'
    report = recall.write_recall_report(expected, search, output)
    assert calls == [(query, 5) for query in rankings]
    assert report['recall_at_1'] == .125 and report['recall_at_5'] == .5
    assert report['mrr_at_5'] == .375 and report['mrr_cutoff'] == 5
    assert report['mean_search_ms'] == 5 and report['query_count'] == 4
    assert report['golden_sha256'] == hashlib.sha256(expected.read_bytes()).hexdigest()
    first, second, third, fourth = report['queries']
    assert [t['first_rank'] for t in first['targets']] == [1, 5]
    assert second['first_hit_rank'] == 2
    assert third['retrieved_at_5'] == 0 and third['first_hit_rank'] is None
    assert fourth['retrieved_at_5'] == 5 and fourth['first_hit_rank'] is None
    raw = (output / 'recall.json').read_text(encoding='utf-8')
    md = (output / 'recall.md').read_text(encoding='utf-8')
    assert json.loads(raw) == report and 'not exported' not in raw
    assert all(text in md for text in ('Recall@1: 12.50%', 'Recall@5: 50.00%', 'MRR@5: 0.3750', '5.000 ms'))


@pytest.mark.parametrize(('row', 'error'), [
    ({'query': 'q'}, 'exactly one'),
    ({'query': 'q', 'expected_files': ['a.md'], 'expected_headings': []}, 'exactly one'),
    ({'query': '', 'expected_files': ['a.md']}, 'query must be nonempty'),
    ({'query': 'q', 'expected_files': []}, 'nonempty array'),
    ({'query': 'q', 'expected_files': ['a/b.md', 'a\\b.md']}, 'duplicate targets'),
    ({'query': 'q', 'expected_files': ['../b.md']}, 'vault-relative path'),
    ({'query': 'q', 'expected_files': ['D:/b.md']}, 'vault-relative path'),
    ({'query': 'q', 'expected_headings': ['b > section']}, 'require file_path and heading_path'),
])
def test_malformed_goldens_fail_before_search(tmp_path, row, error):
    path = golden(tmp_path, {'query': 'valid row', 'expected_files': ['a.md']}, row)
    with pytest.raises(ValueError, match=rf'golden\.jsonl:2:.*{error}'):
        recall.evaluate(path, lambda *args, **kwargs: pytest.fail('Validate the whole golden set first'))


@pytest.mark.parametrize(('raw', 'error'), [
    ([], 'golden dataset is empty'), (['{broken'], r'golden\.jsonl:1:'),
])
def test_empty_and_unparseable_golden_files(tmp_path, raw, error):
    path = tmp_path / 'golden.jsonl'
    path.write_text('\n'.join(raw), encoding='utf-8')
    with pytest.raises(ValueError, match=error):
        recall.evaluate(path, None)


@pytest.mark.parametrize(('chunk', 'error'), [
    ({'chunk_id': 'only'}, 'six contract fields'), (Chunk('x', 'a.md', 'a', (0, 1)), 'line_range'),
    (Chunk('x', 'a.md', 'a', score=float('nan')), 'score must be finite'),
])
def test_invalid_chunks_are_not_counted_as_misses(tmp_path, chunk, error):
    path = golden(tmp_path, {'query': 'q', 'expected_files': ['a.md']})
    out = tmp_path / 'no-report'
    with pytest.raises(ValueError, match=f'invalid Chunk at rank 1: .*{error}'):
        recall.write_recall_report(path, lambda *args, **kwargs: [chunk], out)
    assert not out.exists()


def test_search_errors_propagate_without_a_successful_report(tmp_path):
    path = golden(tmp_path, {'query': 'q', 'expected_files': ['a.md']})
    out = tmp_path / 'no-report'

    def broken(*args, **kwargs):
        raise RuntimeError('local search error')

    with pytest.raises(RuntimeError, match='local search error'):
        recall.write_recall_report(path, broken, out)
    assert not out.exists()
