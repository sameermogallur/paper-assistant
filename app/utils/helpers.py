import asyncio
import difflib
import hashlib
import logging
import random
import re
from typing import List, Optional

logger = logging.getLogger(__name__)


async def sleep_with_backoff(attempt: int, max_delay: float = 5.0) -> None:
    delay = min(1.0 * (2 ** attempt) + random.random() * 0.5, max_delay)
    await asyncio.sleep(delay)


def get_cache_key(text: str) -> str:
    return hashlib.md5(text.encode()).hexdigest()


# Crossref-recommended DOI shape. Kept shared so reference verification and
# ingest metadata extraction can't drift apart. Deliberately excludes <, >, #
# (legal in rare SICI-era DOIs): including them would slurp HTML/XML fragments
# from PDF-extracted text, a worse failure than truncating legacy DOIs.
DOI_PATTERN = re.compile(r"10\.\d{4,9}/[-._;()/:A-Za-z0-9]+")


def extract_first_doi(text: str) -> Optional[str]:
    match = DOI_PATTERN.search(text)
    if not match:
        return None
    # The character class admits sentence-ending punctuation; strip it.
    return match.group(0).rstrip(".,;:")


def get_year_from_item(item: dict) -> Optional[str]:
    for field in ["issued", "published-online", "published-print"]:
        if item.get(field) and item[field].get("date-parts"):
            year = item[field]["date-parts"][0][0]
            if year:
                return str(year)
    return None


def first_year(item: dict) -> Optional[str]:
    for field in ["published-print", "published-online", "issued"]:
        if item.get(field) and item[field].get("date-parts"):
            year = item[field]["date-parts"][0][0]
            if year:
                return str(year)
    return None


def title_similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    a_norm = re.sub(r"\s+", " ", a).strip().lower()
    b_norm = re.sub(r"\s+", " ", b).strip().lower()
    return difflib.SequenceMatcher(None, a_norm, b_norm).ratio()


# Words that carry no identifying information in a paper title. Kept deliberately
# short: a long stoplist starts deciding which *content* words matter, which is
# exactly the judgement this function is supposed to avoid making.
TITLE_STOPWORDS = frozenset(
    {
        "a", "an", "the", "and", "or", "of", "for", "in", "on", "to", "with",
        "by", "from", "at", "as", "is", "are", "be", "using", "via", "into",
        "between", "their", "its", "this", "that", "these", "those",
    }
)

_TITLE_TOKEN_RE = re.compile(r"[a-z0-9]+")


def title_tokens(title: str) -> set:
    """Content words of a title, lowercased, punctuation and stopwords removed.

    Single *letters* are dropped — they are author initials or fragments left
    behind by hyphen splitting, never identifying content. Single *digits* are
    kept, because they are often the only thing distinguishing two subjects
    ("SARS-CoV-2" from "SARS-CoV-1", "type 2 diabetes" from "type 1").
    """
    if not title:
        return set()
    return {
        t
        for t in _TITLE_TOKEN_RE.findall(title.lower())
        if (len(t) > 1 or t.isdigit()) and t not in TITLE_STOPWORDS
    }


def title_token_overlap(a: str, b: str) -> float:
    """Lexical agreement between two titles, as a containment ratio in [0, 1].

    Returns |A ∩ B| / min(|A|, |B|) over content-word sets — the *overlap
    coefficient*, not Jaccard. Containment is the right statistic here because
    the two sides are not comparable in length by construction:
    `extract_title_from_ref()` is a heuristic that routinely captures more than
    the title (a trailing journal name) or less (it truncates at the first
    ". Capital"), and Crossref itself truncates titles at the colon for some
    publishers. Jaccard would penalise all of that as disagreement, when it is
    an artefact of how the two strings were obtained rather than evidence that
    they describe different papers. Containment asks the question that actually
    matters: are the shorter title's content words present in the longer one?

    Purely lexical by design — no embedding model, no network, deterministic.
    It exists to be an independent check on SPECTER, so it must not share
    SPECTER's failure modes.
    """
    tokens_a = title_tokens(a)
    tokens_b = title_tokens(b)
    if not tokens_a or not tokens_b:
        return 0.0
    return len(tokens_a & tokens_b) / min(len(tokens_a), len(tokens_b))


def extract_title_from_ref(ref: str) -> str:
    """Extract likely title from a citation string.

    Handles APA-style (Author. (YEAR). Title. Journal.) and Vancouver-style
    (Author. Title. Journal. YEAR;). The previous regex captured author list
    (everything before the first period) instead of the title.
    """
    if not ref:
        return ref

    # APA-style: "(YEAR[anything]). Title. Journal..."
    m = re.search(r"\(\d{4}[^)]*\)\.\s*(.+)", ref)
    if m:
        candidate = m.group(1).strip()
        title_end = re.search(r"\.\s+[A-Z]", candidate)
        if title_end:
            candidate = candidate[: title_end.start()]
        if len(candidate.split()) >= 2:
            return candidate

    # Vancouver fallback: first segment after authors that looks like a title
    parts = re.split(r"\.\s+", ref)
    for part in parts[1:]:
        part = part.strip()
        if part and part[0].isalpha() and len(part.split()) >= 3:
            return part

    m = re.match(r"^[^.]+", ref)
    return m.group(0).strip() if m else ref


def parse_reference_list(ref_text: str) -> List[str]:
    if not ref_text:
        return []

    references = []

    numbered = re.split(r"\n\s*\[?\d+\]?[\.\)]\s+", ref_text)
    if len(numbered) > 5:
        references = [r.strip() for r in numbered if 20 < len(r.strip()) < 500]
    else:
        lines = ref_text.split("\n")
        current_parts: list = []
        current_len = 0
        for line in lines:
            line = line.strip()
            if re.match(r"^[A-Z]", line) and current_parts and current_len > 20:
                references.append(" ".join(current_parts))
                current_parts = [line]
                current_len = len(line)
            elif line:
                current_parts.append(line)
                current_len += len(line) + 1
        if current_parts and current_len > 20:
            references.append(" ".join(current_parts))

    return references[:50]
