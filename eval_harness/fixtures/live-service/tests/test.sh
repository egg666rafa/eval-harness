#!/bin/bash
set -eu
mkdir -p /logs/verifier
python - <<'PY'
import json
from pathlib import Path
import socket
import urllib.error
import urllib.request

log = Path('/logs/verifier')
try:
    with urllib.request.urlopen('http://127.0.0.1:48123/identity.txt', timeout=2) as response:
        identity = response.read(128).decode().strip()
except urllib.error.URLError:
    identity = None
verifier = socket.gethostname()
(log / 'service-check.json').write_text(json.dumps({'service': identity, 'verifier': verifier}))
(log / 'reward.txt').write_text(str(int(identity == verifier)) + chr(10))
PY
