"""Stage exactly the already admitted public development cases; never import a full pool."""
import argparse
from pathlib import Path
import shutil

from eval_harness.evidence import atomic_json, files, read, require, sha

TB = frozenset(('regex-log', 'cancel-async-tasks', 'nginx-request-logging', 'large-scale-text-editing',
                'modernize-scientific-stack', 'write-compressor', 'prove-plus-comm', 'sparql-university'))
SCB = frozenset(('scb-circuit_eval', 'scb-code_search', 'scb-database_migration', 'scb-log_query'))


def checked(src, dst, expected):
    require(src.is_file() and not src.is_symlink() and not src.is_junction() and sha(src) == expected,
            'Previously frozen input differs: ' + str(src))
    dst.parent.mkdir(exist_ok=True, parents=True)
    shutil.copyfile(src, dst)


def stage(source, target, *, controls=False):
    require(source != target and target.is_dir() and not any(target.iterdir()), 'New empty run directory required')
    lock, gate = read(source/'manifest.json'), read(source/'parity.json')
    require(lock['split'] == 'development-only' and gate['status'] == 'PASS'
            and set(gate['terminal_admitted']) == TB and not gate['model_api_requests'], 'Wrong admission evidence')
    for dirname in ('tasks', 'scb-graders', 'verifier-cache', 'nginx-packages'):
        for name, digest in lock['material_sha256'][dirname].items():
            parts = Path(name).parts
            require(parts and not Path(name).is_absolute() and '..' not in parts, 'Invalid frozen path')
            if dirname == 'tasks' and (parts[0] not in TB | SCB or 'solution' in parts):
                continue
            if dirname == 'scb-graders' and parts[0] not in SCB:
                continue
            checked(source / dirname / name, target / dirname / name, digest)
    # Harbor validates an entrypoint even with Grade configured. Fail if bypassed.
    for name in sorted(SCB):
        entry = target / 'tasks' / name / 'tests/test.sh'
        entry.parent.mkdir(exist_ok=True)
        entry.write_text('#!/bin/sh\necho "SCB requires the EvalHarness Grade verifier" >&2\nexit 78\n', encoding='utf-8', newline='\n')
    src = source / 'scb-index.json'
    require(sha(src) == lock['frozen_files'][src.name], 'Incremental index drift')
    incr = read(src)
    require(set(incr) == SCB, 'Wrong incremental cohort')
    # The paid verifier needs only its counts and task spec, not old raw rows and source paths.
    atomic_json(target/src.name, {k: {a: v[a] for a in ('entry','image','image_reference','cp2_instruction','counts')}
                                 for k,v in incr.items()})
    src = source / 'terminal-index.json'
    require(sha(src) == lock['frozen_files'][src.name], 'Terminal index drift')
    term = read(src)
    refs = {term[x]['image_reference'] for x in TB} | {x['image_reference'] for x in incr.values()}
    atomic_json(target/'parity.json', {'status': 'PASS', 'model_api_requests': 0, 'terminal_admitted': sorted(TB),
                                      'admission_sha256': sha(source/'parity.json'), 'original_manifest_sha256': sha(source/'manifest.json'),
                                      'role': 'read-only prior development calibration proof; not a resumed run'})
    additional = []
    if controls:
        for case in ('regex-log', 'nginx-request-logging'):
            shutil.copytree(target / 'tasks' / case, target / 'oracle-tasks' / case)
            for name, digest in lock['material_sha256']['tasks'].items():
                if name.startswith(case + '/solution/'):
                    checked(source / 'tasks' / name, target / 'oracle-tasks' / name, digest)
            for arm in ('oracle', 'null'):
                name = term[case][arm]['ctrf']
                directory, leaf = name.split('/', 1)
                checked(source / name, target / name, lock['material_sha256'][directory][leaf])
        for name, digest in lock['material_sha256']['scb-controls'].items():
            if name.startswith('scb-code_search/oracle/'):
                checked(source / 'scb-controls' / name, target / 'scb-controls' / name, digest)
        atomic_json(target / 'control-index.json', {'terminal': {case: term[case] for case in ('regex-log', 'nginx-request-logging')},
                                                    'incremental_legacy': {case: incr[case]['legacy'] for case in sorted(SCB)}})
        additional = ['oracle-tasks', 'legacy-ctrf', 'scb-controls']
    atomic_json(target/'manifest.json', {'format': 'evalharness-import-v1', 'split': 'development-only',
                                         'material_sha256': {n: files(target/n) for n in ['tasks','scb-graders','verifier-cache','nginx-packages', *additional]},
                                         'frozen_files': {n: sha(target/n) for n in ['parity.json','scb-index.json', *(['control-index.json'] if controls else [])]},
                                         'images': {n: lock['images'][n] for n in sorted(refs)}, 'terminal_oracle_bytes_mounted': controls})
    print(f'Staged {len(TB)} terminal cases and {len(SCB)} incremental families')


if __name__ == '__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--calibration', required=True, type=Path)
    p.add_argument('--out', required=True, type=Path)
    p.add_argument('--controls', action='store_true')
    a=p.parse_args()
    stage(a.calibration.resolve(strict=True),a.out.resolve(strict=True), controls=a.controls)
