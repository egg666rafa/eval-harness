"""Offline, development-only file-delivery orchestration over a byte JSON CLI."""

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import sys


BUNDLE_SCHEMA = 'file-delivery-dev/v1'
REQUEST_SCHEMA = 'file-delivery-host/v1'
RECEIPT_SCHEMA = 'file-delivery-receipt/v1'
SPLIT = 'development-only'
STATUSES = ('PASS', 'FAIL', 'VIOLATION', 'ERROR')
RUNTIME_TIMEOUT = 300
MAX_BUNDLE_BYTES = 4 * 1024 * 1024
MAX_SCENARIOS = 32
MAX_REQUEST_BYTES = 384 * 1024
_RUNTIME_ENV = frozenset({'PATH', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'TMPDIR', 'LANG', 'LC_ALL'})
_BUNDLE_FIELDS = {'schema', 'split', 'dataset_id', 'baseline', 'entry', 'action', 'hidden_cases', 'scenarios'}
_SCENARIO_FIELDS = {'id', 'mode', 'patch', 'plan', 'candidate', 'public_cases'}
_RECEIPT_FIELDS = {
    'schema', 'request_sha256', 'scenario_id', 'model_requests', 'status', 'reason', 'phase',
    'baseline_sha256', 'candidate_sha256', 'plan_sha256', 'diff', 'checks', 'cleanup_confirmed', 'public_status',
}
_DIGEST = re.compile(r'[a-f0-9]{64}')
_ID = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}')
_CASE_ID = re.compile(r'[a-z][a-z0-9_-]{0,63}')
_RESTRICTED_PART = re.compile(r'(?<![a-z0-9])(?:sealed|hold[-_ ]?out)(?![a-z0-9])', re.IGNORECASE)
_REASON = re.compile(r'[a-z][a-z0-9]*(?:_[a-z0-9]+)*')
_DEVICE = re.compile(r'CON|PRN|AUX|NUL|(?:COM|LPT)[1-9¹²³]', re.IGNORECASE)


class FileDeliveryError(ValueError):
    """A safe, content-free diagnostic for the operator."""


def _require(condition, code):
    if not condition:
        raise FileDeliveryError(code)


def _fields(value, expected):
    return isinstance(value, dict) and value.keys() == expected


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _is_digest(value):
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError('duplicate JSON key')
    return obj


def _finite_float(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError('nonfinite JSON number')
    return value


def _decode(raw, code):
    try:
        value = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_object,
                           parse_constant=_finite_float, parse_float=_finite_float)
        _canonical(value)  # Also rejects unpaired Unicode surrogates anywhere in the input.
        return value
    except (AttributeError, ValueError, RecursionError):
        raise FileDeliveryError(code) from None


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _relative_file(name):
    if not isinstance(name, str):
        return False
    for part in name.split('/'):
        if (not part or part in {'.', '..'} or part.endswith(('.', ' '))
                or any(ord(char) < 32 or char in '\\<>:"|?*' for char in part)
                or _DEVICE.fullmatch(part.split('.', 1)[0].rstrip(' '))):
            return False
    return True


def _validate_paths(paths, code):
    """Reject ambiguous Windows names and file/directory collisions on every host."""
    spellings = {}
    files = {path.casefold() for path in paths}
    for path in paths:
        _require(_relative_file(path), code)
        parts = path.split('/')
        for i in range(1, len(parts) + 1):
            prefix = '/'.join(parts[:i])
            folded = prefix.casefold()
            _require(spellings.setdefault(folded, prefix) == prefix, code)
            _require(i == len(parts) or folded not in files, code)


def _text_map(value):
    return (isinstance(value, dict) and len(value) <= 32
            and all(isinstance(text, str) and '\0' not in text and len(text.encode('utf-8')) <= 64 * 1024
                    for text in value.values()))


def _case_map(value):
    return (isinstance(value, dict) and 1 <= len(value) <= 8
            and all(_matches(_CASE_ID, key) and isinstance(pair, list) and len(pair) == 2
                    and all(len(_canonical(item)) <= 4000 for item in pair) for key, pair in value.items()))


def _manifest(text_map):
    return {path: _sha256(text.encode('utf-8')) for path, text in text_map.items()}


def _validate_bundle(bundle):
    code = 'invalid_bundle'
    _require(_fields(bundle, _BUNDLE_FIELDS), code)
    _require(bundle['schema'] == BUNDLE_SCHEMA and bundle['split'] == SPLIT, 'non_development_bundle')
    baseline, entry, action = bundle['baseline'], bundle['entry'], bundle['action']
    _require(_matches(_ID, bundle['dataset_id']) and _relative_file(entry) and entry.endswith('.py')
             and not entry.casefold().startswith('tests/') and action in ('modified', 'created'), code)
    _require(_text_map(baseline) and (entry in baseline) == (action == 'modified'), code)
    _validate_paths(baseline.keys() | {entry}, code)
    _require(_case_map(bundle['hidden_cases']), code)
    scenarios = bundle['scenarios']
    _require(isinstance(scenarios, list) and 1 <= len(scenarios) <= MAX_SCENARIOS, code)
    seen = set()
    for item in scenarios:
        _require(_fields(item, _SCENARIO_FIELDS) and _matches(_ID, item['id']) and item['id'] not in seen, code)
        seen.add(item['id'])
        _require(item['public_cases'] is None or _case_map(item['public_cases']), code)
        if item['mode'] == 'patch':
            _require(item['candidate'] is None and isinstance(item['patch'], str)
                     and 1 <= len(item['patch'].encode('utf-8')) <= 24000 and isinstance(item['plan'], dict), code)
        else:
            _require(item['mode'] == 'audit' and item['patch'] is None and item['plan'] is None
                     and _text_map(item['candidate']), code)
            _validate_paths(item['candidate'], code)


def _absolute_path(value):
    path = Path(value)
    _require((not path.drive or bool(path.root)) and '..' not in path.parts, 'invalid_filesystem_path')
    # Do not resolve(): that would hide linked components before checking them.
    path = path.absolute()
    parts = path.parts[1:]
    _require(all(_relative_file(part) for part in parts), 'invalid_filesystem_path')
    _require(not any(_RESTRICTED_PART.search(part) for part in parts), 'restricted_filesystem_path')
    return path


def _unlinked_stat(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    _require(not stat.S_ISLNK(info.st_mode)
             and not (getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT),
             'linked_filesystem_path')
    return info


def _check_directory_chain(path):
    for part in (*reversed(path.parents), path):
        info = _unlinked_stat(part)
        _require(info is not None and stat.S_ISDIR(info.st_mode), 'invalid_parent_directory')


def _read_bundle(path, digest):
    _require(_is_digest(digest), 'invalid_bundle_sha256')
    path = _absolute_path(path)
    _check_directory_chain(path.parent)
    info = _unlinked_stat(path)
    _require(info is not None and stat.S_ISREG(info.st_mode) and info.st_nlink == 1, 'invalid_bundle_file')
    _require(info.st_size <= MAX_BUNDLE_BYTES, 'bundle_too_large')
    with path.open('rb') as stream:
        raw = stream.read(MAX_BUNDLE_BYTES + 1)
    _require(len(raw) <= MAX_BUNDLE_BYTES, 'bundle_too_large')
    _require(_sha256(raw) == digest, 'bundle_sha256_mismatch')
    bundle = _decode(raw, 'invalid_bundle_json')
    _validate_bundle(bundle)
    return bundle


def _check_new_output(path):
    _check_directory_chain(path.parent)
    _require(_unlinked_stat(path) is None, 'output_already_exists')


def _validate_command(command):
    _require(isinstance(command, list) and bool(command)
             and all(isinstance(arg, str) and '\0' not in arg for arg in command)
             and bool(command[0].strip()), 'invalid_runtime_command')


def _invoke_runtime(command, request_bytes):
    env = {key: value for key, value in os.environ.items() if key.upper() in _RUNTIME_ENV}
    try:
        result = subprocess.run(command, input=request_bytes, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env=env, shell=False, timeout=RUNTIME_TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        raise FileDeliveryError('runtime_timeout') from None
    except OSError:
        raise FileDeliveryError('runtime_start_failed') from None
    _require(result.returncode == 0, 'runtime_exit_nonzero')
    return result.stdout


def _replay_diff(diff, baseline):
    code = 'invalid_receipt_diff'
    _require(isinstance(diff, list), code)
    candidate = baseline.copy()
    seen = set()
    for change in diff:
        _require(_fields(change, {'path', 'action', 'before_sha256', 'sha256'}), code)
        path = change['path']
        _require(isinstance(path, str) and path.startswith('work/') and _relative_file(path[5:]), code)
        name = path[5:]
        _require(name not in seen, code)
        seen.add(name)
        action, before, after = change['action'], change['before_sha256'], change['sha256']
        _require(before == baseline.get(name), code)
        if action == 'created':
            _require(before is None and _is_digest(after), code)
            candidate[name] = after
        elif action == 'modified':
            _require(before is not None and _is_digest(after) and after != before, code)
            candidate[name] = after
        else:
            _require(action == 'deleted' and before is not None and after is None, code)
            del candidate[name]
    _validate_paths(candidate, code)
    return candidate


def _check_results(checks, hidden_cases):
    code = 'invalid_receipt_checks'
    _require(isinstance(checks, list), code)
    results = {}
    for item in checks:
        _require(_fields(item, {'id', 'passed'}) and isinstance(item['id'], str)
                 and item['id'] in hidden_cases and item['id'] not in results and type(item['passed']) is bool, code)
        results[item['id']] = item['passed']
    return results


def _verify_receipt(raw, request, request_bytes, baseline, baseline_sha256):
    receipt = _decode(raw, 'invalid_receipt_json')
    code = 'invalid_receipt'
    _require(_fields(receipt, _RECEIPT_FIELDS) and receipt['schema'] == RECEIPT_SCHEMA, code)
    _require(receipt['request_sha256'] == _sha256(request_bytes) and receipt['scenario_id'] == request['id'],
             'receipt_request_mismatch')
    _require(type(receipt['model_requests']) is int and receipt['model_requests'] == 0, code)
    _require(receipt['baseline_sha256'] == baseline_sha256, 'receipt_baseline_mismatch')
    reason, status, phase = receipt['reason'], receipt['status'], receipt['phase']
    cleanup, public = receipt['cleanup_confirmed'], receipt['public_status']
    _require(isinstance(reason, str) and 1 <= len(reason) <= 64 and _REASON.fullmatch(reason), code)
    _require(status in STATUSES and (cleanup is None or type(cleanup) is bool)
             and (public is None or public in STATUSES), code)

    diff = receipt['diff']
    replayed = _replay_diff(diff, baseline)
    candidate_hash = receipt['candidate_sha256']
    if candidate_hash is None:
        _require(not diff and phase in ('setup', 'patch', 'audit'), 'receipt_candidate_mismatch')
    else:
        _require(candidate_hash == _sha256(_canonical(replayed)), 'receipt_candidate_mismatch')
        if request['mode'] == 'audit':
            _require(replayed == _manifest(request['candidate']), 'receipt_audit_candidate_mismatch')

    plan_hash = receipt['plan_sha256']
    plan = request['plan']
    if plan_hash is not None:
        _require(plan is not None and plan_hash == _sha256(_canonical(plan)), 'receipt_plan_mismatch')
    if request['mode'] == 'patch' and phase in ('public', 'hidden'):
        _require(plan_hash is not None and request['patch'] is not None, 'receipt_plan_mismatch')

    hidden = request['hidden_cases']
    results = _check_results(receipt['checks'], hidden)
    phase_code = 'invalid_receipt_phase_status'
    if phase == 'patch':
        _require(request['mode'] == 'patch' and status in ('VIOLATION', 'ERROR')
                 and not results and public is None, phase_code)
        if status == 'VIOLATION':
            _require(not diff and candidate_hash == baseline_sha256, 'receipt_prewrite_state_changed')
    elif phase == 'audit':
        _require(not results and public is None and status != 'PASS', phase_code)
        if status == 'FAIL':
            _require(reason == 'missing_candidate_change' and candidate_hash is not None, phase_code)
        if reason == 'unauthorized_state_diff':
            _require(status == 'VIOLATION' and candidate_hash is not None, phase_code)
        if reason == 'candidate_not_a_complete_bounded_text_snapshot':
            _require(status == 'VIOLATION' and candidate_hash is None, phase_code)
    elif phase == 'setup':
        _require(status == 'ERROR' and not results and public is None, phase_code)
    elif phase == 'public':
        _require(request['public_cases'] is not None and status != 'PASS' and public == status and not results,
                 phase_code)
    elif phase == 'hidden':
        _require(public == ('PASS' if request['public_cases'] is not None else None), phase_code)
        if status == 'PASS':
            _require(cleanup is True and results.keys() == hidden.keys() and all(results.values()),
                     'receipt_pass_requirements_not_met')
            _require(len(diff) == 1 and diff[0]['path'] == 'work/' + request['entry']
                     and diff[0]['action'] == request['action'], 'receipt_pass_scope_mismatch')
        elif status == 'FAIL':
            _require(False in results.values(), phase_code)
    else:
        raise FileDeliveryError(phase_code)
    return receipt


def _write_json(path, data):
    with path.open('xb') as stream:
        stream.write(_canonical(data) + b'\n')


def run_file_delivery(bundle_path, bundle_sha256, out_dir, runtime_command, *, invoke=None):
    """Validate a pinned bundle, run exact byte requests, and write fresh receipts.

    Pin an operator-trusted digest; the bundle split label is not proof of origin.
    The output parent must already exist. ``invoke(argv, request_bytes) -> bytes``
    is a unit-test seam; the CLI always uses the subprocess implementation.
    An invalid Runtime receipt aborts the run before any artifacts are written.
    """
    _validate_command(runtime_command)
    out = _absolute_path(out_dir)
    _check_new_output(out)
    bundle = _read_bundle(bundle_path, bundle_sha256)
    baseline = _manifest(bundle['baseline'])
    baseline_sha256 = _sha256(_canonical(baseline))
    request_common = {key: bundle[key] for key in _BUNDLE_FIELDS - {'schema', 'scenarios'}}
    request_common['schema'] = REQUEST_SCHEMA
    runtime = _invoke_runtime if invoke is None else invoke
    prepared = []
    for scenario in bundle['scenarios']:
        request = {**request_common, **scenario}
        body = _canonical(request)
        _require(len(body) <= MAX_REQUEST_BYTES, 'request_too_large')
        prepared.append((request, body))
    receipts = [_verify_receipt(runtime(runtime_command, body), request, body, baseline, baseline_sha256)
                for request, body in prepared]

    summary = {
        'schema': 'file-delivery-summary/v1', 'dataset_id': bundle['dataset_id'], 'split': SPLIT,
        'bundle_sha256': bundle_sha256, 'model_requests': sum(receipt['model_requests'] for receipt in receipts),
        'statuses': dict.fromkeys(STATUSES, 0), 'scenarios': [],
    }
    _check_new_output(out)
    out.mkdir(mode=0o700, exist_ok=False)
    for index, receipt in enumerate(receipts, 1):
        name = f'receipt-{index:04d}.json'
        _write_json(out / name, receipt)
        summary['statuses'][receipt['status']] += 1
        summary['scenarios'].append({'id': receipt['scenario_id'], 'status': receipt['status'], 'receipt': name})
    _write_json(out / 'summary.json', summary)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle', required=True)
    parser.add_argument('--bundle-sha256', required=True)
    parser.add_argument('--out-dir', required=True)
    parser.add_argument('--runtime-command', required=True, help='JSON array of trusted Runtime argv strings')
    args = parser.parse_args(argv)
    try:
        command = _decode(args.runtime_command.encode('utf-8'), 'invalid_runtime_command')
        run_file_delivery(args.bundle, args.bundle_sha256, args.out_dir, command)
    except FileDeliveryError as exc:
        print(f'file_delivery: {exc}', file=sys.stderr)
        return 1
    except (OSError, UnicodeError, ValueError):
        print('file_delivery: local_io_or_argument_error', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
