"""
sql_chunker.py
--------------
Splits a large BigQuery SQL file into semantic chunks (one per CTE or major subquery).
Writes chunks to chunks/ and a dependency/subquery map.

Handles three SQL structure types:
  'cte'     — SQL starts with WITH clause; one chunk per CTE + __MAIN_QUERY__
  'non_cte' — No WITH clause; chunks by subquery nesting (FROM/JOIN subqueries)
  'mixed'   — WITH clause AND inline subqueries within CTE bodies

Edge cases handled by the sqlglot AST approach:
  1. Alias before subquery in text:    AST registers alias at ( position, not SELECT
  2. Same alias in different stmts:    chunk_id prefixed with stmt_name (keyed by stmt_idx)
  3. Mixed CTE + inline subqueries:    detect_sql_structure returns 'mixed', both paths run
  4. No trailing semicolon:            split_statements captures the remaining text
  5. Dollar-quoted strings ($$...$$):  split_statements skips the entire $tag$...$tag$ block
  6. CASE WHEN IN (SELECT ...):        not at exp.From/exp.Join position — not promoted
  7. OVER (PARTITION BY ...):          exp.Window node, no exp.Subquery at FROM position
  8. ARRAY/STRUCT constructors:        exp.Array/exp.Struct, not exp.Subquery at FROM position

Usage:
    python tools/sql_chunker.py <path_to_sql_file>
    python tools/sql_chunker.py --test              # run self-tests
"""

import sys
import os
import re
import json

try:
    import sqlglot
    import sqlglot.expressions as exp
except ImportError:
    print("[chunker] sqlglot not found. Run: pip install sqlglot")
    sys.exit(1)


OUTPUT_DIR = "chunks"
ANNOTATION_DIR = "annotations"
OPTIMIZED_DIR = "optimized_chunks"


def ensure_dirs():
    for d in [OUTPUT_DIR, ANNOTATION_DIR, OPTIMIZED_DIR]:
        os.makedirs(d, exist_ok=True)


# ---------------------------------------------------------------------------
# SQL structure detection
# ---------------------------------------------------------------------------

def detect_sql_structure(sql: str) -> str:
    """
    Classify the SQL structure:
      'cte'     — starts with WITH clause, no inline FROM/JOIN subqueries in CTE bodies
      'non_cte' — no WITH clause
      'mixed'   — has WITH clause AND inline subqueries within at least one CTE body

    This drives the branching in extract_ctes_and_body().
    """
    stripped = sql.strip()
    if not stripped.upper().startswith('WITH'):
        return 'non_cte'

    # Has WITH — inspect CTE bodies for inline subqueries via AST
    try:
        tree = sqlglot.parse_one(stripped, dialect="bigquery",
                                 error_level=sqlglot.ErrorLevel.WARN)
        with_clause = tree.find(exp.With)
        if with_clause:
            for cte in with_clause.expressions:
                for node in cte.this.walk():
                    if isinstance(node, exp.From) and isinstance(node.args.get("this"), exp.Subquery):
                        return 'mixed'
                    if isinstance(node, exp.Join) and isinstance(node.args.get("this"), exp.Subquery):
                        return 'mixed'
    except Exception:
        pass

    return 'cte'


# ---------------------------------------------------------------------------
# Statement splitter (respects comments, quoted strings, dollar-quotes)
# ---------------------------------------------------------------------------

def split_statements(sql: str) -> list:
    """
    Split SQL into individual statements on semicolons, correctly skipping
    semicolons inside:
      - line comments  (-- ...)
      - block comments (/* ... */)
      - dollar-quoted strings ($$ ... $$ or $tag$ ... $tag$)  [edge case 5]
      - quoted strings (' ... ' / " ... " / ` ... `)
    The last statement is kept even if it has no trailing semicolon [edge case 4].
    """
    statements = []
    current: list = []
    i = 0
    n = len(sql)

    while i < n:
        # ── line comment ─────────────────────────────────────────────────────
        if sql[i:i+2] == '--':
            end = sql.find('\n', i)
            end = n if end == -1 else end + 1
            current.append(sql[i:end])
            i = end
            continue

        # ── block comment ────────────────────────────────────────────────────
        if sql[i:i+2] == '/*':
            end = sql.find('*/', i + 2)
            end = n if end == -1 else end + 2
            current.append(sql[i:end])
            i = end
            continue

        # ── dollar-quoted string: $$...$$ or $tag$...$tag$ ───────────────────
        if sql[i] == '$':
            m = re.match(r'\$(\w*)\$', sql[i:])
            if m:
                tag = m.group(0)          # e.g. '$$' or '$my_tag$'
                end = sql.find(tag, i + len(tag))
                end = n if end == -1 else end + len(tag)
                current.append(sql[i:end])
                i = end
                continue

        # ── quoted string / backtick identifier ─────────────────────────────
        if sql[i] in ('"', "'", '`'):
            quote = sql[i]
            j = i + 1
            while j < n:
                if sql[j] == '\\':
                    j += 2
                    continue
                if sql[j] == quote:
                    j += 1
                    break
                j += 1
            current.append(sql[i:j])
            i = j
            continue

        # ── statement terminator ─────────────────────────────────────────────
        if sql[i] == ';':
            stmt = ''.join(current).strip()
            if stmt:
                statements.append(stmt)
            current = []
            i += 1
            continue

        current.append(sql[i])
        i += 1

    # Final statement — may have no trailing semicolon (edge case 4)
    remaining = ''.join(current).strip()
    if remaining:
        statements.append(remaining)

    return statements


# ---------------------------------------------------------------------------
# Pure subquery map builder — no file I/O, used by tests and chunk_non_cte_subqueries
# ---------------------------------------------------------------------------

def build_subquery_map_from_sql(sql: str) -> list:
    """
    Build the subquery_map list from raw SQL without writing any files.
    Used by run_self_tests() for consistency checks, and by chunk_non_cte_subqueries().

    Returns a list of dicts with keys:
        chunk_id, nesting_level, parent_chunk, join_type, statement_id
    """
    subquery_map = []
    statements = split_statements(sql)
    non_empty = [s for s in statements if s.strip()]

    for stmt_idx, stmt in enumerate(non_empty):
        extracted = extract_subqueries_from_statement(stmt, stmt_idx)
        for c in extracted:
            subquery_map.append({
                "chunk_id":      c["chunk_id"],
                "nesting_level": c.get("nesting_level", 1),
                "parent_chunk":  c.get("parent_chunk"),
                "join_type":     c.get("join_type"),
                "statement_id":  c.get("statement_id", stmt_idx + 1),
            })

    return subquery_map


# ---------------------------------------------------------------------------
# Top-level dispatcher
# ---------------------------------------------------------------------------

def extract_ctes_and_body(sql: str):
    structure = detect_sql_structure(sql)

    if structure == 'non_cte':
        return chunk_non_cte_subqueries(sql)

    if structure == 'cte':
        return _extract_cte_chunks(sql)

    # 'mixed' — WITH clause + inline subqueries within CTE bodies
    return _extract_mixed_chunks(sql)


def _extract_cte_chunks(sql: str):
    """Extract one chunk per CTE plus __MAIN_QUERY__ for pure CTE SQL."""
    chunks = []
    try:
        parsed = sqlglot.parse_one(sql, dialect="bigquery",
                                   error_level=sqlglot.ErrorLevel.WARN)
    except Exception as e:
        print(f"[chunker] sqlglot parse warning: {e}. Falling back to regex chunker.")
        return regex_chunker(sql)

    with_clause = parsed.find(exp.With)
    if with_clause:
        for cte in with_clause.expressions:
            cte_name = cte.alias
            cte_sql = cte.this.sql(dialect="bigquery", pretty=True)
            chunks.append({
                "name": cte_name,
                "sql": f"-- CTE: {cte_name}\n{cte_sql}",
                "type": "cte"
            })

    body_only = extract_final_select(sql)
    chunks.append({
        "name": "__MAIN_QUERY__",
        "sql": f"-- Main query body\n{body_only}",
        "type": "body"
    })
    return chunks


def _extract_mixed_chunks(sql: str):
    """
    Mixed mode: extract CTEs as top-level chunks AND extract inline subqueries
    within each CTE body as sub-chunks.  Writes subquery_map.json so the stitcher
    can reassemble the dependencies correctly.
    """
    print("[chunker] Mixed mode detected: WITH clause + inline subqueries in CTE bodies.")
    chunks = []
    subquery_map = []

    try:
        parsed = sqlglot.parse_one(sql, dialect="bigquery",
                                   error_level=sqlglot.ErrorLevel.WARN)
    except Exception as e:
        print(f"[chunker] Parse warning in mixed mode: {e}. Falling back to CTE-only path.")
        return _extract_cte_chunks(sql)

    with_clause = parsed.find(exp.With)
    if with_clause:
        for cte_idx, cte in enumerate(with_clause.expressions):
            cte_name = cte.alias
            cte_body_sql = cte.this.sql(dialect="bigquery", pretty=True)

            # Extract inline subqueries within this CTE body
            # stmt_idx=cte_idx keeps statement_ids distinct per CTE
            sub_extracted = extract_subqueries_from_statement(
                cte_body_sql, stmt_idx=0, outer_name=cte_name
            )

            for sc in sub_extracted:
                if sc["chunk_id"] == cte_name:
                    # This is the CTE body itself
                    chunks.append({
                        "name": cte_name,
                        "sql": f"-- CTE: {cte_name}\n{cte_body_sql}",
                        "type": "cte"
                    })
                    subquery_map.append({
                        "chunk_id": cte_name,
                        "nesting_level": 1,
                        "parent_chunk": None,
                        "join_type": None,
                        "statement_id": 1,
                    })
                else:
                    chunks.append({
                        "name": sc["chunk_id"],
                        "sql": sc["sql"],
                        "type": "subquery"
                    })
                    subquery_map.append({
                        "chunk_id": sc["chunk_id"],
                        "nesting_level": sc.get("nesting_level", 2),
                        "parent_chunk": sc.get("parent_chunk"),
                        "join_type": sc.get("join_type"),
                        "statement_id": 1,
                    })

    # Main query body
    body_only = extract_final_select(sql)
    chunks.append({
        "name": "__MAIN_QUERY__",
        "sql": f"-- Main query body\n{body_only}",
        "type": "body"
    })

    map_path = os.path.join(OUTPUT_DIR, "subquery_map.json")
    with open(map_path, "w") as f:
        json.dump(subquery_map, f, indent=2)
    print(f"[chunker] Mixed mode subquery map: {map_path}")

    return chunks


def chunk_non_cte_subqueries(sql: str):
    """
    For non-CTE SQL (no WITH clause), chunk by subquery nesting depth.
    Calls extract_subqueries_from_statement() once per statement (no duplicate work).
    Writes chunks/subquery_map.json.
    """
    chunks = []
    all_chunk_infos = []

    statements = split_statements(sql)
    non_empty = [s for s in statements if s.strip()]
    print(f"[chunker] Found {len(non_empty)} top-level statement(s).")

    for stmt_idx, stmt in enumerate(non_empty):
        extracted = extract_subqueries_from_statement(stmt, stmt_idx)
        all_chunk_infos.extend(extracted)
        for chunk_info in extracted:
            chunks.append({
                "name": chunk_info["chunk_id"],
                "sql": chunk_info["sql"],
                "type": "subquery" if chunk_info["is_subquery"] else "body"
            })

    subquery_map = [
        {
            "chunk_id":      c["chunk_id"],
            "nesting_level": c.get("nesting_level", 1),
            "parent_chunk":  c.get("parent_chunk"),
            "join_type":     c.get("join_type"),
            "statement_id":  c.get("statement_id", 1),
        }
        for c in all_chunk_infos
    ]

    map_path = os.path.join(OUTPUT_DIR, "subquery_map.json")
    with open(map_path, "w") as f:
        json.dump(subquery_map, f, indent=2)
    print(f"[chunker] Subquery map: {map_path}")

    return chunks


# ---------------------------------------------------------------------------
# Helpers for deep subquery extraction
# ---------------------------------------------------------------------------

def _make_chunk_info(chunk_id: str, sql: str, is_subquery: bool,
                     nesting_level: int, parent_chunk, join_type,
                     statement_id: int) -> dict:
    return {
        "chunk_id":      chunk_id,
        "sql":           sql,
        "is_subquery":   is_subquery,
        "nesting_level": nesting_level,
        "parent_chunk":  parent_chunk,
        "join_type":     join_type,
        "statement_id":  statement_id,
    }


def extract_subqueries_from_statement(stmt: str, stmt_idx: int,
                                      outer_name: str = None) -> list:
    """
    Use sqlglot AST to recursively find FROM/JOIN subqueries and emit them as
    separate child chunks.  Chunks are built depth-first so the deepest
    subqueries (lowest nesting level numbers) come first — matching CLAUDE.md spec.

    Notes on what is intentionally NOT promoted (edge cases 6-8):
      - CASE WHEN x IN (SELECT ...): the subquery is inside exp.In, not exp.From/exp.Join
      - ROW_NUMBER() OVER (...):     the paren is exp.Window, not exp.Subquery
      - ARRAY(SELECT ...):           parsed as exp.Array containing the subquery, not exp.From

    Parameters:
      stmt       — single SQL statement (no semicolon)
      stmt_idx   — 0-based index (used to build unique chunk names and statement_id)
      outer_name — override the default outer_select name (used in mixed mode for CTE bodies)

    Falls back to a single top-level chunk if the AST parse fails.
    """
    stmt = stmt.strip().rstrip(';')
    if not stmt:
        return []

    stmt_id = stmt_idx + 1
    if outer_name:
        stmt_name = outer_name
    elif stmt_idx > 0:
        stmt_name = f"outer_select_stmt{stmt_id}"
    else:
        stmt_name = "outer_select"

    try:
        tree = sqlglot.parse_one(stmt, dialect="bigquery",
                                 error_level=sqlglot.ErrorLevel.WARN)
    except Exception as e:
        print(f"[chunker] AST parse failed for '{stmt_name}': {e}. Using single chunk.")
        return [_make_chunk_info(stmt_name, stmt, False, 1, None, None, stmt_id)]

    result: list = []
    counter = [0]

    def handle_subquery(subq_node, parent_id: str, level: int, join_type: str):
        """Extract one subquery node into a chunk, then recurse into it."""
        counter[0] += 1
        alias = subq_node.alias or f"s{stmt_id}_{counter[0]}"
        chunk_id = f"subq_{alias}"
        inner = subq_node.this
        try:
            inner_sql = inner.sql(dialect="bigquery", pretty=True)
        except Exception:
            inner_sql = str(inner)

        # Recurse depth-first so deepest chunks are appended first
        recurse(inner, chunk_id, level + 1)
        result.append(_make_chunk_info(
            chunk_id, inner_sql, True, level + 1, parent_id, join_type, stmt_id
        ))

    def recurse(node, parent_id: str, level: int):
        if not isinstance(node, exp.Expression):
            return

        # Track subquery already handled via handle_subquery — skip it in generic
        # traversal below so we never visit the same subquery body twice (which
        # would create duplicate entries with wrong nesting levels / parents).
        already_handled = None

        # FROM clause subquery — edge cases 6/7/8 do NOT reach here since their
        # parens are not at exp.From("this") position in the AST
        if isinstance(node, exp.From):
            src = node.args.get("this")
            if isinstance(src, exp.Subquery):
                handle_subquery(src, parent_id, level, "FROM subquery")
                return  # handled; skip generic traversal entirely

        # JOIN clause subquery
        if isinstance(node, exp.Join):
            src = node.args.get("this")
            if isinstance(src, exp.Subquery):
                kind = str(node.args.get("kind", "")).upper()
                label = f"{kind} JOIN subquery".strip() if kind else "JOIN subquery"
                handle_subquery(src, parent_id, level, label)
                already_handled = src   # must NOT revisit this child below

        # Generic child traversal — skip any node already handled above
        for child in node.args.values():
            if isinstance(child, list):
                for item in child:
                    if isinstance(item, exp.Expression) and item is not already_handled:
                        recurse(item, parent_id, level)
            elif isinstance(child, exp.Expression) and child is not already_handled:
                recurse(child, parent_id, level)

    recurse(tree, stmt_name, 1)

    # Outer SELECT is always the shallowest (level 1), appended last
    result.append(_make_chunk_info(stmt_name, stmt, False, 1, None, None, stmt_id))
    return result


def extract_final_select(sql: str) -> str:
    upper = sql.upper()

    with_pos = upper.find("WITH")
    if with_pos == -1:
        return sql.strip()

    i = with_pos + 4
    while i < len(sql):
        while i < len(sql) and sql[i] != '(':
            i += 1
        if i >= len(sql):
            break
        depth = 0
        while i < len(sql):
            if sql[i] == '(':
                depth += 1
            elif sql[i] == ')':
                depth -= 1
                if depth == 0:
                    i += 1
                    break
            i += 1
        while i < len(sql) and sql[i] in ' \t\n\r,':
            i += 1
        # Strip any leading line comments (-- ...) before checking for SELECT
        remaining = sql[i:].lstrip()
        while remaining.startswith('--'):
            remaining = remaining[remaining.index('\n') + 1:].lstrip() if '\n' in remaining else ''
        if remaining.upper().startswith("SELECT"):
            return remaining.strip()

    return sql[i:].strip()


def regex_chunker(sql: str):
    chunks = []

    cte_pattern = re.compile(
        r'(\w+)\s+AS\s*\(',
        re.IGNORECASE
    )

    with_match = re.search(r'\bWITH\b', sql, re.IGNORECASE)
    if not with_match:
        chunks.append({
            "name": "__MAIN_QUERY__",
            "sql": sql.strip(),
            "type": "body"
        })
        return chunks

    pos = with_match.end()
    sql_len = len(sql)

    while pos < sql_len:
        while pos < sql_len and sql[pos] in ' \t\n\r,':
            pos += 1

        remaining = sql[pos:].lstrip()
        if remaining.upper().startswith("SELECT"):
            chunks.append({
                "name": "__MAIN_QUERY__",
                "sql": f"-- Main query body\n{remaining.strip()}",
                "type": "body"
            })
            break

        m = cte_pattern.match(sql, pos)
        if not m:
            break

        cte_name = m.group(1)
        paren_start = sql.index('(', m.end() - 1)
        pos = paren_start

        depth = 0
        start = pos
        while pos < sql_len:
            if sql[pos] == '(':
                depth += 1
            elif sql[pos] == ')':
                depth -= 1
                if depth == 0:
                    pos += 1
                    break
            pos += 1

        cte_body = sql[start + 1: pos - 1].strip()
        chunks.append({
            "name": cte_name,
            "sql": f"-- CTE: {cte_name}\n{cte_body}",
            "type": "cte"
        })

    return chunks


def build_dependency_map(chunks: list) -> dict:
    cte_names = {c["name"] for c in chunks if c["type"] == "cte"}
    dep_map = {}

    for chunk in chunks:
        refs = []
        chunk_sql_upper = chunk["sql"].upper()
        for name in cte_names:
            if name == chunk["name"]:
                continue
            if re.search(r'\b' + re.escape(name.upper()) + r'\b', chunk_sql_upper):
                refs.append(name)
        dep_map[chunk["name"]] = {
            "type": chunk["type"],
            "depends_on": refs
        }

    return dep_map


def write_chunks(chunks: list):
    written = []
    for idx, chunk in enumerate(chunks):
        filename = f"chunk_{idx + 1:02d}.sql"
        filepath = os.path.join(OUTPUT_DIR, filename)
        header = f"-- ============================================================\n"
        header += f"-- Chunk {idx + 1:02d} | Name: {chunk['name']} | Type: {chunk['type']}\n"
        header += f"-- ============================================================\n\n"
        with open(filepath, "w") as f:
            f.write(header + chunk["sql"])
        chunk["file"] = filename
        written.append(filepath)
        print(f"[chunker] Written: {filepath}  ({len(chunk['sql'].splitlines())} lines)")
    return written


# ---------------------------------------------------------------------------
# Self-test harness
# ---------------------------------------------------------------------------

def _assert_map(test_name: str, subquery_map: list, expect_chunk_count: int = None) -> bool:
    """
    Validate a subquery_map list against four consistency assertions:
      1. No duplicate (chunk_id, statement_id) pairs
      2. Every chunk_id is unique within its statement
      3. Parent chunk_id exists in the same statement's map
      4. Nesting levels are consistent: child.level == parent.level + 1

    Returns True if all pass, False otherwise.
    """
    issues = []

    # Group by statement_id for per-statement checks
    by_stmt: dict = {}
    for entry in subquery_map:
        sid = entry["statement_id"]
        chunk_id = entry["chunk_id"]
        if sid not in by_stmt:
            by_stmt[sid] = {}
        if chunk_id in by_stmt[sid]:
            issues.append(f"Duplicate chunk_id '{chunk_id}' in statement {sid}")
        else:
            by_stmt[sid][chunk_id] = entry

    # Check composite key uniqueness across statements
    seen_keys: set = set()
    for entry in subquery_map:
        key = (entry["chunk_id"], entry["statement_id"])
        if key in seen_keys:
            issues.append(f"Duplicate (chunk_id, statement_id): {key}")
        seen_keys.add(key)

    # Check parent exists and nesting levels
    for entry in subquery_map:
        parent = entry.get("parent_chunk")
        if parent is not None:
            sid = entry["statement_id"]
            stmt_map = by_stmt.get(sid, {})
            if parent not in stmt_map:
                issues.append(
                    f"Parent '{parent}' not found in statement {sid} "
                    f"for chunk '{entry['chunk_id']}'"
                )
            else:
                parent_level = stmt_map[parent]["nesting_level"]
                expected = parent_level + 1
                actual = entry["nesting_level"]
                if actual != expected:
                    issues.append(
                        f"Level inconsistency: '{entry['chunk_id']}' at level {actual}, "
                        f"parent '{parent}' at level {parent_level} (expected {expected})"
                    )

    # Optional: check expected chunk count
    if expect_chunk_count is not None and len(subquery_map) != expect_chunk_count:
        issues.append(
            f"Expected {expect_chunk_count} chunks, got {len(subquery_map)}"
        )

    if issues:
        print(f"  FAIL  [{test_name}]")
        for issue in issues:
            print(f"        {issue}")
        return False
    else:
        print(f"  PASS  [{test_name}]  ({len(subquery_map)} chunk(s))")
        return True


def run_self_tests():
    """
    Run 8 mini SQL strings through build_subquery_map_from_sql and validate:
      - No duplicate (chunk_id, statement_id) pairs
      - Every chunk_id is unique within its statement
      - All parent references resolve within the same statement
      - Nesting levels are consistent (child.level == parent.level + 1)
    """
    print("\n[chunker] Running self-tests...")
    print("=" * 60)
    all_pass = True

    # ── Test 1: Simple FROM subquery ────────────────────────────────
    sql1 = """
    SELECT a, b FROM (SELECT a, b FROM t WHERE x = 1) AS sub1
    """
    m1 = build_subquery_map_from_sql(sql1)
    # Expected: subq_sub1 (level 2) + outer_select (level 1) = 2 entries
    ok = _assert_map("Simple FROM subquery", m1, expect_chunk_count=2)
    all_pass = all_pass and ok

    # ── Test 2: Two levels of nesting ───────────────────────────────
    sql2 = """
    SELECT * FROM (
      SELECT a FROM (SELECT a FROM t WHERE x = 1) AS inner1
    ) AS outer1
    """
    m2 = build_subquery_map_from_sql(sql2)
    # Expected: subq_inner1 (level 3) + subq_outer1 (level 2) + outer_select (level 1)
    ok = _assert_map("Two-level nested subqueries", m2, expect_chunk_count=3)
    all_pass = all_pass and ok

    # ── Test 3: Multi-statement, same alias reused ──────────────────
    # Edge case 2: same alias 'ord' appears in two different statements.
    # Must produce separate (chunk_id, statement_id) keys — no collision.
    sql3 = "SELECT a FROM (SELECT a FROM t1) AS ord;\nSELECT b FROM (SELECT b FROM t2) AS ord"
    m3 = build_subquery_map_from_sql(sql3)
    # Expected: 4 entries — subq_ord+outer_select for each of 2 statements
    ok = _assert_map("Same alias in different statements (edge case 2)", m3, expect_chunk_count=4)
    all_pass = all_pass and ok

    # ── Test 4: CASE WHEN IN (SELECT ...) should NOT be promoted ────
    # Edge case 6: IN subquery is at exp.In position, not exp.From/exp.Join.
    sql4 = """
    SELECT
      CASE WHEN id IN (SELECT ref_id FROM lookup WHERE active = TRUE)
           THEN 'yes' ELSE 'no' END AS is_ref
    FROM source_table
    """
    m4 = build_subquery_map_from_sql(sql4)
    # Expected: 1 entry (outer_select only) — CASE WHEN IN not promoted
    ok = _assert_map("CASE WHEN IN subquery not promoted (edge case 6)", m4, expect_chunk_count=1)
    all_pass = all_pass and ok

    # ── Test 5: Window function OVER (...) should NOT be promoted ───
    # Edge case 7: OVER paren is exp.Window, not exp.Subquery at FROM.
    sql5 = """
    SELECT ROW_NUMBER() OVER (PARTITION BY x ORDER BY y DESC) AS rn, a
    FROM t
    """
    m5 = build_subquery_map_from_sql(sql5)
    ok = _assert_map("Window OVER() not promoted (edge case 7)", m5, expect_chunk_count=1)
    all_pass = all_pass and ok

    # ── Test 6: ARRAY constructor should NOT be promoted ────────────
    # Edge case 8: ARRAY(SELECT ...) is exp.Array, not exp.Subquery at FROM.
    sql6 = """
    SELECT ARRAY(SELECT id FROM items WHERE active = TRUE) AS item_ids
    FROM sellers
    """
    m6 = build_subquery_map_from_sql(sql6)
    ok = _assert_map("ARRAY() not promoted (edge case 8)", m6, expect_chunk_count=1)
    all_pass = all_pass and ok

    # ── Test 7: No trailing semicolon on last statement ─────────────
    # Edge case 4: second statement has no trailing semicolon.
    sql7 = (
        "SELECT a FROM (SELECT a FROM t1) AS s1;\n"
        "SELECT b FROM (SELECT b FROM t2) AS s2"
    )
    m7 = build_subquery_map_from_sql(sql7)
    # Expected: 4 entries (2 statements × 2 chunks each)
    ok = _assert_map("No trailing semicolon (edge case 4)", m7, expect_chunk_count=4)
    all_pass = all_pass and ok

    # ── Test 8: LEFT JOIN subquery ───────────────────────────────────
    sql8 = """
    SELECT a, b
    FROM t1
    LEFT JOIN (SELECT id, name FROM t2 WHERE active = TRUE) AS jt
      ON t1.id = jt.id
    """
    m8 = build_subquery_map_from_sql(sql8)
    # Expected: subq_jt (level 2) + outer_select (level 1)
    ok = _assert_map("LEFT JOIN subquery extracted", m8, expect_chunk_count=2)
    all_pass = all_pass and ok

    # ── Bonus Test: Nested JOIN subquery — root-cause regression test ──
    # A JOIN subquery that itself contains a JOIN subquery.
    # Without the 'already_handled' fix in recurse(), the inner subquery would
    # appear twice: once with the correct parent (outer JOIN), once with the
    # grandparent (outer_select) — producing a duplicate (chunk_id, stmt_id).
    sql_nested = """
    SELECT *
    FROM t1
    LEFT JOIN (
      SELECT a, b FROM t2
      JOIN (SELECT id FROM t3 WHERE active = TRUE) AS inner_sub
        ON t2.id = inner_sub.id
    ) AS outer_sub
    ON t1.id = outer_sub.id
    """
    m_nested = build_subquery_map_from_sql(sql_nested)
    # Expected: subq_inner_sub (level 3) + subq_outer_sub (level 2) + outer_select (level 1)
    ok = _assert_map("Nested JOIN no duplicates (regression)", m_nested, expect_chunk_count=3)
    all_pass = all_pass and ok

    print("=" * 60)
    if all_pass:
        print("[chunker] All self-tests PASSED.")
    else:
        print("[chunker] Some self-tests FAILED. See details above.")
    return all_pass


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def main():
    # ── Handle --test flag ────────────────────────────────────────────────────
    if len(sys.argv) >= 2 and sys.argv[1] == '--test':
        success = run_self_tests()
        sys.exit(0 if success else 1)

    if len(sys.argv) < 2:
        print("Usage: python tools/sql_chunker.py <path_to_sql_file>")
        print("       python tools/sql_chunker.py --test")
        sys.exit(1)

    sql_path = sys.argv[1]
    if not os.path.exists(sql_path):
        print(f"[chunker] File not found: {sql_path}")
        sys.exit(1)

    with open(sql_path, "r") as f:
        sql = f.read()

    print(f"[chunker] Input: {sql_path} ({len(sql.splitlines())} lines)")

    structure = detect_sql_structure(sql)
    print(f"[chunker] SQL structure: {structure}")

    ensure_dirs()

    chunks = extract_ctes_and_body(sql)

    if not chunks:
        print("[chunker] No chunks extracted. Check your SQL structure.")
        sys.exit(1)

    write_chunks(chunks)

    if structure == 'non_cte' or structure == 'mixed':
        # subquery_map.json was written by chunk_non_cte_subqueries / _extract_mixed_chunks
        pass
    else:
        # CTE-based: write dependency_map.json
        dep_map = build_dependency_map(chunks)
        dep_map_path = os.path.join(OUTPUT_DIR, "dependency_map.json")
        with open(dep_map_path, "w") as f:
            json.dump(dep_map, f, indent=2)
        print(f"[chunker] Dependency map: {dep_map_path}")

    print(f"\n[chunker] Done. {len(chunks)} chunks created.")
    print(f"[chunker] Next step: Copilot agent reads and annotates each chunk.")


if __name__ == "__main__":
    main()
