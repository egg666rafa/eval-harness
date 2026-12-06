"""Read local JSON receipts and write into a new output directory only."""
import hashlib
import json
from pathlib import Path


def read_json(path):
    raw = Path(path).read_bytes()
    return json.loads(raw.decode('utf-8')), hashlib.sha256(raw).hexdigest()


def write_new(out_dir, *, json_name, data, markdown=None):
    body = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + '\n'
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=False)
    (out / json_name).write_text(body, encoding='utf-8')
    if markdown is not None:
        (out / Path(json_name).with_suffix('.md')).write_text(markdown, encoding='utf-8')
