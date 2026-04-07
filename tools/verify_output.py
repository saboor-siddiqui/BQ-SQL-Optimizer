"""
verify_output.py
----------------
Validates the final optimized_query.sql against BigQuery SQL best practices.

Checks performed:
  1. All statements start with WITH
  2. No SELECT *
  3. No NOT IN (SELECT ...) correlated patterns
  4. No implicit comma-joins (FROM a, b)
  5. No semicolons inside SQL comment lines (breaks statement counting)
  6. Partition / date filter expressions are present
  7. No duplicate CTE names within a single statement
  8. No inline FROM/JOIN subqueries (flag probable deep nesting)

Exits with code 0 if all checks pass, 1 if any fail.

Usage:
    python tools/verify_output.py [path_to_sql_file]
    python tools/verify_output.py                       # defaults to optimized_query.sql
"""

import os
import re
import sys

DEFAULT_FILE = "optimized_query.sql"
MAX_ISSUES_PER_CHECK = 5   # cap printed lines per check to keep output readable


# ---------------------------------------------------------------------------
# Statement splitter (respects comments and quoted strings)
# ---------------------------------------------------------------------------

def split_statements(sql: str) -> list:
    """
    Split SQL into statements on semicolons, skipping semicolons inside:
      - line comments  (-- ...)
      - block comments (/* ... */)
      - quoted strings / backtick identifiers
    """
    statements: list = []
    current: list = []
    i = 0
    n = len(sql)

    while i < n:
        # line comment
        if sql[i:i+2] == '--':
            end = sql.find('\n', i)
            end = n if end == -1 else end + 1
            current.append(sql[i:end])
            i = end
            continue

        # block comment
        if sql[i:i+2] == '/*':
            end = sql.find('*/', i + 2)
            end = n if end == -1 else end + 2
            current.append(sql[i:end])
            i = end
            continue

        # quoted string / backtick identifier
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

        # statement terminator
        if sql[i] == ';':
            stmt = ''.join(current).strip()
            if stmt:
                statements.append(stmt)
            current = []
            i += 1
            continue

        current.append(sql[i])
        i += 1

    remaining = ''.join(current).strip()
    if remaining:
        statements.append(remaining)

    return statements


def _non_comment_lines(sql: str) -> list:
    """Return (line_number, line_text) for lines that are NOT pure comment lines."""
    result = []
    for i, line in enumerate(sql.splitlines(), 1):
        stripped = line.strip()
        if not stripped.startswith('--'):
            result.append((i, line))
    return result


# ---------------------------------------------------------------------------
# Individual checks
# ---------------------------------------------------------------------------

def check_starts_with_with(statements: list) -> list:
    issues = []
    for i, stmt in enumerate(statements, 1):
        first = stmt.strip().split()[0].upper() if stmt.strip() else ""
        if first != "WITH":
            issues.append(
                f"Statement {i} does not start with WITH "
                f"(first keyword: '{first}')"
            )
    return issues


def check_no_select_star(sql: str) -> list:
    issues = []
    for lineno, line in _non_comment_lines(sql):
        if re.search(r'\bSELECT\s+\*', line, re.IGNORECASE):
            issues.append(f"Line {lineno}: SELECT * — {line.strip()[:80]}")
    return issues


def check_no_not_in_subqueries(sql: str) -> list:
    """Only flag NOT IN (SELECT ...) — correlated anti-join patterns.
    Literal lists like NOT IN ('a', 'b') are acceptable."""
    issues = []
    for lineno, line in _non_comment_lines(sql):
        # Match NOT IN followed by opening paren, optional whitespace, then SELECT
        if re.search(r'\bNOT\s+IN\s*\(\s*SELECT\b', line, re.IGNORECASE):
            issues.append(f"Line {lineno}: NOT IN subquery — {line.strip()[:80]}")
    return issues


def check_no_implicit_joins(sql: str) -> list:
    """
    Flag FROM clause lines that contain a comma followed by a word/backtick
    (implicit comma-join).  We exclude function calls by requiring FROM before
    the comma on the same logical token.
    """
    issues = []
    for lineno, line in _non_comment_lines(sql):
        # Only look at lines that contain FROM
        if not re.search(r'\bFROM\b', line, re.IGNORECASE):
            continue
        # FROM ... word, word  — but not inside a function (heuristic: no open paren before comma)
        if re.search(r'\bFROM\b[^(]*,\s*`?\w', line, re.IGNORECASE):
            issues.append(f"Line {lineno}: probable implicit JOIN — {line.strip()[:80]}")
    return issues


def check_no_semicolons_in_comments(sql: str) -> list:
    """Semicolons inside -- comment lines break statement-count heuristics."""
    issues = []
    for i, line in enumerate(sql.splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith('--') and ';' in stripped:
            issues.append(f"Line {i}: semicolon in comment — {stripped[:80]}")
    return issues


def check_partition_filters(sql: str) -> list:
    """At least one partition/date filter expression must be present."""
    patterns = [
        r'_PARTITIONDATE',
        r'_PARTITIONTIME',
        r'DATE_SUB\s*\(',
        r'INTERVAL\s+\d+\s+DAY',
        r'DATE_TRUNC\s*\(',
    ]
    for pat in patterns:
        if re.search(pat, sql, re.IGNORECASE):
            return []
    return [
        "No partition or date-filter expressions found "
        "(_PARTITIONDATE, DATE_SUB, INTERVAL ... DAY, etc.). "
        "Verify partition pruning is in place."
    ]


def check_no_duplicate_cte_names(statements: list) -> list:
    issues = []
    for i, stmt in enumerate(statements, 1):
        names = re.findall(r'\b(\w+)\s+AS\s*\(', stmt, re.IGNORECASE)
        seen: set = set()
        for name in names:
            upper = name.upper()
            if upper in seen:
                issues.append(f"Statement {i}: duplicate CTE name '{name}'")
            seen.add(upper)
    return issues


def check_no_inline_subqueries(sql: str) -> list:
    """
    Flag FROM (...) and JOIN (...) patterns that suggest inline subqueries
    (i.e. subqueries not promoted to CTEs).
    """
    issues = []
    for lineno, line in _non_comment_lines(sql):
        if re.search(r'\b(?:FROM|JOIN)\s*\(', line, re.IGNORECASE):
            issues.append(
                f"Line {lineno}: inline FROM/JOIN subquery — {line.strip()[:80]}"
            )
    return issues


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

ALL_CHECKS = [
    ("WITH clause on every statement",  lambda stmts, sql: check_starts_with_with(stmts)),
    ("No SELECT *",                      lambda stmts, sql: check_no_select_star(sql)),
    ("No NOT IN subqueries",             lambda stmts, sql: check_no_not_in_subqueries(sql)),
    ("No implicit comma-joins",          lambda stmts, sql: check_no_implicit_joins(sql)),
    ("No semicolons in comments",        lambda stmts, sql: check_no_semicolons_in_comments(sql)),
    ("Partition / date filters present", lambda stmts, sql: check_partition_filters(sql)),
    ("No duplicate CTE names",           lambda stmts, sql: check_no_duplicate_cte_names(stmts)),
    ("No inline FROM/JOIN subqueries",   lambda stmts, sql: check_no_inline_subqueries(sql)),
]


def main():
    filepath = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_FILE

    if not os.path.exists(filepath):
        print(f"[verify] File not found: {filepath}")
        sys.exit(1)

    with open(filepath) as f:
        sql = f.read()

    line_count = len(sql.splitlines())
    statements = split_statements(sql)

    print(f"[verify] File   : {filepath}")
    print(f"[verify] Lines  : {line_count}")
    print(f"[verify] Statements detected: {len(statements)}")
    print()

    total_issues = 0

    for check_name, check_fn in ALL_CHECKS:
        issues = check_fn(statements, sql)
        if issues:
            print(f"  FAIL  [{check_name}]")
            for msg in issues[:MAX_ISSUES_PER_CHECK]:
                print(f"          {msg}")
            if len(issues) > MAX_ISSUES_PER_CHECK:
                print(f"          ... and {len(issues) - MAX_ISSUES_PER_CHECK} more")
            total_issues += len(issues)
        else:
            print(f"  PASS  [{check_name}]")

    print()
    if total_issues:
        print(f"[verify] {total_issues} issue(s) found. Fix before finalizing.")
        sys.exit(1)
    else:
        print("[verify] All checks passed.")
        sys.exit(0)


if __name__ == "__main__":
    main()
