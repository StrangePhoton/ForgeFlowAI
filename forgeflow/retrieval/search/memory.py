"""In-memory cosine search over hashed embeddings."""

from forgeflow.retrieval.embeddings import HashedEmbeddingProvider, cosine_similarity, has_terms
from forgeflow.retrieval.search.hits import SCORE_DECIMALS, SearchHit, in_equipment_scope


class IndexedChunk:
    def __init__(self, hit: SearchHit, embedding: list[float]) -> None:
        self.hit = hit
        self.embedding = embedding


class InMemoryDocumentIndex:
    """Same filter, score, and ordering contract as ``PgVectorSearcher``."""

    def __init__(
        self,
        chunks: list[IndexedChunk],
        embedder: HashedEmbeddingProvider | None = None,
    ) -> None:
        self._chunks = chunks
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
        candidates = [
            item
            for item in self._chunks
            if in_equipment_scope(item.hit.equipment_codes, equipment_id)
        ]
        if not candidates:
            return []
        query_vec = self._embedder.embed_query(query)
        ranked = sorted(
            ((cosine_similarity(query_vec, item.embedding), item.hit) for item in candidates),
            key=lambda pair: (-pair[0], pair[1].source_path, pair[1].chunk_index),
        )
        return [
            hit.model_copy(update={"score": round(similarity, SCORE_DECIMALS)})
            for similarity, hit in ranked[: max(1, limit)]
        ]
