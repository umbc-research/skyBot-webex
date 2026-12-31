"""Read the operator roster and save roster files atomically."""

import csv
import os
import tempfile

TRAINEE = "trainee"
OPERATOR_LEVELS = (TRAINEE, "beginner", "intermediate", "expert")


def operator_email(username):
    return f"{username}@umbc.edu"


def read_operators(path):
    """Return {username: level}, including older rows with emails or no stated experience."""
    operators = {}
    try:
        with open(path, newline="") as f:
            for row in csv.reader(f):
                if not row or not any(field.strip() for field in row):
                    continue
                username, *fields = (field.strip().lower() for field in row)
                if fields and "@" in fields[0]:
                    fields = fields[1:]
                level = fields[0] if fields else ""
                if level in ("", "trained"):
                    level = "beginner"
                elif level == "training":
                    level = TRAINEE
                if len(fields) > 1 or level not in OPERATOR_LEVELS:
                    raise ValueError(f"Invalid roster row for {username}")
                operators[username] = level
    except FileNotFoundError:
        pass
    return operators


def save_roster(path, rows):
    """Replace the roster after the entire new file has been written."""
    pending = tempfile.NamedTemporaryFile(mode="w", newline="", dir=os.path.dirname(path) or ".",
                                          delete=False)
    try:
        with pending:
            writer = csv.writer(pending, lineterminator="\n")
            writer.writerows(sorted(rows))
        os.replace(pending.name, path)
    finally:
        if os.path.exists(pending.name):
            os.unlink(pending.name)
