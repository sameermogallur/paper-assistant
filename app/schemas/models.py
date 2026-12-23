from pydantic import BaseModel, Field
from typing import List, Dict, Optional


class TextBody(BaseModel):
    text: str = Field(..., min_length=1, max_length=5000000)


class PDFResponse(BaseModel):
    text: str
    pages: int
    sections: Dict[str, int]
    word_count: int
    extraction_method: str


class Citation(BaseModel):
    raw_text: str
    normalized: str
    status: str
    confidence: float = Field(ge=0, le=1)
    doi: Optional[str] = None
    title: Optional[str] = None
    authors: Optional[List[str]] = None
    explanation: str


class InTextCitations(BaseModel):
    numeric: List[str]
    author_year: List[str]
    total_count: int
    explanation: str


class StatisticsResult(BaseModel):
    p_values: List[str]
    sample_sizes: List[str]
    effect_sizes: List[str]
    cis: List[str]
    red_flags: List[str]
    summary: str


class TruthinessResult(BaseModel):
    # score is None and grade is "needs_ocr" when there was too little text to
    # score at all (see integrity.calculate_truthiness). None means "not
    # scored"; 0 would mean "scored, and scored badly".
    score: Optional[int] = Field(default=None, ge=0, le=100)
    reasons: List[str]
    grade: Optional[str] = None
    disclaimer: str = "This is a heuristic analysis, not peer review"


class IntegrityReport(BaseModel):
    pages: int
    word_count: int
    sections_detected: List[str]
    extraction_method: str

    references_found: int
    references_verified: int
    references_suspicious: int
    references_not_found: int
    citations: List[Citation]

    statistics: StatisticsResult

    # None / "needs_ocr" when text extraction produced too little text to score.
    integrity_score: Optional[int] = Field(default=None, ge=0, le=100)
    integrity_grade: Optional[str] = None
    integrity_signals: List[str]

    intext_total: int
    intext_numeric: int
    intext_author_year: int

    analyzed_at: str
    disclaimer: str = "This is an automated heuristic analysis, not peer review."


class ProjectCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    description: Optional[str] = None


class ProjectUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    description: Optional[str] = None


class ProjectSummary(BaseModel):
    id: int
    name: str
    description: Optional[str]
    paper_count: int
    created_at: str


class ProjectDetail(BaseModel):
    id: int
    name: str
    description: Optional[str]
    paper_ids: List[int]
    created_at: str


class AddPaperRequest(BaseModel):
    paper_id: int


class PaperIngestResponse(BaseModel):
    paper_id: int
    sha256: str
    was_duplicate: bool
    report: Optional[IntegrityReport]


class PaperListItem(BaseModel):
    id: int
    title: Optional[str]
    authors: List[str] = []
    year: Optional[int]
    doi: Optional[str]
    word_count: Optional[int]
    extraction_method: Optional[str]
    created_at: str
    integrity_score: Optional[int]
    integrity_grade: Optional[str]
    has_embedding: bool


class PaperListResponse(BaseModel):
    items: List[PaperListItem]
    total: int
    limit: int
    offset: int


class PaperDetailResponse(PaperListItem):
    sha256: str
    report: Optional[IntegrityReport]


class SimilarPaperItem(BaseModel):
    paper_id: int
    title: Optional[str]
    year: Optional[int]
    score: float


class SimilarPapersResponse(BaseModel):
    paper_id: int
    results: List[SimilarPaperItem]
    reason: Optional[str] = None


class RelatedPaperItem(BaseModel):
    openalex_id: str
    title: str
    authors: List[str] = []
    year: Optional[int]
    doi: Optional[str]
    cited_by_count: Optional[int]
    url: Optional[str]


class RelatedPapersResponse(BaseModel):
    paper_id: int
    results: List[RelatedPaperItem]
    reason: Optional[str] = None


class HealthResponse(BaseModel):
    status: str
    timestamp: str


class VersionResponse(BaseModel):
    app_version: str
    python_version: str
    dependencies: Dict[str, str]
