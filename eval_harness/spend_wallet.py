"""A shared, persistent, fail-closed gate for the frozen DeepSeek route.

Amounts are integer nano-USD. Reserve at documented peak pricing over a
conservative context upper bound, not a guess from JSON size or cache hits.
Neither a transport timeout nor a malformed usage receipt releases its hold.
"""
from contextlib import contextmanager
from pathlib import Path
import sqlite3
import uuid

CAP = 500_000_000
ROLES = frozenset(('proposal', 'baseline', 'candidate'))
CONTEXT_LIMIT = 1_048_576  # Upper interpretation of the published 1M context limit.
OUTPUT_LIMIT = 16_384
PEAK = {'hit': 6, 'miss': 300, 'output': 1200}


class SpendDenied(ValueError):
    pass


class SpendWallet:
    def __init__(self, path):
        self.path = Path(path).resolve()
        if not self.path.parent.is_dir():
            raise ValueError('Create a dedicated wallet directory before using it')
        with self.write() as db:
            db.execute('CREATE TABLE IF NOT EXISTS requests '
                       '(id TEXT PRIMARY KEY, role TEXT NOT NULL, max_output INTEGER NOT NULL, '
                       'held INTEGER NOT NULL, actual INTEGER, breach INTEGER NOT NULL DEFAULT 0)')

    @contextmanager
    def write(self):
        db = sqlite3.connect(self.path, isolation_level=None, timeout=10)
        try:
            db.execute('PRAGMA synchronous=FULL')
            db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        finally:
            db.close()

    def reserve(self, role, max_output):
        if role not in ROLES or type(max_output) is not int or not 1 <= max_output <= OUTPUT_LIMIT:
            raise SpendDenied('unknown_role_or_output_limit')
        held = CONTEXT_LIMIT * PEAK['miss'] + max_output * PEAK['output']
        with self.write() as db:
            liability, breach = db.execute('SELECT coalesce(sum(coalesce(actual, held)), 0), '
                                            'coalesce(max(breach), 0) FROM requests').fetchone()
            if breach or liability + held > CAP:
                raise SpendDenied('nightly_spend_limit')
            request = uuid.uuid4().hex
            db.execute('INSERT INTO requests(id,role,max_output,held) VALUES (?,?,?,?)',
                       (request, role, max_output, held))
        return request

    def settle(self, request, usage):
        if type(usage) is not dict:
            return None
        fields = ('prompt_tokens', 'prompt_cache_hit_tokens', 'prompt_cache_miss_tokens', 'completion_tokens')
        if any(type(usage.get(k)) is not int or usage[k] < 0 for k in fields):
            return None
        prompt, hit, miss, out = (usage[k] for k in fields)
        if hit + miss != prompt:
            return None
        actual = hit * PEAK['hit'] + miss * PEAK['miss'] + out * PEAK['output']
        with self.write() as db:
            limit, held, settled = db.execute('SELECT max_output,held,actual FROM requests WHERE id=?', (request,)).fetchone()
            if settled is not None:
                raise SpendDenied('duplicate_settlement')
            breach = prompt > CONTEXT_LIMIT or out > limit or actual > held
            db.execute('UPDATE requests SET actual=?,breach=? WHERE id=?', (actual, int(breach), request))
        if breach:
            raise SpendDenied('provider_exceeded_request_cost_contract')
        return actual

    def snapshot(self):
        with self.write() as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute('SELECT * FROM requests ORDER BY rowid')]
