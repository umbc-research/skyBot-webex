"""Read and save the operator roster, including the training level."""

import csv
import os
import tempfile

TRAINING = "training"
TRAINED = "trained"


def operator_email(username):
    return f"{username}@umbc.edu"


def read_operators(path):
    """Return {username: level}, defaulting to trained and ignoring legacy emails."""
    operators = {}
    try:
        with open(path, newline="") as f:
            for row in csv.reader(f):
                if not row or not any(field.strip() for field in row):
                    continue
                username, *fields = (field.strip().lower() for field in row)
                if fields and "@" in fields[0]:
                    fields = fields[1:]
                level = fields[0] if fields else TRAINED
                if len(fields) > 1 or level not in (TRAINING, TRAINED):
                    raise ValueError(f"Invalid roster row for {username}")
                operators[username] = level
    except FileNotFoundError:
        pass
    return operators


def save_operators(path, operators):
    """Replace the roster after the entire new file has been written."""
    pending = tempfile.NamedTemporaryFile(mode="w", newline="", dir=os.path.dirname(path) or ".",
                                          delete=False)
    try:
        with pending:
            writer = csv.writer(pending, lineterminator="\n")
            writer.writerows(sorted(operators.items()))
        os.replace(pending.name, path)
    finally:
        if os.path.exists(pending.name):
            os.unlink(pending.name)
