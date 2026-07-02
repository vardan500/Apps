from __future__ import annotations

import re
from typing import List, Tuple


# Member-data patterns the app layer redacts BEFORE the prompt leaves the
# trust boundary. App-layer half of the two-sided enforcement; Content
# Safety handles the model-output half. Purview / Language PII service
# should replace these regexes once wired.
_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("SSN",     re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("ACCOUNT", re.compile(r"\b\d{9,17}\b")),
    ("EMAIL",   re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")),
    ("PHONE",   re.compile(r"\b(?:\+?1[-.\s]?)?\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}\b")),
    ("CARD",    re.compile(r"\b(?:\d[ -]*?){13,19}\b")),
]

# Date-of-birth: redact the date ONLY when it's anchored to a birth-context cue,
# so ordinary dates (meetings, invoices) are left alone. Low recall by design —
# this catches *labeled* DOBs; the ML DateOfBirth entity is the fuller solution.
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_DATE = (
    r"(?:"
    r"\d{1,2}[/\-.]\d{1,2}[/\-.]\d{2,4}"               # 01/05/1990, 5-1-1990
    r"|\d{4}[/\-.]\d{1,2}[/\-.]\d{1,2}"                # 1990-01-05
    rf"|{_MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+\d{{2,4}}"   # January 5, 1990
    rf"|\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH},?\s+\d{{2,4}}"   # 5 January 1990
    r")"
)
_DOB_CUE = r"\b(?:date\s+of\s+birth|d\.?o\.?b\.?|birth\s*date|born(?:\s+on)?|birthday)"
_DOB_CONNECTOR = r"(?:\s+(?:is|was|of|on))?\s*[:\-–—]?\s*"
_DOB = re.compile(rf"(?i)({_DOB_CUE}{_DOB_CONNECTOR})({_DATE})")

# US passport number: letter + 8 digits. Context-anchored like DOB — a bare
# alphanumeric string like "C12345678" is too ambiguous without a cue word.
_PASSPORT_NUMBER = r"[A-Z]\d{8}"
_PASSPORT_CUE = r"\b(?:passport(?:\s+(?:number|no|num|#))?|passport#)"
_PASSPORT_CONNECTOR = r"(?:\s+(?:is|was|number))?\s*[:\-–—#]?\s*"
_PASSPORT = re.compile(
    rf"(?i)({_PASSPORT_CUE}{_PASSPORT_CONNECTOR})({_PASSPORT_NUMBER})\b"
)


class PiiRedactor:
    def redact(self, text: str) -> Tuple[str, List[str]]:
        hits: List[str] = []
        output = text

        # Context-anchored DOB first: keep the cue, mask only the date itself.
        def _dob_sub(m: re.Match[str]) -> str:
            hits.append("DOB")
            return f"{m.group(1)}[REDACTED_DOB]"
        output = _DOB.sub(_dob_sub, output)

        # Context-anchored passport: keep the cue, mask only the number.
        def _passport_sub(m: re.Match[str]) -> str:
            hits.append("PASSPORT")
            return f"{m.group(1)}[REDACTED_PASSPORT]"
        output = _PASSPORT.sub(_passport_sub, output)

        for label, pattern in _RULES:
            def _sub(_m: re.Match[str], _label: str = label) -> str:
                hits.append(_label)
                return f"[REDACTED_{_label}]"
            output = pattern.sub(_sub, output)
        return output, hits
