"""Public dependency cache installed only after the model has finished."""
import asyncio
import hashlib
import json
from pathlib import Path
from harbor.trial.hooks import TrialEvent

def hash_file(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


DEST = "/tmp/agentharness-verifier-deps"
COMMAND = r'''set -eu
mkdir -p /tmp/agentharness-verifier-deps
cd /tmp/agentharness-verifier-deps
tar -xzf assets.tar.gz
mkdir -p /root/.local/bin /root/.local/share/uv/python/cpython-3.13.9-linux-x86_64-gnu
tar -xzf uv.tar.gz --strip-components=1 -C /root/.local/bin uv-x86_64-unknown-linux-gnu/uv uv-x86_64-unknown-linux-gnu/uvx
printf 'export PATH="$HOME/.local/bin:$PATH"\n' > /root/.local/bin/env
tar -xzf python.tar.gz --strip-components=1 -C /root/.local/share/uv/python/cpython-3.13.9-linux-x86_64-gnu
printf 'Acquire::Retries "0";\nAcquire::http::Timeout "1";\nAcquire::https::Timeout "1";\n' > /etc/apt/apt.conf.d/99-evalharness-verifier-timeouts
/root/.local/bin/uv --version
/root/.local/bin/uv python find 3.13.9 --managed-python
'''


def validate_cache(directory):
    directory = Path(directory)
    lock = json.loads((directory / "cache-lock.json").read_text(encoding="utf-8"))
    archive = directory / "assets.tar.gz"
    if hash_file(archive) != lock["archive_sha256"]:
        raise ValueError("Verifier dependency cache changed")
    return archive, lock


def verifier_env():
    return {"UV_FIND_LINKS": DEST + "/wheels", "UV_OFFLINE": "1", "UV_PYTHON_DOWNLOADS": "never"}


def preparation_hook(environment, directory, log_path):
    archive, lock = validate_cache(directory)
    log_path = Path(log_path)
    async def prepare(event):
        if event.event != TrialEvent.VERIFICATION_START:
            raise ValueError("Dependency preparation is verifier-only")
        log = {"phase": "verification-start", "model_execution_already_ended": True,
               "archive_sha256": lock["archive_sha256"], "status": "STARTED"}
        log_path.write_text(json.dumps(log, indent=2) + "\n", encoding="utf-8")
        try:
            async def setup():
                result = await environment.exec("mkdir -p " + DEST, timeout_sec=15)
                if result.return_code:
                    raise RuntimeError("Verifier environment unavailable")
                await environment.upload_file(archive, DEST + "/assets.tar.gz")
                return await environment.exec(COMMAND, timeout_sec=90)
            result = await asyncio.wait_for(setup(), timeout=120)
            log.update(status="READY" if result.return_code == 0 else "FAILED", exit_code=result.return_code,
                       stdout=(result.stdout or "")[-4000:], stderr=(result.stderr or "")[-2000:])
            if result.return_code:
                raise RuntimeError("Verifier cache setup failed")
        except BaseException as exc:
            log.update(status="FAILED", error_type=type(exc).__name__)
            raise
        finally:
            log_path.write_text(json.dumps(log, indent=2) + "\n", encoding="utf-8")
    return prepare



