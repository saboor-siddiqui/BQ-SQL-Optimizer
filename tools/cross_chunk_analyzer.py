"""
cross_chunk_analyzer.py
------------------------
Reads all annotation JSONs from annotations/ and the dependency map.
Identifies cross-chunk issues: duplicate logic, partition filters that need
pushing upstream, and ranks chunks by optimization priority.

Also performs SQL fingerprinting on the actual chunk files to catch
identical/near-identical subqueries that the annotation-level scan may miss,
and identifies the same base table being scanned in multiple chunks.

Writes: cross_chunk_report.json
        optimization_plan.txt

Usage:
    python tools/cross_chunk_analyzer.py
"""

import os
import re
import json
import glob
import hashlib
from collections import defaultdict


ANNOTATIONS_DIR = "annotations"
CHUNKS_DIR = "chunks"
OUTPUT_FILE = "cross_chunk_report.json"
PLAN_FILE = "optimization_plan.txt"


# ---------------------------------------------------------------------------
# SQL fingerprinting helpers
# ---------------------------------------------------------------------------

def _strip_comments(sql: str) -> str:
    """Remove -- line comments and /* */ block comments."""
    sql = re.sub(r'--[^\n]*', '', sql)
    sql = re.sub(r'/\*.*?\*/', '', sql, flags=re.DOTALL)
    return sql


def fingerprint_sql(sql: str) -> str:
    """Normalize SQL (strip comments, collapse whitespace, uppercase) and MD5-hash it."""
    normalized = re.sub(r'\s+', ' ', _strip_comments(sql)).strip().upper()
    return hashlib.md5(normalized.encode()).hexdigest()


def load_chunk_sqls() -> dict:
    """
    Return {chunk_id -> raw_sql} by reading chunks/chunk_*.sql.
    chunk_id is extracted from the '-- Name: X' header; falls back to filename stem.
    """
    chunks = {}
    for path in sorted(glob.glob(os.path.join(CHUNKS_DIR, "chunk_*.sql"))):
        with open(path) as fh:
            content = fh.read()
        m = re.search(r'Name:\s*(\S+?)(?:\s*\||\s*$)', content, re.MULTILINE)
        name = m.group(1) if m else os.path.splitext(os.path.basename(path))[0]
        chunks[name] = content
    return chunks


def load_annotations() -> list:
    """
    Load all annotation JSON files from annotations/.
    Batch-collects all parse errors and prints them as a single warning block
    at the end rather than interleaving with progress output.
    """
    pattern = os.path.join(ANNOTATIONS_DIR, "chunk_*.json")
    files = sorted(glob.glob(pattern))
    annotations = []
    parse_errors = []  # collect all errors for batch reporting

    for f in files:
        with open(f) as fh:
            try:
                data = json.load(fh)
                annotations.append(data)
            except json.JSONDecodeError as e:
                parse_errors.append((f, str(e)))

    print(f"[cross] Loaded {len(annotations)} annotation files.")

    # Print all parse errors as a single warning block (not interleaved)
    if parse_errors:
        print(f"\n[cross] WARNING: {len(parse_errors)} annotation file(s) could not be parsed:")
        for path, err in parse_errors:
            print(f"  ✗  {path}: {err}")
        print()

    return annotations


def load_dependency_map() -> dict:
    dep_path = os.path.join(CHUNKS_DIR, "dependency_map.json")
    if not os.path.exists(dep_path):
        print("[cross] Warning: dependency_map.json not found.")
        return {}
    with open(dep_path) as f:
        return json.load(f)


def find_fingerprint_duplicates(chunk_sqls: dict) -> list:
    """
    Compare normalized SQL hashes across chunk files.
    Chunks that hash identically after normalization are flagged as exact duplicates
    — even if they have different names or were not caught by annotation-level checks.
    """
    fp_map: dict = defaultdict(list)
    for chunk_id, sql in chunk_sqls.items():
        fp = fingerprint_sql(sql)
        fp_map[fp].append(chunk_id)

    duplicates = []
    for fp, chunk_ids in fp_map.items():
        if len(chunk_ids) > 1:
            duplicates.append({
                "fingerprint": fp[:8],
                "identical_chunks": sorted(chunk_ids),
                "recommendation": (
                    "These chunks are identical after normalization — "
                    "consolidate into a single shared TEMP TABLE."
                )
            })
    return duplicates


def find_repeated_table_scans(annotations: list) -> list:
    """
    Identify base tables referenced in multiple chunks by extracting fully-qualified
    table names from annotation line_hints, descriptions, and fix fields.
    Tables appearing in 2+ chunks are candidates for a shared upstream TEMP TABLE.
    """
    _table_pat = re.compile(
        r'`([a-z][a-z0-9_]*\.[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*)`'  # `proj.ds.tbl`
        r'|([a-z][a-z0-9_]*\.[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*)'   # proj.ds.tbl
        r'|`([a-z][a-z0-9_]*\.[a-z][a-z0-9_]*)`'                   # `ds.tbl`
        r'|([a-z][a-z0-9_]*\.[a-z][a-z0-9_]*)',                     # ds.tbl
        re.IGNORECASE
    )

    table_chunks: dict = defaultdict(set)
    for ann in annotations:
        chunk_id = ann["chunk_id"]
        for issue in ann.get("issues", []):
            for field in ("line_hint", "description", "fix"):
                text = issue.get(field, "")
                for m in _table_pat.finditer(text):
                    table = next(g for g in m.groups() if g).lower()
                    if len(table) > 6:
                        table_chunks[table].add(chunk_id)

    repeated = []
    for table, chunk_ids in sorted(table_chunks.items()):
        if len(chunk_ids) > 1:
            repeated.append({
                "table": table,
                "scanned_in_chunks": sorted(chunk_ids),
                "recommendation": (
                    f"Table '{table}' is referenced across {len(chunk_ids)} chunks. "
                    "If the scan logic is identical, extract it into a shared base TEMP TABLE."
                )
            })
    return repeated


def find_duplicate_cte_logic(annotations: list) -> list:
    """
    Improved structural similarity check: two chunks are considered duplicates
    only if they reference the same source tables AND have the same GROUP BY columns
    (both extracted from annotation issue descriptions).

    If the annotation doesn't have enough info for a structural determination,
    the entry is marked as 'possible_duplicate' rather than 'duplicate'.
    """
    duplicates = []

    # Extract source tables per chunk from annotations
    _table_pat = re.compile(
        r'`?([a-z][a-z0-9_]*\.[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)?)`?',
        re.IGNORECASE
    )
    _groupby_pat = re.compile(
        r'GROUP\s+BY\s+([\w\s,`\.]+?)(?:ORDER\s+BY|HAVING|LIMIT|$)',
        re.IGNORECASE
    )

    def extract_tables(ann: dict) -> frozenset:
        tables = set()
        for issue in ann.get("issues", []):
            for field in ("line_hint", "description", "fix"):
                for m in _table_pat.finditer(issue.get(field, "")):
                    t = m.group(1).lower()
                    if len(t) > 6:
                        tables.add(t)
        return frozenset(tables)

    def extract_groupby(ann: dict) -> frozenset:
        cols = set()
        for issue in ann.get("issues", []):
            for field in ("description", "fix"):
                text = issue.get(field, "")
                for m in _groupby_pat.finditer(text):
                    for col in re.split(r'[,\s]+', m.group(1)):
                        col = col.strip().strip('`').lower()
                        if col:
                            cols.add(col)
        return frozenset(cols)

    # Group chunks by (source_tables, groupby_cols) structural key
    structural_groups: dict = defaultdict(list)
    for ann in annotations:
        tables = extract_tables(ann)
        groupby = extract_groupby(ann)
        if tables:  # only group if we have enough info
            key = (tables, groupby)
            structural_groups[key].append(ann["chunk_id"])

    for (tables, groupby), chunk_ids in structural_groups.items():
        if len(chunk_ids) > 1:
            # Determine confidence level
            if groupby:
                confidence = "duplicate"
                rec = (
                    "Chunks share the same source tables AND GROUP BY columns — "
                    "strong indicator of duplicate logic. Consider merging into a single TEMP TABLE."
                )
            else:
                confidence = "possible_duplicate"
                rec = (
                    "Chunks share the same source tables but GROUP BY info is unavailable. "
                    "Review manually to determine if logic is truly duplicated."
                )
            duplicates.append({
                "confidence": confidence,
                "shared_tables": sorted(tables),
                "shared_groupby": sorted(groupby) if groupby else [],
                "found_in_chunks": chunk_ids,
                "recommendation": rec,
            })

    return duplicates


def find_partition_filter_gaps(annotations: list, dep_map: dict) -> list:
    gaps = []
    chunk_has_partition_issue = {}

    for ann in annotations:
        cid = ann["chunk_id"]
        has_partition_issue = any(
            i["type"] == "missing_partition_filter"
            for i in ann.get("issues", [])
        )
        chunk_has_partition_issue[cid] = has_partition_issue

    for chunk_name, meta in dep_map.items():
        deps = meta.get("depends_on", [])
        chunk_id = chunk_name if chunk_name.startswith("chunk_") else None

        for dep in deps:
            dep_id = dep if dep.startswith("chunk_") else None
            if dep_id and chunk_has_partition_issue.get(dep_id):
                gaps.append({
                    "upstream_chunk": dep,
                    "downstream_chunk": chunk_name,
                    "issue": "Upstream chunk is missing partition filter. Push filter earlier.",
                    "priority": "high"
                })

    return gaps


def rank_chunks_by_cost(annotations: list, config: dict = None) -> list:
    """
    Rank chunks by optimization priority score.

    Parameters:
      annotations — list of annotation dicts
      config      — optional dict to override default severity weights:
                    {
                        "severity": {"high": 3, "medium": 2, "low": 1},
                        "bytes":    {"high": 3, "medium": 2, "low": 1}
                    }
                    Defaults are used for any missing keys.
    """
    # Default weights — configurable via config param
    defaults = {
        "severity": {"high": 3, "medium": 2, "low": 1},
        "bytes":    {"high": 3, "medium": 2, "low": 1},
    }

    if config:
        severity_score = {**defaults["severity"], **config.get("severity", {})}
        bytes_score    = {**defaults["bytes"],    **config.get("bytes", {})}
    else:
        severity_score = defaults["severity"]
        bytes_score    = defaults["bytes"]

    ranked = []
    for ann in annotations:
        score = (
            severity_score.get(ann.get("estimated_severity", "low"), 1) +
            bytes_score.get(ann.get("bytes_scan_risk", "low"), 1) +
            len(ann.get("issues", []))
        )
        ranked.append({
            "chunk_id": ann["chunk_id"],
            "cte_name": ann.get("cte_name"),
            "priority_score": score,
            "estimated_severity": ann.get("estimated_severity"),
            "bytes_scan_risk": ann.get("bytes_scan_risk"),
            "issue_count": len(ann.get("issues", []))
        })

    ranked.sort(key=lambda x: x["priority_score"], reverse=True)
    return ranked


def find_redundant_subqueries(annotations: list) -> list:
    """
    Collect all redundant/repeated subquery issues across chunks.
    Catches both the 'redundant_subquery' type (CTE-based input) and the
    'repeated_subquery' type (non-CTE input) so neither slips through.
    """
    candidates = []
    for ann in annotations:
        for issue in ann.get("issues", []):
            if issue.get("type") in ("redundant_subquery", "repeated_subquery"):
                candidates.append({
                    "chunk_id": ann["chunk_id"],
                    "cte_name": ann.get("cte_name"),
                    "issue_type": issue.get("type"),
                    "description": issue.get("description"),
                    "suggested_fix": issue.get("fix"),
                    "action": "Extract repeated subquery into a shared TEMP TABLE above this chunk."
                })
    return candidates


def find_select_star_chunks(annotations: list) -> list:
    flagged = []
    for ann in annotations:
        for issue in ann.get("issues", []):
            if issue.get("type") == "select_star":
                flagged.append({
                    "chunk_id": ann["chunk_id"],
                    "cte_name": ann.get("cte_name"),
                    "action": "Replace SELECT * with explicit column list. Check which columns are actually used downstream."
                })
    return flagged


# ---------------------------------------------------------------------------
# NEW PASS 1 — Table scan frequency (per statement, flag 3+ hits)
# ---------------------------------------------------------------------------

def find_repeated_table_scans_enhanced(annotations: list) -> list:
    """
    Count how many chunks (per statement_id when available) reference each
    source table.  Any table referenced 3+ times in annotations overall is
    flagged as a repeated-scan candidate.
    """
    _table_pat = re.compile(
        r'`([a-z][a-z0-9_]*\.[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*)`'
        r'|([a-z][a-z0-9_]*\.[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*)'
        r'|`([a-z][a-z0-9_]*\.[a-z][a-z0-9_]*)`'
        r'|([a-z][a-z0-9_]*\.[a-z][a-z0-9_]*)',
        re.IGNORECASE
    )

    table_chunks: dict = defaultdict(set)
    table_count: dict = defaultdict(int)

    for ann in annotations:
        chunk_id = ann["chunk_id"]
        for issue in ann.get("issues", []):
            for field in ("line_hint", "description", "fix"):
                text = issue.get(field, "")
                for m in _table_pat.finditer(text):
                    table = next(g for g in m.groups() if g).lower()
                    if len(table) > 6:
                        table_chunks[table].add(chunk_id)
                        table_count[table] += 1

    repeated = []
    for table, chunk_ids in sorted(table_chunks.items()):
        count = table_count[table]
        if len(chunk_ids) >= 2 or count >= 3:
            repeated.append({
                "table": table,
                "reference_count": count,
                "scanned_in_chunks": sorted(chunk_ids),
                "recommendation": (
                    f"Table '{table}' is referenced across {len(chunk_ids)} chunk(s) "
                    f"({count} total refs). "
                    "If scan logic is identical, extract into a shared base TEMP TABLE."
                )
            })
    return repeated


# ---------------------------------------------------------------------------
# NEW PASS 2 — Missing date filter on known high-volume tables
# ---------------------------------------------------------------------------

HIGH_VOLUME_TABLES = {
    "orders", "order_items", "shipments", "events",
    "impressions", "transactions", "listings", "sessions"
}

DATE_FILTER_PATTERNS = [
    r'_PARTITIONDATE', r'_PARTITIONTIME',
    r'DATE\s*\(', r'DATE_SUB\s*\(', r'DATE_TRUNC\s*\(',
    r'TIMESTAMP_TRUNC\s*\(', r'INTERVAL\s+\d+\s+DAY',
]


def find_unfiltered_large_table_scans(annotations: list) -> list:
    """
    Pass 2: For each chunk that scans a known high-volume table, check whether
    a date/partition filter is present.
    """
    _table_pat = re.compile(
        r'`?([a-z][a-z0-9_]*)\.([a-z][a-z0-9_]*)\.([a-z][a-z0-9_]*)`?',
        re.IGNORECASE
    )
    flagged = []

    for ann in annotations:
        chunk_id = ann["chunk_id"]
        tables_mentioned: set = set()
        has_partition_issue = False

        for issue in ann.get("issues", []):
            if issue.get("type") == "missing_partition_filter":
                has_partition_issue = True
            for field in ("line_hint", "description", "fix"):
                text = issue.get(field, "")
                for m in _table_pat.finditer(text):
                    tbl = m.group(3).lower()  # just the table name part
                    tables_mentioned.add(tbl)

        is_high_risk = ann.get("bytes_scan_risk") == "high"

        for tbl in tables_mentioned:
            if tbl in HIGH_VOLUME_TABLES and (has_partition_issue or is_high_risk):
                flagged.append({
                    "chunk_id": chunk_id,
                    "table": tbl,
                    "severity": "high",
                    "recommendation": (
                        f"Chunk '{chunk_id}' scans high-volume table '{tbl}' "
                        "without a confirmed date/partition filter. "
                        "Add DATE(...) >= DATE_SUB(CURRENT_DATE(), INTERVAL N DAY) "
                        "or _PARTITIONDATE filter at the earliest possible TEMP TABLE."
                    )
                })

    return flagged


# ---------------------------------------------------------------------------
# NEW PASS 3 — Nesting depth summary (reads subquery_map.json)
# ---------------------------------------------------------------------------

def load_subquery_map_for_analysis() -> list:
    path = os.path.join(CHUNKS_DIR, "subquery_map.json")
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return json.load(f)


def find_deep_nesting(subquery_map: list) -> list:
    """
    Pass 3: Read subquery_map.json and report max nesting depth per statement.
    Flag any chunk at nesting_level >= 4 as deep_nesting_risk.
    """
    if not subquery_map:
        return []

    by_stmt: dict = defaultdict(list)
    for entry in subquery_map:
        by_stmt[entry.get("statement_id", 1)].append(entry)

    deep_risks = []
    for stmt_id, entries in sorted(by_stmt.items()):
        max_level = max(e.get("nesting_level", 1) for e in entries)
        for entry in entries:
            level = entry.get("nesting_level", 1)
            if level >= 4:
                deep_risks.append({
                    "chunk_id": entry["chunk_id"],
                    "nesting_level": level,
                    "statement_id": stmt_id,
                    "max_level_in_statement": max_level,
                    "recommendation": (
                        f"Chunk '{entry['chunk_id']}' is at nesting level {level}. "
                        "Promote to a named TEMP TABLE to reduce depth."
                    )
                })

    return deep_risks


# ---------------------------------------------------------------------------
# NEW PASS 4 — Window (INTERVAL) inconsistency detection
# ---------------------------------------------------------------------------

_INTERVAL_PAT = re.compile(r'\bINTERVAL\s+(\d+)\s+(DAY|MONTH|YEAR)\b', re.IGNORECASE)


def find_interval_inconsistencies(annotations: list) -> list:
    """
    Pass 4: Scan all annotation issue text for INTERVAL N DAY/MONTH/YEAR patterns.
    If the same unit appears with different N values across chunks, flag it.
    """
    unit_values: dict = defaultdict(list)

    for ann in annotations:
        chunk_id = ann["chunk_id"]
        for issue in ann.get("issues", []):
            for field in ("description", "fix", "line_hint"):
                text = issue.get(field, "")
                for m in _INTERVAL_PAT.finditer(text):
                    n_val = int(m.group(1))
                    unit = m.group(2).upper()
                    unit_values[unit].append((n_val, chunk_id))

    inconsistencies = []
    for unit, hits in unit_values.items():
        distinct_values = list({v for v, _ in hits})
        if len(distinct_values) > 1:
            by_value: dict = defaultdict(list)
            for val, chunk_id in hits:
                by_value[val].append(chunk_id)
            inconsistencies.append({
                "unit": unit,
                "intervals_found": sorted(distinct_values),
                "detail": {
                    str(v): sorted(set(cids))
                    for v, cids in by_value.items()
                },
                "recommendation": (
                    f"Different INTERVAL values for {unit} found across chunks: "
                    f"{sorted(distinct_values)}. "
                    "Verify that lookback windows are intentionally different "
                    "(e.g. 365 DAY for recent vs 730 DAY for lifetime). "
                    "If they represent the same concept, align them."
                )
            })

    return inconsistencies


def build_optimization_order(ranked: list, dep_map: dict) -> list:
    cte_chunks = [r for r in ranked if r["chunk_id"] != "__MAIN_QUERY__"]
    body_chunks = [r for r in ranked if r["chunk_id"] == "__MAIN_QUERY__"]
    return [c["chunk_id"] for c in cte_chunks + body_chunks]


# ---------------------------------------------------------------------------
# NEW — generate_optimization_plan
# ---------------------------------------------------------------------------

def generate_optimization_plan(report: dict) -> str:
    """
    Produce a human-readable, ordered action plan from the cross-chunk report.
    Each step maps to the highest-priority actionable item.
    Returns the plan as a string and writes it to optimization_plan.txt.

    Format:
      Step 1: Fix <highest priority chunk> — <top issue>
      Step 2: ...
    """
    steps = []
    step_num = 1

    # Priority 1: unfiltered large table scans (highest bytes impact)
    for item in report.get("unfiltered_large_table_scans", []):
        steps.append(
            f"Step {step_num}: Fix '{item['chunk_id']}' — "
            f"Add partition/date filter to '{item['table']}' scan (CRITICAL bytes reduction)"
        )
        step_num += 1

    # Priority 2: partition filter gaps in dependency chain
    for item in report.get("partition_filter_gaps", []):
        steps.append(
            f"Step {step_num}: Push partition filter upstream — "
            f"'{item['upstream_chunk']}' must filter before '{item['downstream_chunk']}'"
        )
        step_num += 1

    # Priority 3: deep nesting (promote to TEMP TABLE)
    for item in report.get("deep_nesting", []):
        steps.append(
            f"Step {step_num}: Promote '{item['chunk_id']}' to TEMP TABLE — "
            f"nesting level {item['nesting_level']} exceeds 3"
        )
        step_num += 1

    # Priority 4: fingerprint duplicates
    for item in report.get("fingerprint_duplicates", []):
        chunks = ", ".join(item["identical_chunks"])
        steps.append(
            f"Step {step_num}: Consolidate duplicate TEMP TABLEs [{chunks}] — "
            f"identical SQL (fingerprint {item['fingerprint']})"
        )
        step_num += 1

    # Priority 5: structural duplicates (high confidence)
    for item in report.get("duplicate_cte_candidates", []):
        if item.get("confidence") == "duplicate":
            chunks = ", ".join(item["found_in_chunks"])
            steps.append(
                f"Step {step_num}: Merge duplicate logic in [{chunks}] — "
                f"same tables + GROUP BY: {item.get('shared_tables', [])}"
            )
            step_num += 1

    # Priority 6: redundant subquery candidates
    for item in report.get("redundant_subquery_candidates", []):
        steps.append(
            f"Step {step_num}: Extract repeated subquery in '{item['chunk_id']}' — "
            f"{item.get('description', 'repeated logic')[:60]}"
        )
        step_num += 1

    # Priority 7: SELECT * chunks
    for item in report.get("select_star_chunks", []):
        steps.append(
            f"Step {step_num}: Replace SELECT * in '{item['chunk_id']}' — "
            "enumerate columns used downstream"
        )
        step_num += 1

    # Priority 8: interval inconsistencies
    for item in report.get("interval_inconsistencies", []):
        steps.append(
            f"Step {step_num}: Align INTERVAL {item['unit']} — "
            f"conflicting values {item['intervals_found']}"
        )
        step_num += 1

    # Priority 9: top-ranked chunks by priority score
    for r in report.get("priority_ranking", [])[:3]:
        if r["issue_count"] > 0:
            steps.append(
                f"Step {step_num}: Optimize '{r['chunk_id']}' — "
                f"priority score {r['priority_score']}, {r['issue_count']} issue(s) "
                f"[{r.get('estimated_severity', 'unknown')} severity]"
            )
            step_num += 1

    if not steps:
        steps.append("Step 1: No critical issues found. Review the report for low-priority improvements.")

    plan_lines = [
        "# BQ SQL Optimizer — Optimization Action Plan",
        f"# Generated from: {OUTPUT_FILE}",
        "",
    ] + steps + ["", "# End of plan"]

    plan_text = "\n".join(plan_lines)

    with open(PLAN_FILE, "w") as f:
        f.write(plan_text)

    return plan_text


def main():
    annotations = load_annotations()

    if not annotations:
        print("[cross] No annotations found. Make sure the agent has run Step 3 first.")
        return

    dep_map = load_dependency_map()

    # SQL fingerprinting — requires actual chunk SQL files
    chunk_sqls = load_chunk_sqls()
    fingerprint_dupes = find_fingerprint_duplicates(chunk_sqls)
    if fingerprint_dupes:
        print(f"[cross] Fingerprint duplicates found: {len(fingerprint_dupes)} group(s)")
    else:
        print("[cross] No fingerprint duplicates detected.")

    # PASS 1 — Table scan frequency (enhanced)
    repeated_tables = find_repeated_table_scans_enhanced(annotations)
    if repeated_tables:
        print(f"[cross] Tables scanned in multiple chunks: {len(repeated_tables)}")

    # PASS 2 — Unfiltered large table scans
    unfiltered_scans = find_unfiltered_large_table_scans(annotations)
    if unfiltered_scans:
        print(f"[cross] Unfiltered large-table scans detected: {len(unfiltered_scans)}")

    # PASS 3 — Nesting depth summary
    subquery_map = load_subquery_map_for_analysis()
    deep_nesting = find_deep_nesting(subquery_map)
    if deep_nesting:
        print(f"[cross] Deep nesting risks (level >= 4): {len(deep_nesting)}")

    # PASS 4 — Interval inconsistencies
    interval_issues = find_interval_inconsistencies(annotations)
    if interval_issues:
        print(f"[cross] Interval inconsistencies detected: {len(interval_issues)}")

    ranked = rank_chunks_by_cost(annotations)

    report = {
        "summary": {
            "total_chunks": len(annotations),
            "total_issues": sum(len(a.get("issues", [])) for a in annotations),
            "high_severity_chunks": [
                a["chunk_id"] for a in annotations
                if a.get("estimated_severity") == "high"
            ]
        },
        "priority_ranking": ranked,
        "optimization_order": build_optimization_order(ranked, dep_map),
        "duplicate_cte_candidates": find_duplicate_cte_logic(annotations),
        "fingerprint_duplicates": fingerprint_dupes,
        "repeated_table_scans": repeated_tables,
        "unfiltered_large_table_scans": unfiltered_scans,
        "deep_nesting": deep_nesting,
        "interval_inconsistencies": interval_issues,
        "partition_filter_gaps": find_partition_filter_gaps(annotations, dep_map),
        "redundant_subquery_candidates": find_redundant_subqueries(annotations),
        "select_star_chunks": find_select_star_chunks(annotations),
        "agent_instructions": {
            "merge_duplicates": (
                "For each entry in duplicate_cte_candidates AND fingerprint_duplicates, "
                "review the chunks and merge if the logic is identical. Keep the merged TEMP TABLE "
                "at the earliest point in dependency order."
            ),
            "deduplicate_table_scans": (
                "For each entry in repeated_table_scans, check whether the scan logic is "
                "identical across chunks. If so, extract it into a shared base TEMP TABLE and "
                "reference it from all consumer chunks."
            ),
            "fix_unfiltered_scans": (
                "For each entry in unfiltered_large_table_scans, add a DATE/partition filter "
                "to the earliest TEMP TABLE that scans that table. This is the highest-priority "
                "bytes-reduction opportunity."
            ),
            "promote_deep_subqueries": (
                "For each entry in deep_nesting (level >= 4), promote the subquery to a "
                "named TEMP TABLE. This is mandatory for non-CTE inputs."
            ),
            "align_intervals": (
                "For each entry in interval_inconsistencies, decide if the different lookback "
                "windows are intentional (e.g. 365d recent vs 730d lifetime) or accidental. "
                "If accidental, align to the correct value and add an explanatory comment."
            ),
            "push_partition_filters": (
                "For each entry in partition_filter_gaps, add the partition filter to the "
                "upstream chunk before the downstream chunk is optimized."
            ),
            "promote_subqueries": (
                "For each entry in redundant_subquery_candidates, extract the repeated logic "
                "to a new named TEMP TABLE placed before the first chunk that uses it."
            ),
            "fix_select_star": (
                "For each entry in select_star_chunks, trace which columns are consumed by "
                "downstream chunks and replace SELECT * with that explicit list."
            )
        }
    }

    with open(OUTPUT_FILE, "w") as f:
        json.dump(report, f, indent=2)

    print(f"\n[cross] Report written to {OUTPUT_FILE}")
    print(f"[cross] Total chunks: {report['summary']['total_chunks']}")
    print(f"[cross] Total issues: {report['summary']['total_issues']}")
    print(f"[cross] High severity: {report['summary']['high_severity_chunks']}")
    print(f"\n[cross] Top priority chunks to optimize:")
    for r in report["priority_ranking"][:5]:
        print(f"        {r['chunk_id']} — score {r['priority_score']} — {r['issue_count']} issues")

    # Generate human-readable optimization plan
    plan = generate_optimization_plan(report)
    print(f"\n[cross] Optimization plan written to {PLAN_FILE}")
    print("\n--- Optimization Plan (first 15 steps) ---")
    for line in plan.splitlines()[:18]:
        print(line)


if __name__ == "__main__":
    main()
