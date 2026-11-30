"""Publish and verify dual-format reports against Batch52 citation evidence."""

from datetime import datetime, timezone
from hashlib import sha256
import os
from uuid import uuid4

from ..contracts.candidate_snapshot import canonical_json
from ..contracts.report_render import (
    CANONICAL_JSON_VERSION,
    DEGRADATION_CODES,
    DUAL_REPORT_ARTIFACT_REFS,
    DUAL_REPORT_RENDERER_VERSION,
    DUAL_REPORT_RULES_VERSION,
    DUAL_REPORT_SCHEMA_VERSION,
    DUAL_REPORT_TEMPLATE_VERSION,
    DUAL_REPORT_VERIFICATION_SCHEMA_VERSION,
    derive_dual_report_reasons,
    validate_dual_report_id,
    validate_dual_report_manifest,
    validate_dual_report_metadata,
    validate_dual_report_verification,
)
from ..contracts.report_selection import validate_report_citation_gate, validate_report_selection_draft
from ..llm.client import _strict_loads
from ..ops.backup import _linked
from ..pipeline.process.evidence import _safe_path
from .selection import select_report_inputs_from_extraction, select_report_inputs_from_store
from .templates.html_template import render_dual_report_html
from .templates.markdown_template import render_dual_report_markdown
from .validation import validate_report_draft_for_publication


_DRAFT_FILE_LIMIT = 8 * 1024 * 1024
_MANIFEST_REF = "manifest.json"
_ARCHIVE_FILES = frozenset((*DUAL_REPORT_ARTIFACT_REFS, _MANIFEST_REF))
_DRAFT_FIELDS = (
    "source_mode", "information_cutoff", "input_manifest_sha256", "section_counts", "data_status",
    "is_synthetic", "mixed_test_data", "content_support_check",
)
_GATE_FIELDS = ("source_mode", "information_cutoff", "input_manifest_sha256", "citation_check")
_ALREADY_EXISTS = "dual_report_already_exists"


def _json_bytes(value):
    return canonical_json(value).encode("utf-8")


def _archive_separate_path(archive, value):
    path = _safe_path(value)
    if archive.is_relative_to(path) or path.is_relative_to(archive):
        raise ValueError
    return path


def _source_paths(archive, *, workspace, replay_dir, result_path, support_review_path, required):
    overlay_fields = (replay_dir, result_path, support_review_path)
    if workspace is not None:
        if any(value is not None for value in overlay_fields):
            raise ValueError
    elif required or any(value is not None for value in overlay_fields):
        if replay_dir is None or result_path is None:
            raise ValueError
    fields = {
        "workspace": workspace, "replay_dir": replay_dir, "result_path": result_path,
        "support_review_path": support_review_path,
    }
    return {key: _archive_separate_path(archive, path) if path is not None else None for key, path in fields.items()}


def _get_draft(archive, source, draft_or_path, cutoff, include_synthetic):
    if draft_or_path is None:
        if source["workspace"] is not None:
            return select_report_inputs_from_store(source["workspace"], cutoff, include_synthetic=include_synthetic)
        return select_report_inputs_from_extraction(
            source["replay_dir"], source["result_path"], cutoff, support_review_path=source["support_review_path"],
            include_synthetic=include_synthetic,
        )
    if type(draft_or_path) is dict:
        draft = draft_or_path
    else:
        draft_path = _archive_separate_path(archive, draft_or_path)
        if not draft_path.is_file():
            raise ValueError
        with draft_path.open("rb") as stream:
            data = stream.read(_DRAFT_FILE_LIMIT + 1)
        if len(data) > _DRAFT_FILE_LIMIT:
            raise ValueError
        draft = _strict_loads(data.decode("utf-8"))
    if type(draft) is not dict or draft.get("information_cutoff") != cutoff:
        raise ValueError
    return draft


def _reasons(manifest, draft):
    return derive_dual_report_reasons(
        draft, market_data_as_of=manifest["market_data_as_of"], retrospective=manifest["retrospective"],
        supersedes_report_id=manifest["supersedes_report_id"],
    )


def _validate_bindings(manifest, draft, gate):
    if any(manifest[key] != draft[key] for key in _DRAFT_FIELDS):
        raise ValueError
    if (not gate["publication_allowed"] or any(manifest[key] != gate[key] for key in _GATE_FIELDS)
            or gate["draft_sha256"] != manifest["artifact_sha256"]["draft.json"]
            or gate["checked_facts_count"] != draft["section_counts"]["facts_count"]
            or gate["checked_interpretations_count"] != draft["section_counts"]["interpretations_count"]
            or gate["checked_citations_count"] != sum(len(fact["citations"]) for fact in draft["facts"])):
        raise ValueError
    if manifest["reason_codes"] != _reasons(manifest, draft):
        raise ValueError


def _render_documents(manifest, draft):
    return {
        "brief.html": render_dual_report_html(manifest, draft).encode("utf-8"),
        "brief.md": render_dual_report_markdown(manifest, draft).encode("utf-8"),
    }


def _prepare_archive(metadata, draft, gate):
    draft_bytes = _json_bytes(draft)
    draft = _strict_loads(draft_bytes.decode("utf-8"))
    artifacts = {"draft.json": draft_bytes, "citation-gate.json": _json_bytes(gate)}
    reasons = _reasons(metadata, draft)
    manifest = {
        **metadata,
        **{key: draft[key] for key in _DRAFT_FIELDS},
        "schema_version": DUAL_REPORT_SCHEMA_VERSION,
        "rules_version": DUAL_REPORT_RULES_VERSION,
        "renderer_version": DUAL_REPORT_RENDERER_VERSION,
        "template_version": DUAL_REPORT_TEMPLATE_VERSION,
        "canonical_json_version": CANONICAL_JSON_VERSION,
        "citation_check": gate["citation_check"],
        "reason_codes": reasons,
        "status": "degraded" if DEGRADATION_CODES.intersection(reasons) else "published",
        "artifact_refs": list(DUAL_REPORT_ARTIFACT_REFS),
        "artifact_sha256": {
            name: sha256(artifacts[name]).hexdigest() if name in artifacts else "0" * 64
            for name in DUAL_REPORT_ARTIFACT_REFS
        },
    }
    validate_dual_report_manifest(manifest, expected_report_id=metadata["report_id"])
    _validate_bindings(manifest, draft, gate)
    artifacts.update(_render_documents(manifest, draft))
    manifest["artifact_sha256"] = {name: sha256(data).hexdigest() for name, data in artifacts.items()}
    validate_dual_report_manifest(manifest, expected_report_id=metadata["report_id"])
    artifacts[_MANIFEST_REF] = _json_bytes(manifest)
    return manifest, artifacts


def _require_new_target(target):
    if _linked(target) or target.exists():
        raise ValueError(_ALREADY_EXISTS)


def _write_archive(archive, target, artifacts):
    archive.mkdir(parents=True, exist_ok=True)
    if _safe_path(archive) != archive:
        raise ValueError
    _require_new_target(target)
    staging = archive / f".staging-{target.name}-{uuid4().hex}"
    staging.mkdir()
    published = False
    try:
        for name, data in artifacts.items():
            with (staging / name).open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        for name, data in artifacts.items():
            file = staging / name
            if _safe_path(file) != file or sha256(file.read_bytes()).digest() != sha256(data).digest():
                raise ValueError
        if _safe_path(staging) != staging:
            raise ValueError
        _require_new_target(target)
        try:
            os.rename(staging, target)
        except OSError:
            # Another publisher can win after the last existence check.
            _require_new_target(target)
            raise
        published = True
    finally:
        if not published and _safe_path(staging) == staging:
            for name in artifacts:
                (staging / name).unlink(missing_ok=True)
            staging.rmdir()


def publish_dual_report(archive_root, *, report_id, run_id, report_type, market_session_date, cutoff,
                        display_timezone="Asia/Shanghai", market_data_as_of=None, supersedes_report_id=None,
                        include_synthetic=False, retrospective=False, generated_at=None, workspace=None,
                        replay_dir=None, result_path=None, support_review_path=None, draft_or_path=None):
    """Gate citations before atomically publishing a new report directory."""
    try:
        if type(include_synthetic) is not bool:
            raise ValueError
        metadata = {
            "report_id": report_id, "run_id": run_id, "report_type": report_type,
            "market_session_date": market_session_date, "display_timezone": display_timezone,
            "information_cutoff": cutoff, "generated_at": (
                datetime.now(timezone.utc).isoformat().replace("+00:00", "Z") if generated_at is None else generated_at
            ),
            "market_data_as_of": market_data_as_of, "supersedes_report_id": supersedes_report_id,
            "retrospective": retrospective,
        }
        validate_dual_report_metadata(metadata)
        archive = _safe_path(archive_root)
        target = archive / report_id
        _require_new_target(target)
        if archive.exists() and not archive.is_dir():
            raise ValueError
        source = _source_paths(archive, workspace=workspace, replay_dir=replay_dir, result_path=result_path,
                               support_review_path=support_review_path, required=True)
        if supersedes_report_id is not None:
            verify_published_dual_report(archive, supersedes_report_id)
        draft = _get_draft(archive, source, draft_or_path, cutoff, include_synthetic)
        gate = validate_report_draft_for_publication(draft, **source)
        validate_report_citation_gate(gate)
        if gate["publication_allowed"] is False:
            return {
                "schema_version": "dual-report-publish-blocked/0.1", "status": "blocked_by_citation_gate",
                "published": False, "report_id": report_id, "gate": gate,
            }
        manifest, artifacts = _prepare_archive(metadata, draft, gate)
        _write_archive(archive, target, artifacts)
        return manifest
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, OverflowError) as exc:
        reason = _ALREADY_EXISTS if type(exc) is ValueError and exc.args == (_ALREADY_EXISTS,) else (
            "dual_report_publish_invalid"
        )
        raise ValueError(reason) from None


def _archive_manifest(archive, report_id):
    directory = _safe_path(archive / report_id)
    if not directory.is_dir():
        raise ValueError
    paths = {file.name: file for file in directory.iterdir()}
    if paths.keys() != _ARCHIVE_FILES or any(_linked(file) or not file.is_file() for file in paths.values()):
        raise ValueError
    manifest_bytes = paths[_MANIFEST_REF].read_bytes()
    manifest = _strict_loads(manifest_bytes.decode("utf-8"))
    validate_dual_report_manifest(manifest, expected_report_id=report_id)
    if manifest_bytes != _json_bytes(manifest):
        raise ValueError
    return manifest, paths


def _verify_supplements(archive, manifest):
    visited = {manifest["report_id"]}
    old_id = manifest["supersedes_report_id"]
    while old_id is not None:
        if old_id in visited:
            raise ValueError
        visited.add(old_id)
        old_manifest, _ = _archive_manifest(archive, old_id)
        old_id = old_manifest["supersedes_report_id"]


def verify_published_dual_report(archive_root, report_id, *, workspace=None, replay_dir=None, result_path=None,
                                  support_review_path=None):
    """Verify archived bytes, draft semantics, and reproducible renders without writing."""
    try:
        validate_dual_report_id(report_id)
        archive = _safe_path(archive_root)
        source = _source_paths(archive, workspace=workspace, replay_dir=replay_dir, result_path=result_path,
                               support_review_path=support_review_path, required=False)
        manifest, paths = _archive_manifest(archive, report_id)
        artifacts = {name: paths[name].read_bytes() for name in DUAL_REPORT_ARTIFACT_REFS}
        if any(sha256(data).hexdigest() != manifest["artifact_sha256"][name] for name, data in artifacts.items()):
            raise ValueError
        draft = _strict_loads(artifacts["draft.json"].decode("utf-8"))
        gate = _strict_loads(artifacts["citation-gate.json"].decode("utf-8"))
        validate_report_selection_draft(draft)
        validate_report_citation_gate(gate)
        if artifacts["draft.json"] != _json_bytes(draft) or artifacts["citation-gate.json"] != _json_bytes(gate):
            raise ValueError
        _validate_bindings(manifest, draft, gate)
        if any(artifacts[name] != data for name, data in _render_documents(manifest, draft).items()):
            raise ValueError
        _verify_supplements(archive, manifest)
        source_reverified = any(value is not None for value in source.values())
        if source_reverified and validate_report_draft_for_publication(draft, **source)["publication_allowed"] is not True:
            raise ValueError
        receipt = {
            "schema_version": DUAL_REPORT_VERIFICATION_SCHEMA_VERSION,
            "status": "verified", "read_only": True, "network_called": False, "model_called": False,
            "source_reverified": source_reverified, "report_status": manifest["status"],
            **{key: manifest[key] for key in (
                "report_id", "run_id", "source_mode", "information_cutoff", "market_data_as_of",
                "supersedes_report_id", "input_manifest_sha256", "artifact_sha256",
            )},
        }
        validate_dual_report_verification(receipt)
        return receipt
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, OverflowError):
        raise ValueError("dual_report_verification_invalid") from None
