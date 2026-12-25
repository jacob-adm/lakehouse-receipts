# SPDX-License-Identifier: Apache-2.0
"""What a recorded write does to a table, and what writing it again would do.

The answer comes from the table's own history and fixed rules.
"""
APPEND, REPLACE, REVIEW, NOTHING = "append", "replace", "review", "nothing"

# Operations that change no rows, by the first words Databricks records.
MAINTENANCE = ("OPTIMIZE", "VACUUM", "SET ", "UNSET ", "ADD ", "DROP ", "CHANGE ", "RENAME ", "ANALYZE",
               "COMPUTE ", "CLUSTER BY", "ALTER ", "UPGRADE ", "REORG", "FSCK", "REPLACE COLUMNS",
               "UPDATE COLUMN METADATA", "UPDATE SCHEMA")
# Of those, the ones that RESTORE may undo without a loss: they keep both the rows and the schema.
UPKEEP = ("OPTIMIZE", "VACUUM", "ANALYZE", "COMPUTE ", "REORG")
REPLACING = ("CREATE OR REPLACE TABLE", "REPLACE TABLE", "TRUNCATE")


def number(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def kind(entry):
    """What repeating this recorded write does to the table."""
    operation = (entry["operation"] or "").upper()
    if operation == "WRITE":
        mode = (entry["parameters"].get("mode") or "").lower()
        if mode == "append":
            return NOTHING if number(entry["metrics"].get("numOutputRows")) == 0 else APPEND
        return REPLACE if mode == "overwrite" else REVIEW
    if operation.startswith(REPLACING):
        return REPLACE
    if operation == "CREATE TABLE" or operation.startswith(MAINTENANCE):
        return NOTHING
    return REVIEW


def empties(entry):
    """Whether no earlier row can be left. A replacement with a query may have read the table itself."""
    operation = (entry["operation"] or "").upper()
    return operation.startswith("TRUNCATE") or operation in ("CREATE OR REPLACE TABLE", "REPLACE TABLE")


def standing(history):
    """The versions whose appended rows were not removed by a later RESTORE or replacement."""
    after, current, appended = {}, frozenset(), frozenset()
    for entry in history:
        operation = (entry["operation"] or "").upper()
        if operation == "RESTORE":
            target = number(entry["parameters"].get("version"))
            # Without a version, as when it went back to a time, any earlier row may be there again.
            current = appended if target is None else after.get(target, frozenset())
        elif empties(entry):
            current = frozenset()
        if kind(entry) == APPEND:
            current, appended = current | {entry["version"]}, appended | {entry["version"]}
        after[entry["version"]] = current
    return current


def restore_version(history, versions):
    """The version to go back to so that these writes are undone and no other, or None."""
    first = min(versions)
    if any(e["version"] >= first and e["version"] not in versions
           and not (e["operation"] or "").upper().startswith(UPKEEP) for e in history):
        return None
    earlier = [e["version"] for e in history if e["version"] < first]
    return max(earlier) if earlier else None
