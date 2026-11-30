"""Compare finished runs without pooling results from different billing or routing lanes."""
import argparse
from html import escape
from pathlib import Path

from ._io import read_json, write_new
from .result_manifest import MANIFEST_NAME, OFFICIAL, ROUND1, UNKNOWN, _direct_deepseek, _score, _validated_result


def _rate(counts):
    return counts['passed'] / counts['valid'] if counts and counts['valid'] else None


def _legacy_row(source, result, digest):
    if not isinstance(result, dict):
        raise ValueError(f'Not a supported result receipt: {source}')
    run_dir = source.parent
    row = {'run_id': (run_dir.parent if run_dir.name == 'run' else run_dir).name,
           'provider_profile': UNKNOWN, 'billing_mode': UNKNOWN, 'dataset_id': None, 'scoring_contract': None,
           'models': [], 'score': None, 'cost_usd': None, 'usage_coverage': None,
           'receipts': {'result': {'path': str(source), 'sha256': digest}}, 'legacy': True}
    if source.name == 'rsi-receipt.json' and 'pairs' in result and isinstance(result.get('status'), str):
        row['status'] = result['status']
        route = result.get('route')
    else:
        row['score'], row['cost_usd'] = _score(result, ROUND1)
        row['status'] = result.get('verdict')
        route_path = run_dir / 'live-manifest.json'
        route = None
        if route_path.is_file():
            route_data, route_digest = read_json(route_path)
            route = route_data.get('route') if isinstance(route_data, dict) else None
            row['receipts']['route'] = {'path': str(route_path), 'sha256': route_digest}
    if _direct_deepseek(route):
        row['provider_profile'] = OFFICIAL
        model = route.get('model')
        if isinstance(model, str) and model.strip():
            role = 'shared_rsi_route' if source.name == 'rsi-receipt.json' else 'solver'
            row['models'] = [{'role': role, 'provider': 'deepseek', 'model': model}]
    elif isinstance(result.get('provider_model_reported'), str):
        row['models'] = [{'role': 'solver', 'provider': UNKNOWN, 'model': result['provider_model_reported']}]
    return row


def _load_run(path):
    path = Path(path).resolve(strict=True)
    if path.is_dir():
        path = next((path / name for name in (MANIFEST_NAME, 'report.json', 'rsi-receipt.json')
                     if (path / name).is_file()), path / MANIFEST_NAME)
    data, digest = read_json(path)
    if path.name == MANIFEST_NAME or (isinstance(data, dict) and 'schema_version' in data):
        score, cost, coverage = _validated_result(data)
        row = {key: data[key] for key in ('run_id', 'provider_profile', 'billing_mode', 'dataset_id',
                                         'scoring_contract', 'models', 'receipts')}
        row.update(score=score, cost_usd=cost, usage_coverage=coverage, status=None, legacy=False)
    else:
        row = _legacy_row(path, data, digest)
    row['input'] = {'path': str(path), 'sha256': digest}
    row['success_rate_among_valid'] = _rate(row['score'])
    return row


def compare_runs(inputs):
    """Preserve input order within each lane; compare only within identical known contracts."""
    runs = [_load_run(path) for path in inputs]
    if not runs:
        raise ValueError('At least one result is required')
    receipt_paths = [row['receipts']['result']['path'] for row in runs]
    if len(set(receipt_paths)) != len(receipt_paths):
        raise ValueError('The same result receipt may not appear more than once')
    run_ids = [row['run_id'] for row in runs if not row['legacy']]
    if len(set(run_ids)) != len(run_ids):
        raise ValueError('V2 result run_id must be unique within a comparison')
    groups = {}
    for row in runs:
        # Legacy rows are visible but are never used for deltas, even if their old route is known.
        key = tuple(row[field] for field in ('provider_profile', 'billing_mode', 'dataset_id', 'scoring_contract'))
        groups.setdefault(key, []).append(row)
    lanes = []
    for (profile, mode, dataset, scoring), rows in groups.items():
        reference = rows[0]
        rate = reference['success_rate_among_valid']
        for index, row in enumerate(rows):
            current = row['success_rate_among_valid']
            row['delta_vs_group_reference_pp'] = (100 * (current - rate)
                if index and mode != UNKNOWN and rate is not None and current is not None else None)
        lanes.append({'provider_profile': profile, 'billing_mode': mode, 'dataset_id': dataset,
                      'scoring_contract': scoring,
                      'reference_run_id': reference['run_id'] if mode != UNKNOWN else None, 'runs': rows})
    return {'schema_version': 'evalharness-comparison-v2', 'groups': lanes}


def _cell(value):
    return escape(str(value)).replace('\\', '\\\\').replace('|', '\\|').replace('\r', ' ').replace('\n', ' ')


def _markdown(report):
    lines = ['# EvalHarness V2 · Result comparison', '',
             'Groups are shown side by side; scores, denominators and costs are never pooled.',
             'Deltas are percentage points vs. the first run in the same known group.',
             '`strict_reported` refers to provider usage evidence. USD amounts are not invoices.', '']
    for group in report['groups']:
        lines += [f"## {_cell(group['provider_profile'])} / {_cell(group['billing_mode'])}", '',
                  f"Dataset: {_cell(group['dataset_id'] or 'unknown')} · Scoring: {_cell(group['scoring_contract'] or 'unknown')}", '',
                  '| Run | Provider profile | Billing mode | Models | Passed / valid (scheduled) | Δ pp | Cost USD | Usage reported | Source receipt |',
                  '|---|---|---|---|---:|---:|---:|---:|---|']
        for row in group['runs']:
            counts, delta, cost, coverage = (row[key] for key in ('score', 'delta_vs_group_reference_pp', 'cost_usd', 'usage_coverage'))
            score = ('{passed}/{valid} ({scheduled})'.format(**counts) if counts else row['status'] or '—')
            usage = '{reported_requests}/{total_requests}'.format(**coverage) if coverage else '—'
            models = ', '.join(f"{m['role']}: {m['provider']}/{m['model']}" for m in row['models']) or '—'
            cells = (row['run_id'], row['provider_profile'], row['billing_mode'], models, score,
                     '—' if delta is None else f'{delta:+.2f}', '—' if cost is None else f'{cost:.9g}',
                     usage, row['receipts']['result']['path'])
            lines.append('| ' + ' | '.join(map(_cell, cells)) + ' |')
        lines.append('')
    return '\n'.join(lines)


def write_comparison(out_dir, inputs):
    report = compare_runs(inputs)
    write_new(out_dir, json_name='comparison.json', data=report, markdown=_markdown(report))
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('inputs', nargs='+', help='V2 manifest, legacy report, or directory containing one')
    parser.add_argument('--out-dir', required=True, type=Path, help='New output directory')
    args = parser.parse_args(argv)
    try:
        write_comparison(args.out_dir, args.inputs)
        print(args.out_dir / 'comparison.md')
    except (ValueError, OSError) as exc:
        parser.exit(2, f'{exc}\n')


if __name__ == '__main__':
    main()
