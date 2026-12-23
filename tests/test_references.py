"""
Tests for the DOI fast path in reference verification (_verify_one).

The DOI branch must not blindly trust a resolvable DOI: a typo'd DOI can
resolve to an unrelated article, and title agreement has to carry the
confidence. Crossref is mocked throughout.

Two groups of tests below, deliberately run in two different configurations:

* The original three patch ``USE_SEMANTIC`` **off**, so title similarity uses
  the deterministic difflib fallback.
* ``TestShippedSemanticConfig`` patches ``USE_SEMANTIC`` **on** — the shipped
  default (``USE_SEMANTIC_MATCHING=1``) — with a stand-in for the SPECTER
  encoder. Until this group existed, no test covered the configuration users
  actually get, and the "wrong but resolvable DOI" case passed only because
  SPECTER was switched off for it.

``USE_SEMANTIC`` is patched explicitly in both groups rather than read from the
environment, so each group tests the configuration it names no matter what
``USE_SEMANTIC_MATCHING`` is set to in the runner's environment.
"""
import math
from unittest.mock import AsyncMock, patch

import numpy as np
import pytest

from app.cache import reference_cache
from app.services.references import LEXICAL_TITLE_GATE, _verify_one
from app.utils.helpers import title_token_overlap, title_tokens


class _Resp:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


def _http_returning(payload, status_code=200):
    http = AsyncMock()
    http.get = AsyncMock(return_value=_Resp(status_code, payload))
    return http


@pytest.fixture(autouse=True)
def _clear_cache():
    reference_cache.clear()
    yield
    reference_cache.clear()


REFERENCE = "Smith, J. (2020). Deep Learning for Citation Analysis. https://doi.org/10.1234/abc."


@pytest.mark.asyncio
async def test_doi_lookup_strips_trailing_punctuation():
    http = _http_returning({"message": {}})
    with patch("app.services.references.USE_SEMANTIC", False):
        await _verify_one(http, REFERENCE)
    called_url = http.get.call_args_list[0].args[0]
    assert called_url == "https://api.crossref.org/works/10.1234/abc"


@pytest.mark.asyncio
async def test_doi_match_with_title_agreement_is_verified():
    payload = {"message": {
        "DOI": "10.1234/abc",
        "title": ["Deep Learning for Citation Analysis"],
        "author": [{"family": "Smith"}],
        "issued": {"date-parts": [[2020]]},
    }}
    with patch("app.services.references.USE_SEMANTIC", False):
        result = await _verify_one(_http_returning(payload), REFERENCE)
    assert result.status == "verified"
    assert result.doi == "10.1234/abc"


@pytest.mark.asyncio
async def test_wrong_but_resolvable_doi_is_not_verified():
    # DOI resolves, but to an unrelated article: no title/year/author agreement.
    payload = {"message": {
        "DOI": "10.1234/abc",
        "title": ["Migration Patterns of Pacific Sea Turtles"],
        "author": [{"family": "Jones"}],
        "issued": {"date-parts": [[1999]]},
    }}
    with patch("app.services.references.USE_SEMANTIC", False):
        result = await _verify_one(_http_returning(payload), REFERENCE)
    assert result.status != "verified"


# ---------------------------------------------------------------------------
# The lexical title gate, as a plain function
# ---------------------------------------------------------------------------

def test_title_tokens_drops_stopwords_punctuation_and_initials():
    assert title_tokens("Attention is all you need") == {"attention", "all", "you", "need"}
    # Digits identify a subject and must survive tokenisation.
    assert "2" in title_tokens("Structure of SARS-CoV-2")


def test_title_overlap_is_1_for_an_exact_match():
    title = "Deep Learning for Citation Analysis"
    assert title_token_overlap(title, title) == 1.0


def test_title_overlap_is_0_for_unrelated_titles():
    assert title_token_overlap(
        "Deep Learning for Citation Analysis",
        "Migration Patterns of Pacific Sea Turtles",
    ) == 0.0


def test_title_overlap_tolerates_a_truncated_or_padded_reference_title():
    """Containment, not Jaccard — length mismatch between the two sides is an
    artefact of extract_title_from_ref() and Crossref colon-truncation, not
    evidence of a different paper."""
    item = "Highly accurate protein structure prediction with AlphaFold"
    # Reference side truncated by the title extractor.
    assert title_token_overlap("Highly accurate protein structure prediction", item) == 1.0
    # Reference side padded with the journal name the extractor swept up.
    assert title_token_overlap(item + ". Nature, 596(7873), 583-589.", item) == 1.0


def test_title_overlap_is_empty_safe():
    assert title_token_overlap("", "anything at all") == 0.0
    assert title_token_overlap("anything at all", "") == 0.0


def test_same_field_different_paper_stays_below_the_gate():
    """The hardest negatives from the threshold calibration: same subject area,
    different paper. These must not reach LEXICAL_TITLE_GATE."""
    pairs = [
        ("Transformer models for protein structure prediction",
         "Protein structure prediction using deep learning"),
        ("Deep learning for citation network analysis",
         "Machine learning for citation recommendation"),
        ("RNA-seq differential expression analysis with edgeR",
         "Moderated estimation of fold change and dispersion for RNA-seq data with DESeq2"),
    ]
    for guessed, item in pairs:
        assert title_token_overlap(guessed, item) < LEXICAL_TITLE_GATE, (guessed, item)


# ---------------------------------------------------------------------------
# The shipped configuration: USE_SEMANTIC_MATCHING=1
# ---------------------------------------------------------------------------

class _FakeSpecter:
    """Stand-in for the SPECTER encoder with a fixed cosine between the query
    title (first element given to encode) and every candidate after it.

    The real ``allenai-specter`` model is a ~500 MB download that CI does not
    fetch, and a test depending on it would be testing the model rather than the
    threshold arithmetic this module is about. What matters here is what SPECTER
    *returns*, and that was measured: the 2026-10-26 health check found cosines
    of roughly 0.5–0.9 between completely unrelated scientific titles. Those
    values are what this fake replays.

    Returns 2-D unit vectors: [1, 0] for the query and [c, sqrt(1-c^2)] for each
    candidate, whose dot product with the query is exactly c.
    """

    def __init__(self, cosine: float):
        self.cosine = float(cosine)

    def encode(self, texts, normalize_embeddings=True, **kwargs):
        orthogonal = math.sqrt(max(0.0, 1.0 - self.cosine ** 2))
        rows = [np.array([1.0, 0.0])]
        rows += [np.array([self.cosine, orthogonal]) for _ in texts[1:]]
        return np.vstack(rows)


def _shipped_config(cosine: float):
    """USE_SEMANTIC on (the default) with SPECTER replaced by a fixed cosine."""
    return (
        patch("app.services.references.USE_SEMANTIC", True),
        patch("app.services.references.get_specter_model",
              return_value=_FakeSpecter(cosine)),
    )


MATCHING_WORK = {
    "DOI": "10.1234/abc",
    "title": ["Deep Learning for Citation Analysis"],
    "author": [{"family": "Smith"}],
    "issued": {"date-parts": [[2020]]},
}

UNRELATED_WORK = {
    "DOI": "10.1234/abc",
    "title": ["Migration Patterns of Pacific Sea Turtles"],
    "author": [{"family": "Jones"}],
    "issued": {"date-parts": [[1999]]},
}


class TestShippedSemanticConfig:
    """These are the tests that were missing: the DOI path under SPECTER."""

    @pytest.mark.asyncio
    async def test_wrong_but_resolvable_doi_is_not_verified(self):
        """The regression this patch exists for.

        Before the lexical gate this returned status "verified" at confidence
        0.79: a resolving DOI contributes 30 (base) + 30 (DOI echo) = 60 points
        before any title is compared, so clearing the 75-point bar needed only
        title_sim >= 0.375 — below SPECTER's floor for unrelated titles. The
        reference describes a citation-analysis paper; the DOI resolves to a
        paper about sea turtles.
        """
        semantic, model = _shipped_config(0.79)
        with semantic, model:
            result = await _verify_one(_http_returning({"message": UNRELATED_WORK}), REFERENCE)

        assert result.status != "verified", result.explanation
        # The DOI did resolve, so this is "look at this", not "does not exist".
        assert result.status == "suspicious"
        # The gate's own reading is reported, so the decision is traceable.
        assert "lex:0.00" in result.explanation

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cosine", [0.50, 0.65, 0.79, 0.85, 0.91, 0.95])
    async def test_no_specter_score_can_verify_an_unrelated_title(self, cosine):
        """Across the whole measured SPECTER range, including the 0.91 a live
        fabricated reference scored, an unrelated title must never verify."""
        reference_cache.clear()
        semantic, model = _shipped_config(cosine)
        with semantic, model:
            result = await _verify_one(_http_returning({"message": UNRELATED_WORK}), REFERENCE)
        assert result.status != "verified", f"cosine={cosine}: {result.explanation}"

    @pytest.mark.asyncio
    async def test_correct_doi_is_still_verified(self):
        """The gate must not cost a genuine match its label. Same SPECTER score
        as the unrelated case — only the title agreement differs."""
        semantic, model = _shipped_config(0.79)
        with semantic, model:
            result = await _verify_one(_http_returning({"message": MATCHING_WORK}), REFERENCE)

        assert result.status == "verified", result.explanation
        assert result.doi == "10.1234/abc"
        assert "lex:1.00" in result.explanation

    @pytest.mark.asyncio
    async def test_gate_is_necessary_not_additive(self):
        """Confidence is comfortably over 75 here (base 30 + DOI 30 + year 10 +
        authors 10 + 40*0.95), and the reference still must not verify. That is
        what makes the gate a necessary condition rather than another term added
        into the confidence sum."""
        unrelated_but_corroborated = {
            "DOI": "10.1234/abc",
            "title": ["Migration Patterns of Pacific Sea Turtles"],
            "author": [{"family": "Smith"}],          # author agrees
            "issued": {"date-parts": [[2020]]},       # year agrees
        }
        semantic, model = _shipped_config(0.95)
        with semantic, model:
            result = await _verify_one(
                _http_returning({"message": unrelated_but_corroborated}), REFERENCE
            )
        assert result.confidence >= 0.75, result.explanation
        assert result.status != "verified", result.explanation

    @pytest.mark.asyncio
    async def test_fabricated_reference_without_a_doi_is_not_verified(self):
        """The fuzzy-search path, which the same gate covers. A fabricated
        reference carries no DOI, so it falls through to query.bibliographic;
        Crossref returns its best guess with a high relevance score, and under
        SPECTER that used to verify at 0.75–0.76."""
        fabricated = "Mogallur, S. (2023). Quantum Entanglement in Ribosomal Assembly. Cell Reports."
        search_payload = {"message": {"items": [{
            "DOI": "10.9999/real-but-different",
            "title": ["Structural basis of ribosome recycling in bacteria"],
            "author": [{"family": "Petrov"}],
            "issued": {"date-parts": [[2023]]},
            "score": 60.0,
        }]}}
        semantic, model = _shipped_config(0.80)
        with semantic, model:
            result = await _verify_one(_http_returning(search_payload), fabricated)
        assert result.status != "verified", result.explanation
