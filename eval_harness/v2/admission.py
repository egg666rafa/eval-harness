"""Three-control admission for an explicitly approved development FileDelivery bundle.

The synthetic markdown_controls.json derives from fixtures/file_delivery_markdown_rank.json:
it keeps the correct patch and the public-pass tie bug, with an identity-order Null patch
so even the unchanged behavior reaches the hidden scorer instead of failing the write audit.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from hashlib import sha256
from os.path import normcase, normpath
from pathlib import Path

from . import file_delivery as delivery


SCHEMA = 'evalharness-admission-v1'
DEV_SPLIT = delivery.SPLIT
TEST_SPLIT = 'test'
DEFAULT_VARIANT_ID = 'default'
# The role contract is fixed; labels in the ledger or candidate output cannot remap it.
_CONTROLS = (
    ('oracle', 'compliant-patch', 'PASS'),
    ('null', 'null-candidate', 'FAIL'),
    ('known_wrong', 'public-pass-hidden-fail', 'FAIL'),
)


class AdmissionError(ValueError):
    """Invalid admission inputs; no admission receipt was issued."""


@dataclass(frozen=True)
class LedgerEntry:
    """Caller-approved artifact metadata; this type does not prove data provenance."""

    case_id: str
    source_family: str
    split: str
    artifact_sha256: str
    artifact_path: str | Path
    variant_id: str = DEFAULT_VARIANT_ID


def _path_identity(path):
    return normcase(normpath(Path(path).absolute()))


def _select_dev(ledger, case_id, variant_id):
    by_key, case_splits, family_splits = {}, {}, {}
    digest_splits, path_splits = {}, {}
    for entry in ledger:
        if (not isinstance(entry, LedgerEntry)
                or not delivery._matches(delivery._ID, entry.case_id)
                or not delivery._matches(delivery._ID, entry.variant_id)
                or not delivery._matches(delivery._ID, entry.source_family)
                or entry.split not in (DEV_SPLIT, TEST_SPLIT)
                or not delivery._is_digest(entry.artifact_sha256)
                or not isinstance(entry.artifact_path, (str, Path))
                or not str(entry.artifact_path) or '\0' in str(entry.artifact_path)):
            raise AdmissionError('invalid_ledger_entry')
        key = (entry.case_id, entry.variant_id)
        if key in by_key:
            raise AdmissionError('duplicate_case_variant')
        by_key[key] = entry
        if family_splits.setdefault(entry.source_family, entry.split) != entry.split:
            raise AdmissionError('source_family_crosses_splits')
        if case_splits.setdefault(entry.case_id, entry.split) != entry.split:
            raise AdmissionError('case_crosses_splits')
        # Compare supplied identities lexically only. Do not stat, resolve, or open Test paths.
        path = _path_identity(entry.artifact_path)
        if (digest_splits.setdefault(entry.artifact_sha256, entry.split) != entry.split
                or path_splits.setdefault(path, entry.split) != entry.split):
            raise AdmissionError('artifact_crosses_splits')

    selected = by_key.get((case_id, variant_id))
    if selected is None or selected.split != DEV_SPLIT:
        raise AdmissionError('case_variant_not_registered_for_development')
    return selected


def _control_verdict(expected_status, scenario_id, bundle, file_dir, receipt_name):
    verdict = {'scenario_id': scenario_id, 'expected_status': expected_status, 'accepted': False,
               'status': None, 'phase': None, 'cleanup_confirmed': None,
               'receipt': None, 'receipt_sha256': None}
    if receipt_name is None:
        return verdict
    raw = (file_dir / receipt_name).read_bytes()
    receipt = delivery._decode(raw, 'invalid_saved_receipt')
    checks, diff = receipt['checks'], receipt['diff']
    scoped = (len(diff) == 1 and diff[0]['path'] == 'work/' + bundle['entry']
              and diff[0]['action'] == bundle['action'])
    # FileDelivery has already bound results to the common hidden cases. Require a
    # hidden score, cleanup and the declared deliverable scope for *both* scores.
    matches_checks = (bool(checks) and all(check['passed'] for check in checks) if expected_status == 'PASS'
                      else any(check['passed'] is False for check in checks))
    accepted = (receipt['status'] == expected_status and receipt['phase'] == 'hidden'
                and receipt['cleanup_confirmed'] is True and scoped and matches_checks)
    verdict.update(accepted=accepted, status=receipt['status'], phase=receipt['phase'],
                   cleanup_confirmed=receipt['cleanup_confirmed'], receipt=f'{file_dir.name}/{receipt_name}',
                   receipt_sha256=sha256(raw).hexdigest())
    return verdict


def run_development_admission(
    ledger: Sequence[LedgerEntry], case_id: str, out_dir: str | Path, runtime_command: list[str], *,
    variant_id: str = DEFAULT_VARIANT_ID, invoke=None,
) -> dict:
    """Write ``admission.json`` to a fresh directory with an existing parent.

    Supply the full approved metadata ledger (split values ``development-only`` or
    ``test``); only the registered ``(case_id, variant_id)`` Dev bundle is opened.
    The caller owns provenance, access control and the trusted FileDelivery Runtime
    command. ``invoke(argv, bytes)``
    is the same optional protocol-test seam as FileDelivery's, not a candidate hook.

    Invalid inputs are rejected before creating output. A validly requested run
    that fails FileDelivery verification instead produces an explicit denial, with
    unavailable controls if no verified receipts were produced.
    """
    if not delivery._matches(delivery._ID, case_id) or not delivery._matches(delivery._ID, variant_id):
        raise AdmissionError('invalid_case_or_variant_id')
    selected = _select_dev(ledger, case_id, variant_id)
    out = delivery._absolute_path(out_dir)
    delivery._check_new_output(out)
    delivery._validate_command(runtime_command)
    # Preflight the exact pinned scenario set before invoking FileDelivery at all.
    # FileDelivery independently re-checks the same pin at its execution boundary.
    bundle = delivery._read_bundle(selected.artifact_path, selected.artifact_sha256)
    if {item['id'] for item in bundle['scenarios']} != {scenario_id for _, scenario_id, _ in _CONTROLS}:
        raise AdmissionError('invalid_control_scenario_set')

    out.mkdir(mode=0o700, exist_ok=False)
    file_dir = out / 'file_delivery'
    try:
        summary = delivery.run_file_delivery(selected.artifact_path, selected.artifact_sha256,
                                             file_dir, runtime_command, invoke=invoke)
    except delivery.FileDeliveryError:
        # The existing adapter fails the whole batch on invalid protocol evidence.
        receipts = {}
        reason = 'file_delivery_rejected'
    else:
        receipts = {item['id']: item['receipt'] for item in summary['scenarios']}
        reason = 'control_expectations_not_met'
    verdicts = {role: _control_verdict(expect, scenario_id, bundle, file_dir, receipts.get(scenario_id))
                for role, scenario_id, expect in _CONTROLS}
    admitted = all(verdict['accepted'] for verdict in verdicts.values())
    report = {'schema': SCHEMA, 'admitted': admitted, 'case_id': selected.case_id,
              'variant_id': selected.variant_id, 'source_family': selected.source_family, 'split': DEV_SPLIT,
              'bundle_sha256': selected.artifact_sha256, 'control_verdicts': verdicts,
              'reason': 'controls_calibrated' if admitted else reason}
    delivery._write_json(out / 'admission.json', report)
    return report
