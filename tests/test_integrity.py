"""
Tests for the heuristic integrity score (app/services/integrity.py).
"""
import pytest

from app.services.integrity import (
    MIN_SCORABLE_CHARS,
    NEEDS_OCR_GRADE,
    calculate_truthiness,
)

# Has COI and ethics statements but no limitations section, so the baseline
# lands below the 100 cap and a bonus shows up in the score.
BASE_TEXT = (
    "Conflict of interest: none declared. "
    "Ethics approval was granted by the institutional review board. "
)
DATA_STATEMENT = "All data are available at https://osf.io/abcde/. "


@pytest.mark.asyncio
async def test_open_data_statement_earns_bonus():
    """The data/code availability flag from statistics.py must earn the +10 bonus."""
    without = await calculate_truthiness(BASE_TEXT)
    with_data = await calculate_truthiness(BASE_TEXT + DATA_STATEMENT)

    assert with_data.score == without.score + 10
    assert "✅ Open data/code available" in with_data.reasons
    assert "✅ Open data/code available" not in without.reasons


# ---------------------------------------------------------------------------
# Unreadable documents must not be scored at all
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_empty_text_is_not_scored():
    """A scanned PDF yields no text, and the old code scored that 65/C — a
    confident middling grade on a document the tool never read. An integrity
    tool reporting a grade it cannot support is its worst failure mode, so the
    score must be absent, not low."""
    result = await calculate_truthiness("")

    assert result.score is None
    assert result.grade == "needs_ocr"
    # 0 would read as "scored, and scored badly". It must be absent instead.
    assert result.score != 0
    assert any("OCR" in r for r in result.reasons)


@pytest.mark.asyncio
async def test_short_text_is_not_scored():
    """Just under the cutoff: still nothing worth scoring."""
    result = await calculate_truthiness("A" * (MIN_SCORABLE_CHARS - 1))

    assert result.score is None
    assert result.grade == NEEDS_OCR_GRADE


@pytest.mark.asyncio
async def test_text_at_the_cutoff_is_scored_normally():
    """The boundary is inclusive: exactly MIN_SCORABLE_CHARS characters scores."""
    result = await calculate_truthiness("A" * MIN_SCORABLE_CHARS)

    assert result.score is not None
    assert result.grade in ("A", "B", "C", "D", "F")
