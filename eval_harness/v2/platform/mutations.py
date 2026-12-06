"""Host-owned orthogonal fixture recipes. A judge cannot supply code or expected values."""
from .trace import DEV, fingerprint


def _rank(rows):
    return [row['name'] for row in sorted(rows, key=lambda row: (-row['score'], row['name']))]


def _sorting():
    base = [{'name': 'b', 'score': 1}, {'name': 'c', 'score': 3}, {'name': 'a', 'score': 3}]
    unicode_rows = [{**row, 'name': {'a': 'あ', 'b': 'é', 'c': '界'}[row['name']]} for row in base]
    # Every axis starts from the same base, never from another generated variant.
    for axis, rows in (('input_order', base[1:] + base[:1]),
                       ('cardinality', [*base, {'name': 'd', 'score': 2}]), ('unicode_labels', unicode_rows)):
        yield axis, {'rows': rows}, {'sorted_labels': _rank(rows)}


def _tool_arguments():
    base = {'city': 'Oslo', 'format': 'celsius'}
    for axis, arguments in (('missing_required', {'format': base['format']}),
                            ('wrong_type', {**base, 'city': 123}), ('unexpected_field', {**base, 'debug': True})):
        yield axis, {'tool': 'get_weather', 'arguments': arguments}, {'accepted': False, 'dispatch_count': 0}


_RECIPES = {'ordering': ('sort_score_then_name_v1', _sorting),
            'tool_arguments': ('validate_weather_call_v1', _tool_arguments)}


def generate_variants(root_cause):
    """Return deterministic proposed fixtures; none is a calibrated release test."""
    if root_cause not in _RECIPES:
        return []
    contract, recipe = _RECIPES[root_cause]
    result = []
    for axis, inputs, expected in recipe():
        behavior = {'contract': contract, 'input': inputs, 'expected': expected}
        result.append({'schema': 'evalharness-variant-v1', 'split': DEV, 'state': 'pending_admission',
                       'variant_id': fingerprint(behavior), 'axis': axis, **behavior})
    return result
