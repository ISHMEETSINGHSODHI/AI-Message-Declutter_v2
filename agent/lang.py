"""Which reply language to use: en, hi or hinglish.

The sample data ships a `language` label on every message. Real WhatsApp
messages do not, so the live path needs to work it out. Templates exist in all
three, and replying to Hinglish in formal Hindi reads as oddly as replying to
Hindi in English.

Two signals, deliberately simple:
  - any Devanagari at all  -> hi   (transcripts often mix in Latin words like
                                    "SMS"; the script still says Hindi)
  - enough Hinglish function words in Latin script -> hinglish
  - otherwise              -> en

Words that are also common English ("to", "me", "par", "the") are left out of
the list on purpose: they would turn ordinary English into Hinglish.
"""
import re

_DEVANAGARI = re.compile(r"[\u0900-\u097F]")
_WORD = re.compile(r"[a-z]+")

HINGLISH = {
    "hai", "hain", "ho", "hoga", "hogi", "hua", "hui", "hoon", "hu", "tha", "thi",
    "kya", "kyu", "kyun", "kab", "kaise", "kaisa", "kahan", "kitna", "kitne", "kaunsa",
    "kar", "karo", "karna", "kardo", "karke", "kiya", "kijiye", "dijiye", "dena", "dedo",
    "bhai", "yaar", "bhaiya", "didi", "ji", "sahab",
    "nahi", "nahin", "mat", "haan", "acha", "accha", "theek", "thik",
    "ka", "ki", "ke", "ko", "se", "mein", "mai", "aur", "bhi", "toh", "wala", "wali", "wale",
    "kal", "aaj", "abhi", "jaldi", "baad", "pehle", "parso",
    "aap", "aapka", "aapki", "aapko", "mera", "meri", "mujhe", "hum", "humko", "tum", "tera",
    "gaya", "gayi", "raha", "rahi", "rahe", "sakte", "sakta", "sakti", "chahiye", "lagega",
    "bhej", "bhejo", "bhejna", "bata", "batao", "dekh", "dekho", "dekhiye", "chal", "chalo",
    "paisa", "paise", "kaam", "matlab", "sab", "kuch",
}


def detect(text: str) -> str:
    if not text or not text.strip():
        return "en"
    if _DEVANAGARI.search(text):
        return "hi"
    words = _WORD.findall(text.lower())
    if not words:
        return "en"
    hits = sum(w in HINGLISH for w in words)
    # Two hits, or a fifth of a short message, is enough. "Payment done, thanks"
    # has none; "payment kar diya hai" has three.
    return "hinglish" if hits >= 2 or (hits and hits / len(words) >= 0.2) else "en"
