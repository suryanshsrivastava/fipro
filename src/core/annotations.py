"""Hand-maintained labels for transactions.

The exports are rebuilt from the statements on every run, so labels live in ``corpus/state`` instead:

* ``annotations.csv`` — one row per transaction, keyed by ``Transaction.hash``.
* ``category_rules.csv`` — one row per counterparty, applied to every transaction with that counterparty.

A value set on a transaction's own annotation row wins over the counterparty rule.
"""

import csv
import os
import re
from pathlib import Path

from src.core.recurring import detect_monthly
from src.models.transactions import Transaction, TransactionStatus

ANNOTATION_FIELDS = ("review_status", "category", "need_want", "frequency", "splitwise", "reimbursement", "notes")
RULE_FIELDS = ("category", "need_want", "frequency")
# Categories that mark a row as money moving between your own accounts, set only by your own label or rule.
TRANSFER_PREFIXES = {
    "Settlements": "Settlement: not spend or income",
    "Cards/Bill payment": "Card bill payment: counted on the card",
}
_TRUE = {"1", "true", "yes", "y"}
# Fields that take one of a fixed set of values; category and notes are free text.
LABEL_CHOICES = {
    "review_status": ("cleared", "reconciled", "waiting", "doubt"),
    "need_want": ("Need", "Want"),
    "frequency": ("Monthly", "Once"),
    "splitwise": ("yes",),
    "reimbursement": ("filed", "reimbursed"),  # Work/* spend: blank means not yet filed
}
_HASH = re.compile(r"[0-9a-f]{16}")
_MAX_TEXT = 500


def read_table(path: str, key: str) -> dict[str, dict[str, str]]:
    """Rows of a labels CSV by ``key``; an absent file means nothing is labelled yet."""
    if not Path(path).exists():
        return {}
    with open(path, newline="") as f:
        return {row[key].strip(): row for row in csv.DictReader(f) if row.get(key, "").strip()}


def write_table(path: str, key: str, fields: tuple[str, ...], rows: dict[str, dict[str, str]]) -> None:
    """Replace the file atomically: these labels cannot be regenerated, so a crash must not truncate them."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(path).with_suffix(".tmp")
    with open(tmp, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=[key, *fields], extrasaction="ignore")
        writer.writeheader()
        writer.writerows({key: k, **row} for k, row in sorted(rows.items()))
    os.replace(tmp, path)


def set_label(path: str, txn_hash: str, field: str, value: str) -> None:
    """Set one label on one transaction ("" clears it); raises ValueError for anything unknown or out of range."""
    value = value.strip()
    if not _HASH.fullmatch(txn_hash):
        raise ValueError(f"not a transaction hash: {txn_hash!r}")
    if field not in ANNOTATION_FIELDS:
        raise ValueError(f"unknown label field: {field!r}")
    if value and field in LABEL_CHOICES and value not in LABEL_CHOICES[field]:
        raise ValueError(f"{field} must be one of {LABEL_CHOICES[field]}, not {value!r}")
    if len(value) > _MAX_TEXT:
        raise ValueError(f"{field} is longer than {_MAX_TEXT} characters")
    rows = read_table(path, "hash")
    row = rows.setdefault(txn_hash, {})
    row[field] = value
    if not any(row.get(f) for f in ANNOTATION_FIELDS):
        del rows[txn_hash]
    write_table(path, "hash", ANNOTATION_FIELDS, rows)


def set_category_many(path: str, txn_hashes: list[str], category: str) -> None:
    """Give each transaction its own category in one write; all-or-nothing if any hash or the category is invalid."""
    category = category.strip()
    if not category or len(category) > _MAX_TEXT:
        raise ValueError("a category is required and must be at most 500 characters")
    if not all(_HASH.fullmatch(h) for h in txn_hashes):
        raise ValueError("not a transaction hash")
    rows = read_table(path, "hash")
    for h in txn_hashes:
        rows.setdefault(h, {})["category"] = category
    write_table(path, "hash", ANNOTATION_FIELDS, rows)


def set_rule(path: str, counterparty: str, category: str) -> None:
    """Make ``category`` the category of every transaction with this counterparty (a transaction's own label still wins)."""
    counterparty, category = counterparty.strip().upper(), category.strip()
    if not counterparty or not category:
        raise ValueError("a rule needs a counterparty and a category")
    if max(len(counterparty), len(category)) > _MAX_TEXT:
        raise ValueError(f"rule text is longer than {_MAX_TEXT} characters")
    rows = {name.upper(): row for name, row in read_table(path, "counterparty").items()}
    rows.setdefault(counterparty, {})["category"] = category
    write_table(path, "counterparty", RULE_FIELDS, rows)


def overlay_labels(rows: list[dict], annotations_path: str, rules_path: str) -> None:
    """Show labels saved since the last `fipro process` on exported rows (a row's own label wins over a rule)."""
    annotations = read_table(annotations_path, "hash")
    rules = {name.upper(): row for name, row in read_table(rules_path, "counterparty").items()}
    for row in rows:
        own = annotations.get(row.get("hash", ""), {})
        for field, value in own.items():
            if field in ANNOTATION_FIELDS and value:
                row[field] = value
        if own.get("frequency"):
            row["frequency_detected"] = ""
        if not own.get("category"):
            row["category"] = rules.get(row.get("counterparty", ""), {}).get("category") or row.get("category", "")


def apply_annotations(transactions: list[Transaction], annotations_path: str, rules_path: str) -> None:
    annotations = read_table(annotations_path, "hash")
    rules = {name.upper(): row for name, row in read_table(rules_path, "counterparty").items()}
    monthly = detect_monthly(transactions)
    for txn in transactions:
        own = annotations.get(txn.hash, {})
        rule = rules.get(txn.counterparty, {}) if txn.counterparty else {}
        txn.category = own.get("category") or rule.get("category") or txn.category
        note = next((n for prefix, n in TRANSFER_PREFIXES.items() if (txn.category or "").startswith(prefix)), "")
        if note and txn.status != TransactionStatus.TRANSFER:
            # Only ever from your own label or rule: a UPI payment to a friend and to a vendor look identical.
            txn.status = TransactionStatus.TRANSFER
            txn.notes = note
        txn.need_want = own.get("need_want") or rule.get("need_want") or ""
        labelled = own.get("frequency") or rule.get("frequency") or ""
        txn.frequency_detected = not labelled and txn.hash in monthly
        txn.frequency = labelled or ("Monthly" if txn.frequency_detected else "")
        txn.review_status = own.get("review_status", "")
        txn.splitwise = own.get("splitwise", "").strip().lower() in _TRUE
        txn.reimbursement = own.get("reimbursement", "")
        if own.get("notes"):
            txn.notes = own["notes"]
