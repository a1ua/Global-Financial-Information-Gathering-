"""Pure contracts for dual-format report archives and verification receipts."""

from datetime import date
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import SHA256, choice, fail, instant, record
from .report_selection import derive_watch_counts
from .session_brief import CANONICAL_JSON_VERSION


DUAL_REPORT_SCHEMA_VERSION = "dual-report-manifest/0.1"
DUAL_REPORT_RULES_VERSION = "rpt02-dual-archive/0.1"
DUAL_REPORT_RENDERER_VERSION = "rpt02-renderer/0.1"
DUAL_REPORT_TEMPLATE_VERSION = "rpt02-dual-templates/0.1"
DUAL_REPORT_VERIFICATION_SCHEMA_VERSION = "dual-report-verification/0.1"
_ARTIFACT_REFS = ("brief.html", "brief.md", "citation-gate.json", "draft.json")
DUAL_REPORT_ARTIFACT_REFS = list(_ARTIFACT_REFS)
DEGRADATION_CODES = frozenset({
    "market_data_unavailable", "model_unavailable", "retrospective", "no_eligible_facts_before_cutoff",
    "source_metadata_only", "content_support_not_reviewed", "synthetic_fixture_present", "mixed_test_data",
    "extraction_not_accepted_items_present", "unsupported_or_contradicted_proposal_excluded",
})
NON_DEGRADATION_AUDIT_CODES = frozenset({
    "supplement_revision", "late_items_excluded_after_cutoff", "missing_receipt_items_excluded",
    "extraction_conflict_or_contradiction",
})
ALL_MANIFEST_REASON_CODES = DEGRADATION_CODES | NON_DEGRADATION_AUDIT_CODES


_REPORT_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_SESSION_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_TIMEZONE = re.compile(r"[A-Za-z0-9_+.-]+(?:/[A-Za-z0-9_+.-]+)*")
_REPORT_STATUSES = {"published", "degraded"}
_SOURCE_MODES = {"store", "extraction_overlay"}
_DATA_STATUSES = {"empty", "real", "synthetic", "mixed"}
_SUPPORT_STATUSES = {"not_performed", "partial_reviewed", "all_reviewed_supported", "reviewed_with_rejections"}
_COUNT_FIELDS = {"facts_count", "interpretations_count", "watch_items_count"}
_METADATA_FIELDS = set("""report_id run_id report_type market_session_date display_timezone information_cutoff
generated_at market_data_as_of supersedes_report_id retrospective""".split())
_MANIFEST_FIELDS = _METADATA_FIELDS | set("""schema_version rules_version renderer_version template_version
canonical_json_version source_mode status data_status is_synthetic mixed_test_data citation_check
content_support_check input_manifest_sha256 section_counts artifact_refs artifact_sha256 reason_codes""".split())
_VERIFICATION_FIELDS = set("""schema_version status read_only network_called model_called report_id run_id
report_status source_mode information_cutoff market_data_as_of supersedes_report_id input_manifest_sha256
source_reverified artifact_sha256""".split())


def _object(value, fields, path):
    if type(value) is dict and any(type(key) is not str for key in value):
        fail(path, "plain_string_keys_required")
    record(value, fields, path)


def _bool(value, path):
    if type(value) is not bool:
        fail(path, "boolean_required")


def _sha256(value, path):
    if type(value) is not str or not SHA256.fullmatch(value):
        fail(path, "sha256_required")


def _utc(value, path, *, nullable=False):
    if value is None and nullable:
        return None
    if type(value) is not str or not value.isascii():
        fail(path, "utc_z_timestamp_required")
    return instant(value, path)


def validate_dual_report_id(value, field="report_id"):
    if type(value) is not str or not _REPORT_ID.fullmatch(value):
        fail(field, "invalid_report_id")


def dual_report_timezone(value):
    """Resolve an IANA time zone without accepting a filesystem path."""
    if type(value) is not str or not _TIMEZONE.fullmatch(value) or {".", ".."}.intersection(value.split("/")):
        fail("display_timezone", "unknown_timezone")
    try:
        return ZoneInfo(value)
    except (ValueError, OSError, ZoneInfoNotFoundError):
        pass
    fail("display_timezone", "unknown_timezone")


def _validate_report_links(payload, expected_report_id=None):
    report_id = payload["report_id"]
    validate_dual_report_id(report_id)
    validate_dual_report_id(payload["run_id"], "run_id")
    if expected_report_id is not None:
        validate_dual_report_id(expected_report_id, "expected_report_id")
        if expected_report_id != report_id:
            fail("report_id", "report_id_mismatch")

    supersedes = payload["supersedes_report_id"]
    if supersedes is not None:
        validate_dual_report_id(supersedes, "supersedes_report_id")
        if supersedes == report_id:
            fail("supersedes_report_id", "self_reference")


def _validate_cutoff(payload):
    cutoff = _utc(payload["information_cutoff"], "information_cutoff")
    market_as_of = _utc(payload["market_data_as_of"], "market_data_as_of", nullable=True)
    if market_as_of is not None and market_as_of > cutoff:
        fail("market_data_as_of", "market_data_after_cutoff")


def validate_dual_report_metadata(payload, *, expected_report_id=None):
    """Validate the metadata shared by publication options and the manifest."""
    if type(payload) is not dict or not _METADATA_FIELDS <= payload.keys():
        fail("manifest", "missing_metadata_fields")
    _validate_report_links(payload, expected_report_id)
    choice(payload["report_type"], {"pre_market", "post_market"}, "report_type")
    _bool(payload["retrospective"], "retrospective")
    _validate_cutoff(payload)
    _utc(payload["generated_at"], "generated_at")

    session_date = payload["market_session_date"]
    if type(session_date) is not str or not _SESSION_DATE.fullmatch(session_date):
        fail("market_session_date", "invalid_date")
    try:
        date.fromisoformat(session_date)
    except ValueError:
        pass
    else:
        return dual_report_timezone(payload["display_timezone"])
    fail("market_session_date", "invalid_date")


def derive_dual_report_reasons(draft, *, market_data_as_of, retrospective, supersedes_report_id):
    """Derive archive reasons from a validated selection draft and metadata."""
    reasons = set(derive_watch_counts(draft))
    metadata_reasons = {
        "market_data_unavailable": market_data_as_of is None,
        "model_unavailable": draft["source_mode"] == "store",
        "retrospective": retrospective,
        "supplement_revision": supersedes_report_id is not None,
    }
    reasons.update(code for code, applies in metadata_reasons.items() if applies)
    return sorted(reasons)


def _validate_artifact_hashes(hashes):
    _object(hashes, set(_ARTIFACT_REFS), "artifact_sha256")
    for ref in _ARTIFACT_REFS:
        _sha256(hashes[ref], "artifact_sha256." + ref)


def _validate_reasons(manifest, reasons, counts):
    source_mode = manifest["source_mode"]
    data_status = manifest["data_status"]
    support = manifest["content_support_check"]
    facts_count = counts["facts_count"]
    if ((data_status == "empty") != (facts_count == 0)
            or (data_status == "mixed" and facts_count < 2)
            or manifest["is_synthetic"] != (data_status == "synthetic")
            or manifest["mixed_test_data"] != (data_status == "mixed")):
        fail("data_status", "section_data_mismatch")

    exact_reasons = {
        "market_data_unavailable": manifest["market_data_as_of"] is None,
        "model_unavailable": source_mode == "store",
        "retrospective": manifest["retrospective"],
        "supplement_revision": manifest["supersedes_report_id"] is not None,
        "no_eligible_facts_before_cutoff": facts_count == 0,
        "synthetic_fixture_present": manifest["is_synthetic"],
        "mixed_test_data": manifest["mixed_test_data"],
        "unsupported_or_contradicted_proposal_excluded": support == "reviewed_with_rejections",
    }
    if any((code in reasons) != applies for code, applies in exact_reasons.items()):
        fail("reason_codes", "inconsistent_report_reasons")

    if source_mode == "store" and (support != "not_performed" or "extraction_not_accepted_items_present" in reasons):
        fail("source_mode", "inconsistent_store_support")
    if facts_count == 0 and (
        counts["interpretations_count"] > 0 or support in {"partial_reviewed", "all_reviewed_supported"}
        or reasons.intersection({"source_metadata_only", "content_support_not_reviewed",
                                 "extraction_conflict_or_contradiction"})
    ):
        fail("section_counts", "empty_report_has_fact_details")
    if facts_count > 0 and support != "reviewed_with_rejections":
        if ("content_support_not_reviewed" in reasons) != (support != "all_reviewed_supported"):
            fail("content_support_check", "inconsistent_support_reasons")
    expected_status = "degraded" if reasons & DEGRADATION_CODES else "published"
    if manifest["status"] != expected_status:
        fail("status", "inconsistent_report_status")


def validate_dual_report_manifest(manifest, *, expected_report_id=None):
    """Validate manifest fields and their cross-field invariants."""
    _object(manifest, _MANIFEST_FIELDS, "manifest")
    versions = {
        "schema_version": DUAL_REPORT_SCHEMA_VERSION,
        "rules_version": DUAL_REPORT_RULES_VERSION,
        "renderer_version": DUAL_REPORT_RENDERER_VERSION,
        "template_version": DUAL_REPORT_TEMPLATE_VERSION,
        "canonical_json_version": CANONICAL_JSON_VERSION,
    }
    for field, version in versions.items():
        choice(manifest[field], {version}, field)
    validate_dual_report_metadata(manifest, expected_report_id=expected_report_id)
    choice(manifest["source_mode"], _SOURCE_MODES, "source_mode")
    choice(manifest["status"], _REPORT_STATUSES, "status")
    choice(manifest["data_status"], _DATA_STATUSES, "data_status")
    choice(manifest["citation_check"], {"passed"}, "citation_check")
    choice(manifest["content_support_check"], _SUPPORT_STATUSES, "content_support_check")
    for field in ("is_synthetic", "mixed_test_data"):
        _bool(manifest[field], field)
    _sha256(manifest["input_manifest_sha256"], "input_manifest_sha256")

    counts = manifest["section_counts"]
    _object(counts, _COUNT_FIELDS, "section_counts")
    for field in _COUNT_FIELDS:
        if type(counts[field]) is not int or counts[field] < 0:
            fail("section_counts." + field, "nonnegative_integer_required")
    refs = manifest["artifact_refs"]
    if type(refs) is not list or any(type(ref) is not str for ref in refs) or tuple(refs) != _ARTIFACT_REFS:
        fail("artifact_refs", "fixed_dual_artifact_paths_required")
    _validate_artifact_hashes(manifest["artifact_sha256"])

    reasons = manifest["reason_codes"]
    if type(reasons) is not list:
        fail("reason_codes", "list_required")
    for reason in reasons:
        choice(reason, ALL_MANIFEST_REASON_CODES, "reason_codes")
    reason_set = set(reasons)
    if reasons != sorted(reason_set):
        fail("reason_codes", "sorted_unique_reason_codes_required")
    _validate_reasons(manifest, reason_set, counts)


def validate_dual_report_verification(payload):
    """Validate the fixed fields of a read-only archive verification receipt."""
    _object(payload, _VERIFICATION_FIELDS, "verification")
    choice(payload["schema_version"], {DUAL_REPORT_VERIFICATION_SCHEMA_VERSION}, "schema_version")
    choice(payload["status"], {"verified"}, "status")
    choice(payload["report_status"], _REPORT_STATUSES, "report_status")
    choice(payload["source_mode"], _SOURCE_MODES, "source_mode")
    for field, value in (("read_only", True), ("network_called", False), ("model_called", False)):
        if payload[field] is not value:
            fail(field, "fixed_flag_required")
    _bool(payload["source_reverified"], "source_reverified")
    _validate_report_links(payload)
    _validate_cutoff(payload)
    _sha256(payload["input_manifest_sha256"], "input_manifest_sha256")
    _validate_artifact_hashes(payload["artifact_sha256"])
