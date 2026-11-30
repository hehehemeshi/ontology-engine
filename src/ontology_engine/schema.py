"""Ontology YAML schema dataclasses and strict validation."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import tomllib
from typing import Any

from . import miniyaml

VALID_STATUSES = frozenset({"draft", "certified"})
VALID_ROLES = frozenset({"primary_key", "foreign_key", "dimension", "measure", "timestamp"})
VALID_CARDINALITIES = frozenset({"many_to_one", "one_to_one", "bridge"})


class OntologyValidationError(ValueError):
    """Raised when an ontology YAML document fails structural or semantic validation."""


@dataclass
class TermSpec:
    id: str
    name: str
    status: str = "draft"
    description: str = ""
    synonyms: list[str] = field(default_factory=list)
    tables: list[str] = field(default_factory=list)
    term_family: str | None = None


@dataclass
class AttributeSpec:
    id: str
    term_id: str
    name: str
    table: str
    column: str
    role: str = "dimension"
    status: str = "draft"
    description: str = ""


@dataclass
class RelationshipSpec:
    id: str
    source_table: str
    source_column: str
    target_table: str
    target_column: str
    cardinality: str = "many_to_one"
    is_default: bool = True
    status: str = "draft"
    description: str = ""
    confidence: float | None = None
    evidence_summary: str = ""
    repair_sql_hint: str = ""


@dataclass
class MetricSpec:
    id: str
    name: str
    term_id: str
    sql: str
    status: str = "draft"
    description: str = ""


@dataclass
class OntologyDocument:
    version: int = 1
    workspace: str | None = None
    terms: list[TermSpec] = field(default_factory=list)
    attributes: list[AttributeSpec] = field(default_factory=list)
    relationships: list[RelationshipSpec] = field(default_factory=list)
    metrics: list[MetricSpec] = field(default_factory=list)


def _require_str(raw: dict[str, Any], key: str, ctx: str) -> str:
    val = raw.get(key)
    if not isinstance(val, str) or not val.strip():
        raise OntologyValidationError(f"{ctx}: '{key}' must be a non-empty string.")
    return val.strip()


def _opt_str(raw: dict[str, Any], key: str, default: str = "") -> str:
    val = raw.get(key, default)
    return "" if val is None else str(val)


def _str_list(raw: Any, ctx: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise OntologyValidationError(f"{ctx}: expected a list of strings.")
    return [str(x).strip() for x in raw if x is not None and str(x).strip()]


def parse_ontology_data(data: Any) -> OntologyDocument:
    """Parse a raw YAML mapping into an `OntologyDocument` and validate it."""
    if not isinstance(data, dict):
        raise OntologyValidationError("Ontology root must be a YAML mapping/object.")

    version = int(data.get("version", 1))
    workspace = data.get("workspace")
    if workspace is not None:
        workspace = str(workspace).strip() or None

    terms: list[TermSpec] = []
    for idx, item in enumerate(data.get("terms") or []):
        if not isinstance(item, dict):
            raise OntologyValidationError(f"terms[{idx}]: must be a mapping.")
        ctx = f"terms[{idx}]"
        terms.append(
            TermSpec(
                id=_require_str(item, "id", ctx),
                name=_require_str(item, "name", ctx),
                status=_opt_str(item, "status", "draft").strip(),
                description=_opt_str(item, "description", ""),
                synonyms=_str_list(item.get("synonyms"), f"{ctx}.synonyms"),
                tables=_str_list(item.get("tables"), f"{ctx}.tables"),
                term_family=(str(item["term_family"]).strip() if item.get("term_family") else None),
            )
        )

    attributes: list[AttributeSpec] = []
    for idx, item in enumerate(data.get("attributes") or []):
        if not isinstance(item, dict):
            raise OntologyValidationError(f"attributes[{idx}]: must be a mapping.")
        ctx = f"attributes[{idx}]"
        attributes.append(
            AttributeSpec(
                id=_require_str(item, "id", ctx),
                term_id=_require_str(item, "term_id", ctx),
                name=_require_str(item, "name", ctx),
                table=_require_str(item, "table", ctx),
                column=_require_str(item, "column", ctx),
                role=_opt_str(item, "role", "dimension").strip(),
                status=_opt_str(item, "status", "draft").strip(),
                description=_opt_str(item, "description", ""),
            )
        )

    relationships: list[RelationshipSpec] = []
    for idx, item in enumerate(data.get("relationships") or []):
        if not isinstance(item, dict):
            raise OntologyValidationError(f"relationships[{idx}]: must be a mapping.")
        ctx = f"relationships[{idx}]"
        raw_conf = item.get("confidence")
        conf_val = float(raw_conf) if raw_conf is not None and str(raw_conf) != "" else None
        relationships.append(
            RelationshipSpec(
                id=_require_str(item, "id", ctx),
                source_table=_require_str(item, "source_table", ctx),
                source_column=_require_str(item, "source_column", ctx),
                target_table=_require_str(item, "target_table", ctx),
                target_column=_require_str(item, "target_column", ctx),
                cardinality=_opt_str(item, "cardinality", "many_to_one").strip(),
                is_default=bool(item.get("is_default", True)),
                status=_opt_str(item, "status", "draft").strip(),
                description=_opt_str(item, "description", ""),
                confidence=conf_val,
                evidence_summary=_opt_str(item, "evidence_summary", ""),
                repair_sql_hint=_opt_str(item, "repair_sql_hint", ""),
            )
        )

    metrics: list[MetricSpec] = []
    for idx, item in enumerate(data.get("metrics") or []):
        if not isinstance(item, dict):
            raise OntologyValidationError(f"metrics[{idx}]: must be a mapping.")
        ctx = f"metrics[{idx}]"
        metrics.append(
            MetricSpec(
                id=_require_str(item, "id", ctx),
                name=_require_str(item, "name", ctx),
                term_id=_require_str(item, "term_id", ctx),
                sql=_require_str(item, "sql", ctx),
                status=_opt_str(item, "status", "draft").strip(),
                description=_opt_str(item, "description", ""),
            )
        )

    doc = OntologyDocument(
        version=version,
        workspace=workspace,
        terms=terms,
        attributes=attributes,
        relationships=relationships,
        metrics=metrics,
    )
    return validate_ontology_document(doc)


def parse_ontology_yaml(yaml_path: str | Path) -> OntologyDocument:
    """Load and validate an ontology YAML, JSON, or TOML file from disk."""
    path = Path(yaml_path)
    if not path.is_file():
        raise FileNotFoundError(f"Ontology YAML file not found: {path}")
    text = path.read_text(encoding="utf-8")
    suffix = path.suffix.lower()
    if suffix == ".json":
        raw = json.loads(text)
    elif suffix == ".toml":
        raw = tomllib.loads(text)
    else:
        raw = miniyaml.safe_load(text)
    return parse_ontology_data(raw)


def validate_ontology_document(doc: OntologyDocument) -> OntologyDocument:
    """Validate structural invariants, enum values, and internal references."""
    term_ids: set[str] = set()
    term_names: set[str] = set()
    for term in doc.terms:
        if not term.id or not term.name:
            raise OntologyValidationError("Every term must have non-empty id and name.")
        if term.id in term_ids:
            raise OntologyValidationError(f"Duplicate term id: {term.id!r}")
        if term.name in term_names:
            raise OntologyValidationError(f"Duplicate term name: {term.name!r}")
        if term.status not in VALID_STATUSES:
            raise OntologyValidationError(
                f"Term {term.id!r} has invalid status {term.status!r}; expected {sorted(VALID_STATUSES)}."
            )
        if not term.tables:
            raise OntologyValidationError(f"Term {term.id!r} must map to at least one physical table.")
        term_ids.add(term.id)
        term_names.add(term.name)

    attr_ids: set[str] = set()
    for attr in doc.attributes:
        if attr.id in attr_ids:
            raise OntologyValidationError(f"Duplicate attribute id: {attr.id!r}")
        if attr.term_id not in term_ids:
            raise OntologyValidationError(
                f"Attribute {attr.id!r} references unknown term_id {attr.term_id!r}."
            )
        if attr.role not in VALID_ROLES:
            raise OntologyValidationError(
                f"Attribute {attr.id!r} has invalid role {attr.role!r}; expected {sorted(VALID_ROLES)}."
            )
        if attr.status not in VALID_STATUSES:
            raise OntologyValidationError(
                f"Attribute {attr.id!r} has invalid status {attr.status!r}; expected {sorted(VALID_STATUSES)}."
            )
        attr_ids.add(attr.id)

    rel_ids: set[str] = set()
    for rel in doc.relationships:
        if rel.id in rel_ids:
            raise OntologyValidationError(f"Duplicate relationship id: {rel.id!r}")
        if rel.cardinality not in VALID_CARDINALITIES:
            raise OntologyValidationError(
                f"Relationship {rel.id!r} has invalid cardinality {rel.cardinality!r}; expected {sorted(VALID_CARDINALITIES)}."
            )
        if rel.status not in VALID_STATUSES:
            raise OntologyValidationError(
                f"Relationship {rel.id!r} has invalid status {rel.status!r}; expected {sorted(VALID_STATUSES)}."
            )
        rel_ids.add(rel.id)

    metric_ids: set[str] = set()
    metric_names: set[str] = set()
    for met in doc.metrics:
        if met.id in metric_ids:
            raise OntologyValidationError(f"Duplicate metric id: {met.id!r}")
        if met.name in metric_names:
            raise OntologyValidationError(f"Duplicate metric name: {met.name!r}")
        if met.term_id not in term_ids:
            raise OntologyValidationError(
                f"Metric {met.id!r} references unknown term_id {met.term_id!r}."
            )
        if met.status not in VALID_STATUSES:
            raise OntologyValidationError(
                f"Metric {met.id!r} has invalid status {met.status!r}; expected {sorted(VALID_STATUSES)}."
            )
        metric_ids.add(met.id)
        metric_names.add(met.name)

    return doc


def ontology_to_dict(doc: OntologyDocument) -> dict[str, Any]:
    """Convert an `OntologyDocument` into a clean YAML-serializable dictionary."""
    out: dict[str, Any] = {
        "version": doc.version,
        "workspace": doc.workspace,
        "terms": [
            {
                "id": t.id,
                "name": t.name,
                "status": t.status,
                "description": t.description,
                "synonyms": list(t.synonyms),
                "tables": list(t.tables),
                **({"term_family": t.term_family} if t.term_family else {}),
            }
            for t in doc.terms
        ],
        "attributes": [
            {
                "id": a.id,
                "term_id": a.term_id,
                "name": a.name,
                "table": a.table,
                "column": a.column,
                "role": a.role,
                "status": a.status,
                "description": a.description,
            }
            for a in doc.attributes
        ],
        "relationships": [
            {
                "id": r.id,
                "source_table": r.source_table,
                "source_column": r.source_column,
                "target_table": r.target_table,
                "target_column": r.target_column,
                "cardinality": r.cardinality,
                "is_default": r.is_default,
                "status": r.status,
                "description": r.description,
                **({"confidence": r.confidence} if r.confidence is not None else {}),
                **({"evidence_summary": r.evidence_summary} if r.evidence_summary else {}),
                **({"repair_sql_hint": r.repair_sql_hint} if r.repair_sql_hint else {}),
            }
            for r in doc.relationships
        ],
        "metrics": [
            {
                "id": m.id,
                "name": m.name,
                "term_id": m.term_id,
                "status": m.status,
                "description": m.description,
                "sql": m.sql,
            }
            for m in doc.metrics
        ],
    }
    return out
