from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from codebase_rag.services.mcp_service.models import (
    ProjectNotIndexedError,
    RerankerError,
    RerankerScoreEntry,
)
from codebase_rag.services.mcp_service.service import McpService
from codebase_rag.services.memory_qdrant.errors import NoActiveInstanceError
from codebase_rag.services.memory_qdrant.models import SearchResult


class _ConfigManager:
    def __init__(self, *, recall_limit: int = 20, timeout: float | None = None, min_score: float | None = None) -> None:
        reranker_kwargs = {"recall_limit": recall_limit}
        if timeout is not None:
            reranker_kwargs["timeout"] = timeout
        if min_score is not None:
            reranker_kwargs["min_score"] = min_score
        self.config = SimpleNamespace(
            mcp=SimpleNamespace(
                reranker=SimpleNamespace(**reranker_kwargs),
                knowledge_submission=SimpleNamespace(point_token_limit=8000),
            )
        )


class _Embedding:
    async def embed(self, texts, is_query: bool):
        return [
            SimpleNamespace(dense_vector=[0.1, 0.2])
            for _ in texts
        ]


class _Memory:
    def __init__(
        self,
        error: Exception | None = None,
        results: list[SearchResult] | None = None,
    ) -> None:
        self.error = error
        self.results = results
        self.active_info_calls = 0
        self.dense_search_calls = 0

    async def get_active_instance_info(self, project_id: str):
        self.active_info_calls += 1
        return None

    async def dense_search(self, project_id: str, query_dense, top_k: int):
        self.dense_search_calls += 1
        if self.error is not None:
            raise self.error
        if self.results is not None:
            return list(self.results)
        return [
            SearchResult(
                score=0.9,
                file_version_id="file-version-1",
                file_path="src/example.py",
                entity_type="file",
                entity_name="example.py",
                business_description="example knowledge",
            )
        ]


def _create_project_path(tmp: str, project_id: str = "project-1") -> str:
    meta_dir = Path(tmp) / ".git" / "codebase-rag"
    meta_dir.mkdir(parents=True)
    (meta_dir / "project_id").write_text(project_id, encoding="utf-8")
    return tmp


class McpSearchTest(unittest.IsolatedAsyncioTestCase):
    async def test_search_delegates_to_dense_search_without_active_precheck(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project_path = _create_project_path(tmp)
            memory = _Memory()
            service = McpService(
                config_manager=_ConfigManager(),
                embedding=_Embedding(),
                memory_qdrant=memory,
                agent=SimpleNamespace(),
            )

            results = await service.search(project_path, "find example", top_k=10)

            self.assertEqual(memory.active_info_calls, 0)
            self.assertEqual(memory.dense_search_calls, 1)
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0].file_path, os.path.normpath(os.path.join(project_path, "src/example.py")))

    async def test_search_wraps_lazy_rebuild_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project_path = _create_project_path(tmp)
            memory = _Memory(error=NoActiveInstanceError("no active instance"))
            service = McpService(
                config_manager=_ConfigManager(),
                embedding=_Embedding(),
                memory_qdrant=memory,
                agent=SimpleNamespace(),
            )

            with self.assertRaises(ProjectNotIndexedError) as ctx:
                await service.search(project_path, "find example", top_k=10)

            self.assertEqual(memory.active_info_calls, 0)
            self.assertEqual(memory.dense_search_calls, 1)
            self.assertIn("lazy rebuild failed", str(ctx.exception))

    async def test_multi_chunk_candidates_merge_and_filter_noise(self) -> None:
        raw_hits = [
            SearchResult(
                score=0.88,
                file_version_id="fv-big",
                file_path="src/big.py",
                entity_type="file",
                entity_name="big.py",
                business_description="chunk 1 body",
                point_id="p-big-1",
                chunk_index=1,
            ),
            SearchResult(
                score=0.82,
                file_version_id="fv-big",
                file_path="src/big.py",
                entity_type="file",
                entity_name="big.py",
                business_description="chunk 0 body",
                point_id="p-big-0",
                chunk_index=0,
            ),
            SearchResult(
                score=0.79,
                file_version_id="fv-other",
                file_path="src/other.py",
                entity_type="file",
                entity_name="other.py",
                business_description="other primary",
                chunk_index=0,
            ),
            SearchResult(
                score=0.77,
                file_version_id="fv-other",
                file_path="src/other.py",
                entity_type="file",
                entity_name="other.py",
                business_description="other weak filler",
                chunk_index=1,
            ),
            SearchResult(
                score=0.75,
                file_version_id="fv-noise",
                file_path="src/noise.py",
                entity_type="file",
                entity_name="noise.py",
                business_description="irrelevant file",
                point_id="p-noise",
            ),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            project_path = _create_project_path(tmp)
            service = McpService(
                config_manager=_ConfigManager(min_score=0.3),
                embedding=_Embedding(),
                memory_qdrant=_Memory(results=raw_hits),
                agent=SimpleNamespace(),
            )
            rerank_mock = AsyncMock(
                return_value=[
                    RerankerScoreEntry(id="p-big-1", score=0.90),
                    RerankerScoreEntry(id="p-big-0", score=0.80),
                    RerankerScoreEntry(id="fv-other#chunk:0", score=0.84),
                    RerankerScoreEntry(id="fv-other#chunk:1", score=0.31),
                    RerankerScoreEntry(id="p-noise", score=0.15),
                ]
            )
            with patch.object(service, "_run_reranker", rerank_mock):
                results = await service.search(project_path, "find big & other", top_k=2)

            passed_candidates = rerank_mock.call_args.args[1]
            self.assertEqual(len({c.id for c in passed_candidates}), 5)
            self.assertEqual([c.id for c in passed_candidates[2:4]], ["fv-other#chunk:0", "fv-other#chunk:1"])
            self.assertEqual(rerank_mock.call_args.args[2], 5)

            self.assertEqual(len(results), 2)
            self.assertEqual(results[0].file_path, os.path.normpath(os.path.join(project_path, "src/big.py")))
            self.assertEqual(results[0].business_description, "chunk 0 body\n\n---\n\nchunk 1 body")
            self.assertFalse(results[0].degraded)

            self.assertEqual(results[1].file_path, os.path.normpath(os.path.join(project_path, "src/other.py")))
            self.assertEqual(results[1].business_description, "other primary")
            self.assertFalse(results[1].degraded)

    async def test_min_score_supports_explicit_zero(self) -> None:
        raw_hits = [
            SearchResult(0.9, "fv-1", "src/a.py", "file", "a.py", "a", point_id="p1"),
            SearchResult(0.8, "fv-2", "src/b.py", "file", "b.py", "b", point_id="p2"),
            SearchResult(0.7, "fv-3", "src/c.py", "file", "c.py", "c", point_id="p3"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            project_path = _create_project_path(tmp)
            service = McpService(
                config_manager=_ConfigManager(min_score=0.0),
                embedding=_Embedding(),
                memory_qdrant=_Memory(results=raw_hits),
                agent=SimpleNamespace(),
            )
            rerank_mock = AsyncMock(
                return_value=[
                    RerankerScoreEntry(id="p1", score=0.0),
                    RerankerScoreEntry(id="p2", score=0.5),
                ]
            )
            with patch.object(service, "_run_reranker", rerank_mock):
                results = await service.search(project_path, "zero threshold", top_k=2)

            self.assertEqual(len(results), 2)
            self.assertEqual([os.path.basename(r.file_path) for r in results], ["b.py", "a.py"])

    async def test_stage2_fallback_marks_degraded_and_merges_same_file(self) -> None:
        raw_hits = [
            SearchResult(0.90, "fv-a", "src/a.py", "file", "a.py", "a chunk 1", point_id="pa1", chunk_index=1),
            SearchResult(0.80, "fv-a", "src/a.py", "file", "a.py", "a chunk 0", point_id="pa0", chunk_index=0),
            SearchResult(0.50, "fv-a", "src/a.py", "file", "a.py", "a weak chunk", point_id="pa2", chunk_index=2),
            SearchResult(0.75, "fv-b", "src/b.py", "file", "b.py", "b chunk 0", point_id="pb0"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            project_path = _create_project_path(tmp)
            service = McpService(
                config_manager=_ConfigManager(),
                embedding=_Embedding(),
                memory_qdrant=_Memory(results=raw_hits),
                agent=SimpleNamespace(),
            )
            with patch.object(service, "_run_reranker", AsyncMock(side_effect=RerankerError("boom"))):
                results = await service.search(project_path, "fallback test", top_k=2)

            self.assertEqual(len(results), 2)
            self.assertTrue(all(r.degraded for r in results))
            self.assertEqual(results[0].business_description, "a chunk 0\n\n---\n\na chunk 1")
            self.assertEqual(os.path.basename(results[1].file_path), "b.py")

    def test_search_timeout_seconds_scales_with_reranker_timeout(self) -> None:
        default_svc = McpService(
            config_manager=_ConfigManager(),
            embedding=_Embedding(),
            memory_qdrant=_Memory(),
            agent=SimpleNamespace(),
        )
        small_svc = McpService(
            config_manager=_ConfigManager(timeout=30),
            embedding=_Embedding(),
            memory_qdrant=_Memory(),
            agent=SimpleNamespace(),
        )
        large_svc = McpService(
            config_manager=_ConfigManager(timeout=600),
            embedding=_Embedding(),
            memory_qdrant=_Memory(),
            agent=SimpleNamespace(),
        )
        self.assertEqual(default_svc.search_timeout_seconds, 120.0)
        self.assertEqual(small_svc.search_timeout_seconds, 120.0)
        self.assertEqual(large_svc.search_timeout_seconds, 630.0)
