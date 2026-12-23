import re
import logging
import asyncio
from typing import List, Optional

import httpx
import numpy as np

from app.config import CROSSREF_EMAIL, USE_SEMANTIC
from app.cache import CROSSREF_SEMAPHORE, reference_cache
from app.schemas.models import Citation
from app.utils.helpers import (
    extract_first_doi,
    get_cache_key,
    sleep_with_backoff,
    extract_title_from_ref,
    title_similarity,
    title_tokens,
    title_token_overlap,
    first_year,
)
from app.services.embeddings import get_specter_model

logger = logging.getLogger(__name__)

# Minimum lexical title agreement required before a reference may be called
# "verified". See the comment at the status ladder in _verify_one() for the
# calibration behind these two numbers.
LEXICAL_TITLE_GATE = 0.70
MIN_SHARED_TITLE_TOKENS = 2


async def crossref_query(
    http: httpx.AsyncClient,
    query: str,
    use_title: bool = False,
    rows: int = 1,
) -> Optional[dict]:
    url = "https://api.crossref.org/works"
    params = {
        "query.bibliographic" if not use_title else "query.title": query,
        "rows": rows,
        "mailto": CROSSREF_EMAIL,
    }
    for attempt in range(3):
        try:
            response = await http.get(url, params=params)
            if response.status_code == 200:
                return response.json()
            elif response.status_code in (429, 500, 502, 503, 504):
                await sleep_with_backoff(attempt)
                continue
            else:
                logger.warning(f"Crossref returned {response.status_code}")
                break
        except httpx.TimeoutException:
            logger.warning(f"Crossref timeout on attempt {attempt + 1}")
            if attempt < 2:
                await sleep_with_backoff(attempt)
            else:
                break
    return None


def _title_sims(guessed_title: str, cand_titles: List[str]) -> List[float]:
    # SPECTER encode is CPU-bound and synchronous — callers on the async path
    # must invoke this via asyncio.to_thread so it can't stall the event loop.
    # Concurrency is naturally bounded by CROSSREF_SEMAPHORE at the call sites.
    if USE_SEMANTIC:
        model = get_specter_model()
        vecs = model.encode([guessed_title] + cand_titles, normalize_embeddings=True)
        return [float(np.dot(vecs[0], vecs[i + 1])) for i in range(len(cand_titles))]
    return [title_similarity(guessed_title, ct) for ct in cand_titles]


async def _verify_one(http: httpx.AsyncClient, reference: str) -> Citation:
    cache_key = get_cache_key(reference)
    if cache_key in reference_cache:
        return reference_cache[cache_key]

    async with CROSSREF_SEMAPHORE:
        clean_ref = re.sub(r"^\[?\d+\]?[\.\)]\s*", "", reference)[:200]

        year_match = re.search(r"\b(19|20)\d{2}\b", reference)
        author_matches = re.findall(
            r"([A-Z][a-z]+)(?:\s*,|\s+and\s+|\s+&\s+)", reference
        )[:5]

        doi_in_ref = extract_first_doi(reference)
        item = None
        base = 0.0
        title_sim_val = 0.0
        doi_ok = False
        # Set by whichever branch below finds a candidate; needed again at the
        # status ladder for the lexical gate, so it is bound up front.
        guessed_title = ""

        if doi_in_ref:
            work_url = f"https://api.crossref.org/works/{doi_in_ref}"
            for attempt in range(2):
                try:
                    resp = await http.get(work_url, params={"mailto": CROSSREF_EMAIL})
                    if resp.status_code == 200:
                        msg = resp.json().get("message", {})
                        if msg:
                            item = msg
                            # A resolvable DOI alone must not verify the reference:
                            # works/{doi} responses carry no relevance score, and a
                            # typo'd DOI can resolve to an unrelated article. Title
                            # agreement has to carry the rest of the confidence.
                            base = 30.0
                            item_title = msg.get("title", [""])[0] if msg.get("title") else ""
                            guessed_title = extract_title_from_ref(clean_ref)
                            if item_title and guessed_title:
                                title_sim_val = (
                                    await asyncio.to_thread(_title_sims, guessed_title, [item_title])
                                )[0]
                            doi_ok = True
                        break
                    elif resp.status_code in (429, 500, 502, 503, 504):
                        await sleep_with_backoff(attempt)
                        continue
                    else:
                        break
                except httpx.TimeoutException:
                    await sleep_with_backoff(attempt)

        if item is None:
            data = await crossref_query(http, clean_ref, rows=3)
            if data and data.get("message", {}).get("items"):
                guessed_title = extract_title_from_ref(clean_ref)
                candidates = data["message"]["items"]
                cand_titles = [c.get("title", [""])[0] if c.get("title") else "" for c in candidates]
                sims = await asyncio.to_thread(_title_sims, guessed_title, cand_titles)

                best = None
                best_total = -1.0
                best_base = 0.0
                best_sim = 0.0
                for cand, sim in zip(candidates, sims):
                    cand_base = float(cand.get("score", 0.0))
                    total = cand_base + 40.0 * sim
                    if total > best_total:
                        best_total = total
                        best = cand
                        best_base = cand_base
                        best_sim = sim
                if best is not None:
                    item = best
                    base = best_base
                    title_sim_val = best_sim

        if item is not None:
            boost = 0
            year_ok = False
            authors_ok = False
            if year_match:
                item_year = first_year(item)
                if item_year and item_year == year_match.group(0):
                    boost += 10
                    year_ok = True
            if author_matches and item.get("author"):
                crossref_authors = {a.get("family", "").lower() for a in item["author"] if a.get("family")}
                ref_authors = {a.lower() for a in author_matches}
                if crossref_authors & ref_authors:
                    boost += 10
                    authors_ok = True
            if doi_in_ref and item.get("DOI") and doi_in_ref.lower() == item["DOI"].lower():
                boost += 30
                doi_ok = True

            confidence = max(0.0, min(100.0, base + 40.0 * title_sim_val + boost))

            # --- Lexical title gate -------------------------------------------------
            # "verified" additionally requires that the reference's title and the
            # matched work's title share content words. This is a *necessary*
            # condition on top of the confidence threshold, not another term added
            # into it, so a high similarity score can no longer carry the label on
            # its own.
            #
            # Why it is needed: on the DOI path a resolving DOI already contributes
            # base 30 plus the 30-point DOI-echo boost = 60 points before any title
            # is compared, so clearing 75 needs only 40 * title_sim >= 15, i.e.
            # title_sim >= 0.375. With USE_SEMANTIC_MATCHING=1 (the shipped default)
            # title_sim is SPECTER cosine, whose floor for completely unrelated
            # scientific titles is around 0.5 — above that bar. So every reference
            # with a resolvable DOI verified, whether or not the DOI pointed at the
            # right paper. The gate has to be lexical precisely so that it cannot
            # share that failure mode.
            #
            # Threshold calibration (containment ratio, see title_token_overlap):
            #   true match, clean text .................... 1.00  (9/9 labelled pairs)
            #   true match, one word split by pypdf ....... 0.75  (4+ content words)
            #   same field, different paper ............... 0.33 - 0.60
            #   unrelated article (typo'd DOI resolving
            #     to something else; fabricated reference)  0.00  (4/4 labelled pairs)
            # 0.70 sits above every measured near-miss and at/below the floor for a
            # true match that lost one word to PDF text extraction. The failure the
            # gate actually closes measures 0.00, so the exact cut is not delicate;
            # 0.70 buys margin against same-topic near-misses as well.
            #
            # Accepted cost: a correct match whose title is badly mangled by pypdf,
            # or whose title is only two or three content words long, is downgraded
            # from "verified" to "suspicious" rather than certified. For an
            # integrity tool that is the safe direction — "suspicious" means "a
            # human should look at this", and a false "verified" is the failure that
            # costs the tool its credibility.
            #
            # MIN_SHARED_TITLE_TOKENS guards the degenerate case the ratio alone
            # cannot: if the title extractor yields a single content word and that
            # word appears in the candidate, containment is trivially 1.00.
            item_title = item.get("title", [""])[0] if item.get("title") else ""
            lexical_overlap = title_token_overlap(guessed_title, item_title)
            shared_tokens = len(title_tokens(guessed_title) & title_tokens(item_title))
            lexical_ok = (
                lexical_overlap >= LEXICAL_TITLE_GATE
                and shared_tokens >= MIN_SHARED_TITLE_TOKENS
            )

            if confidence >= 75.0 and lexical_ok:
                status = "verified"
            elif confidence >= 45.0:
                status = "suspicious"
            else:
                status = "not_found"
            explanation = (
                f"base:{base:.0f} title_sim:{title_sim_val:.2f} lex:{lexical_overlap:.2f} "
                f"year:{'✓' if year_ok else '—'} authors:{'✓' if authors_ok else '—'} doi:{'✓' if doi_ok else '—'}"
            )
            result = Citation(
                raw_text=reference[:200],
                normalized=(item.get("title", ["Unknown"])[0][:200] if item.get("title") else clean_ref[:200]),
                status=status,
                confidence=confidence / 100.0,
                doi=item.get("DOI"),
                title=item.get("title", [""])[0] if item.get("title") else None,
                authors=[a.get("family", "") for a in item.get("author", [])[:5]] if item.get("author") else None,
                explanation=explanation,
            )
        else:
            result = Citation(
                raw_text=reference[:200],
                normalized=clean_ref[:200],
                status="not_found",
                confidence=0.0,
                doi=None,
                title=None,
                authors=None,
                explanation="base:0 title_sim:0.00 year:— authors:— doi:—",
            )

        reference_cache[cache_key] = result
        return result


async def verify_references(http: httpx.AsyncClient, text: str) -> List[Citation]:
    from app.utils.helpers import parse_reference_list
    from app.services.pdf import extract_references_section

    ref_section = extract_references_section(text)
    if not ref_section:
        return []

    ref_list = parse_reference_list(ref_section)
    if not ref_list:
        return []

    results = await asyncio.gather(
        *[_verify_one(http, ref) for ref in ref_list[:20]],
        return_exceptions=True,
    )

    valid: List[Citation] = []
    for r in results:
        if isinstance(r, Citation):
            valid.append(r)
        elif isinstance(r, Exception):
            logger.exception("verify_references worker failed", exc_info=r)
    return valid
