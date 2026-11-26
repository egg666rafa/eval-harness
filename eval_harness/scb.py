"""Isolated subprocess transport for SCB tasks with writable pytests fixtures.

Only the invoked test's scratch directory is copied in; no test code, upstream
reference, credentials or workspace is mounted with a live submission. Returned
files are copied only into that same disposable test fixture after validation.
"""
import argparse
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
import xml.etree.ElementTree as ET

from .evidence import sha


def check_no_links(path):
    path = Path(path).absolute()
    for node in (path, *path.parents):
        if node.is_symlink() or node.is_junction():
            raise ValueError('Fixture contains a link')

def suite_result(xml, returncode, expected_count):
    root = ET.fromstring(xml)
    suite = root if root.tag=='testsuite' else root.find('testsuite')
    if suite is None:
        raise ValueError('missing test suite receipt')
    tests = suite.findall('testcase')
    summary = {k:int(suite.attrib[k]) for k in ('tests','failures','errors','skipped')}
    if (len(tests)!=expected_count or summary['tests']!=expected_count or summary['errors'] or summary['skipped'] or
        summary['failures']!=sum(t.find('failure') is not None for t in tests) or
        returncode!=int(summary['failures']>0)):
        raise ValueError('incomplete/invalid test execution; no agent failure inferred')
    return {**summary,'passed':summary['failures']==0,
            'failed_nodeids':[f"{t.attrib['classname']}::{t.attrib['name']}" for t in tests if t.find('failure') is not None]}



MAX_FILES = 256
MAX_BYTES = 24 * 1024 * 1024


def tree(root):
    files=[]; size=0
    check_no_links(root)
    for p in root.rglob('*'):
        check_no_links(p)
        if p.is_dir(): continue
        if not p.is_file(): raise ValueError('Non-regular fixture file')
        size+=p.stat().st_size; files.append(p)
        if len(files)>MAX_FILES or size>MAX_BYTES: raise ValueError('Fixture transport limit')
    return files


def execute(submission, entry, fixtures, scratch, image, args, roundtrip_paths=False):
    if not re.fullmatch(r'[A-Za-z0-9_]+\.py',entry) or not re.fullmatch(r'sha256:[a-f0-9]{64}',image):
        raise ValueError('Invalid entrypoint or image')
    root=fixtures.resolve(strict=True); cwd=Path.cwd().resolve()
    check_no_links(submission)
    slots=set()
    cwd_rel=cwd.relative_to(root) if cwd.is_relative_to(root) else None
    def scope(rel):
        if len(rel.parts)<2: raise ValueError('Not a per-test fixture path')
        return Path(*rel.parts[:2])
    if cwd_rel: slots.add(scope(cwd_rel))
    mapped=[]; path_aliases={}; static={}
    public=Path(os.environ['EVALHARNESS_STATIC_FIXTURES']).resolve()
    for val in args:
        key, sep, path = val.partition('=') if val.startswith('--') else ('','',val)
        p=Path(path)
        if p.is_absolute():
            check_no_links(p)
            p=p.resolve()
            if p.is_relative_to(public) and p != public:
                label=f'static-{len(static)}'
                static[label]=p
                mapped.append(key+sep+'/fixtures/'+label)
                continue
            rel=p.relative_to(root)
            if not rel.parts:raise ValueError('Unscoped fixture argument')
            linux='/fixtures/'+rel.as_posix()
            slots.add(scope(rel)); mapped.append(key+sep+linux)
            path_aliases[linux]=path
        else:
            mapped.append(val)
    if len(slots)>1:raise ValueError('Paths span multiple independent fixture slots')
    slot=next(iter(slots),None)
    name='evalharness-scb-'+uuid.uuid4().hex
    with tempfile.TemporaryDirectory(dir=scratch,prefix='invocation-') as temp:
        copied=Path(temp)/'fixtures';copied.mkdir()
        host=root/slot if slot else None
        if host is not None:
            check_no_links(host)
            if host.is_dir():
                files=tree(host)
                target=copied/slot; target.mkdir(parents=True)
                for p in files:
                    dest=target/p.relative_to(host);dest.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(p,dest)
            elif host.exists():raise ValueError('Unknown fixture layout')
        for label, path in static.items():
            if path.is_dir():
                tree(path)
                shutil.copytree(path,copied/label)
            elif path.is_file() and path.stat().st_size <= MAX_BYTES:
                shutil.copyfile(path,copied/label)
            else:
                raise ValueError('Unknown static fixture')
        command=['docker','run','--rm','--name',name,'--label','evalharness.scope='+os.environ['EVALHARNESS_SCOPE'],'--pull=never','--network=none','--read-only',
                 '--cap-drop=ALL','--security-opt=no-new-privileges','--user=65534:65534','--memory=384m','--cpus=1',
                 '--pids-limit=32','--tmpfs','/tmp:rw,nosuid,size=16m',
                 '-e','OPENBLAS_NUM_THREADS=1','-e','OMP_NUM_THREADS=1',
                 '-w',('/fixtures/'+cwd_rel.as_posix()) if cwd_rel else '/fixtures',
                 '--mount',f'type=bind,source={submission},target=/submission,readonly',
                 '--mount',f'type=bind,source={copied},target=/fixtures',image,
                 'sh','-c','ulimit -f 16384; exec python -X utf8 -B "$@"','entry','/submission/'+entry,*mapped]
        try:
            p=subprocess.run(command,capture_output=True,timeout=20)
        except subprocess.TimeoutExpired:
            subprocess.run(['docker','rm','-f',name],capture_output=True,timeout=10)
            raise RuntimeError('isolated CLI timeout') from None
        if p.returncode in {125,126,127} and p.stderr.startswith(b'docker:'):
            raise RuntimeError('Docker transport invalid')
        if host is not None and (copied/slot).is_dir():
            check_no_links(host)
            for src in tree(copied/slot):
                rel=src.relative_to(copied/slot)
                dst=host/rel
                check_no_links(dst)
                if dst.exists() and dst.is_file() and sha(dst)==sha(src):continue
                dst.parent.mkdir(parents=True,exist_ok=True); shutil.copyfile(src,dst)
        if roundtrip_paths:
            # A grader observing an echoed command-line path should see the path
            # it supplied, not the equivalent container mount. No error text or
            # result content is synthesized by the adapter.
            pattern=re.compile(rb'/fixtures/[^\s\"\']+')
            aliases={k.encode():v.encode() for k,v in path_aliases.items()}
            def translate(data): return pattern.sub(lambda m:aliases.get(m.group(),m.group()),data)
            p.stdout,p.stderr=translate(p.stdout),translate(p.stderr)
        return p


def pytest_configure(config):
    original=subprocess.run
    def run(argv,*args,**kw):
        # This wraps only the process deadline for our container transport, not pytest assertions.
        if isinstance(argv,list) and len(argv)>2 and argv[1:5]==['-X','utf8','-m','eval_harness.scb']:
            kw['timeout']=35
        return original(argv,*args,**kw)
    subprocess.run=run


def grade(entry,home,submission,dest,groups,counts,out,roundtrip_paths=False):
    dest.mkdir(); scores={}
    image=out
    for index,group in enumerate(groups,1):
        scratch=dest/(group+'-transport');scratch.mkdir()
        # The independent tests may create tempfile dirs as well as pytest basetemp children.
        root=dest/(group+'-scope'); root.mkdir()
        fixtures=root/'pytest'; temps=root/'temp'; temps.mkdir()
        env={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parents[1]),'PYTEST_ADDOPTS':'','PYTEST_DISABLE_PLUGIN_AUTOLOAD':'1',
             'EVALHARNESS_STATIC_FIXTURES':str(home/'grader/tests/data'),
             'PYTHONDONTWRITEBYTECODE':'1','PYTHONUTF8':'1','TMPDIR':str(temps),'TEMP':str(temps),'TMP':str(temps)}
        argv=' '.join(f'"{x}"' if ' ' in x else x for x in (Path(sys.executable).as_posix(),'-X','utf8','-m','eval_harness.scb',
                      '--mvp-submission',submission.as_posix(),'--mvp-entry',entry,'--mvp-fixtures',root.as_posix(),
                      '--mvp-scratch',scratch.as_posix(),'--mvp-image',image,*(['--mvp-roundtrip-paths'] if roundtrip_paths else []),'--'))
        junit=dest/(group+'.xml')
        result=subprocess.run([sys.executable,'-X','utf8','-m','pytest','-c','pytest.ini','-p','no:cacheprovider',
                               '-p','eval_harness.scb','--capture=sys','--disable-warnings','-q','--entrypoint',argv,'--checkpoint',
                               f'checkpoint_{index}','--basetemp',str(fixtures),'--junitxml',str(junit),f'tests/test_checkpoint_{index}.py'],
                               cwd=home/'grader',env=env,capture_output=True,timeout=480)
        (dest/(group+'.log')).write_bytes(result.stdout+b'\n'+result.stderr)
        if list(scratch.glob('error-*')) or not junit.is_file() or result.returncode not in (0,1):raise RuntimeError('Invalid grading process')
        xml=junit.read_bytes()
        count=counts[group] if counts is not None else len(ET.fromstring(xml).findall('.//testcase'))
        if not count:raise ValueError('No checks executed')
        scores[group]={**suite_result(xml,result.returncode,count),'junit_sha256':sha(junit)}
    return scores


def main():
    p=argparse.ArgumentParser()
    for name in ('submission','entry','fixtures','scratch','image'): p.add_argument('--mvp-'+name,required=True)
    p.add_argument('--mvp-roundtrip-paths',action='store_true')
    known,args=p.parse_known_args(); scratch=Path(known.mvp_scratch)
    try:
        r=execute(Path(known.mvp_submission),known.mvp_entry,Path(known.mvp_fixtures),scratch,known.mvp_image,
                  args[1:] if args[:1]==['--'] else args,known.mvp_roundtrip_paths)
    except (ValueError,OSError,RuntimeError,subprocess.SubprocessError) as exc:
        (scratch/f'error-{uuid.uuid4().hex}.txt').write_text(f'{type(exc).__name__}: {exc}',encoding='utf8')
        return 125
    sys.stdout.buffer.write(r.stdout);sys.stderr.buffer.write(r.stderr)
    return r.returncode


if __name__=='__main__':raise SystemExit(main())


