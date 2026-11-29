"""Pure validation for the published-brief conflict audit contract."""

from datetime import date
import re

from . import EVENT_CATEGORIES, SHA256, choice, fail, identifier, instant, record, text
from .session_brief import REPORT_ID, REPORT_TYPES


SCHEMA_VERSION = "session-brief-conflicts/0.1"
_ASCII_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_FIELDS = {
    "schema_version", "report_id", "report_type", "market_session_date",
    "information_cutoff", "input_manifest_sha256", "read_only", "is_synthetic",
    "counts", "relation_breakdown", "direct_contradictions", "revision_chains",
    "cross_event_same_title_groups", "cross_event_exact_duplicate_groups", "reason_codes",
}
_COUNTS = {
    "published_events", "direct_contradictions", "published_contradictions",
    "prior_revision_contradictions", "events_with_revision_chains",
    "cross_event_same_title_groups", "cross_event_exact_duplicate_groups",
}
_RELATIONS = {"supports", "reports", "contradicts"}
_SCOPES = ("published_version", "prior_visible_revision")
_STORAGE_POLICIES = {"full_text", "excerpt_metadata", "metadata_only", "full_text_fixture"}
_MARKETS = {"A", "US", "GLOBAL"}
_VERSION_FIELDS = {
    "event_version_id", "version", "raw_item_id", "evidence_id", "relation",
    "supersedes_event_version_id", "available_at", "bundle_sha256",
}
_CONTRADICTION_FIELDS = _VERSION_FIELDS | {"scope", "event_id", "storage_policy", "is_synthetic"}
_CHAIN_FIELDS = {
    "event_id", "published_event_version_id", "visible_version_count",
    "has_contradiction_in_chain", "versions",
}
_GROUP_FIELDS = {"category", "markets", "member_event_version_ids", "has_contradiction"}


def derive_reason_codes(counts, is_synthetic):
    """Return the report's derived codes in contract order."""
    codes = ["read_only_audit"]
    if counts["published_events"] == 0:
        codes.append("no_published_events")
    codes.append("contradictions_present" if counts["direct_contradictions"] else "no_direct_contradictions")
    for field, code in (
        ("prior_revision_contradictions", "superseded_contradiction_preserved"),
        ("events_with_revision_chains", "revision_history_present"),
        ("cross_event_same_title_groups", "ambiguous_title_overlap_present"),
        ("cross_event_exact_duplicate_groups", "exact_duplicate_overlap_present"),
    ):
        if counts[field]:
            codes.append(code)
    if is_synthetic:
        codes.append("synthetic_fixture")
    return codes


def _integer(value, path, *, minimum=0):
    if type(value) is not int or value < minimum:
        fail(path, "invalid_integer")


def _boolean(value, path):
    if type(value) is not bool:
        fail(path, "boolean_required")


def _sha256(value, path):
    if type(value) is not str or not SHA256.fullmatch(value):
        fail(path, "sha256_required")


def _array(value, path, *, minimum=0):
    if type(value) is not list or len(value) < minimum:
        fail(path, "invalid_array")


def _ordered(values, path):
    if any(left >= right for left, right in zip(values, values[1:])):
        fail(path, "invalid_order_or_duplicate")


def _relation_counts(value, total, path):
    record(value, _RELATIONS, path)
    for count in value.values():
        _integer(count, path)
    if sum(value.values()) != total:
        fail(path, "relation_total_mismatch")


def _version(value, cutoff, path):
    for field in ("event_version_id", "raw_item_id", "evidence_id"):
        identifier(value[field], f"{path}.{field}")
    identifier(value["supersedes_event_version_id"], f"{path}.supersedes_event_version_id", nullable=True)
    if value["supersedes_event_version_id"] == value["event_version_id"]:
        fail(path, "self_reference")
    _integer(value["version"], f"{path}.version", minimum=1)
    choice(value["relation"], _RELATIONS, f"{path}.relation")
    if instant(value["available_at"], f"{path}.available_at") > cutoff:
        fail(path, "available_after_cutoff")
    _sha256(value["bundle_sha256"], f"{path}.bundle_sha256")


def _contradictions(rows, cutoff, counts):
    path = "direct_contradictions"
    _array(rows, path)
    order = []
    version_ids = set()
    published = 0
    for row in rows:
        record(row, _CONTRADICTION_FIELDS, path)
        _version(row, cutoff, path)
        identifier(row["event_id"], f"{path}.event_id")
        choice(row["scope"], _SCOPES, f"{path}.scope")
        choice(row["relation"], {"contradicts"}, f"{path}.relation")
        choice(row["storage_policy"], _STORAGE_POLICIES, f"{path}.storage_policy")
        _boolean(row["is_synthetic"], f"{path}.is_synthetic")
        version_id = row["event_version_id"]
        if version_id in version_ids:
            fail(path, "duplicate_version_id")
        version_ids.add(version_id)
        order.append((row["event_id"], row["version"], version_id))
        published += row["scope"] == "published_version"
    _ordered(order, path)
    if (counts["direct_contradictions"] != len(rows)
            or counts["published_contradictions"] != published
            or counts["prior_revision_contradictions"] != len(rows) - published):
        fail(path, "contradiction_total_mismatch")


def _revision_chains(chains, cutoff, counts):
    path = "revision_chains"
    _array(chains, path)
    order = []
    for chain in chains:
        record(chain, _CHAIN_FIELDS, path)
        identifier(chain["event_id"], f"{path}.event_id")
        order.append(chain["event_id"])
        identifier(chain["published_event_version_id"], f"{path}.published_event_version_id")
        _integer(chain["visible_version_count"], f"{path}.visible_version_count", minimum=2)
        _boolean(chain["has_contradiction_in_chain"], f"{path}.has_contradiction_in_chain")
        versions = chain["versions"]
        _array(versions, f"{path}.versions", minimum=2)
        for row in versions:
            record(row, _VERSION_FIELDS, f"{path}.versions")
            _version(row, cutoff, f"{path}.versions")
        version_ids = {row["event_version_id"] for row in versions}
        _ordered([row["version"] for row in versions], f"{path}.versions")
        if (chain["visible_version_count"] != len(versions) or len(version_ids) != len(versions)
                or chain["published_event_version_id"] != versions[-1]["event_version_id"]
                or chain["has_contradiction_in_chain"]
                != any(row["relation"] == "contradicts" for row in versions)):
            fail(path, "revision_chain_mismatch")
    _ordered(order, path)
    if counts["events_with_revision_chains"] != len(chains) or len(chains) > counts["published_events"]:
        fail(path, "revision_total_mismatch")


def _groups(groups, total, path, *, exact):
    _array(groups, path)
    fields = _GROUP_FIELDS | ({"normalization_version", "content_sha256"} if exact else {"relation_summary"})
    order = []
    for group in groups:
        record(group, fields, path)
        choice(group["category"], EVENT_CATEGORIES, f"{path}.category")
        markets = group["markets"]
        _array(markets, f"{path}.markets", minimum=1)
        for market in markets:
            choice(market, _MARKETS, f"{path}.markets")
        _ordered(markets, f"{path}.markets")
        members = group["member_event_version_ids"]
        _array(members, f"{path}.member_event_version_ids", minimum=2)
        for member in members:
            identifier(member, f"{path}.member_event_version_ids")
        _ordered(members, f"{path}.member_event_version_ids")
        order.append(members)
        _boolean(group["has_contradiction"], f"{path}.has_contradiction")
        if exact:
            text(group["normalization_version"], f"{path}.normalization_version")
            _sha256(group["content_sha256"], f"{path}.content_sha256")
        else:
            relations = group["relation_summary"]
            _relation_counts(relations, len(members), f"{path}.relation_summary")
            if group["has_contradiction"] != (relations["contradicts"] > 0):
                fail(path, "group_contradiction_mismatch")
    _ordered(order, path)
    if total != len(groups):
        fail(path, "group_total_mismatch")


def validate_session_brief_conflicts_report(payload):
    """Validate the exact conflict-audit shape without I/O or mutation."""
    record(payload, _FIELDS, "conflict_report")
    choice(payload["schema_version"], {SCHEMA_VERSION}, "schema_version")
    report_id = payload["report_id"]
    if type(report_id) is not str or not REPORT_ID.fullmatch(report_id):
        fail("report_id", "invalid_report_id")
    choice(payload["report_type"], REPORT_TYPES, "report_type")
    day = payload["market_session_date"]
    if type(day) is not str or not _ASCII_DATE.fullmatch(day):
        fail("market_session_date", "invalid_calendar_date")
    try:
        date.fromisoformat(day)
    except ValueError:
        fail("market_session_date", "invalid_calendar_date")
    cutoff = instant(payload["information_cutoff"], "information_cutoff")
    _sha256(payload["input_manifest_sha256"], "input_manifest_sha256")
    if payload["read_only"] is not True:
        fail("read_only", "true_required")
    _boolean(payload["is_synthetic"], "is_synthetic")

    counts = payload["counts"]
    record(counts, _COUNTS, "counts")
    for name, value in counts.items():
        _integer(value, f"counts.{name}")
    relations = payload["relation_breakdown"]
    _relation_counts(relations, counts["published_events"], "relation_breakdown")
    if (counts["published_contradictions"] != relations["contradicts"]
            or (counts["published_events"] == 0 and counts["direct_contradictions"])):
        fail("counts", "published_contradiction_total_mismatch")
    _contradictions(payload["direct_contradictions"], cutoff, counts)
    _revision_chains(payload["revision_chains"], cutoff, counts)
    for path, exact in (("cross_event_same_title_groups", False), ("cross_event_exact_duplicate_groups", True)):
        _groups(payload[path], counts[path], path, exact=exact)

    reasons = payload["reason_codes"]
    _array(reasons, "reason_codes")
    expected = set(derive_reason_codes(counts, payload["is_synthetic"]))
    for reason in reasons:
        choice(reason, expected, "reason_codes")
    if set(reasons) != expected or len(reasons) != len(expected):
        fail("reason_codes", "derived_reasons_mismatch")
