"""Register finished local runs without modifying the original evaluation evidence."""
import argparse
import math
from pathlib import Path
import re

from ._io import read_json, write_new

MANIFEST_NAME = 'result-manifest.v2.json'
SCHEMA_VERSION = 'evalharness-result-v2'
OFFICIAL = 'official-deepseek'
DUAL = 'dual-planner-executor'
STRICT = 'strict_reported'
ESTIMATED = 'estimated_or_relay'
UNKNOWN = 'unknown'
SUMMARY = 'score-summary-v1'
ROUND1 = 'round1-report'
_DIGEST = re.compile(r'[0-9a-f]{64}')
_PROFILE = re.compile(r'[a-z][a-z0-9-]*')


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _count(value):
    return type(value) is int and value >= 0


def _reference(path):
    path = Path(path).resolve(strict=True)
    _, digest = read_json(path)
    return {'path': str(path), 'sha256': digest}


def _verified(ref):
    _require(isinstance(ref, dict) and set(ref) == {'path', 'sha256'} and _text(ref.get('path'))
             and Path(ref['path']).is_absolute()
             and isinstance(ref.get('sha256'), str) and _DIGEST.fullmatch(ref['sha256']),
             'Receipt reference requires an absolute path and SHA-256')
    data, digest = read_json(ref['path'])
    _require(digest == ref['sha256'], f"Receipt SHA-256 mismatch: {ref['path']}")
    return data


def _direct_deepseek(route):
    return isinstance(route, dict) and route.get('base_url') in (
        'https://api.deepseek.com', 'https://api.deepseek.com/')


def _score(result, result_format):
    _require(isinstance(result, dict), 'Result receipt must be a JSON object')
    if result_format == ROUND1:
        counts = result.get('unified_score')
        cost = (result.get('total_known_window_cost_usd')
                if _count(result.get('total_unknown_charge_requests'))
                and result['total_unknown_charge_requests'] == 0 else None)
    else:
        counts, cost = result.get('score'), result.get('cost_usd')
    _require(isinstance(counts, dict) and all(_count(counts.get(key)) for key in ('scheduled', 'valid', 'passed'))
             and counts['passed'] <= counts['valid'] <= counts['scheduled'],
             'Score must satisfy 0 <= passed <= valid <= scheduled')
    _require(cost is None or (type(cost) in (int, float) and 0 <= cost < math.inf),
             'Cost must be a finite nonnegative USD amount or null')
    return {key: counts[key] for key in ('scheduled', 'valid', 'passed')}, cost


def _official_usage(receipts, model, result, result_format):
    _require(all(key in receipts for key in ('route', 'usage')),
             'strict_reported requires route and usage receipts')
    route_data = _verified(receipts['route'])
    usage = _verified(receipts['usage'])
    _require(len({Path(receipts[key]['path']).parent for key in ('result', 'route', 'usage')}) == 1,
             'Official route, usage and result receipts must come from the same run directory')
    route = route_data.get('route') if isinstance(route_data, dict) else None
    _require(_direct_deepseek(route) and route.get('model') == model,
             'strict_reported requires a matching official DeepSeek route')
    if result_format == ROUND1:
        _require(result.get('provider_model_reported') == model,
                 'Round 1 reported model differs from the official route')
    _require(isinstance(usage, list) and all(isinstance(row, dict) for row in usage),
             'Official usage receipt must be an array of request records')
    known = 0
    for row in usage:
        reported, tokens = row.get('model_reported'), row.get('usage')
        _require(reported is None or reported == model, 'Unexpected model in official usage receipt')
        if reported == model and isinstance(tokens, dict) and all(
            _count(tokens.get(key)) for key in ('prompt_tokens', 'completion_tokens')
        ):
            known += 1
    _require(known > 0, 'strict_reported requires at least one provider-reported usage record')
    return {'reported_requests': known, 'total_requests': len(usage)}


def _validated_result(manifest):
    _require(isinstance(manifest, dict) and manifest.get('schema_version') == SCHEMA_VERSION,
             'Unsupported V2 result manifest schema')
    _require(all(_text(manifest.get(key)) for key in ('run_id', 'dataset_id', 'scoring_contract')),
             'run_id, dataset_id and scoring_contract must be explicit nonempty strings')
    profile, mode = manifest.get('provider_profile'), manifest.get('billing_mode')
    _require(isinstance(profile, str) and profile != UNKNOWN and _PROFILE.fullmatch(profile),
             'provider_profile must be an explicit lower-case profile id')
    _require(mode in (STRICT, ESTIMATED), 'billing_mode must be strict_reported or estimated_or_relay')
    models = manifest.get('models')
    _require(isinstance(models, list) and all(isinstance(model, dict) and set(model) == {'role', 'provider', 'model'}
             and all(_text(model[key]) for key in model) for model in models),
             'models must contain role, provider and model strings')
    required = ['executor', 'planner'] if profile == DUAL else ['solver']
    _require(sorted(model['role'] for model in models) == required,
             f"Profile {profile} requires exactly these model roles: {', '.join(required)}")
    result_format, receipts = manifest.get('result_format'), manifest.get('receipts')
    _require(result_format in (SUMMARY, ROUND1), 'Unsupported result_format')
    _require(isinstance(receipts, dict) and 'result' in receipts and receipts.keys() <= {'result', 'route', 'usage'},
             'A result receipt is required; only route and usage receipts may supplement it')
    result = _verified(receipts['result'])
    if mode == STRICT:
        _require(profile == OFFICIAL and models[0]['provider'] == 'deepseek',
                 'This version only verifies strict_reported for single-model official-deepseek runs')
        coverage = _official_usage(receipts, models[0]['model'], result, result_format)
    else:
        for key in receipts.keys() - {'result'}:
            _verified(receipts[key])
        coverage = None
    counts, cost = _score(result, result_format)
    if coverage is not None and coverage['reported_requests'] != coverage['total_requests']:
        cost = None
    return counts, cost, coverage


def build_manifest(*, run_id, provider_profile, billing_mode, models, dataset_id, scoring_contract,
                   result_receipt, result_format=SUMMARY, route_receipt=None, usage_receipt=None):
    """Return a validated manifest for immutable local receipt files."""
    receipts = {'result': _reference(result_receipt)}
    for key, path in (('route', route_receipt), ('usage', usage_receipt)):
        if path is not None:
            receipts[key] = _reference(path)
    manifest = {'schema_version': SCHEMA_VERSION, 'run_id': run_id, 'provider_profile': provider_profile,
                'billing_mode': billing_mode, 'models': models, 'dataset_id': dataset_id,
                'scoring_contract': scoring_contract, 'result_format': result_format, 'receipts': receipts}
    _validated_result(manifest)
    return manifest


def write_manifest(out_dir, **fields):
    manifest = build_manifest(**fields)
    write_new(out_dir, json_name=MANIFEST_NAME, data=manifest)
    return Path(out_dir) / MANIFEST_NAME


def _model_arg(raw):
    parts = raw.split(':', 2)
    if len(parts) != 3 or not all(_text(part) for part in parts):
        raise argparse.ArgumentTypeError('Use role:provider:model')
    return dict(zip(('role', 'provider', 'model'), parts, strict=True))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('run-id', 'provider-profile', 'billing-mode', 'dataset-id', 'scoring-contract', 'result-receipt', 'out-dir'):
        parser.add_argument(f'--{name}', required=True)
    parser.add_argument('--model', dest='models', type=_model_arg, action='append', required=True)
    parser.add_argument('--result-format', choices=(SUMMARY, ROUND1), default=SUMMARY)
    parser.add_argument('--route-receipt')
    parser.add_argument('--usage-receipt')
    try:
        print(write_manifest(**vars(parser.parse_args(argv))))
    except (ValueError, OSError) as exc:
        parser.exit(2, f'{exc}\n')


if __name__ == '__main__':
    main()
