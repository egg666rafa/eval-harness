"""Local evidence I/O; deliberately independent of runners and agents."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import subprocess
import uuid


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def sha(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def atomic_json(path, data):
    path = Path(path)
    temporary = path.with_name(f'.{path.name}.{uuid.uuid4().hex}.tmp')
    try:
        temporary.write_text(json.dumps(data, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def files(folder):
    result = {}
    for path in sorted(Path(folder).rglob('*')):
        if path.is_symlink() or path.is_junction():
            raise ValueError('Linked evidence is not admissible')
        if path.is_file():
            result[path.relative_to(folder).as_posix()] = sha(path)
    return result


def require(condition, message):
    if not condition:
        raise ValueError(message)


def docker_sync(*args, timeout=30):
    return subprocess.run(['docker', *args], capture_output=True, encoding='utf-8', errors='replace',
                          timeout=timeout, check=True).stdout.strip()


async def docker(*args, timeout=30):
    return await asyncio.to_thread(docker_sync, *args, timeout=timeout)


def project_names(trial_name):
    from harbor.environments.docker.docker import _sanitize_docker_compose_project_name
    return {_sanitize_docker_compose_project_name(trial_name + suffix)
            for suffix in ('__env', '__verifier__trial', '__verifier')}


async def inventory(projects, *, scope=None):
    kinds = {'containers': ('ps', '-a'), 'networks': ('network', 'ls'), 'volumes': ('volume', 'ls')}
    selector = 'com.docker.compose.project'
    rows = await asyncio.gather(*(docker(*args, '--filter', f'label={selector}', '--format', '{{json .}}')
                                  for args in kinds.values()))
    result = {kind: [] for kind in kinds}
    for kind, text in zip(kinds, rows, strict=True):
        for line in text.splitlines():
            row = json.loads(line)
            labels = dict(label.split('=', 1) for label in (row.get('Labels') or '').split(',') if '=' in label)
            if labels.get(selector) in projects:
                result[kind].append(row.get('ID') or row['Name'])
    if scope:
        for kind, args in kinds.items():
            text = await docker(*args, '--filter', f'label=evalharness.scope={scope}', '--format', '{{.ID}}' if kind != 'volumes' else '{{.Name}}')
            result[kind].extend(text.splitlines())
    return result
