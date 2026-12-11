"""TPO-OCR-MASK-1: the ONE SSN/TIN/EIN masking helper (CLOP-1210A-144).

Every read path that can serve OCR text (the extracted-return detail route and
the Accounting-Ops source-document manifest) masks through this module; the
frontend never masks. Masking happens at SERVE time only - stored rows are
never rewritten.

Rules:
  * a PII-class KEY is any key whose lowercase form contains ``ssn``, ``ein``,
    ``taxpayer`` or ``social``, or a standalone ``tin`` token (a ``tin`` that
    is part of a larger word, e.g. rou-TIN-g, is not a TIN-class key);
  * a PII-class VALUE is any string, at any depth, containing a 9-digit
    SSN/EIN shape (``nnn-nn-nnnn``, ``nn-nnnnnnn`` or nine bare digits);
  * masked forms keep the LAST FOUR digits only: ``***-**-1234`` for an
    SSN-class value, ``**-***1234`` for an EIN-class value; a PII-class key
    whose value carries no recognizable shape is reduced to last-4 too;
  * bank account / routing-class keys (``account``, ``acct``, ``routing``,
    ``aba`` tokens) are masked the same way when the caller opts in
    (``bank_keys=True``, the source-document manifest).
"""
from __future__ import annotations

import re
from typing import Any

_PII_KEY_RE = re.compile(r"ssn|ein|taxpayer|social|(?:^|[^a-z0-9])tin(?:[^a-z0-9]|$)")
_BANK_KEY_RE = re.compile(r"(?:^|[^a-z0-9])(account|routing|aba)(?:[^a-z0-9]|$)|acct")
# 9-digit shapes: nnn-nn-nnnn (SSN) and nnnnnnnnn; nn-nnnnnnn (EIN) is the
# second pass, after the SSN pattern so a bare 9-digit run never reads as EIN.
_SSN_SHAPE_RE = re.compile(r"\b(\d{3})-?(\d{2})-?(\d{4})\b")
_EIN_SHAPE_RE = re.compile(r"\b(\d{2})-?(\d{7})\b")


def is_pii_key(key: str) -> bool:
    """True for an SSN/TIN/EIN/taxpayer-id-class field name."""
    return bool(_PII_KEY_RE.search(key.lower()))


def is_bank_key(key: str) -> bool:
    """True for a bank account / routing-number-class field name."""
    return bool(_BANK_KEY_RE.search(key.lower()))


def mask_text(text: str) -> str:
    """Replace every 9-digit SSN/EIN-shaped run in ``text`` with its masked
    last-4 form; anything that does not match a shape is left alone."""
    masked = _SSN_SHAPE_RE.sub(lambda m: f"***-**-{m.group(3)}", text)
    return _EIN_SHAPE_RE.sub(lambda m: f"**-***{m.group(2)[-4:]}", masked)


def mask_pii_value(value: Any) -> str:
    """Mask a value that sits UNDER a PII-class key: shapes are masked first;
    if nothing matched, the last 4 digits (of any digits present) survive and
    everything else becomes ``*``."""
    text = value if isinstance(value, str) else str(value)
    masked = mask_text(text)
    if masked != text:
        return masked
    digits = re.sub(r"\D", "", text)
    if len(digits) >= 4:
        return f"***-**-{digits[-4:]}"
    return "*" * max(len(text), 1)


def mask_json(data: Any, *, bank_keys: bool = False) -> Any:
    """Return a masked deep copy of a JSON-ish structure: PII-class keys (and
    bank-class keys when asked) get ``mask_pii_value``; every other string at
    any depth gets ``mask_text``. The input is never mutated."""
    if isinstance(data, dict):
        masked: dict[str, Any] = {}
        for key, value in data.items():
            key_str = str(key)
            pii = is_pii_key(key_str) or (bank_keys and is_bank_key(key_str))
            if pii and not isinstance(value, dict | list):
                masked[key_str] = mask_pii_value(value)
            else:
                # A PII-class key holding a container is walked, not
                # stringified: the identity value is inside it, and the rest
                # of the subtree only loses its own shapes.
                masked[key_str] = mask_json(value, bank_keys=bank_keys)
        return masked
    if isinstance(data, list):
        return [mask_json(item, bank_keys=bank_keys) for item in data]
    if isinstance(data, str):
        return mask_text(data)
    return data


def sanitize_field_text(field_key: str, value_text: str | None) -> str | None:
    """The ``ExtractedFieldRead.value_text`` sanitizer: PII-class field keys
    get full value masking; any other text gets shape masking."""
    if value_text is None:
        return None
    if is_pii_key(field_key):
        return mask_pii_value(value_text)
    return mask_text(value_text)


def pii_field_names(
    extraction_raw: Any,
    field_texts: list[tuple[str, str | None]] | None = None,
) -> list[str]:
    """The field-NAME list for a reveal audit row (names only, NEVER values):
    dotted paths in ``extraction_raw`` whose key is PII-class or whose string
    value contained a masked shape, plus ``ExtractedField`` keys (with their
    text) that are PII-class or carry a masked shape. Sorted, deduplicated."""
    names: set[str] = set()

    def walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                child = f"{path}.{key}" if path else str(key)
                if isinstance(value, dict | list):
                    # a PII-class key holding a container: descend to the leaf
                    walk(value, child)
                elif is_pii_key(str(key)):
                    names.add(child)
                elif isinstance(value, str) and mask_text(value) != value and child:
                    names.add(child)
        elif isinstance(node, list):
            for index, item in enumerate(node):
                walk(item, f"{path}[{index}]")
        elif isinstance(node, str) and mask_text(node) != node and path:
            names.add(path)

    walk(extraction_raw, "")
    for key, text in field_texts or []:
        if is_pii_key(key) or (text is not None and mask_text(text) != text):
            names.add(key)
    return sorted(names)
