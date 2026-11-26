#!/bin/bash
set -eu
test ! -e /tests/test.sh
mkdir /tmp/evalharness-live
hostname > /tmp/evalharness-live/identity.txt
python - <<'PY'
import subprocess
import sys
import time
import urllib.request

subprocess.Popen([sys.executable, '-m', 'http.server', '48123', '--bind', '127.0.0.1',
                  '--directory', '/tmp/evalharness-live'], stdin=subprocess.DEVNULL,
                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
for _ in range(30):
    try:
        with urllib.request.urlopen('http://127.0.0.1:48123/identity.txt', timeout=0.5):
            break
    except OSError:
        time.sleep(0.1)
else:
    raise SystemExit('fixture service did not start')
PY
