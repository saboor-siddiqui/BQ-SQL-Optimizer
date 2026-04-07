"""
verify_output.py
----------------
Validates the final optimized_query.sql against BigQuery SQL best practices.
Built for TEMP TABLE output format (CREATE TEMP TABLE ... AS (...);).

Checks performed:
  1. No WITH keyword in output SQL
  2. No SELECT *
  3. No NOT IN (SELECT ...) correlated patterns
  4. No implicit comma-joins (FROM a, b)
  5. No semicolons inside SQL comment lines
  6. Partition / date filter expressions are present
  7. No duplicate TEMP TABLE names
  8. No inline FROM/JOIN subqueries
  9. All statements use CREATE TEMP TABLE or final SELECT
 10. No forward references between TEMP TABLEs
 11. Final statement is a plain SELECT (not CREATE)

Exits with code 0 if all checks pass, 1 if any fail.

Usage:
    python tools/verify_output.py [path_to_sql_file]
    python tools/verify_output.py                        # defaults to optimized_query.sql
    python tools/verify_output.py --fix optimized_query.sql
    python tools/verify_output.py --json optimized_query.sql
"""

import os
import re
import sys
import json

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


# ---------------------------------------------------------------------------
# Pre-processing — build shared line index used by all checks
# ---------------------------------------------------------------------------

class SqlIndex:
    """
    Pre-processes SQL once and provides shared data structures for all checks:
      - lines: original lines with 1-based index
      - code_lines: [(lineno, line)] excluding comment lines (both -- and /* */)
      - statements: list of statement strings (split on semicolons)
      - clean_sql: SQL with all comments removed
    """

    def __init__(self, sql: str):
        self.sql = sql
        self.lines = sql.splitlines()
        self.statements = split_statements(sql)

        # Build set of line numbers that are inside /* */ block comments
        block_comment_lines: set = set()
        in_block = False
        for i, line in enumerate(self.lines, 1):
            if in_block:
                block_comment_lines.add(i)
                if '*/' in line:
                    # Find end of block comment on this line
                    end_idx = line.index('*/')
                    # If there's more non-comment SQL after */, don't mark entire line
                    rest = line[end_idx + 2:].strip()
                    if not rest:
                        in_block = False
                    else:
                        in_block = False
                        # line has code after block comment — keep in code_lines
                        block_comment_lines.discard(i)
            else:
                # Check if a block comment starts on this line
                if '/*' in line:
                    before = line[:line.index('/*')].strip()
                    after_open = line[line.index('/*') + 2:]
                    if '*/' in after_open:
                        # Block comment opens and closes on same line — keep line
                        pass
                    else:
                        in_block = True
                        # If nothing before /*, mark entire line as comment
                        if not before:
                            block_comment_lines.add(i)

        # code_lines: exclude pure -- comment lines AND lines inside block comments
        self.code_lines = [
            (i + 1, line)
            for i, line in enumerate(self.lines)
            if not line.strip().startswith("--")
            and (i + 1) not in block_comment_lines
        ]

        # clean_sql: both line and block comments stripped
        self.clean_sql = re.sub(r'--[^\n]*', '', re.sub(r'/\*.*?\*/', '', sql, flags=re.DOTALL))


# ---------------------------------------------------------------------------
# Individual checks (all receive SqlIndex)
# ---------------------------------------------------------------------------

def check_no_with_keyword(idx: SqlIndex) -> list:
    """
    CHECK 1 — No WITH keyword in output SQL.
    Fails if any WITH keyword is found outside a comment.
    Strips inline /* ... */ block comments from each line before checking,
    so comments like /* implicit join mixed with explicit */ don't false-fire.
    """
    issues = []
    for lineno, line in idx.code_lines:
        # Strip inline block comments (/* ... */ on same line) before checking
        clean_line = re.sub(r'/\*.*?\*/', '', line)
        # Also strip trailing line comments (-- ...) so "with" in a comment
        # does not false-fire (e.g. "WHERE x IS NULL  -- anti-join with blacklist")
        clean_line = re.sub(r'--[^\n]*', '', clean_line)
        if re.search(r'\bWITH\b', clean_line, re.IGNORECASE):
            issues.append(
                f"Line {lineno}: WITH clause found — output must use "
                f"CREATE TEMP TABLE instead — {line.strip()[:60]}"
            )
    return issues


def check_no_select_star(idx: SqlIndex) -> list:
    """CHECK 2 — No SELECT *"""
    issues = []
    for lineno, line in idx.code_lines:
        if re.search(r'\bSELECT\s+\*', line, re.IGNORECASE):
            issues.append(f"Line {lineno}: SELECT * — {line.strip()[:80]}")
    return issues


def check_no_not_in_subqueries(idx: SqlIndex) -> list:
    """CHECK 3 — No NOT IN (SELECT ...) correlated patterns."""
    issues = []
    for lineno, line in idx.code_lines:
        if re.search(r'\bNOT\s+IN\s*\(\s*SELECT\b', line, re.IGNORECASE):
            issues.append(f"Line {lineno}: NOT IN subquery — {line.strip()[:80]}")
    return issues


def check_no_implicit_joins(idx: SqlIndex) -> list:
    """CHECK 4 — No implicit comma-joins (FROM a, b)."""
    issues = []
    for lineno, line in idx.code_lines:
        if not re.search(r'\bFROM\b', line, re.IGNORECASE):
            continue
        if re.search(r'\bFROM\b[^(]*,\s*`?\w', line, re.IGNORECASE):
            issues.append(f"Line {lineno}: probable implicit JOIN — {line.strip()[:80]}")
    return issues


def check_no_semicolons_in_comments(idx: SqlIndex) -> list:
    """CHECK 5 — No semicolons inside -- comment lines."""
    issues = []
    for i, line in enumerate(idx.lines, 1):
        stripped = line.strip()
        if stripped.startswith('--') and ';' in stripped:
            issues.append(f"Line {i}: semicolon in comment — {stripped[:80]}")
    return issues


def check_partition_filters(idx: SqlIndex) -> list:
    """CHECK 6 — At least one partition/date filter expression must be present."""
    patterns = [
        r'_PARTITIONDATE',
        r'_PARTITIONTIME',
        r'DATE_SUB\s*\(',
        r'INTERVAL\s+\d+\s+DAY',
        r'DATE_TRUNC\s*\(',
    ]
    for pat in patterns:
        if re.search(pat, idx.sql, re.IGNORECASE):
            return []
    return [
        "No partition or date-filter expressions found "
        "(_PARTITIONDATE, DATE_SUB, INTERVAL ... DAY, etc.). "
        "Verify partition pruning is in place."
    ]


def check_no_duplicate_temp_table_names(idx: SqlIndex) -> list:
    """CHECK 7 — No duplicate TEMP TABLE names in the output file."""
    issues = []
    seen: dict = {}
    for lineno, line in idx.code_lines:
        m = re.match(
            r'\s*CREATE\s+TEMP(?:ORARY)?\s+TABLE\s+(`?\w+`?)',
            line, re.IGNORECASE
        )
        if m:
            name = m.group(1).strip('`').upper()
            if name in seen:
                issues.append(
                    f"Line {lineno}: duplicate TEMP TABLE name '{name}' "
                    f"(first at line {seen[name]})"
                )
            else:
                seen[name] = lineno
    return issues


def check_no_inline_subqueries(idx: SqlIndex) -> list:
    """
    CHECK 8 — No inline FROM/JOIN subqueries.
    These should all be replaced by TEMP TABLE references.
    Strips inline /* ... */ block comments before checking to avoid false positives.
    """
    issues = []
    for lineno, line in idx.code_lines:
        clean_line = re.sub(r'/\*.*?\*/', '', line)
        if re.search(r'\b(?:FROM|JOIN)\s*\(', clean_line, re.IGNORECASE):
            issues.append(
                f"Line {lineno}: inline FROM/JOIN subquery — {line.strip()[:80]}"
            )
    return issues


def check_all_statements_temp_table_or_select(idx: SqlIndex) -> list:
    """
    CHECK 9 — Every semicolon-terminated statement must be either:
      CREATE TEMP TABLE ... AS (...);
      or a plain SELECT ... ;
    Fail if any other statement type is found.
    """
    issues = []
    for i, stmt in enumerate(idx.statements, 1):
        first_word = stmt.strip().split()[0].upper() if stmt.strip() else ""
        stmt_upper = stmt.strip().upper()

        if first_word == "SELECT":
            continue  # plain SELECT — OK

        if re.match(r'CREATE\s+TEMP(?:ORARY)?\s+TABLE\b', stmt_upper):
            continue  # CREATE TEMP TABLE — OK

        # Anything else is a violation
        issues.append(
            f"Statement {i}: not a CREATE TEMP TABLE or SELECT "
            f"(starts with '{first_word}') — {stmt.strip()[:60]}"
        )
    return issues


def check_no_forward_references(idx: SqlIndex) -> list:
    """
    CHECK 10 — Forward reference check.
    For each CREATE TEMP TABLE <name> AS (...), scan its body for references
    to other temp table names.  If a referenced temp table is defined AFTER
    the current one, flag it as a forward reference error.
    """
    issues = []

    # Collect all temp table names in definition order
    defined_order = []
    for lineno, line in idx.code_lines:
        m = re.match(
            r'\s*CREATE\s+TEMP(?:ORARY)?\s+TABLE\s+(`?\w+`?)',
            line, re.IGNORECASE
        )
        if m:
            defined_order.append(m.group(1).strip('`').upper())

    all_temp_names = set(defined_order)

    # For each statement, check if it references a temp table defined later
    defined_so_far: set = set()
    for stmt in idx.statements:
        stmt_upper = stmt.upper().strip()
        m = re.match(r'CREATE\s+TEMP(?:ORARY)?\s+TABLE\s+(`?\w+`?)', stmt_upper)
        if m:
            this_name = m.group(1).strip('`')
            # Get body of this CREATE TEMP TABLE (everything after AS ()
            body_match = re.match(
                r'CREATE\s+TEMP(?:ORARY)?\s+TABLE\s+\S+\s+AS\s*\((.*)\)\s*$',
                stmt_upper,
                re.DOTALL
            )
            body = body_match.group(1) if body_match else stmt_upper

            for other in all_temp_names:
                if other == this_name:
                    continue
                if other not in defined_so_far:
                    if re.search(rf'\b{re.escape(other)}\b', body):
                        issues.append(
                            f"TEMP TABLE '{this_name}' references '{other}' "
                            f"which is defined later (forward reference)"
                        )
            defined_so_far.add(this_name)

    return issues


def check_final_select_is_plain_select(idx: SqlIndex) -> list:
    """
    CHECK 11 — The last statement must be a plain SELECT (not CREATE TEMP TABLE).
    """
    if not idx.statements:
        return ["No statements found in output file."]

    last = idx.statements[-1].strip()
    first_word = last.split()[0].upper() if last.split() else ""

    if first_word != "SELECT":
        return [
            f"Final statement starts with '{first_word}', not SELECT. "
            "The last statement must be a plain SELECT query."
        ]
    return []


# ---------------------------------------------------------------------------
# All checks registry
# ---------------------------------------------------------------------------

ALL_CHECKS = [
    ("No WITH keyword in output",               lambda idx: check_no_with_keyword(idx)),
    ("No SELECT *",                             lambda idx: check_no_select_star(idx)),
    ("No NOT IN subqueries",                    lambda idx: check_no_not_in_subqueries(idx)),
    ("No implicit comma-joins",                 lambda idx: check_no_implicit_joins(idx)),
    ("No semicolons in comments",               lambda idx: check_no_semicolons_in_comments(idx)),
    ("Partition / date filters present",        lambda idx: check_partition_filters(idx)),
    ("No duplicate TEMP TABLE names",           lambda idx: check_no_duplicate_temp_table_names(idx)),
    ("No inline FROM/JOIN subqueries",          lambda idx: check_no_inline_subqueries(idx)),
    ("All statements: TEMP TABLE or SELECT",    lambda idx: check_all_statements_temp_table_or_select(idx)),
    ("No forward references",                   lambda idx: check_no_forward_references(idx)),
    ("Final statement is plain SELECT",         lambda idx: check_final_select_is_plain_select(idx)),
]

FIX_INSTRUCTIONS = {
    "No WITH keyword in output": (
        "Run: python tools/stitcher.py  (it will regenerate using CREATE TEMP TABLE format)"
    ),
    "No SELECT *": "Replace SELECT * with an explicit column list.",
    "No NOT IN subqueries": "Rewrite NOT IN (SELECT ...) as a LEFT JOIN with IS NULL check.",
    "No implicit comma-joins": "Replace FROM a, b with FROM a JOIN b ON ...",
    "No semicolons in comments": "Remove or rephrase semicolons inside -- comment lines.",
    "Partition / date filters present": (
        "Add DATE(...) >= DATE_SUB(CURRENT_DATE(), INTERVAL N DAY) "
        "or _PARTITIONDATE filter to raw table scans."
    ),
    "No duplicate TEMP TABLE names": "Rename or remove duplicate CREATE TEMP TABLE definitions.",
    "No inline FROM/JOIN subqueries": (
        "Extract the inline subquery into a new CREATE TEMP TABLE above the current statement."
    ),
    "All statements: TEMP TABLE or SELECT": (
        "Every statement must be CREATE TEMP TABLE ... AS (...); or SELECT ...;"
    ),
    "No forward references": (
        "Move the CREATE TEMP TABLE definition above all statements that reference it."
    ),
    "Final statement is plain SELECT": (
        "Add a final SELECT ... FROM <last_temp_table> after the last CREATE TEMP TABLE."
    ),
}


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

def main():
    # ── Parse flags ──────────────────────────────────────────────────────────
    args = sys.argv[1:]
    fix_mode = "--fix" in args
    json_mode = "--json" in args
    args = [a for a in args if a not in ("--fix", "--json")]

    filepath = args[0] if args else DEFAULT_FILE

    if not os.path.exists(filepath):
        print(f"[verify] File not found: {filepath}")
        sys.exit(1)

    with open(filepath) as f:
        sql = f.read()

    # ── Pre-process once ─────────────────────────────────────────────────────
    idx = SqlIndex(sql)

    line_count = len(idx.lines)
    print(f"[verify] File   : {filepath}")
    print(f"[verify] Lines  : {line_count}")
    print(f"[verify] Statements detected: {len(idx.statements)}")
    print()

    total_issues = 0
    json_results = []

    for check_name, check_fn in ALL_CHECKS:
        issues = check_fn(idx)
        passed = len(issues) == 0

        if issues:
            print(f"  FAIL  [{check_name}]")
            for msg in issues[:MAX_ISSUES_PER_CHECK]:
                print(f"          {msg}")
            if len(issues) > MAX_ISSUES_PER_CHECK:
                print(f"          ... and {len(issues) - MAX_ISSUES_PER_CHECK} more")

            # Print fix instruction if available
            fix_hint = FIX_INSTRUCTIONS.get(check_name)
            if fix_hint:
                if fix_mode and check_name == "No WITH keyword in output":
                    print(f"          [--fix] Auto-fix: calling stitcher.py to regenerate...")
                    import subprocess
                    result = subprocess.run(
                        [sys.executable, "tools/stitcher.py"],
                        capture_output=True, text=True
                    )
                    print(result.stdout)
                    if result.returncode == 0:
                        print(f"          [--fix] stitcher.py ran successfully.")
                    else:
                        print(f"          [--fix] stitcher.py failed: {result.stderr[:200]}")
                else:
                    print(f"          Fix: {fix_hint}")

            total_issues += len(issues)
        else:
            print(f"  PASS  [{check_name}]")

        json_results.append({
            "name": check_name,
            "passed": passed,
            "issues": issues[:MAX_ISSUES_PER_CHECK]
        })

    print()
    if total_issues:
        print(f"[verify] {total_issues} issue(s) found. Fix before finalizing.")
    else:
        print("[verify] All checks passed.")

    # ── JSON output ───────────────────────────────────────────────────────────
    if json_mode:
        json_output = {
            "file": filepath,
            "passed": total_issues == 0,
            "checks": json_results
        }
        json_path = "verify_results.json"
        with open(json_path, "w") as f:
            json.dump(json_output, f, indent=2)
        print(f"[verify] Results written to {json_path}")

    sys.exit(0 if total_issues == 0 else 1)


if __name__ == "__main__":
    main()
