"""Search hit returned to MCP tools and the investigation graph."""

from typing import Protocol

from pydantic import BaseModel, Field

SCORE_DECIMALS = 6


class SearchHit(BaseModel):
    document_id: str
    title: str
    source_path: str
    content: str
    score: float
    """Cosine similarity between the query and chunk embeddings, in [-1, 1]."""
    equipment_codes: list[str] = Field(default_factory=list)
    chunk_index: int = 0


def in_equipment_scope(equipment_codes: list[str], equipment_id: str | None) -> bool:
    """Scoped searches only see chunks tagged with that exact equipment code.

    Chunks with no equipment codes (generic documentation) are only visible to unscoped
    searches, so a scoped search never falls back to another asset's manual.
    """
    if not equipment_id:
        return True
    return equipment_id in equipment_codes


class DocumentSearcher(Protocol):
    async def search(
        self,
        query: str,
        *,
        equipment_id: str | None = None,
        limit: int = 5,
    ) -> list[SearchHit]: ...
