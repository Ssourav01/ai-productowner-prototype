"""Small deterministic text helpers used for evidence checks and overlap scores."""
import re
import unicodedata

_STOPWORDS = {
    "a", "an", "the", "and", "or", "of", "to", "in", "on", "for", "by", "with", "as", "at", "is", "are",
    "be", "been", "was", "were", "it", "its", "this", "that", "these", "those", "from", "into", "than",
    "then", "so", "i", "want", "system", "must", "may", "can", "should", "shall", "will", "which", "who",
    "not", "no", "only", "after", "before", "until", "when", "if", "any", "all", "each", "their", "they",
    "have", "has", "had", "such", "also", "using", "use", "used", "per", "via", "your", "our", "other",
    "story", "user", "claim", "claims",
}


def normalize_text(value) -> str:
    """Lower-case, unify quotes/dashes and collapse whitespace."""
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = (text.replace("\u2019", "'").replace("\u2018", "'").replace("\u201c", '"')
            .replace("\u201d", '"').replace("\u2013", "-").replace("\u2014", "-"))
    return " ".join(text.lower().split())


def _stem(word: str) -> str:
    for suffix, replacement in (("ies", "y"), ("ing", ""), ("ed", ""), ("es", ""), ("s", "")):
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[: len(word) - len(suffix)] + replacement
    return word


def tokenize(value) -> set:
    """Content-word stems of a text (stop-words removed)."""
    words = re.findall(r"[a-z0-9\u20ac]+", normalize_text(value))
    return {_stem(w) for w in words if w not in _STOPWORDS and len(w) > 2}


def containment(source, target) -> float:
    """Fraction of the source's content words that also occur in target."""
    a, b = tokenize(source), tokenize(target)
    return len(a & b) / len(a) if a else 0.0


def jaccard(left, right) -> float:
    a, b = tokenize(left), tokenize(right)
    return len(a & b) / len(a | b) if (a | b) else 0.0


def quote_in_text(quote, text) -> bool:
    """True when the quote occurs in the text (whitespace/quote-style insensitive)."""
    q = normalize_text(quote).strip(" .\"'")
    return len(q) >= 8 and q in normalize_text(text)


def split_sentences(text: str) -> list:
    parts = re.split(r"(?<=[.!?])\s+|\n+", str(text or ""))
    return [p.strip() for p in parts if p and p.strip()]


def best_sentences(text: str, reference: str, limit: int = 2) -> list:
    """Sentences of `text` that overlap most with `reference` (verbatim sentences)."""
    ranked = sorted(((containment(reference, s), i, s) for i, s in enumerate(split_sentences(text))),
                    key=lambda item: (-item[0], item[1]))
    return [s for score, _, s in ranked[:limit] if score > 0]
