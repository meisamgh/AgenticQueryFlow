"""Bounded LangGraph recovery and database-evidence tools."""

from __future__ import annotations

import asyncio
import calendar
import inspect
import json
import os
import re
from collections.abc import Callable
from time import monotonic, perf_counter
from typing import Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError

from semantic_text2sql.crew_evidence import (
    SpecialistEvidence,
    SpecialistTool,
    active_evidence_reviewer,
    active_specialist_tool,
    build_review_packet,
)
from semantic_text2sql.database import DatabaseRegistry
from semantic_text2sql.dialects import DatabaseDialect
from semantic_text2sql.glossary import BusinessGlossary
from semantic_text2sql.llm import ModelError
from semantic_text2sql.models import (
    ApprovedMetricDefinition,
    CallLedgerEntry,
    DatabaseProfile,
    RecoveryClaim,
    RecoveryToolCall,
    RecoveryTrace,
    RecoveryUsage,
    SchemaInfo,
    SemanticContract,
    SemanticFinding,
    TokenUsage,
)
from semantic_text2sql.ontology import OntologyAdapter, configured_local_ontology
from semantic_text2sql.postgres import PostgresRegistry
from semantic_text2sql.resources import run_diagnostic
from semantic_text2sql.runtime import RequestBudget, RequestBudgetExceeded
from semantic_text2sql.semantic_catalog import schema_fingerprint
from semantic_text2sql.validator import validate_sql, validate_sql_semantics

MAX_RECOVERY_TOOL_CALLS = 3
MAX_RECOVERY_MODEL_CALLS = 4


async def review_unresolved_recovery(
    *, question: str, candidate: str, dialect: DatabaseDialect,
    columns: dict[str, set[str]], context: dict[str, Any],
    contract: dict[str, Any], findings: list[SemanticFinding],
    stage: str, diagnostics: list[dict[str, Any]] | None = None,
    timeout: float | None = None,
    specialist_tool: SpecialistTool | None = None,
) -> tuple[list[str], list[CallLedgerEntry]]:
    """Single advisory handoff; callers retain the existing recovery decision policy."""
    reviewer = active_evidence_reviewer.get()
    if reviewer is None or (timeout is not None and timeout <= 0):
        return [], []
    packet = build_review_packet(
        question=question, candidate=candidate, dialect=dialect, columns=columns,
        context=context, contract=contract, findings=findings, stage=stage,
        diagnostics=diagnostics,
    )
    if packet is None:
        return [], []
    token = active_specialist_tool.set(specialist_tool)
    try:
        return await asyncio.wait_for(reviewer(packet), timeout=timeout)
    except TimeoutError:
        return [], []
    finally:
        active_specialist_tool.reset(token)


class RecoveryState(TypedDict):
    mode: str
    question: str
    failed_sql: str
    failure_code: str
    failure_message: str
    allowed_tables: list[str]
    category: str
    diagnosis_code: str | None
    diagnosis_summary: str | None
    filter_checks: list[dict[str, Any]]
    evidence: list[str]
    tool_calls: list[dict[str, str]]
    requires_human_review: bool


def _verified_alias_candidate(
    candidate: str, dialect: DatabaseDialect, question: str, glossary: BusinessGlossary | None,
    table: str, column: str, value: str,
) -> tuple[str, str] | None:
    if not glossary or not value or len(value) > 160:
        return None
    if not re.search(rf"(?<!\w){re.escape(value)}(?!\w)", question, re.I):
        return None
    options = {canonical for term in glossary.terms if f"{table}.{column}" in term.columns
               for alias, canonical in term.value_aliases.items() if alias == value}
    if len(options) != 1:
        return None
    replacement = next(iter(options))
    if replacement == value or len(replacement) > 160:
        return None
    try:
        tree = parse_one(candidate, read=dialect)
    except SqlglotError:
        return None
    if (not isinstance(tree, exp.Select)
            or any(tree.find(kind) for kind in (exp.Join, exp.CTE, exp.Subquery))):
        return None
    tables = list(tree.find_all(exp.Table))
    where = tree.args.get("where")
    if (len(tables) != 1 or tables[0].name != table or tables[0].db or tables[0].catalog
            or not isinstance(where, exp.Where)):
        return None
    matches = [
        predicate.right for predicate in _split_and(where.this)
        if isinstance(predicate, exp.EQ) and isinstance(predicate.left, exp.Column)
        and predicate.left.name == column
        and predicate.left.table in {"", tables[0].alias_or_name}
        and isinstance(predicate.right, exp.Literal) and predicate.right.is_string
        and predicate.right.this == value
    ]
    if len(matches) != 1:
        return None
    matches[0].replace(exp.Literal.string(replacement))
    return replacement, tree.sql(dialect=dialect)


def _specialist_failure_scope(
    columns: dict[str, set[str]], allowed_tables: list[str],
) -> dict[str, set[str]]:
    allowed = {table.casefold() for table in allowed_tables}
    return {table: fields for table, fields in columns.items() if table.casefold() in allowed}


class RecoveryTools:
    """Capability-scoped tools; the model never receives a database connection."""

    def __init__(
        self,
        database: DatabaseRegistry | PostgresRegistry,
        db_id: str,
        schema: SchemaInfo,
        profile: DatabaseProfile | None,
        *,
        max_rows: int = 20,
        max_database_probes: int = 8,
        max_recovery_seconds: float = 8.0,
        budget: RequestBudget | None = None,
        ontology: OntologyAdapter | None = None,
    ) -> None:
        self.database = database
        self.db_id = db_id
        self.schema = schema
        self.profile = profile
        self.max_rows = min(max_rows, 20)
        self.max_database_probes = min(max(1, max_database_probes), 8)
        self.max_recovery_seconds = min(max(0.1, max_recovery_seconds), 8.0)
        self.request_budget = budget
        self._deadline: float | None = None
        self.budget_exhausted = False
        self._database_probe_count = 0
        self._ontology = ontology

    def begin_recovery(self) -> None:
        self._deadline = monotonic() + self.max_recovery_seconds
        self.budget_exhausted = False
        self._database_probe_count = 0

    def query_ontology(self, query: str, *, allowed_tables: list[str]) -> dict[str, Any]:
        if self.remaining_seconds() <= 0:
            raise TimeoutError("Recovery deadline reached")
        if self._ontology is None:
            self._ontology = configured_local_ontology(self.schema, self.profile)
        allowed = set(allowed_tables) & {table.name for table in self.schema.tables}
        result = self._ontology.lookup(query[:500], allowed_tables=allowed)
        if self.remaining_seconds() <= 0:
            raise TimeoutError("Recovery deadline reached")
        return result

    @property
    def database_probe_count(self) -> int:
        return self._database_probe_count

    def _claim_database_probe(self) -> None:
        if self._database_probe_count >= self.max_database_probes:
            self.budget_exhausted = True
            raise TimeoutError("The recovery database-probe budget is exhausted.")
        if self.request_budget is not None:
            try:
                self.request_budget.claim("database")
            except RequestBudgetExceeded:
                self.budget_exhausted = True
                raise
        self._database_probe_count += 1

    def remaining_seconds(self) -> float:
        if self._deadline is None:
            return self.max_recovery_seconds
        return max(0.0, self._deadline - monotonic())

    def inspect_schema(self, tables: list[str]) -> dict[str, Any]:
        allowed = set(tables)
        selected = [table for table in self.schema.tables if table.name in allowed]
        return {
            "tables": {
                table.name: {
                    "columns": {column.name: column.data_type for column in table.columns},
                    "primary_key": [column.name for column in table.columns if column.primary_key],
                }
                for table in selected
            },
            "relationships": [
                item.model_dump()
                for item in self.schema.relationships
                if item.from_table in allowed and item.to_table in allowed
            ],
        }

    def inspect_schema_rich(
        self, tables: list[str], columns: dict[str, list[str]] | None = None
    ) -> dict[str, Any]:
        """One bounded metadata tool for schema, profiles, grain and relationships."""
        allowed = set(tables)
        requested = columns or {}
        profile_columns = (
            {(item.table, item.column): item for item in self.profile.columns}
            if self.profile
            else {}
        )
        table_profiles = {item.table: item for item in self.profile.tables} if self.profile else {}
        result: dict[str, Any] = {"tables": {}, "relationships": []}
        for table in self.schema.tables:
            if table.name not in allowed:
                continue
            selected = set(requested.get(table.name, []))
            live_columns = (
                table.columns
                if not selected
                else [item for item in table.columns if item.name in selected]
            )
            table_profile = table_profiles.get(table.name)
            result["tables"][table.name] = {
                "grain": table_profile.grain if table_profile else None,
                "primary_key": [item.name for item in table.columns if item.primary_key],
                "columns": {
                    item.name: _rich_column_metadata(
                        item.data_type,
                        item.primary_key,
                        profile_columns.get((table.name, item.name)),
                    )
                    for item in live_columns
                },
            }
        result["relationships"] = [
            item.model_dump()
            for item in self.schema.relationships
            if item.from_table in allowed and item.to_table in allowed
        ]
        return result

    def query_database(
        self, sql: str, *, allowed_tables: list[str],
        allowed_columns: dict[str, set[str]] | None = None, parameters: tuple[Any, ...] = (),
    ) -> dict[str, Any]:
        """Execute one SQLGlot-checked, allowlisted, bounded read-only SELECT probe."""
        validation = validate_sql(
            sql,
            self.schema,
            dialect=self.schema.dialect,
            allowed_tables={item.casefold() for item in allowed_tables},
            allowed_columns=allowed_columns,
        )
        if not validation.valid:
            raise ValueError(f"{validation.code}: {validation.message}")
        tree = parse_one(sql, dialect=self.schema.dialect)
        remaining = self.remaining_seconds()
        if remaining <= 0:
            self.budget_exhausted = True
            raise TimeoutError("The recovery database budget is exhausted.")
        self._claim_database_probe()
        executed_sql = sql if parameters else tree.sql(dialect=self.schema.dialect)
        columns, rows, truncated = self.database.execute(
            self.db_id,
            executed_sql,
            max_rows=self.max_rows,
            timeout_seconds=min(2.0, remaining),
            **({"parameters": parameters} if parameters else {}),
        )
        return {"sql": executed_sql, "columns": columns, "rows": rows, "truncated": truncated}

    def specialist_probe(
        self, table: str, column: str, template: str, value: str = "",
    ) -> dict[str, Any]:
        """Only fixed templates, using a single already-authorized physical column."""
        dialect = self.schema.dialect
        if dialect not in {"sqlite", "postgres"}:
            raise ValueError("Specialist probes currently support SQLite and PostgreSQL.")
        name = exp.to_identifier(column, quoted=True).sql(dialect=dialect)
        relation = exp.to_identifier(table, quoted=True).sql(dialect=dialect)
        parameters: tuple[Any, ...] = ()
        if template in {"exists", "selectivity"}:
            # Validate the SQLGlot placeholder representation, then use the
            # driver's bound-parameter style at the executor boundary.
            placeholder = "%s" if dialect == "postgres" else "?"
            projection = name if template == "exists" else "COUNT(*)"
            query = (
                f"SELECT {projection} FROM {relation} WHERE CAST({name} AS TEXT) = {placeholder}"
            )
            if template == "exists":
                query += " LIMIT 1"
            parameters = (value,)
        elif template == "nulls":
            query = f"SELECT COUNT(*) FROM {relation} WHERE {name} IS NULL"
        elif template == "range":
            query = f"SELECT MIN({name}), MAX({name}) FROM {relation}"
        elif template == "available":
            query = f"SELECT {name} FROM {relation} WHERE {name} IS NOT NULL LIMIT 1"
        else:
            raise ValueError("Unknown diagnostic template.")
        result = self.query_database(
            query, allowed_tables=[table], allowed_columns={table: {column}}, parameters=parameters,
        )
        rows = result["rows"]
        if template in {"exists", "available"}:
            return {"exists": bool(rows)}
        return {"aggregate": rows[0] if rows else []}

    def inspect_values(
        self,
        table: str,
        column: str,
        value: str,
        *,
        allowed_tables: list[str],
        mode: str = "EXACT",
    ) -> dict[str, Any]:
        """Inspect exact existence or perform a separate bounded fuzzy value search."""
        live_table = next((item for item in self.schema.tables if item.name == table), None)
        if live_table is None or table not in set(allowed_tables):
            raise ValueError("The requested table is not authorized for recovery.")
        if column not in {item.name for item in live_table.columns}:
            raise ValueError("The requested column does not exist in the authorized table.")
        normalized_mode = mode.upper()
        if normalized_mode not in {"EXACT", "SEARCH"}:
            raise ValueError("inspect_values mode must be EXACT or SEARCH.")
        escaped = value.replace("'", "''")
        operator = "=" if normalized_mode == "EXACT" else "LIKE"
        sql_value = escaped if normalized_mode == "EXACT" else f"%{escaped}%"
        sql = (
            f'SELECT DISTINCT "{column}" FROM "{table}" '
            f"WHERE LOWER(CAST(\"{column}\" AS TEXT)) {operator} LOWER('{sql_value}') LIMIT 10"
        )
        if self.schema.dialect not in {"sqlite", "postgres"}:
            sql = parse_one(sql, read="postgres").sql(dialect=self.schema.dialect)
        result = self.query_database(sql, allowed_tables=allowed_tables)
        return {
            "evidence_type": "VALUE_PROBE",
            "table": table,
            "column": column,
            "value": value,
            "mode": normalized_mode,
            "exact_match": bool(result["rows"]) if normalized_mode == "EXACT" else None,
            **result,
        }

    def scoped_specialist(
        self, *, question: str, candidate: str, columns: dict[str, set[str]],
        glossary: BusinessGlossary | None, findings: list[SpecialistEvidence],
    ) -> SpecialistTool:
        """Bind tools to a request's verified scope; no model-supplied SQL or datasource."""
        scope = {
            table.name: {col.name for col in table.columns
                         if col.name.casefold() in columns[table.name.casefold()]}
            for table in self.schema.tables if table.name.casefold() in columns
        }
        calls = asyncio.Lock()
        seen: set[tuple[str, tuple[tuple[str, str], ...]]] = set()

        async def invoke(tool: str, args: dict[str, str]) -> SpecialistEvidence:
            async with calls:
                key = (tool, tuple(sorted(args.items())))
                if key in seen or len(seen) >= 3 or self.remaining_seconds() <= 0:
                    raise ValueError("Specialist evidence limit reached or request repeated.")
                seen.add(key)
                return await run_diagnostic(run, tool, args)

        def run(tool: str, args: dict[str, str]) -> SpecialistEvidence:
            finding: dict[str, Any]
            table, column = args.get("table", ""), args.get("column", "")
            if tool in {"definitions", "relationships"}:
                result = self.query_ontology(
                    question if tool == "definitions" else "relationship",
                    allowed_tables=list(scope),
                )
                if tool == "definitions":
                    approved = [
                        {"id": metric["id"], "formula": metric["formula"],
                         "catalog_version": result.get("catalog_version"),
                         "source_relation": metric["source_relation"]}
                        for metric in result.get("metrics", [])
                        if metric.get("required_fields")
                        and all(field.rsplit(".", 1)[-1] in scope.get(
                            metric["source_relation"], set())
                            for field in metric["required_fields"])
                    ]
                    # Do not expose a free-form formula from a partially authorized relation.
                    complete = {
                        item.name for item in self.schema.tables
                        if {col.name for col in item.columns} <= scope.get(item.name, set())
                    }
                    terms = [
                        {"term": item.term, "definition": item.definition[:500]}
                        for item in (glossary.terms if glossary else [])
                        if item.columns and all(
                            field.rsplit(".", 1)[0] in complete
                            for field in item.columns
                        ) and re.search(rf"(?<!\w){re.escape(item.term)}(?!\w)", question, re.I)
                    ][:4]
                    finding = {"approved_metrics": approved,
                               "glossary_terms": terms}
                else:
                    finding = {"relationships": [
                        edge for edge in result.get("relationship_definitions", [])
                        if edge.get("authoritative")
                        and edge["facts"].get("child_columns")
                        and edge["facts"].get("parent_columns")
                        and set(edge["facts"]["child_columns"]) <= scope.get(
                            edge["source"].removeprefix("table:"), set())
                        and set(edge["facts"]["parent_columns"]) <= scope.get(
                            edge["target"].removeprefix("table:"), set())
                    ]}
                finding["snapshot_id"] = result.get("snapshot_id")
                finding["schema_fingerprint"] = result.get("schema_fingerprint")
                observation = SpecialistEvidence(
                    specialist="Business Analyst" if tool == "definitions" else "Schema Expert",
                    tool=tool, datasource=self.db_id, source="scoped semantic catalog",
                    finding=finding,
                )
                findings.append(observation)
                return observation
            if column not in scope.get(table, set()):
                raise ValueError("Column is outside the verified specialist scope.")
            if tool == "resolve_filter_value":
                value = args.get("value", "")
                mapped = _verified_alias_candidate(candidate, self.schema.dialect, question,
                                                   glossary, table, column, value)
                if mapped is None:
                    raise ValueError("No unambiguous scoped mapping matches the original filter.")
                replacement, revised_sql = mapped
                original_exists = self.specialist_probe(table, column, "exists", value)["exists"]
                exists = (
                    not original_exists
                    and self.specialist_probe(table, column, "exists", replacement)["exists"]
                )
                finding = {
                    "canonical_value_exists": exists, "original_value_exists": original_exists,
                }
                if exists and not original_exists:
                    finding["replacement_sql"] = revised_sql
            else:
                value = args.get("value", "")
                if len(value) > 160:
                    raise ValueError("Diagnostic lookup value exceeds the permitted size.")
                if tool == "range" and not any(
                    item["column"] == f"{table}.{column}"
                    for item in self.inspect_temporal_coverage([table])
                ):
                    raise ValueError("Temporal coverage requires a profiled temporal column.")
                finding = self.specialist_probe(table, column, tool, value)
            observation = SpecialistEvidence(
                specialist="Data Expert", tool=tool, datasource=self.db_id,
                source="bounded live database probe", table=table, column=column, finding=finding,
            )
            findings.append(observation)
            # The revised SQL stays in the server-side policy, not the model or event store.
            return observation.model_copy(update={"finding": {
                key: value for key, value in finding.items() if key != "replacement_sql"
            }})

        return invoke


    def inspect_profiles(self, tables: list[str]) -> list[dict[str, Any]]:
        if self.profile is None:
            return []
        allowed = set(tables)
        return [
            {
                "column": f"{item.table}.{item.column}",
                "semantic_type": item.semantic_type,
                "observed_format": item.observed_format,
                "observed_nulls": item.null_count > 0,
                "examples": item.examples[:3],
                "top_values": [value.value for value in item.top_values[:5]],
            }
            for item in self.profile.columns
            if item.table in allowed
            and (item.observed_format or item.examples or item.top_values or item.null_count)
        ][:20]

    def inspect_temporal_coverage(self, tables: list[str]) -> list[dict[str, Any]]:
        """Return verified storage format and bounds for date columns in allowed tables."""
        if self.profile is None:
            return []
        allowed = set(tables)
        return [
            {
                "column": f"{item.table}.{item.column}",
                "observed_format": item.observed_format,
                "minimum": item.minimum,
                "maximum": item.maximum,
                "range_exact": item.range_exact,
            }
            for item in self.profile.columns
            if item.table in allowed
            and item.semantic_type in {"date", "datetime"}
            and (item.observed_format or item.minimum or item.maximum)
        ][:10]

    def sample_values(
        self, table: str, column: str, *, allowed_tables: list[str]
    ) -> dict[str, Any]:
        live_table = next((item for item in self.schema.tables if item.name == table), None)
        if live_table is None or table not in set(allowed_tables):
            raise ValueError("Table is outside the recovery allowlist.")
        if column not in {item.name for item in live_table.columns}:
            raise ValueError("Column is outside the recovery allowlist.")
        dialect = self.schema.dialect
        query = (
            exp.select(exp.Distinct(expressions=[exp.column(column)]))
            .from_(exp.to_table(table))
            .where(exp.column(column).is_(exp.null()).not_())
            .limit(self.max_rows)
            .sql(dialect=dialect)
        )
        columns, rows, truncated = self.database.execute(self.db_id, query, max_rows=self.max_rows)
        return {"columns": columns, "rows": rows, "truncated": truncated}

    def inspect_filters(self, sql: str, *, allowed_tables: list[str]) -> list[dict[str, Any]]:
        """Enumerate every explicit SQL filter with bounded profile evidence."""
        try:
            tree = parse_one(sql, dialect=self.schema.dialect)
        except Exception:
            return []
        allowed = set(allowed_tables)
        aliases = {
            table.alias_or_name: table.name
            for table in tree.find_all(exp.Table)
            if table.name in allowed
        }
        profiles = (
            {(item.table, item.column): item for item in self.profile.columns}
            if self.profile
            else {}
        )
        predicates: list[dict[str, Any]] = []
        filter_types = (
            exp.EQ,
            exp.NEQ,
            exp.GT,
            exp.GTE,
            exp.LT,
            exp.LTE,
            exp.In,
            exp.Between,
            exp.Like,
            exp.ILike,
            exp.Is,
        )
        for where in tree.find_all(exp.Where):
            for predicate in where.walk():
                if not isinstance(predicate, filter_types):
                    continue
                columns = list(predicate.find_all(exp.Column))
                if not columns:
                    continue
                column_evidence: list[dict[str, Any]] = []
                for column in columns:
                    table = aliases.get(column.table, column.table)
                    if table and table not in allowed:
                        # Aliases are still useful in the trace, but never authorize a new table.
                        profile = None
                    else:
                        candidates = [
                            item
                            for (profile_table, profile_column), item in profiles.items()
                            if profile_column == column.name
                            and (not table or profile_table == table)
                            and profile_table in allowed
                        ]
                        profile = candidates[0] if len(candidates) == 1 else None
                    column_evidence.append(
                        {
                            "column": column.sql(dialect=self.schema.dialect),
                            "semantic_type": profile.semantic_type if profile else None,
                            "observed_format": profile.observed_format if profile else None,
                            "observed_nulls": profile.null_count > 0 if profile else None,
                            "domain_complete": bool(profile and profile.allowed_values),
                            "known_values": (
                                profile.allowed_values[:20]
                                if profile and profile.allowed_values
                                else [value.value for value in profile.top_values[:5]]
                                if profile
                                else []
                            ),
                        }
                    )
                predicates.append(
                    {
                        "expression": predicate.sql(dialect=self.schema.dialect),
                        "plain_language": _plain_filter(predicate),
                        "columns": column_evidence,
                        "literals": [literal.this for literal in predicate.find_all(exp.Literal)],
                    }
                )
        # Nested predicates can repeat; preserve order while deduplicating exact expressions.
        unique: dict[str, dict[str, Any]] = {}
        for item in predicates:
            unique.setdefault(item["expression"], item)
        return list(unique.values())[:20]

    def probe_filter_counts(self, sql: str, *, allowed_tables: list[str]) -> list[dict[str, Any]]:
        """Run one bounded count probe per top-level AND filter."""
        validation = validate_sql(
            sql, self.schema, dialect=self.schema.dialect, allowed_tables=set(allowed_tables),
        )
        if not validation.valid:
            return []
        try:
            tree = parse_one(sql, dialect=self.schema.dialect)
        except Exception:
            return []
        select = tree if isinstance(tree, exp.Select) else None
        if select is None or select.args.get("where") is None:
            return []
        context_limited = any(tree.find(kind) for kind in (exp.Join, exp.CTE, exp.Subquery))
        all_predicates = _split_and(select.args["where"].this)
        predicates = all_predicates[: self.max_database_probes]
        if len(all_predicates) > self.max_database_probes:
            self.budget_exhausted = True
        checks: list[dict[str, Any]] = []
        for predicate in predicates:
            remaining = self.remaining_seconds()
            if remaining <= 0:
                self.budget_exhausted = True
                break
            probe_tree = tree.copy()
            probe_select = (
                probe_tree if isinstance(probe_tree, exp.Select) else probe_tree.find(exp.Select)
            )
            if probe_select is None:
                continue
            probe_select.set(
                "expressions",
                [exp.alias_(exp.Count(this=exp.Star()), "match_count")],
            )
            probe_select.set("where", exp.Where(this=predicate.copy()))
            for clause in ("group", "having", "qualify", "order", "limit", "offset"):
                probe_select.set(clause, None)
            probe_select.set("distinct", None)
            probe_sql = probe_tree.sql(dialect=self.schema.dialect)
            try:
                result = self.query_database(probe_sql, allowed_tables=allowed_tables)
                rows = result["rows"]
                if (result["truncated"] or len(rows) != 1 or len(rows[0]) != 1
                        or type(rows[0][0]) is not int or rows[0][0] < 0):
                    raise ValueError("Filter probe did not return one verified nonnegative count.")
                count = rows[0][0]
                subject_kind = _filter_subject_kind(predicate)
                checks.append(
                    {
                        "filter": predicate.sql(dialect=self.schema.dialect),
                        "plain_language": _plain_filter(predicate),
                        "subject_kind": subject_kind,
                        "no_match_explanation": (
                            "No rows match this filter within the query's joined or derived data. "
                            "This does not establish that the record is absent from the database."
                            if count == 0 and context_limited else
                            _no_match_explanation(predicate, subject_kind) if count == 0 else None
                        ),
                        "match_count": count,
                        "status": "MATCH" if count > 0 else "NO_MATCH",
                    }
                )
            except Exception as exc:
                checks.append(
                    {
                        "filter": predicate.sql(dialect=self.schema.dialect),
                        "plain_language": _plain_filter(predicate),
                        "match_count": None,
                        "status": "PROBE_FAILED",
                        "error": str(exc)[:200],
                    }
                )
        return checks


class RecoveryCoordinator:
    """A deterministic controller expressed as a bounded LangGraph."""

    def __init__(self, tools: RecoveryTools) -> None:
        self.tools = tools
        graph = StateGraph(RecoveryState)
        graph.add_node("classify", self._classify)
        graph.add_node("gather", self._gather)
        graph.add_edge(START, "classify")
        graph.add_edge("classify", "gather")
        graph.add_edge("gather", END)
        self.graph = graph.compile()

    def investigate(
        self,
        *,
        question: str,
        failed_sql: str,
        failure_code: str,
        failure_message: str,
        allowed_tables: list[str],
        mode: str = "FAILURE",
        reset_budget: bool = True,
    ) -> RecoveryTrace:
        started = perf_counter()
        if reset_budget:
            self.tools.begin_recovery()
        result = self.graph.invoke(
            RecoveryState(
                mode=mode,
                question=question,
                failed_sql=failed_sql,
                failure_code=failure_code,
                failure_message=failure_message,
                allowed_tables=allowed_tables,
                category="sql",
                diagnosis_code=None,
                diagnosis_summary=None,
                filter_checks=[],
                evidence=[],
                tool_calls=[],
                requires_human_review=False,
            )
        )
        return RecoveryTrace(
            mode=mode,  # type: ignore[arg-type]
            failure_code=failure_code,
            failure_category=result["category"],
            diagnosis_code=result["diagnosis_code"],
            diagnosis_summary=result["diagnosis_summary"],
            filter_checks=result["filter_checks"],
            usage=RecoveryUsage(
                llm_calls=0,
                database_probe_count=self.tools.database_probe_count,
                latency_ms=round((perf_counter() - started) * 1_000),
                max_tool_calls=MAX_RECOVERY_TOOL_CALLS,
                max_database_probes=self.tools.max_database_probes,
                max_recovery_ms=round(self.tools.max_recovery_seconds * 1_000),
                budget_exhausted=self.tools.budget_exhausted,
                estimated_llm_cost_usd=0.0,
            ),
            evidence=result["evidence"],
            tool_calls=[RecoveryToolCall.model_validate(item) for item in result["tool_calls"]],
            requires_human_review=result["requires_human_review"],
        )

    async def ainvestigate(
        self,
        *,
        question: str,
        failed_sql: str,
        failure_code: str,
        failure_message: str,
        allowed_tables: list[str],
        mode: str = "FAILURE",
        completer: Any | None = None,
        provider: str | None = None,
        model: str | None = None,
        budget: RequestBudget | None = None,
        progress: Callable[[str], None] | None = None,
        specialist_columns: dict[str, set[str]] | None = None,
        glossary: BusinessGlossary | None = None,
    ) -> RecoveryTrace:
        """Run one bounded agent with two tools; fall back to deterministic recovery."""

        async def fallback() -> RecoveryTrace:
            if progress:
                progress("recovery_checks")
            trace = await run_diagnostic(
                self.investigate,
                question=question,
                failed_sql=failed_sql,
                failure_code=failure_code,
                failure_message=failure_message,
                allowed_tables=allowed_tables,
                mode=mode,
                reset_budget=False,
            )
            scoped_columns = _specialist_failure_scope(specialist_columns or {}, allowed_tables)
            # Only add advisory context after inconclusive diagnostics. Never
            # reinterpret a verified absence or a deterministic diagnosis.
            mapping_gap = (
                mode in {"ZERO_RESULT", "NULL_RESULT"} and bool(scoped_columns)
                and trace.diagnosis_code in {"FILTER_NO_MATCH", "FILTER_VALUE_NOT_FOUND"}
                and glossary is not None
                and any(
                    _verified_alias_candidate(
                        failed_sql, self.tools.schema.dialect, question,
                        glossary, table, column, alias,
                    )
                    for table, columns in scoped_columns.items() for column in columns
                    for term in glossary.terms if f"{table}.{column}" in term.columns
                    for alias in term.value_aliases
                )
            )
            if ((trace.diagnosis_code and not mapping_gap) or trace.agent_action
                    or trace.failure_category in {"provider", "safety"}
                    or (mode == "FAILURE" and failure_code != "DATABASE_ERROR")
                    or self.tools.remaining_seconds() <= 0):
                return trace
            observations: list[SpecialistEvidence] = []
            specialist_tool = self.tools.scoped_specialist(
                question=question, candidate=failed_sql, columns=scoped_columns,
                glossary=glossary, findings=observations,
            ) if scoped_columns else None
            notes, ledger = await review_unresolved_recovery(
                question=question, candidate=failed_sql, dialect=self.tools.schema.dialect,
                columns=scoped_columns,
                context={}, contract={}, stage="recovery",
                diagnostics=[{"tool": tool.tool, "evidence_id": tool.evidence_id}
                             for tool in trace.tool_calls[:8]],
                timeout=self.tools.remaining_seconds(),
                specialist_tool=specialist_tool,
                findings=[SemanticFinding(status="UNRESOLVED", code="RECOVERY_UNRESOLVED",
                                          evidence="Existing diagnostics were inconclusive.")],
            )
            replacements = {item.finding["replacement_sql"] for item in observations
                            if item.tool == "resolve_filter_value"
                            and item.finding.get("canonical_value_exists") is True
                            and "replacement_sql" in item.finding}
            update: dict[str, Any] = {}
            if len(replacements) == 1 and self.tools.remaining_seconds() > 0:
                update = {
                    "agent_action": "REPAIR", "diagnosis_code": "VERIFIED_FILTER_MAPPING",
                    "diagnosis_summary": "A verified representation of the requested value exists.",
                    "repair_instruction": "Apply the verified literal-only filter correction.",
                    "repair_applicability": "SUPPORTED", "requires_human_review": False,
                    "verified_replacement_sql": replacements.pop(),
                }
            return trace.model_copy(update={
                **update,
                "usage": trace.usage.model_copy(update={
                    "database_probe_count": self.tools.database_probe_count,
                }),
                "tool_calls": [*trace.tool_calls, *[
                    RecoveryToolCall(tool=item.tool, purpose="Investigate a verified scope",
                                     result_summary=item.source, evidence_id=item.evidence_id)
                    for item in observations
                ]][:6],
                "evidence": [*trace.evidence, *[
                    f"{item.evidence_id}: {item.tool} ({item.source})"
                    for item in observations
                ], *[
                    f"Unverified collaboration advice; do not change requirements: {note}"
                    for note in notes[:5]
                ]][:20],
                "call_ledger": [*trace.call_ledger, *ledger][:16],
            })

        self.tools.begin_recovery()
        category = _failure_category(mode, failure_code, failure_message)
        if completer is None or model is None or category in {"provider", "safety"}:
            return await fallback()
        observations: list[dict[str, Any]] = []
        calls: list[RecoveryToolCall] = []
        total_usage = TokenUsage(input_tokens=0, output_tokens=0)
        model_ledger: list[CallLedgerEntry] = []
        attempted_model_calls = 0
        started = perf_counter()

        async def fallback_with_agent_usage() -> RecoveryTrace:
            trace = await fallback()
            agent_evidence = [
                f"{item['evidence_id']} {item['tool']}: {item['result']}"
                for item in observations
            ]
            return trace.model_copy(
                update={
                    "usage": trace.usage.model_copy(
                        update={
                            "llm_calls": attempted_model_calls,
                            "token_usage": total_usage,
                            "estimated_llm_cost_usd": (None if attempted_model_calls else 0.0),
                            "database_probe_count": self.tools.database_probe_count,
                            "latency_ms": round((perf_counter() - started) * 1_000),
                        }
                    ),
                    "tool_calls": [*calls, *trace.tool_calls],
                    "call_ledger": [*model_ledger, *trace.call_ledger][:16],
                    "evidence": [*agent_evidence, *trace.evidence],
                }
            )

        try:
            detailed = getattr(completer, "complete_detailed", None)
            if not callable(detailed):
                return await fallback()
            for model_call in range(MAX_RECOVERY_MODEL_CALLS):
                if progress:
                    progress("recovery_reasoning")
                prompt = _agent_recovery_prompt(
                    question,
                    failed_sql,
                    failure_code,
                    failure_message,
                    allowed_tables,
                    observations,
                )
                # Select the compatibility signature before calling. An internal
                # provider TypeError is a failed call, never permission to retry
                # with different arguments (or consume an unreported second call).
                arguments_for_call: tuple[object, ...] = (provider, model, prompt)
                call_signature = inspect.signature(detailed)
                try:
                    call_signature.bind(*arguments_for_call)
                except TypeError:
                    arguments_for_call = (model, prompt)
                    call_signature.bind(*arguments_for_call)
                if budget is not None:
                    await budget.reserve("model")
                attempted_model_calls += 1
                call_started = perf_counter()
                call_status: Literal["FAILED", "SUCCEEDED", "CANCELLED"] = "FAILED"
                call_usage = TokenUsage()
                try:
                    raw, usage = await asyncio.wait_for(
                        detailed(*arguments_for_call),
                        timeout=max(0.001, min(
                            self.tools.remaining_seconds(),
                            budget.remaining() if budget else self.tools.remaining_seconds(),
                        )),
                    )
                    call_usage = usage if isinstance(usage, TokenUsage) else TokenUsage()
                    if budget is not None:
                        await budget.record_tokens(
                            call_usage.input_tokens, call_usage.output_tokens,
                        )
                    call_status = "SUCCEEDED"
                except ModelError as exc:
                    call_usage = exc.usage
                    raise
                except asyncio.CancelledError:
                    call_status = "CANCELLED"
                    raise
                finally:
                    model_ledger.append(CallLedgerEntry(
                        component=f"recovery_reasoning_{attempted_model_calls}",
                        kind="MODEL", status=call_status, task="recovery",
                        provider=provider, requested_model=model,
                        input_tokens=call_usage.input_tokens,
                        output_tokens=call_usage.output_tokens,
                        retry_count=call_usage.provider_retries,
                        latency_ms=round((perf_counter() - call_started) * 1_000),
                    ))
                if isinstance(usage, TokenUsage):
                    total_usage = TokenUsage(
                        input_tokens=(total_usage.input_tokens or 0) + (usage.input_tokens or 0),
                        output_tokens=(total_usage.output_tokens or 0) + (usage.output_tokens or 0),
                        cache_read_tokens=(total_usage.cache_read_tokens or 0)
                        + (usage.cache_read_tokens or 0),
                        cache_creation_tokens=(total_usage.cache_creation_tokens or 0)
                        + (usage.cache_creation_tokens or 0),
                        provider_retries=total_usage.provider_retries + usage.provider_retries,
                    )
                payload = json.loads(_strip_json_fence(raw))
                action = str(payload.get("action") or "").upper()
                if action in {"REPAIR", "INFORM", "ESCALATE"}:
                    if progress:
                        progress("recovery_decision")
                    diagnosis = str(payload.get("diagnosis") or "").strip()
                    if not diagnosis:
                        return await fallback_with_agent_usage()
                    claims = _validated_claims(
                        payload.get("claims"),
                        observations,
                        expected_db_id=self.tools.db_id,
                        expected_schema_fingerprint=schema_fingerprint(self.tools.schema),
                        require_tool_evidence=(
                            category in {"data_grounding", "correctness"}
                            and action in {"REPAIR", "INFORM"}
                        ),
                    )
                    if action in {"REPAIR", "INFORM"} and not claims:
                        return await fallback_with_agent_usage()
                    applicability = "NOT_REQUESTED"
                    ontology_metrics = []
                    for claim in claims:
                        if claim.claim_type != "METRIC_DEFINITION":
                            continue
                        for observation in observations:
                            if observation["evidence_id"] not in claim.evidence_ids:
                                continue
                            for metric in observation.get("result", {}).get("metrics", []):
                                if (metric.get("id") == claim.metric_id
                                        and metric.get("formula") == claim.value
                                        and metric.get("source_relation") == claim.table):
                                    ontology_metrics.append(ApprovedMetricDefinition(
                                        id=metric["id"], formula=metric["formula"],
                                        source_relation=metric["source_relation"],
                                        required_fields=metric.get("required_fields", []),
                                        mandatory_filters=metric.get("mandatory_filters", []),
                                        catalog_identity=metric.get("catalog_identity"),
                                        catalog_version=metric.get("catalog_version"),
                                    ))
                    if action == "REPAIR" and any(
                        claim.claim_type == "METRIC_DEFINITION" for claim in claims
                    ):
                        applicability = ("SUPPORTED" if ontology_repair_supported(
                            failed_sql, claims, self.tools.schema) else "UNSUPPORTED")
                        if applicability == "UNSUPPORTED":
                            action = "ESCALATE"
                            diagnosis = ("The approved definition is available, "
                                         "but a safe correction "
                                         "cannot be verified from the current evidence.")
                            payload["repair_instruction"] = None
                    base = RecoveryTrace(
                        mode=mode,  # type: ignore[arg-type]
                        failure_code=failure_code,
                        failure_category=category,
                    )
                    return base.model_copy(
                        update={
                            "agent_diagnosis": diagnosis[:1_000],
                            "agent_confidence": max(
                                0.0, min(float(payload.get("confidence", 0.0)), 1.0)
                            ),
                            "agent_action": action,
                            "repair_applicability": applicability,
                            "ontology_metrics": ontology_metrics[:4],
                            "repair_instruction": (
                                str(payload.get("repair_instruction") or "")[:1_000] or None
                            ),
                            "diagnosis_summary": diagnosis[:1_000],
                            "evidence": [
                                f"failure-1 {failure_code}: {failure_message}",
                                *[
                                    f"{item['evidence_id']} {item['tool']}: {item['result']}"
                                    for item in observations
                                ],
                            ],
                            "claims": claims,
                            "call_ledger": model_ledger,
                            "tool_calls": calls,
                            "requires_human_review": action == "ESCALATE",
                            "usage": RecoveryUsage(
                                llm_calls=model_call + 1,
                                token_usage=total_usage,
                                database_probe_count=self.tools.database_probe_count,
                                latency_ms=round((perf_counter() - started) * 1_000),
                                max_tool_calls=MAX_RECOVERY_TOOL_CALLS,
                                max_database_probes=self.tools.max_database_probes,
                                max_recovery_ms=round(self.tools.max_recovery_seconds * 1_000),
                                budget_exhausted=self.tools.budget_exhausted,
                                estimated_llm_cost_usd=None,
                            ),
                        }
                    )
                if action != "CALL_TOOL" or len(calls) >= MAX_RECOVERY_TOOL_CALLS:
                    return await fallback_with_agent_usage()
                tool = str(payload.get("tool") or "")
                arguments = payload.get("arguments") or {}
                if tool == "inspect_schema":
                    if progress:
                        progress("recovery_schema")
                    requested_tables = [
                        item
                        for item in arguments.get("tables", allowed_tables)
                        if item in allowed_tables
                    ]
                    result = self.tools.inspect_schema_rich(
                        requested_tables, arguments.get("columns")
                    )
                elif tool == "inspect_values":
                    if progress:
                        progress("recovery_values")
                    result = await run_diagnostic(
                        self.tools.inspect_values,
                        str(arguments.get("table") or ""),
                        str(arguments.get("column") or ""),
                        str(arguments.get("value") or arguments.get("search") or ""),
                        allowed_tables=allowed_tables,
                        mode=str(arguments.get("mode") or "EXACT"),
                    )
                elif tool == "query_database":
                    if progress:
                        progress("recovery_probe")
                    result = await run_diagnostic(
                        self.tools.query_database,
                        str(arguments.get("sql") or ""),
                        allowed_tables=allowed_tables,
                    )
                elif tool == "query_ontology" and ontology_recovery_allowed(failure_code):
                    result = await asyncio.wait_for(run_diagnostic(
                        self.tools.query_ontology, str(arguments.get("query") or question),
                        allowed_tables=allowed_tables),
                        timeout=max(.01, self.tools.remaining_seconds()))
                else:
                    return await fallback_with_agent_usage()
                purpose = str(payload.get("purpose") or "Gather verified recovery evidence.")
                evidence_id = f"observation-{len(observations) + 1}"
                observations.append(
                    {"evidence_id": evidence_id, "tool": tool, "result": result}
                )
                calls.append(
                    RecoveryToolCall(
                        tool=tool,
                        purpose=purpose[:500],
                        result_summary=f"Returned bounded {tool} evidence.",
                        evidence_id=evidence_id,
                    )
                )
                absent_key = _verified_absent_requested_key(
                    question, failed_sql, self.tools.schema, tool, result
                ) if mode == "ZERO_RESULT" else None
                if absent_key is not None:
                    table, column, value = absent_key
                    diagnosis = (
                        f"Customer ID {value} is not in the {table} table."
                        if column.casefold() == "customerid"
                        else f"{column} {value} is not in the {table} table."
                    )
                    if progress:
                        progress("recovery_decision")
                    return RecoveryTrace(
                        mode="ZERO_RESULT",
                        failure_code=failure_code,
                        failure_category=category,
                        diagnosis_code="REQUESTED_KEY_ABSENT",
                        diagnosis_summary=diagnosis,
                        agent_diagnosis=diagnosis,
                        agent_confidence=1.0,
                        agent_action="INFORM",
                        claims=[RecoveryClaim(
                            claim_type="VALUE_ABSENT", statement=diagnosis,
                            evidence_ids=[evidence_id], table=table,
                            column=column, value=value,
                        )],
                        call_ledger=model_ledger,
                        tool_calls=calls,
                        evidence=[
                            f"failure-1 {failure_code}: {failure_message}",
                            f"{evidence_id} {tool}: {result}",
                        ],
                        usage=RecoveryUsage(
                            llm_calls=attempted_model_calls,
                            token_usage=total_usage,
                            database_probe_count=self.tools.database_probe_count,
                            latency_ms=round((perf_counter() - started) * 1_000),
                            max_tool_calls=MAX_RECOVERY_TOOL_CALLS,
                            max_database_probes=self.tools.max_database_probes,
                            max_recovery_ms=round(self.tools.max_recovery_seconds * 1_000),
                            budget_exhausted=self.tools.budget_exhausted,
                            estimated_llm_cost_usd=None,
                        ),
                    )
        except json.JSONDecodeError:
            if model_ledger:
                model_ledger[-1] = model_ledger[-1].model_copy(update={
                    "status": "FAILED", "validation_issues": ["RECOVERY_RESPONSE_INVALID_JSON"],
                })
            return await fallback_with_agent_usage()
        except ModelError as exc:
            total_usage = TokenUsage(
                input_tokens=(total_usage.input_tokens or 0) + (exc.usage.input_tokens or 0),
                output_tokens=(total_usage.output_tokens or 0) + (exc.usage.output_tokens or 0),
                cache_read_tokens=(total_usage.cache_read_tokens or 0)
                + (exc.usage.cache_read_tokens or 0),
                cache_creation_tokens=(total_usage.cache_creation_tokens or 0)
                + (exc.usage.cache_creation_tokens or 0),
                provider_retries=total_usage.provider_retries + exc.usage.provider_retries,
            )
            return await fallback_with_agent_usage()
        except Exception:
            return await fallback_with_agent_usage()
        return await fallback_with_agent_usage()

    def _classify(self, state: RecoveryState) -> dict[str, Any]:
        return {
            "category": _failure_category(
                state["mode"], state["failure_code"], state["failure_message"]
            )
        }

    def _gather(self, state: RecoveryState) -> dict[str, Any]:
        evidence = [f"Failure {state['failure_code']}: {state['failure_message']}"]
        calls: list[dict[str, str]] = []
        filters: list[dict[str, Any]] = []
        if state["category"] in {"schema", "data_grounding", "correctness"} and len(calls) < 6:
            schema = self.tools.inspect_schema(state["allowed_tables"])
            evidence.append(f"Verified schema: {schema}")
            calls.append(
                {
                    "tool": "inspect_schema",
                    "purpose": "Verify referenced schema after the failed attempt.",
                    "result_summary": f"Inspected {len(schema['tables'])} allowed tables.",
                }
            )
        if state["category"] in {"data_grounding", "correctness"} and len(calls) < 6:
            profiles = self.tools.inspect_profiles(state["allowed_tables"])
            evidence.append(f"Relevant column profiles: {profiles}")
            calls.append(
                {
                    "tool": "inspect_column",
                    "purpose": "Verify date, value, and NULL representations.",
                    "result_summary": f"Returned {len(profiles)} bounded profile entries.",
                }
            )
        if state["category"] in {"data_grounding", "correctness"} and len(calls) < 6:
            temporal = self.tools.inspect_temporal_coverage(state["allowed_tables"])
            if temporal:
                evidence.append(f"Verified temporal coverage: {temporal}")
                calls.append(
                    {
                        "tool": "inspect_temporal_coverage",
                        "purpose": (
                            "Compare requested periods with observed date formats and bounds."
                        ),
                        "result_summary": f"Returned coverage for {len(temporal)} date columns.",
                    }
                )
        if (
            state["mode"] in {"ZERO_RESULT", "NULL_RESULT", "FILTER", "CORRECTNESS"}
            and len(calls) < 6
        ):
            filters = self.tools.inspect_filters(
                state["failed_sql"], allowed_tables=state["allowed_tables"]
            )
            evidence.append(f"All explicit SQL filters: {filters}")
            calls.append(
                {
                    "tool": "inspect_filters",
                    "purpose": "Check every explicit filter and its grounded column evidence.",
                    "result_summary": f"Inspected {len(filters)} distinct filter predicates.",
                }
            )
        filter_checks: list[dict[str, Any]] = []
        if state["mode"] in {"ZERO_RESULT", "NULL_RESULT", "FILTER"} and len(calls) < 6:
            filter_checks = self.tools.probe_filter_counts(
                state["failed_sql"], allowed_tables=state["allowed_tables"]
            )
            evidence.append(f"Independent filter counts: {filter_checks}")
            calls.append(
                {
                    "tool": "probe_filter_counts",
                    "purpose": "Test each top-level filter independently with a bounded SELECT.",
                    "result_summary": f"Probed {len(filter_checks)} filters with a 2 second limit.",
                }
            )
        diagnosis_code, diagnosis_summary = _diagnose(
            mode=state["mode"],
            sql=state["failed_sql"],
            filters=filters,
            checks=filter_checks,
        )
        if diagnosis_code:
            evidence.append(f"Diagnosis {diagnosis_code}: {diagnosis_summary}")
        return {
            "evidence": evidence,
            "tool_calls": calls,
            "requires_human_review": state["category"] == "provider"
            or state["mode"] in {"ZERO_RESULT", "NULL_RESULT", "FILTER"},
            "diagnosis_code": diagnosis_code,
            "diagnosis_summary": diagnosis_summary,
            "filter_checks": filter_checks,
        }


def recovery_feedback(trace: RecoveryTrace) -> str:
    evidence = "\n".join(f"- {item}" for item in trace.evidence)
    instruction = (
        f"\nAgent repair instruction: {trace.repair_instruction}"
        if trace.agent_action == "REPAIR" and trace.repair_instruction
        else ""
    )
    return (
        "Bounded recovery was activated after the first failure. Fix only the diagnosed "
        "violation while preserving the original question and grounded context.\n"
        + evidence
        + instruction
    )


def _failure_category(mode: str, failure_code: str, failure_message: str) -> str:
    if mode in {"ZERO_RESULT", "NULL_RESULT", "FILTER"}:
        return "data_grounding"
    if mode == "CORRECTNESS":
        return "correctness"
    text = f"{failure_code} {failure_message}".casefold()
    if any(token in text for token in ("column", "table", "alias", "schema")):
        return "schema"
    if any(token in text for token in ("date", "type", "value", "null", "empty")):
        return "data_grounding"
    if any(token in text for token in ("timeout", "rate limit", "unavailable")):
        return "provider"
    if "safety" in text or "write" in text:
        return "safety"
    return "sql"


def ontology_repair_supported(sql: str, claims: list[RecoveryClaim], schema: SchemaInfo) -> bool:
    definitions = [ApprovedMetricDefinition(id=claim.metric_id or "metric",
        source_relation=claim.table or "", formula=claim.value or "")
        for claim in claims if claim.claim_type == "METRIC_DEFINITION"]
    if not definitions:
        return False
    try:
        findings = validate_sql_semantics(sql, SemanticContract(approved_metrics=definitions),
                                          dialect=schema.dialect)
        return any(item.status == "FAIL" and item.code == "APPROVED_METRIC_INPUT_MISMATCH"
                   for item in findings)
    except (ValueError, SqlglotError):
        return False


def ontology_recovery_allowed(failure_code: str) -> bool:
    return (os.environ.get("TEXT2SQL_ONTOLOGY_RECOVERY_ENABLED", "true").lower() == "true"
            and any(term in failure_code.upper() for term in
                    ("SEMANTIC", "METRIC", "JOIN", "CORRECTNESS", "GRAIN"))
            and not any(term in failure_code.upper() for term in
                        ("SYNTAX", "PARSE", "SAFETY", "PROVIDER", "TIMEOUT")))


def _agent_recovery_prompt(
    question: str,
    failed_sql: str,
    failure_code: str,
    failure_message: str,
    allowed_tables: list[str],
    observations: list[dict[str, Any]],
) -> str:
    ontology_instruction = (
        'Optional tool: {"action":"CALL_TOOL","tool":"query_ontology",'
        '"arguments":{"query":"metric or relationship"},"purpose":"semantic lookup"}. '
        'Only current approved metrics can support METRIC_DEFINITION claims; include exact '
        'metric_id, table=source_relation, value=formula and observation evidence IDs. '
        'Concept suggestions cannot authorize automatic repair.'
        if ontology_recovery_allowed(failure_code) else "")
    return f"""You are one bounded Text-to-SQL recovery agent.
{ontology_instruction}
Return one JSON object only, using one of these shapes:
{{"action":"CALL_TOOL","tool":"inspect_schema","arguments":{{"tables":["name"],
"columns":{{"name":["column"]}}}},"purpose":"short reason"}}
{{"action":"CALL_TOOL","tool":"inspect_values","arguments":{{"table":"name",
"column":"name","value":"literal","mode":"EXACT"}},"purpose":"short reason"}}
{{"action":"CALL_TOOL","tool":"query_database","arguments":{{"sql":"SELECT ..."}},
"purpose":"short reason"}}
{{"action":"INFORM","diagnosis":"plain-language fact","confidence":0.0,
"claims":[{{"claim_type":"VALUE_ABSENT","statement":"verified fact",
"table":"name","column":"name","value":"literal",
"evidence_ids":["observation-1"]}}]}}
{{"action":"REPAIR","diagnosis":"plain-language cause","confidence":0.0,
"repair_instruction":"focused instruction for the SQL generator",
"claims":[{{"claim_type":"FILTER_MISMATCH","statement":"verified cause",
"evidence_ids":["observation-1"]}}]}}
{{"action":"ESCALATE","diagnosis":"plain-language uncertainty","confidence":0.0}}

Rules:
- Use inspect_schema for types, grain, keys, relationships, NULLs and temporal coverage.
- Schema/profile examples are advisory and cannot prove that a filter value exists or is absent.
- Use inspect_values mode EXACT to prove existence or absence. SEARCH only discovers candidates
  and cannot support VALUE_EXISTS, VALUE_ABSENT or FILTER_MISMATCH claims.
- Use query_database only for narrow analytical probes that inspect_values cannot answer.
- Prefer one tool at a time and stop as soon as evidence is sufficient.
- The original failure has evidence ID failure-1. Every tool result has its own observation-N ID.
- INFORM and REPAIR must include typed claims. Every claim must cite compatible evidence IDs.
- VALUE_EXISTS and VALUE_ABSENT claims must include table, column and value fields identical to an
  EXACT inspect_values observation whose exact_match result supports the claim.
- For data-grounding or correctness decisions, every claim must cite at least one observation-N
  produced by a tool. Profile examples and the failure message alone are not sufficient.
- Before a final action, check every independent explicit filter that could explain an empty or
  NULL result. Report all confirmed issues, not only the first one discovered.
- For temporal filters, inspect the date format and coverage. For identifier and categorical
  filters, verify whether the requested value exists. Distinguish an individually invalid filter
  from a valid set of filters whose combination has no rows.
- Never silently change an explicit value or date and never expose chain-of-thought.
- Final diagnosis must be at most three short sentences for a non-technical stakeholder.
- Separate verified facts from uncertainty. Do not call a value a typo unless you say you cannot
  determine the intended replacement.

Question: {question}
Failure: {failure_code}: {failure_message}
SQL: {failed_sql or "No SQL was produced."}
Allowed tables: {json.dumps(allowed_tables)}
Tool observations: {json.dumps(observations, default=str)[:12_000]}
"""


def _validated_claims(
    raw_claims: Any,
    observations: list[dict[str, Any]],
    *,
    require_tool_evidence: bool,
    expected_db_id: str | None = None,
    expected_schema_fingerprint: str | None = None,
) -> list[RecoveryClaim]:
    """Accept only typed claims whose evidence references exist in this recovery trace."""
    if not isinstance(raw_claims, list):
        return []
    observation_by_id = {
        str(item["evidence_id"]): item for item in observations if item.get("evidence_id")
    }
    observation_ids = set(observation_by_id)
    known_ids = {"failure-1", *observation_ids}
    validated: list[RecoveryClaim] = []
    for item in raw_claims[:10]:
        try:
            claim = RecoveryClaim.model_validate(item)
        except Exception:
            return []
        cited = set(claim.evidence_ids)
        if not cited or not cited.issubset(known_ids):
            return []
        if require_tool_evidence and cited.isdisjoint(observation_ids):
            return []
        if not _claim_has_compatible_evidence(
            claim, cited, observation_by_id, expected_db_id=expected_db_id,
            expected_schema_fingerprint=expected_schema_fingerprint,
        ):
            return []
        validated.append(claim)
    return validated


def _claim_has_compatible_evidence(
    claim: RecoveryClaim,
    cited: set[str],
    observations: dict[str, dict[str, Any]],
    *, expected_db_id: str | None = None,
    expected_schema_fingerprint: str | None = None,
) -> bool:
    """Enforce deterministic claim-type to observation-type compatibility."""
    cited_observations = [observations[item] for item in cited if item in observations]
    if claim.claim_type == "METRIC_DEFINITION":
        return any(item.get("tool") == "query_ontology"
                   and isinstance(item.get("result"), dict)
                   and item["result"].get("evidence_type") == "APPROVED_ONTOLOGY"
                   and item["result"].get("available") is True
                   and (expected_db_id is None or item["result"].get("db_id") == expected_db_id)
                   and (expected_schema_fingerprint is None
                        or item["result"].get("schema_fingerprint") == expected_schema_fingerprint)
                   and isinstance(item["result"].get("catalog_version"), int)
                   and item["result"]["catalog_version"] > 0
                   and bool(item["result"].get("schema_fingerprint"))
                   and claim.table in item["result"].get("authorized_tables", [])
                   and any(metric.get("id") == claim.metric_id
                           and metric.get("source_relation") == claim.table
                           and metric.get("formula") == claim.value
                           and metric.get("status") == "approved"
                           and metric.get("catalog_version") == item["result"]["catalog_version"]
                           and metric.get("provenance") == "human_approved_semantic_catalog"
                           for metric in item["result"].get("metrics", []))
                   for item in cited_observations)
    if claim.claim_type in {"SQL_FAILURE", "UNCERTAINTY"}:
        return "failure-1" in cited or bool(cited_observations)
    if claim.claim_type == "SCHEMA_FACT":
        return any(_schema_observation_matches(claim, item) for item in cited_observations)
    if claim.claim_type in {"VALUE_EXISTS", "VALUE_ABSENT"}:
        expected = claim.claim_type == "VALUE_EXISTS"
        return any(
            _exact_value_observation_matches(claim, item, expected)
            for item in cited_observations
        )
    if claim.claim_type == "FILTER_MISMATCH":
        return any(
            _exact_value_observation_matches(claim, item, False)
            or _database_probe_has(item, require_filter=True)
            for item in cited_observations
        )
    if claim.claim_type == "NULL_CAUSE":
        return any(
            _database_probe_has(item, require_null_probe=True) for item in cited_observations
        )
    if claim.claim_type == "JOIN_EFFECT":
        return any(_database_probe_has(item, require_join=True) for item in cited_observations)
    return False


def _verified_absent_requested_key(
    question: str,
    sql: str,
    schema: SchemaInfo,
    tool: str,
    result: dict[str, Any],
) -> tuple[str, str, str] | None:
    """Stop only for an absent, explicitly requested primary-key equality.

    An arbitrary absent lookup or a SEARCH result cannot establish why the
    user's SQL returned no rows.
    """
    if tool != "inspect_values" or result.get("mode") != "EXACT":
        return None
    if result.get("exact_match") is not False:
        return None
    table = str(result.get("table") or "")
    column = str(result.get("column") or "")
    value = str(result.get("value") or "")
    if not table or not column or not value:
        return None
    live_table = next((item for item in schema.tables if item.name == table), None)
    if live_table is None or not any(
        item.name == column and item.primary_key for item in live_table.columns
    ):
        return None
    if re.search(rf"(?<!\w){re.escape(value)}(?!\w)", question, re.I) is None:
        return None
    try:
        tree = parse_one(sql, dialect=schema.dialect)
    except Exception:
        return None
    aliases = {
        item.alias_or_name.casefold(): item.name.casefold()
        for item in tree.find_all(exp.Table)
    }
    for where in tree.find_all(exp.Where):
        for predicate in where.find_all(exp.EQ):
            sides = ((predicate.left, predicate.right), (predicate.right, predicate.left))
            for left, right in sides:
                if not isinstance(left, exp.Column) or not isinstance(right, exp.Literal):
                    continue
                owner = aliases.get(left.table.casefold(), left.table.casefold())
                if (
                    left.name.casefold() == column.casefold()
                    and str(right.this) == value
                    and (
                        owner == table.casefold()
                        or (not owner and len(aliases) == 1
                            and table.casefold() in aliases.values())
                    )
                ):
                    return table, column, value
    return None


def _exact_value_observation_matches(
    claim: RecoveryClaim, observation: dict[str, Any], expected_match: bool
) -> bool:
    result = observation.get("result")
    if observation.get("tool") != "inspect_values" or not isinstance(result, dict):
        return False
    if result.get("mode") != "EXACT" or result.get("exact_match") is not expected_match:
        return False
    if not claim.table or not claim.column or claim.value is None:
        return False
    return (
        claim.table.casefold() == str(result.get("table") or "").casefold()
        and claim.column.casefold() == str(result.get("column") or "").casefold()
        and claim.value.casefold() == str(result.get("value") or "").casefold()
    )


def _schema_observation_matches(
    claim: RecoveryClaim, observation: dict[str, Any]
) -> bool:
    result = observation.get("result")
    if observation.get("tool") != "inspect_schema" or not isinstance(result, dict):
        return False
    tables = result.get("tables")
    if not claim.table or not isinstance(tables, dict) or claim.table not in tables:
        return False
    if not claim.column:
        return True
    columns = tables[claim.table].get("columns", {})
    return claim.column in columns


def _database_probe_has(
    observation: dict[str, Any],
    *,
    require_filter: bool = False,
    require_null_probe: bool = False,
    require_join: bool = False,
) -> bool:
    result = observation.get("result")
    if observation.get("tool") != "query_database" or not isinstance(result, dict):
        return False
    sql = str(result.get("sql") or "")
    try:
        tree = parse_one(sql)
    except Exception:
        return False
    if require_filter and tree.args.get("where") is None and tree.find(exp.Where) is None:
        return False
    if require_join and tree.find(exp.Join) is None:
        return False
    if require_null_probe:
        normalized = sql.casefold()
        has_relevant_operation = any(
            token in normalized
            for token in (
                " is null",
                " is not null",
                "nullif",
                "coalesce",
                "count(",
                "sum(",
                "avg(",
            )
        )
        if not has_relevant_operation:
            return False
        if not any(value is None for row in result.get("rows", []) for value in row):
            return False
    if require_filter and not _probe_reports_zero(result):
        return False
    return not require_join or _probe_reports_join_difference(result)


def _probe_reports_zero(result: dict[str, Any]) -> bool:
    rows = result.get("rows")
    return bool(rows and rows[0] and isinstance(rows[0][0], (int, float)) and rows[0][0] == 0)


def _probe_reports_join_difference(result: dict[str, Any]) -> bool:
    columns = [str(item).casefold() for item in result.get("columns", [])]
    rows = result.get("rows")
    if len(columns) < 2 or not rows or len(rows[0]) < 2:
        return False
    if not all("count" in column for column in columns[:2]):
        return False
    left, right = rows[0][:2]
    return isinstance(left, (int, float)) and isinstance(right, (int, float)) and left != right


def _rich_column_metadata(data_type: str, primary_key: bool, profile: Any | None) -> dict[str, Any]:
    result: dict[str, Any] = {"type": data_type, "primary_key": primary_key}
    if profile is None:
        return result
    result.update(
        {
            "semantic_type": profile.semantic_type,
            "observed_nulls": profile.null_count > 0,
            "format": profile.observed_format,
            "minimum": profile.minimum if profile.semantic_type in {"date", "datetime"} else None,
            "maximum": profile.maximum if profile.semantic_type in {"date", "datetime"} else None,
            "range_exact": profile.range_exact,
        }
    )
    return {key: value for key, value in result.items() if value is not None}


def _strip_json_fence(value: str) -> str:
    cleaned = value.strip()
    match = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", cleaned, re.I | re.S)
    return match.group(1) if match else cleaned


def _split_and(expression: exp.Expression) -> list[exp.Expression]:
    if isinstance(expression, exp.And):
        return [*_split_and(expression.left), *_split_and(expression.right)]
    return [expression]


def _diagnose(
    *,
    mode: str,
    sql: str,
    filters: list[dict[str, Any]],
    checks: list[dict[str, Any]],
) -> tuple[str | None, str | None]:
    for item in filters:
        literals = {str(value).casefold() for value in item.get("literals", [])}
        for column in item.get("columns", []):
            known = {str(value).casefold() for value in column.get("known_values", [])}
            if column.get("domain_complete") and known and literals and literals.isdisjoint(known):
                return (
                    "FILTER_VALUE_NOT_FOUND",
                    f"The requested value in '{item['plain_language']}' is not stored in the "
                    "selected database column.",
                )
    no_match = [
        item.get("no_match_explanation") or item.get("plain_language", item["filter"])
        for item in checks
        if item.get("status") == "NO_MATCH"
    ]
    matched = [item for item in checks if item.get("status") == "MATCH"]
    if no_match:
        return "FILTER_NO_MATCH", " ".join(no_match)
    if mode == "ZERO_RESULT" and checks and len(matched) == len(checks):
        return (
            "FILTER_COMBINATION_EMPTY",
            "Every checked filter matched independently, but their complete combination "
            "returned no rows.",
        )
    if mode == "ZERO_RESULT" and not filters:
        return "VALID_EMPTY_RESULT", "The query has no explicit filter to relax or remap."
    if mode == "NULL_RESULT":
        try:
            tree = parse_one(sql)
        except Exception:
            tree = None
        if tree is not None and any(
            join.args.get("side") == "LEFT" for join in tree.find_all(exp.Join)
        ):
            return "QUERY_INDUCED_NULL", "A LEFT JOIN can introduce NULL for unmatched rows."
        if tree is not None and tree.find(exp.Nullif) is not None:
            return "DIVISION_BY_ZERO", "NULLIF can intentionally turn a zero denominator into NULL."
        aggregate_types = (exp.Sum, exp.Avg, exp.Min, exp.Max)
        if tree is not None and any(tree.find(kind) is not None for kind in aggregate_types):
            return (
                "AGGREGATION_OVER_EMPTY_SET",
                "An aggregate may return NULL when its qualifying input contains no non-NULL "
                "values.",
            )
        return (
            "SOURCE_DATA_NULL_OR_EXPRESSION",
            "The NULL may come from stored data or a SQL expression; human confirmation is "
            "required.",
        )
    return None, None


def _plain_filter(predicate: exp.Expression) -> str:
    """Render a common SQL predicate as concise user-facing language."""
    column = next(predicate.find_all(exp.Column), None)
    subject = column.name if column is not None else "calculated value"
    literals = [str(item.this) for item in predicate.find_all(exp.Literal)]
    values = [_human_literal(item) for item in literals]
    value = values[0] if values else "the requested value"
    if isinstance(predicate, exp.EQ):
        return f"{subject} must equal {value}"
    if isinstance(predicate, exp.NEQ):
        return f"{subject} must not equal {value}"
    if isinstance(predicate, exp.GT):
        return f"{subject} must be greater than {value}"
    if isinstance(predicate, exp.GTE):
        return f"{subject} must be at least {value}"
    if isinstance(predicate, exp.LT):
        return f"{subject} must be less than or earlier than {value}"
    if isinstance(predicate, exp.LTE):
        return f"{subject} must be at most or no later than {value}"
    if isinstance(predicate, exp.In):
        return f"{subject} must be one of {', '.join(values) or 'the requested values'}"
    if isinstance(predicate, exp.Between) and len(values) >= 2:
        return f"{subject} must be from {values[0]} through {values[1]}"
    if isinstance(predicate, (exp.Like, exp.ILike)):
        return f"{subject} must match {value}"
    if isinstance(predicate, exp.Is):
        return f"{subject} must have the requested missing-value state"
    return f"The condition on {subject} must be satisfied"


def _filter_subject_kind(predicate: exp.Expression) -> str:
    column = next(predicate.find_all(exp.Column), None)
    name = column.name.casefold() if column is not None else ""
    if name.endswith("id") or name.endswith("_id"):
        return "identifier"
    if any(token in name for token in ("date", "year", "month", "time")):
        return "date"
    if isinstance(predicate, (exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between)):
        return "numeric_or_date"
    return "categorical_or_text"


def _no_match_explanation(predicate: exp.Expression, subject_kind: str) -> str:
    column = next(predicate.find_all(exp.Column), None)
    subject = column.name if column is not None else "selected field"
    literal = next(predicate.find_all(exp.Literal), None)
    value = _human_literal(str(literal.this)) if literal is not None else "the requested value"
    if subject_kind == "identifier":
        entity = subject[:-2].replace("_", " ").strip() or "record"
        return (
            f"There is no {entity.lower()} with ID {value} in this database. "
            f"Because the selected {entity.lower()} is unavailable, the requested result "
            "cannot be calculated."
        )
    if subject_kind == "date":
        literals = [_human_literal(str(item.this)) for item in predicate.find_all(exp.Literal)]
        if isinstance(predicate, exp.Between) and len(literals) >= 2:
            return f"No records were found from {literals[0]} through {literals[1]}."
        return f"No records were found for the requested date or period: {value}."
    if subject_kind == "numeric_or_date":
        return f"No records satisfy the requested condition on {subject} using {value}."
    return f"The value {value} is not used by any matching record in {subject}."


def _human_literal(value: str) -> str:
    compact_month = re.fullmatch(r"(?P<year>\d{4})(?P<month>\d{2})", value)
    if compact_month:
        month = int(compact_month.group("month"))
        if 1 <= month <= 12:
            return f"{calendar.month_name[month]} {compact_month.group('year')}"
    iso_date = re.fullmatch(r"(?P<year>\d{4})-(?P<month>\d{2})-(?P<day>\d{2})", value)
    if iso_date:
        month = int(iso_date.group("month"))
        day = int(iso_date.group("day"))
        if 1 <= month <= 12 and 1 <= day <= 31:
            return f"{calendar.month_name[month]} {day}, {iso_date.group('year')}"
    return value
