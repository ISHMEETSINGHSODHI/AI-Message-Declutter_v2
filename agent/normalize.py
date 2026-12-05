"""Plain-code normalisers. Models find the spans; this turns them into typed values."""
import re

_MULT = {
    "k": 1_000, "thousand": 1_000, "hazaar": 1_000, "hazar": 1_000, "hajar": 1_000,
    "हज़ार": 1_000, "हजार": 1_000,
    "lakh": 100_000, "lakhs": 100_000, "lac": 100_000, "lacs": 100_000, "लाख": 100_000,
    "crore": 10_000_000, "करोड़": 10_000_000,
}
_MULT_RE = "|".join(sorted(map(re.escape, _MULT), key=len, reverse=True))
_AMOUNT = re.compile(
    rf"(?P<cur>₹|rs\.?|inr)?\s*(?P<num>\d[\d,]*(?:\.\d+)?)\s*(?P<mult>{_MULT_RE})?\s*(?P<suf>rupees?|rupaye|rupaiye|रुपये|रुपए)?(?![\w])",
    re.IGNORECASE,
)

def find_amounts(text: str) -> list[int]:
    """Rupee amounts. A bare number counts only with a currency marker or a multiplier word,
    so '5 Dec 2026' and 12-digit UPI refs are not mistaken for money."""
    out = []
    for m in _AMOUNT.finditer(text):
        if not (m.group("cur") or m.group("mult") or m.group("suf")):
            continue
        val = float(m.group("num").replace(",", ""))
        if m.group("mult"):
            val *= _MULT[m.group("mult").lower()]
        out.append(int(round(val)))
    return out

_MONTHS = {m: i for i, m in enumerate(
    ["jan","feb","mar","apr","may","jun","jul","aug","sep","oct","nov","dec"], 1)}
_DATE_TXT = re.compile(r"\b(\d{1,2})\s+(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?,?\s+(\d{4})\b", re.I)
_DATE_ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_DATE_SLASH = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b")

def find_dates(text: str) -> list[str]:
    """Absolute dates as ISO strings. Relative words (kal, Monday, this week) are NOT guessed here."""
    out = []
    for d, mon, y in _DATE_TXT.findall(text):
        out.append(f"{int(y):04d}-{_MONTHS[mon.lower()[:3]]:02d}-{int(d):02d}")
    out += [f"{y}-{m}-{d}" for y, m, d in _DATE_ISO.findall(text)]
    out += [f"{int(y):04d}-{int(m):02d}-{int(d):02d}" for d, m, y in _DATE_SLASH.findall(text)]
    return out

_UTR = re.compile(r"(?<!\d)(\d{12})(?!\d)")

def find_utr(text: str) -> list[str]:
    """12-digit UPI reference numbers."""
    return _UTR.findall(text)

RELATIVE_HINTS = ["kal", "कल", "aaj", "आज", "parso", "tomorrow", "today", "monday", "tuesday", "wednesday",
                  "thursday", "friday", "saturday", "sunday", "this week", "इस हफ्ते", "is hafte", "next week"]

def has_relative_date(text: str) -> bool:
    t = text.lower()
    return any(re.search(rf"(?<!\w){re.escape(h)}(?!\w)", t) for h in RELATIVE_HINTS)


_SCOPE = re.compile(r"scope\s*:\s*(.*?)(?:\||$)", re.IGNORECASE | re.DOTALL)
_SPLIT = re.compile(r"\s*(?:,|;|\+|&|\band\b|\baur\b|और)\s*", re.IGNORECASE)

def scope_segments(text: str) -> list[str]:
    """Documents (work orders, POs) list several items in one 'Scope:' field: match each separately.
    Without a 'Scope:' field the whole message is one segment (chat messages are not split on commas)."""
    m = _SCOPE.search(text)
    if not m:
        return [text]
    parts = [x.strip() for x in _SPLIT.split(m.group(1)) if x.strip()]
    return parts or [text]


_MONTH_NAMES = {"january":1,"february":2,"march":3,"april":4,"may":5,"june":6,"july":7,"august":8,
                "september":9,"october":10,"november":11,"december":12}
_MONTH_HI = {"जनवरी":1,"फ़रवरी":2,"फरवरी":2,"मार्च":3,"अप्रैल":4,"मई":5,"जून":6,"जुलाई":7,"अगस्त":8,
             "सितंबर":9,"सितम्बर":9,"अक्टूबर":10,"नवंबर":11,"नवम्बर":11,"दिसंबर":12,"दिसम्बर":12}

def find_month(text: str) -> int | None:
    """A bare month reference ('invoice for November'). Use only where a month is expected."""
    t = text.lower()
    for name, n in _MONTH_NAMES.items():
        if re.search(rf"\b{name}\b", t):
            return n
    for name, n in _MONTH_HI.items():
        if name in text:
            return n
    return None
