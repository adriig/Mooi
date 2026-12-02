#!/usr/bin/env python3
"""Verify persisted factory enum declarations against the final Liquibase CHECKs."""

from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
JAVA = ROOT / "src/main/java/dev/mooi/mic/features/ProjectWorkFeature.java"
MIGRATIONS = ROOT / "src/main/resources/db/changelog/changes"


def fail(message):
    print(f"Factory enum/CHECK validation failed: {message}", file=sys.stderr)
    raise SystemExit(1)


source = JAVA.read_text(encoding="utf-8")
migrations = sorted(MIGRATIONS.glob("*.yaml"))
sql = "\n".join(path.read_text(encoding="utf-8") for path in migrations)


def enum_values(name):
    match = re.search(rf"\benum\s+{re.escape(name)}\s*\{{([^}}]*)\}}", source)
    if not match:
        fail(f"Java enum {name} was not found")
    body = match.group(1).split(";", 1)[0]
    return set(re.findall(r"\b([A-Za-z_$][\w$]*)\s*(?:\([^)]*\))?\s*(?:,|$)", body.strip()))


def latest_check(column, table, constraint=None):
    # Later migrations replace a named constraint, so the last matching
    # expression is current. For inline CHECKs, bind to table creation context.
    candidates = []
    pattern = (rf"{re.escape(constraint)}\s+CHECK\s*\((.*?\bIN\s*\([^)]*\))" if constraint else
               rf"CHECK\s*\((.*?\bIN\s*\([^)]*\))")
    for match in re.finditer(pattern, sql, re.IGNORECASE | re.DOTALL):
        expression = match.group(1)
        if re.search(rf"\b{re.escape(column)}\b", expression, re.IGNORECASE):
            candidates.append(expression)
    if not candidates:
        fail(f"no CHECK expression found for {table}.{column}")
    expression = candidates[-1]
    # The check may use a nullable guard, e.g. reported_outcome IS NULL OR ... IN (...).
    lists = re.findall(r"\bIN\s*\(([^()]*)\)", expression, re.IGNORECASE)
    if not lists:
        fail(f"CHECK for {table}.{column} has no explicit IN value list: {expression}")
    return set(re.findall(r"'([^']*)'", lists[-1]))


def compare(java_name, table, column, constraint):
    java = enum_values(java_name)
    database = latest_check(column, table, constraint)
    missing = sorted(java - database)
    extra = sorted(database - java)
    if missing or extra:
        details = []
        if missing:
            details.append(f"missing from CHECK: {', '.join(missing)}")
        if extra:
            details.append(f"missing from Java enum: {', '.join(extra)}")
        fail(f"{java_name} vs {table}.{column}: {'; '.join(details)}")


compare("ItemKind", "work_items", "kind", "ck_work_items_kind")
compare("ItemStatus", "work_items", "status", "ck_work_items_status")
compare("TaskCategory", "work_tasks", "category", "ck_work_tasks_category")
compare("TaskStatus", "work_tasks", "status", "ck_work_tasks_status")
compare("QaOutcome", "work_qa_deliveries", "outcome", "ck_work_qa_deliveries_outcome")

# The development task report outcome is stored as varchar rather than a Java enum.
reported = latest_check("reported_outcome", "work_tasks")
accepted_reported = {"done", "blocked", "passed", "defect", "continue"}
if reported != accepted_reported:
    fail("reported task outcomes vs work_tasks.reported_outcome: "
         f"missing from CHECK: {', '.join(sorted(accepted_reported - reported)) or '(none)'}; "
         f"missing from Java contract: {', '.join(sorted(reported - accepted_reported)) or '(none)'}")

print("Factory enum/CHECK validation passed (6 persisted contracts).")
