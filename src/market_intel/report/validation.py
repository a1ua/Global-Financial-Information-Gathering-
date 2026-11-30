"""Fail-closed publication checks for a draft and its immutable sources."""

from hashlib import sha256
import sqlite3

from ..contracts import ID, SHA256, instant
from ..contracts.candidate_snapshot import canonical_json
from ..contracts.report_selection import (
    REPORT_CITATION_GATE_RULES_VERSION,
    derive_gate_reason_codes,
    derive_source_manifest,
    validate_report_citation_gate,
    validate_report_selection_draft,
)
from ..llm.client import _strict_loads
from ..pipeline.process.evidence import _safe_path
from .selection import _read_overlay, _read_store


_DRAFT_LIMIT = 8 * 1024 * 1024
_FACT_SOURCE_FIELDS = (
    "source_origin", "event_id", "event_version_id", "version", "source_id", "source_tier",
    "storage_policy", "normalization_version", "category", "title", "fact_summary", "relation",
    "claim_key", "extraction_call_id", "extraction_quality", "support_verdict", "is_synthetic",
)
_SOURCE_ISSUE_DETAILS = {
    "after_cutoff_input": "source_after_cutoff",
    "missing_or_late_receipt": "source_receipt_missing_or_late",
    "dangling_citation": "source_citation_unavailable",
    "content_hash_mismatch": "source_content_hash_invalid",
    "quote_mismatch": "source_quote_binding_invalid",
    "metadata_only_violation": "source_metadata_only_invalid",
    "source_provenance_mismatch": "source_record_invalid",
    "rejected_proposal_in_facts": "source_proposal_rejected",
}


def _timestamp(value):
    if type(value) is not str or not value.isascii():
        raise ValueError
    return instant(value, "information_cutoff")


def _optional_timestamp(value):
    try:
        return _timestamp(value)
    except ValueError:
        return None


def _object(value):
    return value if type(value) is dict else {}


def _list(value):
    return value if type(value) is list else []


def _identifier(value):
    return value if type(value) is str and ID.fullmatch(value) else None


def _read_draft(draft_or_path):
    if type(draft_or_path) is dict:
        draft = draft_or_path
        # Escape invalid surrogate code points so the schema can report them in a gate receipt.
        data = canonical_json(draft).encode("utf-8", errors="backslashreplace")
        digest = sha256(data).hexdigest()
    else:
        path = _safe_path(draft_or_path)
        if not path.is_file() or path.stat().st_size > _DRAFT_LIMIT:
            raise ValueError
        with path.open("rb") as stream:
            data = stream.read(_DRAFT_LIMIT + 1)
        if len(data) > _DRAFT_LIMIT:
            raise ValueError
        draft = _strict_loads(data.decode("utf-8"))
        canonical_json(draft)  # Reject numbers that overflow to infinity during JSON parsing.
        digest = sha256(data).hexdigest()
    if type(draft) is not dict:
        raise ValueError
    cutoff = _timestamp(draft.get("information_cutoff"))
    manifest_digest = draft.get("input_manifest_sha256")
    if type(manifest_digest) is not str or not SHA256.fullmatch(manifest_digest):
        raise ValueError
    return draft, digest, cutoff


def _check_draft(draft, facts, interpretations, add):
    try:
        validate_report_selection_draft(draft)
    except ValueError:
        add("draft_schema_invalid", "contract_invariants_invalid")

    manifest = draft.get("input_manifest")
    try:
        manifest_digest = sha256(canonical_json(manifest).encode("utf-8")).hexdigest()
    except UnicodeError:
        manifest_digest = None
    if manifest_digest != draft["input_manifest_sha256"]:
        add("manifest_hash_mismatch", "manifest_digest_differs")
    try:
        expected_manifest = derive_source_manifest(facts)
    except (TypeError, KeyError, IndexError, ValueError):
        pass  # The draft schema violation already identifies an unconstructable closure.
    else:
        if manifest != expected_manifest:
            add("manifest_hash_mismatch", "manifest_fact_closure_differs")

    fact_ids = {_identifier(_object(fact).get("fact_id")) for fact in facts} - {None}
    for interpretation in interpretations:
        refs = _list(_object(interpretation).get("fact_ids"))
        if not refs or any(_identifier(ref) not in fact_ids for ref in refs):
            add("ungrounded_interpretation", "interpretation_basis_missing")
        elif len(set(refs)) != len(refs):
            add("ungrounded_interpretation", "interpretation_basis_duplicate")


def _metadata_fields_valid(fact, locator):
    quote = fact.get("quote")
    return (
        fact.get("storage_policy") == fact.get("extraction_quality") == "metadata_only"
        and type(quote) is str
        and fact.get("title") == fact.get("fact_summary") == quote
        and fact.get("relation") == "reports"
        and fact.get("claim_key") == "title"
        and type(locator.get("start")) is int and locator["start"] == 0
        and type(locator.get("end")) is int and locator["end"] == len(quote)
    )


def _check_fact(fact, candidate, cutoff, add):
    timestamps = _object(fact.get("timestamps"))
    observed = (_optional_timestamp(timestamps.get(field)) for field in (
        "first_seen_at", "effective_available_at", "receipt_committed_at",
    ))
    if any(time is not None and time > cutoff for time in observed):
        add("after_cutoff_input", "draft_timestamp_after_cutoff", fact)
    if fact.get("is_synthetic") is False:
        receipt = _optional_timestamp(timestamps.get("receipt_committed_at"))
        effective = _optional_timestamp(timestamps.get("effective_available_at"))
        if receipt is None or receipt > cutoff or effective is not None and receipt > effective:
            add("missing_or_late_receipt", "draft_receipt_missing_or_late", fact)

    original = None
    if candidate is None:
        add("dangling_citation", "event_version_not_in_source", fact)
    else:
        original = candidate.fact
        for code in candidate.issues:
            add(code, _SOURCE_ISSUE_DETAILS.get(code, "source_citation_invalid"), fact)
        if candidate.eligibility == "after_cutoff" and "after_cutoff_input" not in candidate.issues:
            add("after_cutoff_input", "source_after_cutoff", fact)
        if candidate.eligibility == "missing_receipt" and "missing_or_late_receipt" not in candidate.issues:
            add("missing_or_late_receipt", "source_receipt_missing_or_late", fact)
        if candidate.eligibility in {"extraction_not_accepted", "rejected_by_support_review"}:
            add("rejected_proposal_in_facts", candidate.eligibility, fact)
        if candidate.eligibility in {"superseded_older_versions", "excluded_synthetic"}:
            add("source_provenance_mismatch", candidate.eligibility, fact)
    if original is not None:
        original_times = original["timestamps"]
        times_match = all(
            (timestamps.get(field) is None if stamp is None else
             _optional_timestamp(timestamps.get(field)) == _optional_timestamp(stamp))
            for field, stamp in original_times.items()
        )
        markets = _list(fact.get("markets"))
        markets_match = all(type(market) is str for market in markets) and set(markets) == set(original["markets"])
        if (not times_match or not markets_match
                or any(fact.get(field) != original[field] for field in _FACT_SOURCE_FIELDS)):
            add("source_provenance_mismatch", "fact_fields_differ_from_source", fact)

    citations = _list(fact.get("citations"))
    if not citations:
        add("dangling_citation", "fact_has_no_citation", fact)
    for citation in citations:
        if type(citation) is not dict:
            add("dangling_citation", "citation_record_invalid", fact)
            continue
        _check_citation(fact, citation, original, add)


def _check_citation(fact, citation, original, add):
    locator = _object(citation.get("locator"))
    start, end = locator.get("start"), locator.get("end")
    quote = fact.get("quote")
    try:
        digest = sha256(quote.encode("utf-8")).hexdigest() if type(quote) is str else None
    except UnicodeError:
        digest = None
    if (digest is None or digest != citation.get("quote_sha256")
            or type(start) is not int or type(end) is not int or not 0 <= start < end
            or end - start != len(quote)):
        add("quote_mismatch", "draft_quote_binding_invalid", fact)
    metadata_only = (fact.get("storage_policy") == "metadata_only"
                     or fact.get("extraction_quality") == "metadata_only"
                     or original is not None and original["storage_policy"] == "metadata_only")
    if metadata_only and (not _metadata_fields_valid(fact, locator)
                          or original is not None and fact.get("title") != original["title"]):
        add("metadata_only_violation", "metadata_title_binding_invalid", fact)
    if original is None:
        return

    source = original["citations"][0]
    if any(citation.get(key) != source[key] for key in ("raw_item_id", "evidence_id")):
        add("dangling_citation", "citation_ids_differ_from_source", fact)
    if citation.get("content_sha256") != source["content_sha256"]:
        add("content_hash_mismatch", "draft_content_hash_differs", fact)
    if quote != original["quote"] or locator != source["locator"] or citation.get("quote_sha256") != source["quote_sha256"]:
        add("quote_mismatch", "citation_quote_differs_from_source", fact)


def validate_report_draft_for_publication(draft_or_path, *, workspace=None, replay_dir=None,
                                         result_path=None, support_review_path=None):
    """Check a draft without publishing it or writing any input."""
    try:
        draft, digest, cutoff = _read_draft(draft_or_path)
        facts = _list(draft.get("facts"))
        interpretations = _list(draft.get("interpretations"))
        include_synthetic = draft.get("include_synthetic") is True
        if workspace is not None:
            if any(value is not None for value in (replay_dir, result_path, support_review_path)):
                raise ValueError
            mode = "store"
            referenced = {_identifier(_object(fact).get("event_version_id")) for fact in facts} - {None}
            source = _read_store(workspace, draft["information_cutoff"], include_synthetic=include_synthetic,
                                 for_gate=True, referenced=referenced)
        else:
            if replay_dir is None or result_path is None:
                raise ValueError
            mode = "extraction_overlay"
            source = _read_overlay(replay_dir, result_path, draft["information_cutoff"],
                                   support_review_path=support_review_path, include_synthetic=include_synthetic,
                                   for_gate=True)

        observed = set()

        def add(code, detail, item=None):
            fact = _object(item)
            observed.add((code, _identifier(fact.get("fact_id")), _identifier(fact.get("event_version_id")), detail))

        _check_draft(draft, facts, interpretations, add)
        if draft.get("source_mode") != mode or draft.get("source_provenance") != source.draft["source_provenance"]:
            add("source_provenance_mismatch", "draft_provenance_differs_from_source")
        for code in source.issues:
            add(code, _SOURCE_ISSUE_DETAILS.get(code, "source_citation_invalid"))
        for fact in facts:
            if type(fact) is dict:
                candidate = source.candidates.get(_identifier(fact.get("event_version_id")))
                _check_fact(fact, candidate, cutoff, add)
            else:
                add("dangling_citation", "fact_record_invalid")

        violations = [dict(zip(("code", "fact_id", "event_version_id", "detail_code"), values))
                      for values in sorted(observed, key=lambda row: tuple(value or "" for value in row))]
        allowed = not violations
        receipt = {
            "schema_version": "report-citation-gate/0.1", "rules_version": REPORT_CITATION_GATE_RULES_VERSION,
            "read_only": True, "network_called": False, "model_called": False, "source_mode": mode,
            "information_cutoff": draft["information_cutoff"], "draft_sha256": digest,
            "input_manifest_sha256": draft["input_manifest_sha256"], "publication_allowed": allowed,
            "citation_check": "passed" if allowed else "failed", "checked_facts_count": len(facts),
            "checked_citations_count": sum(len(_list(_object(fact).get("citations"))) for fact in facts),
            "checked_interpretations_count": len(interpretations), "violation_count": len(violations),
            "violations": violations, "reason_codes": derive_gate_reason_codes(violations),
        }
        validate_report_citation_gate(receipt)
        return receipt
    except (OSError, RuntimeError, TypeError, ValueError, KeyError, sqlite3.Error):
        raise ValueError("report_citation_validation_invalid") from None
