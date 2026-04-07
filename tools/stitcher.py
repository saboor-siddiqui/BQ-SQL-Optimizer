"""
stitcher.py
-----------
Reassembles optimized chunks from optimized_chunks/ into a single
valid BigQuery SQL file, respecting CTE dependency order.

Handles two assembly modes:
  1. Multi-statement flat mode  — subquery_map.json exists and ALL entries are
     nesting_level=1 / parent_chunk=null.  Each optimized chunk is already a
     complete WITH...SELECT statement; emit them semicolon-separated.
  2. CTE assembly mode          — dependency_map.json exists (CTE-based input),
     OR subquery_map has genuine nesting (mixed levels).  Reassemble CTEs in
     dependency order, append main query body last.

Writes: optimized_query.sql

Usage:
    python tools/stitcher.py
"""

import os
import json
import glob
import re
from collections import defaultdict, deque


OPTIMIZED_DIR = "optimized_chunks"
CHUNKS_DIR = "chunks"
OUTPUT_FILE = "optimized_query.sql"


# ---------------------------------------------------------------------------
# Map loaders
# ---------------------------------------------------------------------------

def load_subquery_map() -> list | None:
    """Return subquery_map.json contents, or None if the file does not exist."""
    path = os.path.join(CHUNKS_DIR, "subquery_map.json")
    if not os.path.exists(path):
        return None
    with open(path) as f:
        return json.load(f)


def is_flat_multi_statement(subquery_map: list) -> bool:
    """
    Return True when every entry in the map is a top-level statement
    (nesting_level == 1, parent_chunk == null).  This means each optimized
    chunk is already a complete WITH...SELECT block — not a CTE body.
    """
    return all(
        entry.get("nesting_level", 1) == 1 and entry.get("parent_chunk") is None
        for entry in subquery_map
    )


def assemble_multi_statement(subquery_map: list, chunks: dict) -> str:
    """
    Flat multi-statement mode: each chunk is a complete SQL statement.
    Strip the chunk header comment, remove any trailing semicolon, then
    join with ';\n\n' and append a final semicolon.
    """
    statements = []
    for entry in subquery_map:
        chunk_id = entry["chunk_id"]
        if chunk_id not in chunks:
            print(f"[stitcher] Warning: optimized chunk for '{chunk_id}' not found — skipping.")
            continue
        body = strip_chunk_header(chunks[chunk_id]).strip().rstrip(";").rstrip()
        statements.append(body)

    if not statements:
        return "-- ERROR: No statements were assembled."

    print(f"[stitcher] Multi-statement mode: emitting {len(statements)} independent statement(s).")
    return ";\n\n".join(statements) + ";"


def load_dependency_map() -> dict:
    dep_path = os.path.join(CHUNKS_DIR, "dependency_map.json")
    if not os.path.exists(dep_path):
        print("[stitcher] Warning: dependency_map.json not found. Using file order.")
        return {}
    with open(dep_path) as f:
        return json.load(f)


def load_optimized_chunks() -> dict:
    """
    Returns dict: { chunk_name -> sql_content }

    Scans both the canonical chunk_*.sql pattern AND any extra *.sql files
    written by the agent (e.g. order_aggregates.sql for a newly extracted CTE).
    """
    # Collect all .sql files in the optimized dir
    all_files = sorted(glob.glob(os.path.join(OPTIMIZED_DIR, "*.sql")))

    if not all_files:
        print(f"[stitcher] No optimized chunks found in {OPTIMIZED_DIR}/")
        print("[stitcher] Falling back to chunks/ directory (unoptimized).")
        all_files = sorted(glob.glob(os.path.join(CHUNKS_DIR, "chunk_*.sql")))

    chunks = {}
    for f in all_files:
        with open(f) as fh:
            content = fh.read()
        name = extract_chunk_name(content, f)
        chunks[name] = content
        print(f"[stitcher] Loaded: {f}  (name={name})")

    return chunks


def extract_chunk_name(content: str, filepath: str) -> str:
    """
    Extract the logical name from the chunk header comment.
    Falls back to filename stem.
    """
    m = re.search(r'Name:\s*(\S+)', content)
    if m:
        return m.group(1)
    # Fallback: use filename
    base = os.path.basename(filepath)
    return os.path.splitext(base)[0]


def infer_dependencies_from_sql(chunks: dict) -> dict:
    """
    Build a dependency map by scanning each chunk's SQL for references
    to other chunk names.  This picks up agent-created CTEs (e.g.
    order_aggregates) that were never in the original dependency_map.json.

    Returns a dep-map dict with the same structure as dependency_map.json:
        { chunk_name: { "type": "cte", "depends_on": [...] } }
    """
    chunk_names = set(chunks.keys()) - {"__MAIN_QUERY__"}
    inferred: dict = {}

    for name, sql in chunks.items():
        body = strip_chunk_header(sql)
        deps = []
        for other in chunk_names:
            if other == name:
                continue
            # Look for the other CTE name as a standalone word (FROM x / JOIN x / CTE ref)
            if re.search(rf'\b{re.escape(other)}\b', body):
                deps.append(other)

        ctype = "body" if name == "__MAIN_QUERY__" else "cte"
        inferred[name] = {"type": ctype, "depends_on": sorted(deps)}

    return inferred


def merge_dep_maps(original: dict, inferred: dict) -> dict:
    """
    Merge the original dependency_map.json (authoritative for known CTEs)
    with the inferred map (fills in agent-created CTEs that are missing).

    Strategy:
    - For keys present in original → keep original entry (it was hand-crafted
      or written by the chunker and is more reliable).
    - For keys in inferred but NOT in original → add them (these are new CTEs
      the agent promoted, e.g. order_aggregates extracted from a subquery).

    Logs clearly so the operator can see what was auto-detected.
    """
    merged = dict(original)

    new_keys = set(inferred.keys()) - set(original.keys())
    if new_keys:
        print(f"\n[stitcher] Auto-detected {len(new_keys)} agent-created CTE(s) "
              f"not in dependency_map.json:")
        for k in sorted(new_keys):
            merged[k] = inferred[k]
            print(f"  + {k}  depends_on={inferred[k]['depends_on']}")
    else:
        print("[stitcher] No new CTEs detected beyond dependency_map.json.")

    # Also patch depends_on for known nodes that now reference a new CTE
    # (the original map may list a dependency that didn't exist before)
    for k in original:
        for dep in original[k].get("depends_on", []):
            if dep not in merged:
                # dep was referenced but never had an entry — add a stub
                print(f"[stitcher] Warning: '{k}' depends on '{dep}' "
                      f"which has no entry — adding stub.")
                merged[dep] = {"type": "cte", "depends_on": []}

    return merged


def detect_cycles(dep_map: dict) -> list:
    """
    Detect cycles in the dependency graph using iterative DFS.
    Returns a list of cycles; each cycle is a list of node names forming the loop.
    An empty list means no cycles.
    """
    WHITE, GRAY, BLACK = 0, 1, 2
    color = {n: WHITE for n in dep_map}
    cycles: list = []

    for start in dep_map:
        if color[start] != WHITE:
            continue

        # Iterative DFS with explicit stack
        stack = [(start, iter(sorted(dep_map.get(start, {}).get("depends_on", []))))]
        path: list = [start]
        color[start] = GRAY

        while stack:
            node, children = stack[-1]
            try:
                child = next(children)
                if child not in dep_map:
                    continue
                if color[child] == GRAY:
                    # Cycle detected — extract the cycle from path
                    try:
                        idx = path.index(child)
                        cycles.append(path[idx:] + [child])
                    except ValueError:
                        cycles.append([child])
                elif color[child] == WHITE:
                    color[child] = GRAY
                    path.append(child)
                    stack.append(
                        (child, iter(sorted(dep_map.get(child, {}).get("depends_on", []))))
                    )
            except StopIteration:
                color[node] = BLACK
                stack.pop()
                if path and path[-1] == node:
                    path.pop()

    return cycles


def topological_sort(dep_map: dict) -> list:
    """
    Kahn's algorithm — returns chunk names in dependency order.
    CTEs that nothing depends on go last among CTEs; __MAIN_QUERY__ always last.

    If cycles are detected, they are broken alphabetically (safe fallback —
    BigQuery will catch genuine SQL cycles at parse time).  A WARNING comment
    is printed so the operator knows which CTEs were affected.
    """
    if not dep_map:
        return []

    # ── Cycle detection ───────────────────────────────────────────────────────
    cycles = detect_cycles(dep_map)
    if cycles:
        print("\n[stitcher] WARNING: Dependency cycles detected!")
        for cycle in cycles:
            print(f"  Cycle: {' → '.join(cycle)}")
        print("[stitcher] Breaking cycles alphabetically. Verify SQL is semantically correct.")
        # Remove cycle-causing edges (keep the node, drop the back-edge)
        dep_map = dict(dep_map)  # shallow copy
        cycle_nodes: set = set()
        for cycle in cycles:
            cycle_nodes.update(cycle)
            for node in cycle:
                if node in dep_map:
                    # Remove dependencies that point to earlier nodes in the cycle
                    cycle_set = set(cycle)
                    safe_deps = [
                        d for d in dep_map[node].get("depends_on", [])
                        if d not in cycle_set or d == dep_map[node].get("depends_on", [None])[0]
                    ]
                    dep_map[node] = dict(dep_map[node], depends_on=safe_deps)

    # ── Kahn's algorithm ──────────────────────────────────────────────────────
    in_degree = defaultdict(int)
    graph = defaultdict(list)
    all_nodes = set(dep_map.keys())

    for node, meta in dep_map.items():
        in_degree.setdefault(node, 0)
        for dep in meta.get("depends_on", []):
            if dep in all_nodes:
                graph[dep].append(node)
                in_degree[node] += 1

    queue = deque(
        sorted([n for n in all_nodes if in_degree[n] == 0 and n != "__MAIN_QUERY__"])
    )
    result = []

    while queue:
        node = queue.popleft()
        if node == "__MAIN_QUERY__":
            continue
        result.append(node)
        for neighbor in sorted(graph[node]):
            in_degree[neighbor] -= 1
            if in_degree[neighbor] == 0 and neighbor != "__MAIN_QUERY__":
                queue.append(neighbor)

    # Safety net: any node not reached (residual from broken cycles) appended alphabetically
    visited = set(result)
    for node in sorted(all_nodes):
        if node not in visited and node != "__MAIN_QUERY__":
            result.append(node)

    # Append main query last
    if "__MAIN_QUERY__" in all_nodes:
        result.append("__MAIN_QUERY__")

    return result


def strip_chunk_header(sql: str) -> str:
    """
    Remove the chunk header comment block added by the chunker.
    """
    lines = sql.splitlines()
    clean = []
    in_header = True
    for line in lines:
        if in_header and (line.startswith("--") or line.strip() == ""):
            continue
        else:
            in_header = False
            clean.append(line)
    return "\n".join(clean).strip()


def strip_cte_wrapper(sql: str, cte_name: str) -> str:
    """
    If the optimized chunk was written as a full SELECT statement,
    extract just the inner body for use inside the WITH block.
    The agent may have written: SELECT ... or WITH ... AS (SELECT ...)
    We want just the SELECT body to place inside: cte_name AS (...)
    """
    sql = sql.strip()

    # If it starts with SELECT, it's already the body
    if re.match(r'^\s*SELECT', sql, re.IGNORECASE):
        return sql

    # If it wraps itself in WITH name AS (...), extract the inner body
    m = re.match(
        r'^\s*WITH\s+\w+\s+AS\s*\((.*)\)\s*$',
        sql, re.IGNORECASE | re.DOTALL
    )
    if m:
        return m.group(1).strip()

    return sql


def assemble(sorted_names: list, chunks: dict) -> str:
    """
    Assembles the final SQL with proper WITH ... AS (...) structure.
    """
    cte_parts = []
    main_body = None

    for name in sorted_names:
        if name not in chunks:
            print(f"[stitcher] Warning: chunk '{name}' not found in optimized_chunks/. Skipping.")
            continue

        raw_sql = chunks[name]
        body = strip_chunk_header(raw_sql)

        if name == "__MAIN_QUERY__":
            main_body = body
        else:
            inner = strip_cte_wrapper(body, name)
            cte_parts.append(f"{name} AS (\n  {indent(inner, 2)}\n)")

    lines = []

    if cte_parts:
        lines.append("WITH")
        for i, part in enumerate(cte_parts):
            comma = "," if i < len(cte_parts) - 1 else ""
            lines.append(part + comma)
        lines.append("")

    if main_body:
        lines.append(main_body)
    else:
        lines.append("-- WARNING: Main query body was not found in optimized chunks.")

    return "\n".join(lines)


def indent(text: str, spaces: int) -> str:
    pad = " " * spaces
    return "\n".join(
        (pad + line) if line.strip() else line
        for line in text.splitlines()
    )


def _split_stmts_for_validation(sql: str) -> list:
    """Minimal statement splitter for validate_bq_syntax — skips comments/strings."""
    statements, current = [], []
    i, n = 0, len(sql)
    while i < n:
        if sql[i:i+2] == '--':
            end = sql.find('\n', i); end = n if end == -1 else end + 1
            current.append(sql[i:end]); i = end; continue
        if sql[i:i+2] == '/*':
            end = sql.find('*/', i + 2); end = n if end == -1 else end + 2
            current.append(sql[i:end]); i = end; continue
        if sql[i] in ('"', "'", '`'):
            quote, j = sql[i], i + 1
            while j < n:
                if sql[j] == '\\': j += 2; continue
                if sql[j] == quote: j += 1; break
                j += 1
            current.append(sql[i:j]); i = j; continue
        if sql[i] == ';':
            stmt = ''.join(current).strip()
            if stmt: statements.append(stmt)
            current = []; i += 1; continue
        current.append(sql[i]); i += 1
    remaining = ''.join(current).strip()
    if remaining: statements.append(remaining)
    return statements


def validate_bq_syntax(sql: str) -> list:
    """
    Validate the assembled SQL against BigQuery-specific rules.
    Returns a list of (check_name, passed: bool, detail: str) tuples.
    Prints a PASS/FAIL checklist.

    Checks:
      1. No nested WITH clause inside a CTE definition
      2. No quoted INTERVAL syntax  (INTERVAL '90' DAY — invalid in BQ standard SQL)
      3. No SELECT * in any CTE or final SELECT
      4. No duplicate CTE names within the same statement
    """
    results = []

    # Check 1: No nested WITH (WITH inside a CTE body)
    # Pattern: AS ( ... WITH  — simplified; catches the most common case
    nested = re.search(r'\bAS\s*\(\s*(?:--[^\n]*)?\s*WITH\b', sql, re.IGNORECASE | re.DOTALL)
    results.append((
        "No nested WITH clauses",
        not bool(nested),
        f"Found at: {nested.group(0)[:40]!r}" if nested else ""
    ))

    # Check 2: No quoted INTERVAL (INTERVAL '90' DAY)
    q_interval = re.search(r"\bINTERVAL\s+'[^']+'\s+\w+", sql, re.IGNORECASE)
    results.append((
        "No quoted INTERVAL syntax",
        not bool(q_interval),
        f"Found: {q_interval.group(0)!r}" if q_interval else ""
    ))

    # Check 3: No SELECT *
    select_star = re.search(r'\bSELECT\s+\*', sql, re.IGNORECASE)
    results.append((
        "No SELECT *",
        not bool(select_star),
        "SELECT * present — enumerate columns explicitly" if select_star else ""
    ))

    # Check 4: No duplicate CTE names within same statement
    statements = _split_stmts_for_validation(sql)
    dup_detail = []
    for i, stmt in enumerate(statements, 1):
        names = re.findall(r'\b(\w+)\s+AS\s*\(', stmt, re.IGNORECASE)
        seen: set = set()
        for name in names:
            if name.upper() in seen:
                dup_detail.append(f"Stmt {i}: '{name}'")
            seen.add(name.upper())
    results.append((
        "No duplicate CTE names",
        len(dup_detail) == 0,
        "; ".join(dup_detail) if dup_detail else ""
    ))

    # Print checklist
    print("\n[stitcher] BQ syntax validation:")
    for check_name, passed, detail in results:
        status = "  PASS" if passed else "  FAIL"
        suffix = f"  — {detail}" if detail else ""
        print(f"{status}  [{check_name}]{suffix}")

    return results


def validate_basic(sql: str) -> list:
    """
    Basic sanity checks on the assembled SQL.
    Returns list of warnings.
    """
    warnings = []
    upper = sql.upper()

    if "SELECT *" in upper:
        warnings.append("SELECT * still present — consider specifying columns explicitly.")

    if not re.search(r'_PARTITIONDATE|_PARTITIONTIME|DATE\(|TIMESTAMP_TRUNC', upper):
        warnings.append("No obvious partition filter detected. Verify partition pruning is in place.")

    # Check for duplicate CTE names
    cte_names = re.findall(r'\b(\w+)\s+AS\s*\(', sql, re.IGNORECASE)
    seen = set()
    for name in cte_names:
        if name.upper() in seen:
            warnings.append(f"Duplicate CTE name detected: '{name}'")
        seen.add(name.upper())

    return warnings


def main():
    # ── 1. Load all optimized chunk SQL ──────────────────────────────────────
    chunks = load_optimized_chunks()

    if not chunks:
        print("[stitcher] Nothing to stitch. Exiting.")
        return

    # ── 2. Detect input type and choose assembly mode ─────────────────────────
    subquery_map = load_subquery_map()

    if subquery_map is not None and is_flat_multi_statement(subquery_map):
        # ── PATH A: flat multi-statement (each chunk = complete SQL statement) ─
        print("\n[stitcher] Detected flat subquery_map — using multi-statement assembly.")
        final_sql = assemble_multi_statement(subquery_map, chunks)

    else:
        # ── PATH B: CTE assembly (dependency_map or nested subquery_map) ──────
        print("\n[stitcher] Using CTE dependency assembly.")

        original_dep_map = load_dependency_map()

        # ── 3. Infer deps from actual SQL content ─────────────────────────────
        print("\n[stitcher] Inferring dependencies from SQL content...")
        inferred_dep_map = infer_dependencies_from_sql(chunks)

        # ── 4. Merge: original is authoritative; inferred fills gaps ──────────
        print("\n[stitcher] Merging dependency maps...")
        dep_map = merge_dep_maps(original_dep_map, inferred_dep_map)

        # ── 5. Topological sort ───────────────────────────────────────────────
        if dep_map:
            sorted_names = topological_sort(dep_map)
            # Safety net: include any chunks that slipped through
            for name in chunks:
                if name not in sorted_names:
                    print(f"[stitcher] Warning: '{name}' not in sorted order — inserting before main.")
                    idx = (sorted_names.index("__MAIN_QUERY__")
                           if "__MAIN_QUERY__" in sorted_names else len(sorted_names))
                    sorted_names.insert(idx, name)
        else:
            sorted_names = sorted(
                [n for n in chunks if n != "__MAIN_QUERY__"]
            ) + (["__MAIN_QUERY__"] if "__MAIN_QUERY__" in chunks else [])

        print(f"\n[stitcher] Assembly order: {sorted_names}")
        final_sql = assemble(sorted_names, chunks)

    # ── 6. BQ syntax validation (before writing) ─────────────────────────────
    bq_checks = validate_bq_syntax(final_sql)
    failed_checks = [c for c in bq_checks if not c[1]]
    if failed_checks:
        print(f"\n[stitcher] {len(failed_checks)} BQ syntax check(s) failed — review before use.")

    # ── 7. Write output ───────────────────────────────────────────────────────
    with open(OUTPUT_FILE, "w") as f:
        f.write(final_sql)

    print(f"\n[stitcher] Written: {OUTPUT_FILE} ({len(final_sql.splitlines())} lines)")

    # ── 8. Basic validate ─────────────────────────────────────────────────────
    warnings = validate_basic(final_sql)
    if warnings:
        print("\n[stitcher] Additional validation warnings:")
        for w in warnings:
            print(f"  ⚠  {w}")
    else:
        print("[stitcher] Validation: no additional issues found.")

    print("\n[stitcher] Done. Run: python tools/verify_output.py")


if __name__ == "__main__":
    main()
