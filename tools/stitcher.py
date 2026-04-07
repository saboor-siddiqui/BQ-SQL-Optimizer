"""
stitcher.py
-----------
Reassembles optimized chunks from optimized_chunks/ into a single
valid BigQuery SQL file using CREATE TEMP TABLE statements.

Output format (TEMP TABLE — NO WITH clauses):
  CREATE TEMP TABLE <name> AS (
    <inner SELECT body>
  );
  ...
  SELECT <final columns>
  FROM <last_temp_table>
  ...;

Handles two assembly modes:
  1. Multi-statement flat mode  — subquery_map.json exists and ALL entries are
     nesting_level=1 / parent_chunk=null.  Each optimized chunk is already a
     complete CREATE TEMP TABLE...SELECT block; emit them concatenated with
     blank lines between, then final SELECT.
  2. TEMP TABLE assembly mode   — dependency_map.json exists (CTE-based input),
     OR subquery_map has genuine nesting (mixed levels).  Reassemble TEMP TABLE
     statements in dependency order, append main query body (plain SELECT) last.

Writes: optimized_query.sql

Usage:
    python tools/stitcher.py
"""

import os
import json
import glob
import re
import subprocess
import sys
from collections import defaultdict, deque


OPTIMIZED_DIR = "optimized_chunks"
CHUNKS_DIR = "chunks"
OUTPUT_FILE = "optimized_query.sql"

# SQL reserved words that need backtick-quoting when used as temp table names
_SQL_RESERVED_WORDS = frozenset({
    "order", "group", "select", "from", "where", "join", "left", "right",
    "inner", "outer", "on", "and", "or", "not", "in", "is", "null", "true",
    "false", "as", "by", "having", "limit", "offset", "union", "intersect",
    "except", "with", "create", "drop", "alter", "insert", "update", "delete",
    "table", "temp", "temporary", "if", "exists", "case", "when", "then",
    "else", "end", "between", "like", "over", "partition", "window",
    "distinct", "all", "any", "some", "set", "into", "values", "default",
    "primary", "foreign", "key", "index", "view", "function", "procedure",
    "return", "returns", "begin", "commit", "rollback", "transaction",
})


# ---------------------------------------------------------------------------
# Reserved word guard
# ---------------------------------------------------------------------------

def reserved_word_guard(name: str) -> str:
    """
    If `name` is a SQL reserved word (case-insensitive), wrap it in backticks
    so it can safely be used as a TEMP TABLE name in BigQuery SQL output.
    """
    if name.lower() in _SQL_RESERVED_WORDS:
        return f"`{name}`"
    return name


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
    chunk is already a complete CREATE TEMP TABLE...SELECT block — not a CTE body.
    """
    return all(
        entry.get("nesting_level", 1) == 1 and entry.get("parent_chunk") is None
        for entry in subquery_map
    )


def is_multi_statement_nested(subquery_map: list) -> bool:
    """
    Return True when the subquery_map has multiple distinct statement_ids,
    each with its own nesting hierarchy.  Each statement must be assembled
    independently (temp tables per statement + final SELECT per statement).
    """
    stmt_ids = {e.get("statement_id", 1) for e in subquery_map}
    has_nesting = any(e.get("nesting_level", 1) > 1 for e in subquery_map)
    return len(stmt_ids) > 1 and has_nesting


def assemble_multi_statement(subquery_map: list, chunks: dict) -> str:
    """
    Flat multi-statement mode: each chunk is a complete SQL statement.
    Strip the chunk header comment, wrap in CREATE TEMP TABLE if needed, then
    join with '\\n\\n' separating statements.
    """
    statements = []
    for entry in subquery_map:
        chunk_id = entry["chunk_id"]
        if chunk_id not in chunks:
            print(f"[stitcher] Warning: optimized chunk for '{chunk_id}' not found — skipping.")
            continue
        body = strip_chunk_header(chunks[chunk_id]).strip()
        statements.append(body)

    if not statements:
        return "-- ERROR: No statements were assembled."

    print(f"[stitcher] Multi-statement mode: emitting {len(statements)} independent statement(s).")
    return "\n\n".join(statements)


def assemble_nested_multi_statement(subquery_map: list, chunks: dict) -> str:
    """
    Multi-statement nested mode: subquery_map has multiple statement_ids,
    each containing a hierarchy of nesting_levels.

    For each statement group (ordered by statement_id):
      1. Emit CREATE TEMP TABLE <name> AS (...); for every chunk at nesting_level > 1
         — ordered deepest first (highest nesting_level number first, so dependencies
           are always defined before their consumers within the same statement)
      2. Emit the outermost chunk (nesting_level == 1) as a plain SELECT ...;

    Extra chunks in optimized_chunks/ that are NOT in subquery_map (created during
    optimization) are placed automatically by scanning which subquery_map entries
    reference them, then assigning them to the correct statement at nesting_level + 1.

    Statement groups are separated by two blank lines.
    """
    from collections import defaultdict as _dd

    # Group entries by statement_id, preserving insertion order
    by_stmt: dict = _dd(list)
    all_map_chunk_ids = {e["chunk_id"] for e in subquery_map}
    for entry in subquery_map:
        by_stmt[entry.get("statement_id", 1)].append(entry)

    # Find extra chunks not in subquery_map (created during optimization)
    extra_chunks = sorted(name for name in chunks if name not in all_map_chunk_ids)
    if extra_chunks:
        print(f"\n[stitcher] Found {len(extra_chunks)} optimization-created chunk(s) "
              f"not in subquery_map: {extra_chunks}")

        # For each extra chunk, find which statement to place it in by scanning
        # which subquery_map entries reference it, then assign at level + 1.
        for extra_name in extra_chunks:
            best_stmt = None
            best_level = 0

            for stmt_id, entries in by_stmt.items():
                for entry in entries:
                    cid = entry["chunk_id"]
                    if cid not in chunks:
                        continue
                    body = strip_chunk_header(chunks[cid])
                    if re.search(rf'\b{re.escape(extra_name)}\b', body):
                        candidate_level = entry.get("nesting_level", 1) + 1
                        if candidate_level > best_level:
                            best_level = candidate_level
                            best_stmt = stmt_id

            if best_stmt is None:
                best_stmt = 1
                best_level = 2
                print(f"[stitcher] Warning: no referencing chunk found for '{extra_name}' "
                      f"— placing in statement 1 at level 2")

            print(f"[stitcher] Placing '{extra_name}' → statement {best_stmt}, level {best_level}")
            by_stmt[best_stmt].append({
                "chunk_id": extra_name,
                "nesting_level": best_level,
                "statement_id": best_stmt,
                "parent_chunk": None,
                "join_type": None,
            })

    all_stmt_blocks = []

    for stmt_id in sorted(by_stmt.keys()):
        entries = by_stmt[stmt_id]

        # Sort: deepest (highest nesting_level) first so each TEMP TABLE is defined
        # before anything that references it within the same statement
        sorted_entries = sorted(entries, key=lambda e: -e.get("nesting_level", 1))

        stmt_parts = []
        final_select = None

        for entry in sorted_entries:
            chunk_id = entry["chunk_id"]
            level = entry.get("nesting_level", 1)

            if chunk_id not in chunks:
                print(f"[stitcher] Warning: chunk '{chunk_id}' not found — skipping.")
                continue

            raw_sql = chunks[chunk_id]
            body = strip_chunk_header(raw_sql)

            if level == 1:
                # Outermost chunk = final plain SELECT for this statement
                final_select = strip_temp_table_wrapper(body, chunk_id)
                final_select = final_select.rstrip(";").rstrip() + ";"
            else:
                safe_name = reserved_word_guard(chunk_id)
                inner = strip_temp_table_wrapper(body, chunk_id)
                indented_inner = indent(inner, 2)
                stmt_parts.append(
                    f"CREATE TEMP TABLE {safe_name} AS (\n{indented_inner}\n);"
                )

        if final_select:
            stmt_parts.append(final_select)
        else:
            print(f"[stitcher] Warning: statement {stmt_id} has no outermost SELECT (level=1).")

        if stmt_parts:
            all_stmt_blocks.append("\n\n".join(stmt_parts))

        print(f"[stitcher] Statement {stmt_id}: assembled {len(stmt_parts)} part(s).")

    print(f"[stitcher] Nested multi-statement: {len(all_stmt_blocks)} statement block(s).")
    return "\n\n\n".join(all_stmt_blocks)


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
    written by the agent (e.g. order_aggregates.sql for a newly extracted temp table).
    """
    # Collect all .sql files in the optimized dir
    all_files = sorted(glob.glob(os.path.join(OPTIMIZED_DIR, "*.sql")))

    if not all_files:
        print(f"[stitcher] No optimized chunks found in {OPTIMIZED_DIR}/")
        print("[stitcher] Falling back to chunks/ directory (unoptimized).")
        all_files = sorted(glob.glob(os.path.join(CHUNKS_DIR, "chunk_*.sql")))

    chunks = {}
    for f in all_files:
        # Skip .gitkeep or empty sentinel files
        if os.path.basename(f).startswith("."):
            continue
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
    to other chunk names.  This picks up agent-created temp tables (e.g.
    order_aggregates) that were never in the original dependency_map.json.

    Returns a dep-map dict with the same structure as dependency_map.json:
        { chunk_name: { "type": "temp_table", "depends_on": [...] } }
    """
    chunk_names = set(chunks.keys()) - {"__MAIN_QUERY__"}
    inferred: dict = {}

    for name, sql in chunks.items():
        body = strip_chunk_header(sql)
        deps = []
        for other in chunk_names:
            if other == name:
                continue
            # Look for the other temp table name as a standalone word
            if re.search(rf'\b{re.escape(other)}\b', body):
                deps.append(other)

        ctype = "body" if name == "__MAIN_QUERY__" else "temp_table"
        inferred[name] = {"type": ctype, "depends_on": sorted(deps)}

    return inferred


def merge_dep_maps(original: dict, inferred: dict) -> dict:
    """
    Merge the original dependency_map.json (authoritative for known entries)
    with the inferred map (fills in agent-created temp tables that are missing).

    Strategy:
    - For keys present in original → keep original entry.
    - For keys in inferred but NOT in original → add them (new temp tables).

    Logs clearly so the operator can see what was auto-detected.
    """
    merged = dict(original)

    new_keys = set(inferred.keys()) - set(original.keys())
    if new_keys:
        print(f"\n[stitcher] Auto-detected {len(new_keys)} agent-created TEMP TABLE(s) "
              f"not in dependency_map.json:")
        for k in sorted(new_keys):
            merged[k] = inferred[k]
            print(f"  + {k}  depends_on={inferred[k]['depends_on']}")
    else:
        print("[stitcher] No new TEMP TABLEs detected beyond dependency_map.json.")

    # Also patch depends_on for known nodes that now reference a new temp table
    for k in original:
        for dep in original[k].get("depends_on", []):
            if dep not in merged:
                print(f"[stitcher] Warning: '{k}' depends on '{dep}' "
                      f"which has no entry — adding stub.")
                merged[dep] = {"type": "temp_table", "depends_on": []}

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
    Temp tables that nothing depends on go last among temp tables; __MAIN_QUERY__ always last.
    """
    if not dep_map:
        return []

    # Cycle detection
    cycles = detect_cycles(dep_map)
    if cycles:
        print("\n[stitcher] WARNING: Dependency cycles detected!")
        for cycle in cycles:
            print(f"  Cycle: {' → '.join(cycle)}")
        print("[stitcher] Breaking cycles alphabetically. Verify SQL is semantically correct.")
        dep_map = dict(dep_map)  # shallow copy
        for cycle in cycles:
            cycle_set = set(cycle)
            for node in cycle:
                if node in dep_map:
                    safe_deps = [
                        d for d in dep_map[node].get("depends_on", [])
                        if d not in cycle_set or d == dep_map[node].get("depends_on", [None])[0]
                    ]
                    dep_map[node] = dict(dep_map[node], depends_on=safe_deps)

    # Kahn's algorithm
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

    # Safety net: any node not reached appended alphabetically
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


def strip_temp_table_wrapper(sql: str, table_name: str) -> str:
    """
    Strip any existing CREATE TEMP TABLE wrapper from an optimized chunk file
    so the inner SELECT body can be re-wrapped cleanly.

    Handles these cases:
      1. Already a plain SELECT body → return as-is
      2. CREATE TEMP TABLE <name> AS ( ... ); → extract inner body
      3. WITH <name> AS ( ... ) legacy format → extract inner body
    """
    sql = sql.strip().rstrip(";").strip()

    # Case 1: already a plain SELECT
    if re.match(r'^\s*SELECT\b', sql, re.IGNORECASE):
        return sql

    # Case 2: CREATE TEMP TABLE <name> AS ( ... )
    m = re.match(
        r'^\s*CREATE\s+TEMP(?:ORARY)?\s+TABLE\s+\S+\s+AS\s*\((.*)\)\s*$',
        sql, re.IGNORECASE | re.DOTALL
    )
    if m:
        return m.group(1).strip()

    # Case 3: WITH <name> AS ( ... ) legacy format
    m = re.match(
        r'^\s*WITH\s+\w+\s+AS\s*\((.*)\)\s*$',
        sql, re.IGNORECASE | re.DOTALL
    )
    if m:
        return m.group(1).strip()

    return sql


def assemble(sorted_names: list, chunks: dict) -> str:
    """
    Assembles the final SQL using CREATE TEMP TABLE ... AS (...); structure.
    The final __MAIN_QUERY__ (or outer_select) is emitted as a plain SELECT.
    """
    parts = []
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
            safe_name = reserved_word_guard(name)
            inner = strip_temp_table_wrapper(body, name)
            indented = indent(inner, 2)
            parts.append(f"CREATE TEMP TABLE {safe_name} AS (\n{indented}\n);")

    if main_body:
        # The main body should be a plain SELECT; strip any CREATE TEMP TABLE wrapper
        main_body_clean = strip_temp_table_wrapper(main_body, "__MAIN_QUERY__")
        # Ensure it ends with a semicolon
        main_body_clean = main_body_clean.rstrip(";").rstrip() + ";"
        parts.append(main_body_clean)
    else:
        parts.append("-- WARNING: Main query body was not found in optimized chunks.")

    return "\n\n".join(parts)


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
    Validate the assembled SQL against BigQuery-specific TEMP TABLE rules.
    Returns a list of (check_name, passed: bool, detail: str) tuples.
    Scans line-by-line and reports exact line numbers for all violations.

    Checks:
      1. No WITH keyword in output (must use CREATE TEMP TABLE instead)
      2. No quoted INTERVAL syntax  (INTERVAL '90' DAY — invalid in BQ standard SQL)
      3. No SELECT * in any statement
      4. No duplicate TEMP TABLE names within the output file
      5. No inline FROM (...) or JOIN (...) subqueries
      6. No forward references (temp table used before it is defined)
    """
    results = []
    lines = sql.splitlines()

    # ── Build block-comment-aware code_lines (skips -- and /* */ lines) ───────
    block_comment_lines: set = set()
    in_block = False
    for i, line in enumerate(lines, 1):
        if in_block:
            block_comment_lines.add(i)
            if '*/' in line:
                in_block = False
                rest = line[line.index('*/') + 2:].strip()
                if rest:
                    block_comment_lines.discard(i)
        else:
            if '/*' in line:
                before = line[:line.index('/*')].strip()
                after_open = line[line.index('/*') + 2:]
                if '*/' not in after_open:
                    in_block = True
                    if not before:
                        block_comment_lines.add(i)

    code_lines = [
        (i + 1, line)
        for i, line in enumerate(lines)
        if not line.strip().startswith("--")
        and (i + 1) not in block_comment_lines
    ]

    # ── Check 1: No WITH keyword ──────────────────────────────────────────────
    with_violations = []
    for lineno, line in code_lines:
        clean_line = re.sub(r'/\*.*?\*/', '', line)  # strip inline block comments
        if re.search(r'\bWITH\b', clean_line, re.IGNORECASE):
            with_violations.append(f"Line {lineno}: {line.strip()[:80]}")
    results.append((
        "No WITH keyword (must use CREATE TEMP TABLE)",
        len(with_violations) == 0,
        "; ".join(with_violations) if with_violations else ""
    ))

    # ── Check 2: No quoted INTERVAL ───────────────────────────────────────────
    q_interval_violations = []
    for lineno, line in code_lines:
        if re.search(r"\bINTERVAL\s+'[^']+'\s+\w+", line, re.IGNORECASE):
            q_interval_violations.append(f"Line {lineno}: {line.strip()[:80]}")
    results.append((
        "No quoted INTERVAL syntax",
        len(q_interval_violations) == 0,
        "; ".join(q_interval_violations) if q_interval_violations else ""
    ))

    # ── Check 3: No SELECT * ─────────────────────────────────────────────────
    select_star_violations = []
    for lineno, line in code_lines:
        if re.search(r'\bSELECT\s+\*', line, re.IGNORECASE):
            select_star_violations.append(f"Line {lineno}: {line.strip()[:80]}")
    results.append((
        "No SELECT *",
        len(select_star_violations) == 0,
        "; ".join(select_star_violations) if select_star_violations else ""
    ))

    # ── Check 4: No duplicate TEMP TABLE names ────────────────────────────────
    temp_table_names = []
    for lineno, line in code_lines:
        m = re.match(r'\s*CREATE\s+TEMP(?:ORARY)?\s+TABLE\s+(`?\w+`?)', line, re.IGNORECASE)
        if m:
            temp_table_names.append((m.group(1).strip('`').upper(), lineno))
    seen_names: dict = {}
    dup_violations = []
    for name, lineno in temp_table_names:
        if name in seen_names:
            dup_violations.append(
                f"Line {lineno}: duplicate TEMP TABLE name '{name}' "
                f"(first defined at line {seen_names[name]})"
            )
        else:
            seen_names[name] = lineno
    results.append((
        "No duplicate TEMP TABLE names",
        len(dup_violations) == 0,
        "; ".join(dup_violations) if dup_violations else ""
    ))

    # ── Check 5: No inline FROM/JOIN subqueries ───────────────────────────────
    inline_violations = []
    for lineno, line in code_lines:
        clean_line = re.sub(r'/\*.*?\*/', '', line)  # strip inline block comments
        if re.search(r'\b(?:FROM|JOIN)\s*\(', clean_line, re.IGNORECASE):
            inline_violations.append(f"Line {lineno}: {line.strip()[:80]}")
    results.append((
        "No inline FROM/JOIN subqueries",
        len(inline_violations) == 0,
        "; ".join(inline_violations[:3]) if inline_violations else ""
    ))

    # ── Check 6: No forward references ───────────────────────────────────────
    # Build ordered list of defined temp table names and where they're defined
    defined_order = []  # [(name, lineno)]
    for lineno, line in code_lines:
        m = re.match(r'\s*CREATE\s+TEMP(?:ORARY)?\s+TABLE\s+(`?\w+`?)', line, re.IGNORECASE)
        if m:
            defined_order.append((m.group(1).strip('`').upper(), lineno))

    forward_violations = []
    all_defined_names = {n for n, _ in defined_order}
    defined_so_far: set = set()
    # Track which lines are inside a CREATE TEMP TABLE body
    current_table_start_line = None
    brace_depth = 0
    in_create_body = False
    body_lines_by_table: dict = defaultdict(list)
    current_table_name_tracking = None

    # Simple pass: for each CREATE TEMP TABLE block, check if its body
    # references any temp table not yet defined above it
    create_definition_lines = {lineno: name.strip('`').upper()
                                for name, lineno in defined_order}

    stmt_texts = _split_stmts_for_validation(sql)
    stmt_defined_before = set()
    for stmt in stmt_texts:
        stmt_upper = stmt.upper().strip()
        m = re.match(r'CREATE\s+TEMP(?:ORARY)?\s+TABLE\s+(`?\w+`?)', stmt_upper)
        if m:
            this_name = m.group(1).strip('`')
            # Check if this table's body references any table not yet defined
            for other_name in all_defined_names:
                if other_name == this_name:
                    continue
                if other_name not in stmt_defined_before:
                    # Check if this name is actually referenced in the body
                    body_match = re.search(
                        rf'\b{re.escape(other_name)}\b',
                        stmt_upper
                    )
                    if body_match:
                        forward_violations.append(
                            f"TEMP TABLE '{this_name}' references '{other_name}' "
                            f"which is defined later (forward reference)"
                        )
            stmt_defined_before.add(this_name)

    results.append((
        "No forward references between TEMP TABLEs",
        len(forward_violations) == 0,
        "; ".join(forward_violations[:3]) if forward_violations else ""
    ))

    # Print checklist with line numbers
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

    if "WITH" in upper and not re.search(r'--.*WITH', upper):
        warnings.append("WITH keyword detected — output must use CREATE TEMP TABLE instead.")

    if "SELECT *" in upper:
        warnings.append("SELECT * still present — consider specifying columns explicitly.")

    if not re.search(r'_PARTITIONDATE|_PARTITIONTIME|DATE\(|TIMESTAMP_TRUNC', upper):
        warnings.append("No obvious partition filter detected. Verify partition pruning is in place.")

    # Check for duplicate TEMP TABLE names
    temp_names = re.findall(r'CREATE\s+TEMP(?:ORARY)?\s+TABLE\s+(`?\w+`?)', sql, re.IGNORECASE)
    seen = set()
    for name in temp_names:
        clean = name.strip('`').upper()
        if clean in seen:
            warnings.append(f"Duplicate TEMP TABLE name detected: '{name}'")
        seen.add(clean)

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

    elif subquery_map is not None and is_multi_statement_nested(subquery_map):
        # ── PATH A2: multi-statement each with nested subqueries ─────────────
        print("\n[stitcher] Detected multi-statement nested subquery_map — "
              "using statement-aware TEMP TABLE assembly.")
        final_sql = assemble_nested_multi_statement(subquery_map, chunks)

    else:
        # ── PATH B: TEMP TABLE assembly (dependency_map or nested subquery_map) ─
        print("\n[stitcher] Using TEMP TABLE dependency assembly.")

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
    basic_warnings = validate_basic(final_sql)
    if basic_warnings:
        print("\n[stitcher] Additional validation warnings:")
        for w in basic_warnings:
            print(f"  ⚠  {w}")
    else:
        print("[stitcher] Validation: no additional issues found.")

    # ── 9. Auto-run verify_output.py ─────────────────────────────────────────
    print("\n[stitcher] Running verify_output.py...")
    verify_script = os.path.join("tools", "verify_output.py")
    if os.path.exists(verify_script):
        try:
            result = subprocess.run(
                [sys.executable, verify_script, OUTPUT_FILE],
                capture_output=True,
                text=True
            )
            print(result.stdout)
            if result.stderr:
                print(result.stderr)
            if result.returncode != 0:
                print("[stitcher] WARNING: verify_output.py found issues — review before use")
            else:
                print("[stitcher] verify_output.py: all checks passed.")
        except Exception as e:
            print(f"[stitcher] Could not run verify_output.py: {e}")
    else:
        print(f"[stitcher] verify_output.py not found at {verify_script} — skipping.")

    print("\n[stitcher] Done.")


if __name__ == "__main__":
    main()
