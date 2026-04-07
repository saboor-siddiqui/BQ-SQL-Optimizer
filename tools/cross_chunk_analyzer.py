"""
cross_chunk_analyzer.py
------------------------
Reads all annotation JSONs from annotations/ and the dependency map.
Identifies cross-chunk issues: duplicate CTEs, partition filters that need
pushing upstream, and ranks chunks by optimization priority.

Also performs SQL fingerprinting on the actual chunk files to catch
identical/near-identical subqueries that the annotation-level scan may miss,
and identifies the same base table being scanned in multiple chunks.

Writes: cross_chunk_report.json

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
    pattern = os.path.join(ANNOTATIONS_DIR, "chunk_*.json")
    files = sorted(glob.glob(pattern))
    annotations = []
    for f in files:
        with open(f) as fh:
            try:
                data = json.load(fh)
                annotations.append(data)
            except json.JSONDecodeError as e:
                print(f"[cross] Warning: Could not parse {f}: {e}")
    print(f"[cross] Loaded {len(annotations)} annotation files.")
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
                    "consolidate into a single shared CTE."
                )
            })
    return duplicates


def find_repeated_table_scans(annotations: list) -> list:
    """
    Identify base tables referenced in multiple chunks by extracting fully-qualified
    table names (project.dataset.table or dataset.table) from annotation line_hints,
    descriptions, and fix fields.  Tables appearing in 2+ chunks are candidates for
    a shared upstream CTE.
    """
    # Match backtick-quoted or bare 3-part and 2-part identifiers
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
                    # Skip very short/generic matches like "a.b"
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
                    "If the scan logic is identical, extract it into a shared base CTE."
                )
            })
    return repeated


def find_duplicate_cte_logic(annotations: list) -> list:
    duplicates = []
    seen_patterns = defaultdict(list)

    for ann in annotations:
        for issue in ann.get("issues", []):
            key = (
                issue.get("type", ""),
                issue.get("line_hint", "")[:40].lower().strip()
            )
            seen_patterns[key].append(ann["chunk_id"])

    for key, chunk_ids in seen_patterns.items():
        if len(chunk_ids) > 1:
            duplicates.append({
                "pattern": key[0],
                "hint": key[1],
                "found_in_chunks": chunk_ids,
                "recommendation": "Review these chunks for duplicate logic. Consider merging into a single CTE."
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


def rank_chunks_by_cost(annotations: list) -> list:
    severity_score = {"high": 3, "medium": 2, "low": 1}
    bytes_score = {"high": 3, "medium": 2, "low": 1}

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
                    "action": "Extract repeated subquery into a shared CTE above this chunk."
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
    Replaces / supersedes the original find_repeated_table_scans().
    """
    _table_pat = re.compile(
        r'`([a-z][a-z0-9_]*\.[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*)`'
        r'|([a-z][a-z0-9_]*\.[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*)'
        r'|`([a-z][a-z0-9_]*\.[a-z][a-z0-9_]*)`'
        r'|([a-z][a-z0-9_]*\.[a-z][a-z0-9_]*)',
        re.IGNORECASE
    )

    # table → set of chunk_ids that reference it
    table_chunks: dict = defaultdict(set)
    # table → count of total references (including multiple issues in same chunk)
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
                    "If scan logic is identical, extract into a shared base CTE."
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
    a date/partition filter is present.  Flags chunks where such a filter is
    conspicuously absent — these are the highest byte-scan risk issues.

    Checks annotation issue descriptions for table mentions + missing_partition_filter type.
    """
    _table_pat = re.compile(
        r'`?([a-z][a-z0-9_]*)\.[a-z][a-z0-9_]*\.([a-z][a-z0-9_]*)`?',
        re.IGNORECASE
    )
    flagged = []

    for ann in annotations:
        chunk_id = ann["chunk_id"]
        # Collect table names mentioned in issues for this chunk
        tables_mentioned: set = set()
        has_partition_issue = False

        for issue in ann.get("issues", []):
            if issue.get("type") == "missing_partition_filter":
                has_partition_issue = True
            for field in ("line_hint", "description", "fix"):
                text = issue.get(field, "")
                for m in _table_pat.finditer(text):
                    tbl = m.group(2).lower()  # just the table name part
                    tables_mentioned.add(tbl)

        # Also check the bytes_scan_risk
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
                        "or _PARTITIONDATE filter at the earliest possible CTE."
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

    # Group by statement_id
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
                        "Promote to a named CTE to reduce depth."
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
    If the same unit (DAY/MONTH/YEAR) appears with different N values across chunks
    (especially for 'orders' or 'lookback' contexts), flag it as a potential
    window inconsistency that may cause silent data mismatches.
    """
    # unit → { (N, chunk_id) }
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
                "review the chunks and merge if the logic is identical. Keep the merged CTE "
                "at the earliest point in dependency order."
            ),
            "deduplicate_table_scans": (
                "For each entry in repeated_table_scans, check whether the scan logic is "
                "identical across chunks. If so, extract it into a shared base CTE and "
                "reference it from all consumer chunks."
            ),
            "fix_unfiltered_scans": (
                "For each entry in unfiltered_large_table_scans, add a DATE/partition filter "
                "to the earliest CTE that scans that table. This is the highest-priority "
                "bytes-reduction opportunity."
            ),
            "promote_deep_subqueries": (
                "For each entry in deep_nesting (level >= 4), promote the subquery to a "
                "named CTE. This is mandatory for non-CTE inputs."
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
                "to a new named CTE placed before the first chunk that uses it."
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


if __name__ == "__main__":
    main()
