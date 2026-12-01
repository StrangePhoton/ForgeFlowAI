"""pgvector cosine search."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from forgeflow.domain.models import DocumentChunk
from forgeflow.retrieval.embeddings import HashedEmbeddingProvider, has_terms
from forgeflow.retrieval.search.hits import SCORE_DECIMALS, SearchHit


class PgVectorSearcher:
    """Equipment filter in SQL, then cosine ranking, then the limit.

    ``score`` is cosine similarity (``1 - cosine_distance``), matching
    ``InMemoryDocumentIndex``.
    """

    def __init__(
        self,
        session: AsyncSession,
        embedder: HashedEmbeddingProvider | None = None,
    ) -> None:
        self._session = session
        self._embedder = embedder or HashedEmbeddingProvider()

    async def search(
        self,
        query: str,
        *,
        equipment_id: str | None = None,
        limit: int = 5,
    ) -> list[SearchHit]:
        if not has_terms(query):
            return []
        vector = self._embedder.embed_query(query)
        distance = DocumentChunk.embedding.cosine_distance(vector).label("distance")
        stmt = select(DocumentChunk, distance)
        if equipment_id:
            stmt = stmt.where(
                DocumentChunk.chunk_metadata.contains({"equipment_codes": [equipment_id]})
            )
        stmt = stmt.order_by(distance, DocumentChunk.source_path, DocumentChunk.chunk_index).limit(
            max(1, limit)
        )
        rows = (await self._session.execute(stmt)).all()
        hits: list[SearchHit] = []
        for row, row_distance in rows:
            metadata = dict(row.chunk_metadata or {})
            hits.append(
                SearchHit(
                    document_id=str(row.document_id),
                    title=str(metadata.get("title") or row.source_path),
                    source_path=row.source_path,
                    content=row.content,
                    score=round(1.0 - float(row_distance), SCORE_DECIMALS),
                    equipment_codes=[str(code) for code in metadata.get("equipment_codes", [])],
                    chunk_index=row.chunk_index,
                )
            )
        return hits


class SessionFactorySearcher:
    """Open a short-lived session for each live investigation search."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        embedder: HashedEmbeddingProvider | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._embedder = embedder or HashedEmbeddingProvider()

    async def search(
        self,
        query: str,
        *,
        equipment_id: str | None = None,
        limit: int = 5,
    ) -> list[SearchHit]:
        async with self._session_factory() as session:
            return await PgVectorSearcher(session, self._embedder).search(
                query, equipment_id=equipment_id, limit=limit
            )
