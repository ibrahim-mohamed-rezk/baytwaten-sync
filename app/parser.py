"""Parse 'تم حجز قطعة' messages from the Bayt Al-Watan channel."""
import re
import unicodedata

HEADER = "تم حجز قطعة"
# "تم حجز قطعة", and since 2026-11 also "تم حجز 1 قطعة". A count above 1 is never parsed (one plot per row).
HEADER_RE = re.compile(r"تم حجز\s*(?:([0-9٠-٩]+)\s*)?قطع")


def _header_count(text: str) -> int | None:
    """1 for a single-plot header, the stated count otherwise, None when there is no header."""
    m = HEADER_RE.search(text)
    return (int(m.group(1).translate(_AR_NORMALIZE)) if m.group(1) else 1) if m else None

_AR_NORMALIZE = str.maketrans({
    "أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا",
    "ة": "ه", "ى": "ي", "ؤ": "و", "ئ": "ي",
    "ـ": None,  # tatweel
    "٠": "0", "١": "1", "٢": "2", "٣": "3", "٤": "4",
    "٥": "5", "٦": "6", "٧": "7", "٨": "8", "٩": "9",
})
# harakat (U+064B-0652), the combining hamza/madda marks (U+0653-065F) and superscript alef (U+0670)
_DIACRITICS = re.compile(r"[\u064b-\u065f\u0670]")


def normalize(s: str | None) -> str:
    """Normalize Arabic text so 'القاهرة الجديدة' == 'القاهره الجديده'."""
    if not s:
        return ""
    # NFC first: madinty writes "حدائق" as ي + combining hamza (U+064A U+0654), Telegram as one ئ (U+0626)
    s = _DIACRITICS.sub("", unicodedata.normalize("NFC", s)).translate(_AR_NORMALIZE)
    s = re.sub(r"[()\-–_|,،.]", " ", s)
    return re.sub(r"\s+", " ", s).strip().lower()


def _search(pattern: str, text: str) -> str | None:
    m = re.search(pattern, text)
    return m.group(1).strip() if m else None


def _field(label: str, text: str) -> str | None:
    return _search(r"•\s*" + label + r"\s*:\s*(.+)", text)


# 1,050 / 1،050 / 1٬050 / 1 050 / 1'050: thousands groups of exactly three digits. A dot (or ٫) is always the
# decimal point; a comma is one only before one or two digits (594,2 / 594,20).
_NUMBER = re.compile(r"\d{1,3}(?:[,،٬'’ \u00a0\u202f]\d{3})+(?:[.٫]\d+)?(?!\d)|\d+(?:[.٫,،]\d{1,2}(?!\d)|[.٫]\d+)?")


def _number(s: str | None) -> float | None:
    if not s:
        return None
    m = _NUMBER.search(s.translate(_AR_NORMALIZE))
    t = m.group()
    if re.search(r"[,،]\d{1,2}$", t):  # decimal comma
        t = re.sub(r"[,،]", ".", t)
    return float(re.sub(r"[^\d.٫]", "", t).replace("٫", ".")) if m else None


def parse_reservation(text: str) -> dict | None:
    """Return the reservation fields, or None if this isn't a reservation message."""
    if not text or _header_count(text) != 1 or len(re.findall(r"•\s*رقم القطعة", text)) > 1:
        return None
    plot = _field("رقم القطعة", text)
    city = _search(r"🏙\s*(.+)", text)
    if not plot or not city:
        return None

    reserved = _search(r"محجوز\s*(\d+)\s*من", text)
    total = _search(r"محجوز\s*\d+\s*من\s*(\d+)", text)
    day_count = _search(r"إجمالي اليوم\s*:\s*(\d+)", text)
    return {
        "day_count": int(day_count) if day_count else None,
        "city": city,
        "sector": _search(r"🏘\s*(.+)", text),
        "block": _field("المربع", text),
        "plot": plot.translate(_AR_NORMALIZE),
        "area": _number(_field("المساحة", text)),
        "features": _field("التميز", text),
        "down_payment": _field("المقدم", text),
        "project_reserved": int(reserved) if reserved else None,
        "project_total": int(total) if total else None,
        "updated_at": _search(r"تاريخ التحديث\s*:\s*(.+)", text),
    }


def day_counter(text: str | None) -> int | None:
    """The "إجمالي اليوم" number of any message, parsed or not ("(إجمالي اليوم : 122 – 41% من الهدف)" -> 122)."""
    m = re.search(r"اجمالي اليوم\s*:?\s*(\d+)", (text or "").translate(_AR_NORMALIZE))
    return int(m.group(1)) if m else None


def why_unparsed(text: str | None) -> str:
    """Replays parse_reservation()'s checks in order and says (in Arabic, for the panel) which one rejected it."""
    if not text:
        return "الرسالة مفيهاش نص (صورة أو ملف بس)."
    if (n := _header_count(text)) and n > 1 or len(re.findall(r"•\s*رقم القطعة", text)) > 1:
        return "فيها أكتر من قطعة في رسالة واحدة، ودي مش بنقراها لوحدنا عشان الأمان."
    if not n:
        first = next((line.strip() for line in text.splitlines() if "تم حجز" in line), "")
        return f'مفيهاش جملة "{HEADER}" بالظبط' + (f'. مكتوب فيها: "{first}"' if first else "") + "."
    if not _field("رقم القطعة", text):
        return 'مفيش سطر "• رقم القطعة: ..." بالشكل المعتاد.'
    if not _search(r"🏙\s*(.+)", text):
        return "مفيش سطر المدينة اللي بيبدأ بـ 🏙."
    return "بتتقري عادي دلوقتي (يمكن اتعدلت بعد كده)."


def plot_key(r: dict) -> str:
    """Identity of a plot: city + sector + block + plot number."""
    return "|".join(normalize(r.get(k)) for k in ("city", "sector", "block", "plot"))
