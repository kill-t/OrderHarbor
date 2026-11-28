import asyncio
import hashlib
import json
import logging
import math
import os
from pathlib import Path

import asyncpg
import httpx

from ..context import compact_json
from ..evaluation import BudgetExceeded, completion_usage, provider_attempt
from ..provider import gateway_url
from .bm25 import BM25, fuse_ranks, rule_units

logger = logging.getLogger(__name__)
VECTOR_SIZE = 1536
MAX_EMBEDDING_BYTES = 4 * 1024 * 1024
FIELDS = 'document_id AS "documentId", title, category, content'


class EmbeddingGateway:
    def __init__(self, base_url, model, key):
        base = gateway_url(base_url, "EMBEDDING_BASE_URL")
        self.endpoint = base if base.endswith("/embeddings") else base + "/embeddings"
        self.model = model
        self.client = httpx.AsyncClient(headers={"Authorization": f"Bearer {key}"} if key else {},
                                        timeout=20, follow_redirects=False)

    async def embed(self, value):
        body = {"model": self.model, "input": value}
        with provider_attempt("embedding", self.model, request_bytes=len(compact_json(body).encode())) as record:
            return await self._embed(body, record)

    async def _embed(self, body, record):
        async with asyncio.timeout(20):
            async with self.client.stream("POST", self.endpoint, json=body) as reply:
                record["httpStatus"] = reply.status_code
                reply.raise_for_status()
                body = bytearray()
                async for chunk in reply.aiter_bytes():
                    if len(body) + len(chunk) > MAX_EMBEDDING_BYTES:
                        raise ValueError("embedding response exceeds size limit")
                    body.extend(chunk)
        result = json.loads(body)
        record["usage"] = completion_usage(result)
        vector = result["data"][0]["embedding"]
        if (not isinstance(vector, list) or len(vector) != VECTOR_SIZE
                or any(type(item) not in (int, float) or not math.isfinite(item)
                       or abs(item) > 3.402823466e38 for item in vector)
                or not any(vector)):
            raise ValueError("embedding must contain 1536 finite values and have nonzero norm")
        return compact_json(vector)


class VectorKnowledge:
    mode = "pgvector_rrf"

    def __init__(self, pool, embedder, fallback):
        self.pool = pool
        self.embedder = embedder
        self.fallback = fallback

    @classmethod
    async def from_env(cls, fallback, schema: Path):
        dsn = os.getenv("PGVECTOR_DSN", "").strip()
        if not dsn:
            return None
        base, model = (os.getenv(name, "").strip() for name in ("EMBEDDING_BASE_URL", "EMBEDDING_MODEL"))
        if not base or not model:
            raise ValueError("EMBEDDING_BASE_URL and EMBEDDING_MODEL are required with PGVECTOR_DSN")
        embedder = EmbeddingGateway(base, model, os.getenv("EMBEDDING_API_KEY", ""))
        pool = None
        try:
            pool = await asyncpg.create_pool(dsn, min_size=1, max_size=6, timeout=5, command_timeout=10)
            index = cls(pool, embedder, fallback)
            async with pool.acquire() as conn, conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock(hashtext('orderpilot_knowledge_schema'))")
                await conn.execute(schema.read_text(encoding="utf-8"))
            for document in fallback.documents:
                await index.upsert_document(document)
            return index
        except BaseException:
            try:
                if pool is not None:
                    await pool.close()
            finally:
                await embedder.client.aclose()
            raise

    async def close(self):
        try:
            await self.pool.close()
        finally:
            await self.embedder.client.aclose()

    async def upsert_document(self, document):
        identifier, title, category, content = (document[key] for key in ("ID", "Title", "Category", "Content"))
        chunks = (rule_units(content) if "适用条件：" in content
                  else [content[start:start + 360] for start in range(0, len(content), 360)])
        if not chunks:
            raise ValueError("knowledge document is empty")
        digest = hashlib.sha256(compact_json([self.embedder.endpoint, self.embedder.model, document]).encode()).hexdigest()
        scope = "left(document_id, length($1::text) + 1) = $1 || '#'"
        existing = await self.pool.fetch(f"SELECT metadata->>'fingerprint' AS digest FROM knowledge_chunks WHERE {scope}",
                                         identifier)
        if len(existing) == len(chunks) and all(row["digest"] == digest for row in existing):
            return
        entries = [(f"{identifier}#{i}", title, category, chunk, await self.embedder.embed(f"{title} {chunk}"),
                    compact_json({"fingerprint": digest})) for i, chunk in enumerate(chunks, start=1)]
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", identifier)
            await conn.execute(f"DELETE FROM knowledge_chunks WHERE {scope}", identifier)
            await conn.executemany(
                "INSERT INTO knowledge_chunks(document_id,title,category,content,embedding,metadata) "
                "VALUES($1,$2,$3,$4,$5::text::vector,$6::jsonb)", entries,
            )

    async def keyword(self, query, limit):
        rows = await self.pool.fetch(f"SELECT {FIELDS} FROM knowledge_chunks ORDER BY document_id LIMIT 10001")
        if len(rows) > 10000:
            raise ValueError("keyword corpus exceeds 10000 chunks")
        return BM25([dict(row) for row in rows]).search(query, limit)

    async def vector(self, query, limit):
        vector = await self.embedder.embed(query)
        rows = await self.pool.fetch(
            f"SELECT {FIELDS}, 1 - (embedding <=> $1::text::vector) AS score "
            "FROM knowledge_chunks ORDER BY embedding <=> $1::text::vector LIMIT $2", vector, limit,
        )
        return [dict(row) for row in rows if row["score"] is not None and math.isfinite(row["score"])]

    async def retrieve(self, query, limit=32):
        limit = min(100, limit if limit > 0 else 32)
        rankings = []
        for result in await asyncio.gather(self.keyword(query, limit * 3), self.vector(query, limit * 3),
                                           return_exceptions=True):
            if isinstance(result, (asyncio.CancelledError, BudgetExceeded)):
                raise result
            if isinstance(result, Exception):
                logger.warning("Knowledge retrieval branch failed: %s", type(result).__name__)
            else:
                rankings.append(result)
        return fuse_ranks(limit, *rankings) if rankings else self.fallback.search(query, limit)
