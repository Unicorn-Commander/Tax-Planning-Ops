"""TPO-OCR-MASK-1: the ONE SSN/TIN/EIN masking helper (CLOP-1210A-144).

Every read path that can serve OCR text (the extracted-return detail route and
the Accounting-Ops source-document manifest) masks through this module; the
frontend never masks. Masking happens at SERVE time only - stored rows are
never rewritten.

Rules:
  * a PII-class KEY is C-1 (review 4621) TOKEN-AWARE: camelCase is split
    (``recipientTIN`` -> recipient + TIN) and the key is PII-class when a
    token is ``ssn`` / ``tin`` / ``ein`` / ``fein`` / ``taxid``, the compacted
    key contains ``taxpayer`` (``taxpayer_id``), or the compacted key spells
    "social security" followed by an id word (``social_security_number`` -
    but NOT ``social_security_benefits``, which is a money box); a bare
    substring no longer matches, so ``reinvested_dividends`` (contains "ein")
    and ``social_security_benefits`` (contains "social") serve their figures
    verbatim;
  * a PII-class VALUE is any string, at any depth, containing a 9-digit
    SSN/EIN shape (``nnn-nn-nnnn``, ``nn-nnnnnnn`` or nine bare digits);
    B-1 (review 4621): the separators between the digit groups may be spaces,
    dots, hyphens, en/em dashes or underscores, and the run may be glued to
    letters (``SSN900001234``) - detection uses digit lookarounds, not ``\\b``;
    9-digit int/float VALUES are shape-masked under any key, and every leaf
    under a PII-class key (however deep, through containers and lists) is
    masked with ``mask_pii_value``, not just shape-scanned;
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

# C-1 (review 4621): the old bare-substring key regexes both missed real keys
# and hit fake ones: ``recipientTIN`` lower-cases to ``recipienttin`` (the
# ``tin`` token never appears with a boundary) while ``reinvested_dividends``
# contains "ein" and ``social_security_benefits`` contains "social", so real
# money boxes were masked. Keys are now split into tokens (camelCase split +
# non-alphanumeric split) and matched as TOKENS.
_PII_TOKENS = frozenset({"ssn", "tin", "ein", "fein", "taxid"})
_SOCIAL_ID_RE = re.compile(r"socialsecurity(?:number|no|num|ssn|id)")
_BANK_TOKENS = frozenset({"account", "routing", "aba", "acct"})
# B-1 (review 4621): a 9-digit run is found with digit lookarounds (NOT ``\b``,
# which does not fire between word characters, so ``SSN900001234`` and
# ``id_900001234`` slipped through) and any of these separators between the
# groups: whitespace, punctuation, Unicode dashes, or underscores. The EIN pass runs
# after the SSN pass so a bare 9-digit run never reads as EIN.
_SEP = r"(?:\s*[.\-_/\u2010-\u2015\u2212]\s*|\s+)"
_SSN_SHAPE_RE = re.compile(rf"(?<!\d)(\d{{3}}){_SEP}?(\d{{2}}){_SEP}?(\d{{4}})(?!\d)")
_EIN_SHAPE_RE = re.compile(rf"(?<!\d)(\d{{2}}){_SEP}?(\d{{7}})(?!\d)")


def _key_tokens(key: str) -> list[str]:
    """Split a field name into lower-case tokens: camelCase boundaries first
    (``recipientTIN`` -> recipient + TIN; runs like ``TIN`` stay one token),
    then any non-alphanumeric run."""
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", key)
    return [token for token in re.split(r"[^a-z0-9]+", spaced.lower()) if token]


def is_pii_key(key: str) -> bool:
    """True for an SSN/TIN/EIN/taxpayer-id-class field name (token-aware; see
    the C-1 note above the token tables)."""
    tokens = _key_tokens(key)
    if _PII_TOKENS.intersection(tokens):
        return True
    compact = "".join(tokens)
    return "taxpayer" in compact or "taxid" in compact or bool(_SOCIAL_ID_RE.search(compact))


def is_bank_key(key: str) -> bool:
    """True for a bank account / routing-number-class field name (token-aware,
    same C-1 reasoning: ``discounter`` is not an account box)."""
    tokens = _key_tokens(key)
    return bool(_BANK_TOKENS.intersection(tokens)) or any(
        token.startswith("acct") or "routing" in token for token in tokens
    )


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


def _nine_digit_number(data: int | float) -> bool:
    """True when the integer part of a JSON number has exactly 9 digits (the
    SSN/EIN digit count) - the B-1 shape for values a JSON writer emitted as
    numbers, where no separator can help a scanner spot them."""
    digits = str(abs(int(data)))
    return len(digits) == 9


def mask_json(data: Any, *, bank_keys: bool = False, _pii_subtree: bool = False) -> Any:
    """Return a masked deep copy of a JSON-ish structure: PII-class keys (and
    bank-class keys when asked) get ``mask_pii_value``; every other string at
    any depth gets ``mask_text``; 9-digit numbers get masked under ANY key.
    B-1 (review 4621): the "under a PII key" verdict is carried DOWN into
    containers, so every leaf below ``{"ssn": {...}}`` or ``{"ssn": [...]}``
    is masked with ``mask_pii_value``, not merely shape-scanned.
    The input is never mutated."""
    if isinstance(data, dict):
        masked: dict[str, Any] = {}
        for key, value in data.items():
            key_str = str(key)
            pii = _pii_subtree or is_pii_key(key_str) or (bank_keys and is_bank_key(key_str))
            if pii and not isinstance(value, dict | list):
                masked[key_str] = mask_pii_value(value)
            else:
                # A PII-class key holding a container is walked with the
                # PII flag set: every leaf inside it gets mask_pii_value.
                masked[key_str] = mask_json(value, bank_keys=bank_keys, _pii_subtree=pii)
        return masked
    if isinstance(data, list):
        return [mask_json(item, bank_keys=bank_keys, _pii_subtree=_pii_subtree) for item in data]
    if isinstance(data, str):
        return mask_pii_value(data) if _pii_subtree else mask_text(data)
    if isinstance(data, bool):
        return data
    if isinstance(data, (int, float)) and _nine_digit_number(data):
        return mask_pii_value(int(data))
    return data


def sanitize_field_text(field_key: str, value_text: str | None) -> str | None:
    """The ``ExtractedFieldRead.value_text`` sanitizer: PII-class field keys
    get full value masking; any other text gets shape masking (B-1: including
    space/dot/dash-separated and glued 9-digit runs)."""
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
    dotted paths in ``extraction_raw`` whose key is PII-class (or that sit
    under a PII-class key, at any depth - B-1: ``{"ssn": [900001234]}`` names
    ``ssn``, it must not audit as an empty reveal) or whose value carried a
    masked shape, plus ``ExtractedField`` keys (with their text) that are
    PII-class or carry a masked shape. Sorted, deduplicated."""
    names: set[str] = set()

    def walk(node: Any, path: str, under_pii: bool = False) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                child = f"{path}.{key}" if path else str(key)
                pii = under_pii or is_pii_key(str(key))
                if isinstance(value, dict | list):
                    if is_pii_key(str(key)):
                        # the PII key itself names the reveal, then descend
                        names.add(child)
                    walk(value, child, pii)
                elif pii:
                    names.add(child)
                elif isinstance(value, str) and mask_text(value) != value and child:
                    names.add(child)
        elif isinstance(node, list):
            for index, item in enumerate(node):
                walk(item, f"{path}[{index}]", under_pii)
        elif (under_pii or (isinstance(node, str) and mask_text(node) != node)) and path:
            names.add(path)

    walk(extraction_raw, "")
    for key, text in field_texts or []:
        if is_pii_key(key) or (text is not None and mask_text(text) != text):
            names.add(key)
    return sorted(names)
