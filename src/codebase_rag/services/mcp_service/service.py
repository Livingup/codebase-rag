"""MCP Service — two-stage semantic search with LLM reranking + knowledge sync.

Provides the core search logic used by the MCP Server tools:
  Stage 1: Dense vector search → recall up to recall_limit candidates
  Stage 2: LLM reranker agent scores candidates → return top_k results

Also provides knowledge point management:
  - get_file_knowledge: batch-query committed knowledge descriptions
  - add_file_knowledge: submit pre-commit knowledge through KnowledgeSyncService

Internal dependencies:
  - 01-Qdrant Storage Service (committed knowledge query)
  - 02-Memory Qdrant Service (dense search)
  - 03-Agent Service (reranker agent execution)
  - 04-Embedding Service (query vectorization + knowledge embedding)
  - 07-Git Operations Service (workdir blob hash)
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
from typing import Any, Dict, List, Optional, Sequence, Tuple

from codebase_rag.common.logging import get_logger
from codebase_rag.common.paths import normalize_repo_key
from codebase_rag.common.types import (
    EmbedInputItem,
    FileType,
    IMAGE_TOKEN_COST,
    MultimodalEmbedInput,
)
from codebase_rag.config.loader import ConfigManager
from codebase_rag.config.schema import KnowledgeSubmissionConfig, MCPRerankerConfig
from codebase_rag.services.agent.errors import AgentTaskComplete
from codebase_rag.services.agent.models import AgentDefinition, ToolSchema
from codebase_rag.services.agent.service import AgentService
from codebase_rag.services.embedding.service import EmbeddingService
from codebase_rag.services.git_operations.service import (
    GitOperationsService,
    compute_file_version_id,
    normalize_repo_relative_path,
)
from codebase_rag.services.knowledge_sync.service import KnowledgeSyncService
from codebase_rag.services.memory_qdrant.errors import NoActiveInstanceError
from codebase_rag.services.memory_qdrant.models import ActiveInstanceInfo
from codebase_rag.services.memory_qdrant.service import MemoryQdrantService
from codebase_rag.services.mcp_service.models import (
    AddFileFailure,
    AddFileSuccess,
    AddKnowledgeResult,
    CandidatePoint,
    FileKnowledgeResult,
    InvalidGitRepoPathError,
    McpServiceError,
    ProjectNotIndexedError,
    ProjectNotRegisteredError,
    RerankerError,
    RerankerScoreEntry,
    SearchResultPoint,
)
from codebase_rag.services.qdrant_storage.models import PointData
from codebase_rag.services.qdrant_storage.service import QdrantStorageService
from codebase_rag.services.mcp_service.jev_client import JevRerankerClient

logger = get_logger(__name__)

# Directory inside .git/ for project metadata
_PROJECT_META_DIR = "codebase-rag"
_PROJECT_ID_FILE = "project_id"

# Reranker agent name prefix (suffixed with index: reranker_0, reranker_1, ...)
_RERANKER_AGENT_PREFIX = "reranker"


class McpService:
    """MCP search service with two-stage retrieval + LLM reranking.

    Also provides knowledge point submission for pre-commit files.

    Args:
        config_manager: Configuration manager.
        embedding: Embedding service for query vectorization and knowledge embedding.
        memory_qdrant: Memory Qdrant service for dense search.
        agent: Agent service for reranker execution.
        git_ops: Git operations service for workdir blob hash computation.
        qdrant_storage: Qdrant storage service for committed knowledge query.
        knowledge_sync: Shared knowledge synchronization service.
    """

    def __init__(
        self,
        config_manager: ConfigManager,
        embedding: EmbeddingService,
        memory_qdrant: MemoryQdrantService,
        agent: AgentService,
        git_ops: Optional[GitOperationsService] = None,
        qdrant_storage: Optional[QdrantStorageService] = None,
        knowledge_sync: Optional[KnowledgeSyncService] = None,
    ) -> None:
        self._config_manager = config_manager
        self._embedding = embedding
        self._memory = memory_qdrant
        self._agent = agent
        self._git_ops = git_ops
        self._qdrant_storage = qdrant_storage
        self._knowledge_sync = knowledge_sync

        self._sorted_providers: list = []
        self._reranker_agent_names: List[str] = []
        self._reranker_next_idx: int = 0
        self._jev_client = JevRerankerClient()
        self._registered_agents: Dict[int, str] = {}
        self._initialized = False

        # Moved-repo auto-heal callback, injected by the app container:
        # async def handler(project_id: str, incoming_path: str) -> bool
        self._move_heal_handler: Optional[object] = None
        # Strong references to fire-and-forget heal tasks (GC safety)
        self._heal_tasks: set = set()

    def set_move_heal_handler(self, handler) -> None:
        """Register the moved-repository auto-heal callback.

        The handler receives ``(project_id, incoming_path)`` — the identity
        resolved from the caller's path plus the path itself — and returns
        True when a re-registration was performed.  It must be conservative:
        verify identity from the repository's root commit and only heal when
        the registered path differs and no longer exists on disk.
        """
        self._move_heal_handler = handler

    @property
    def _reranker_config(self) -> MCPRerankerConfig:
        return self._config_manager.config.mcp.reranker

    @property
    def search_timeout_seconds(self) -> float:
        """Outer timeout budget for multi-repo codebase_search calls."""
        rerank_timeout = float(getattr(self._reranker_config, "timeout", 60) or 60.0)
        return max(120.0, rerank_timeout + 30.0)

    @property
    def _knowledge_submission_config(self) -> KnowledgeSubmissionConfig:
        return self._config_manager.config.mcp.knowledge_submission

    # =========================================================================
    # Lifecycle
    # =========================================================================

    async def initialize(self) -> None:
        """Initialize service and register the reranker agent."""
        logger.info("mcp_service_initializing")

        await self._register_reranker_agent()

        self._initialized = True
        logger.info("mcp_service_initialized")

    async def shutdown(self) -> None:
        """Graceful shutdown."""
        self._initialized = False
        if hasattr(self, "_jev_client") and self._jev_client is not None:
            await self._jev_client.aclose()
        logger.info("mcp_service_shutdown")

    # =========================================================================
    # 2.1 Two-stage search
    # =========================================================================

    async def search(
        self,
        project_path: str,
        query: str,
        top_k: int = 10,
    ) -> List[SearchResultPoint]:
        """Execute two-stage search: vector recall + LLM reranking.

        Args:
            project_path: Absolute path to project root (contains .git/).
            query: Natural language search query.
            top_k: Max results to return after reranking.

        Returns:
            List of SearchResultPoint sorted by reranker score descending.
        """
        # Step 0: Resolve project_id from .git/codebase-rag/project_id
        # (also schedules a background moved-repo heal when needed)
        project_id = self._resolve_project_id(project_path)
        # Instance identity: the caller's local repository copy
        repo_key = normalize_repo_key(project_path)

        # ---- Stage 1: Vector recall ----
        recall_limit = self._reranker_config.recall_limit

        # Embed query (dense)
        embeddings = await self._embedding.embed([query], is_query=True)
        emb = embeddings[0]

        logger.info(
            "mcp_search_start",
            project_id=project_id,
            repo_key=repo_key,
            query_preview=query[:80],
            top_k=top_k,
            recall_limit=recall_limit,
            dense_dim=len(emb.dense_vector),
        )

        # Vector search
        try:
            candidates_raw = await self._memory.dense_search(
                repo_key,
                query_dense=emb.dense_vector,
                top_k=recall_limit,
            )
        except NoActiveInstanceError as e:
            # One-time synchronous heal before failing: a moved repository
            # (restarted service, pruned registry entry, evicted instance)
            # surfaces here first.  After a successful heal the registration
            # points at the caller's path, so the retry's lazy rebuild can
            # load persisted points for it.
            healed = await self._heal_moved_project_quietly(
                project_id, project_path,
            )
            if not healed:
                raise ProjectNotIndexedError(
                    f"Project at '{project_path}' has no active index and lazy rebuild failed. "
                    f"Ensure the project is registered and indexed via the management API."
                ) from e
            try:
                candidates_raw = await self._memory.dense_search(
                    normalize_repo_key(project_path),
                    query_dense=emb.dense_vector,
                    top_k=recall_limit,
                )
            except NoActiveInstanceError as e2:
                raise ProjectNotIndexedError(
                    f"Project at '{project_path}' has no active index and lazy rebuild failed. "
                    f"Ensure the project is registered and indexed via the management API."
                ) from e2

        if not candidates_raw:
            logger.info("mcp_search_no_candidates", project_id=project_id)
            return []

        # Build candidate list with collision-free point identifiers
        candidates = self._build_candidates(candidates_raw)

        logger.info(
            "stage1_recall_complete",
            project_id=project_id,
            query_len=len(query),
            candidates=len(candidates),
        )

        # If recall count <= top_k, skip reranking (not enough to rerank)
        if len(candidates) <= top_k:
            logger.info(
                "mcp_rerank_skipped",
                project_id=project_id,
                reason="candidates_leq_top_k",
                candidates=len(candidates),
                top_k=top_k,
            )
            return self._build_vector_results(
                project_path, candidates, top_k, degraded=False,
            )

        # ---- Stage 2: LLM reranking (scaled for multi-chunk files) ----
        pick_n = self._compute_pick_n(top_k, candidates)
        logger.info(
            "stage2_reranker_start",
            project_id=project_id,
            candidates=len(candidates),
            pick_n=pick_n,
            provider_count=len(self._reranker_agent_names),
        )
        try:
            rerank_timeout = float(getattr(self._reranker_config, "timeout", 60) or 60.0)
            scores = await asyncio.wait_for(
                self._run_reranker(query, candidates, pick_n),
                timeout=rerank_timeout,
            )
        except (RerankerError, asyncio.TimeoutError, Exception) as e:
            logger.warning(
                "stage2_reranker_fallback",
                project_id=project_id,
                reason="reranker_failed_or_timeout",
                error=str(e),
                fallback="un-reranked top_k",
            )
            return self._build_vector_results(
                project_path, candidates, top_k, degraded=True,
            )

        min_score_raw = getattr(self._reranker_config, "min_score", 0.3)
        min_score = max(
            0.0,
            min(1.0, float(min_score_raw if min_score_raw is not None else 0.3)),
        )
        results = self._build_reranked_results(
            project_path,
            candidates,
            scores,
            top_k,
            min_score=min_score,
        )

        logger.info(
            "stage2_reranker_success",
            project_id=project_id,
            candidates=len(candidates),
            pick_n=pick_n,
            scored_count=len(scores),
            min_score=min_score,
            returned=len(results),
            top_score=round(results[0].score, 4) if results else 0,
        )

        return results

    @staticmethod
    def _build_candidates(candidates_raw: Sequence[Any]) -> List[CandidatePoint]:
        """Convert raw vector hits to CandidatePoints with unique IDs per chunk."""
        candidates: List[CandidatePoint] = []
        seen_ids: set[str] = set()
        for idx, r in enumerate(candidates_raw):
            raw_pid = getattr(r, "point_id", "") or ""
            raw_ci = getattr(r, "chunk_index", None)
            chunk_idx = (
                raw_ci
                if isinstance(raw_ci, int) and not isinstance(raw_ci, bool)
                else None
            )
            fvid = getattr(r, "file_version_id", "") or ""
            if raw_pid:
                cand_id = raw_pid
            elif chunk_idx is not None:
                cand_id = f"{fvid}#chunk:{chunk_idx}"
            else:
                cand_id = fvid or f"cand:{idx}"
            if cand_id in seen_ids:
                cand_id = f"{cand_id}#dup:{idx}"
            seen_ids.add(cand_id)
            candidates.append(CandidatePoint(
                id=cand_id,
                file_path=r.file_path,
                business_description=r.business_description,
                vector_score=r.score,
                file_type=getattr(r, "file_type", "text"),
                file_version_id=fvid,
                chunk_index=chunk_idx,
            ))
        return candidates

    @staticmethod
    def _compute_pick_n(top_k: int, candidates: Sequence[CandidatePoint]) -> int:
        """Compute rerank candidate budget, scaling up when multi-chunk files appear."""
        unique_files = len({c.file_path for c in candidates})
        if unique_files >= len(candidates):
            return min(top_k + 5, len(candidates))
        dup_ratio = len(candidates) / max(1, unique_files)
        scaled = int(round((top_k + 5) * dup_ratio))
        return min(len(candidates), max(top_k + 5, min(scaled, top_k * 3)))

    @staticmethod
    def _merge_file_chunks(
        file_chunks: Sequence[Tuple[float, CandidatePoint]],
        project_path: str,
        *,
        best_score: float,
        degraded: bool,
    ) -> SearchResultPoint:
        """Merge matched chunks of the same file in chunk order into one result."""
        ordered = sorted(
            file_chunks,
            key=lambda item: (
                item[1].chunk_index if item[1].chunk_index is not None else 10**9,
                -item[0],
                -item[1].vector_score,
            ),
        )
        seen_texts: set[str] = set()
        merged_parts: List[str] = []
        for _, cand in ordered:
            desc = (cand.business_description or "").strip()
            if desc and desc not in seen_texts:
                seen_texts.add(desc)
                merged_parts.append(cand.business_description)
        merged_description = (
            "\n\n---\n\n".join(merged_parts)
            if merged_parts
            else ordered[0][1].business_description
        )
        primary_cand = max(
            file_chunks,
            key=lambda item: (item[0], item[1].vector_score),
        )[1]
        return SearchResultPoint(
            score=best_score,
            file_path=os.path.normpath(os.path.join(project_path, primary_cand.file_path)),
            business_description=merged_description,
            file_type=primary_cand.file_type,
            degraded=degraded,
        )

    @classmethod
    def _build_vector_results(
        cls,
        project_path: str,
        candidates: Sequence[CandidatePoint],
        top_k: int,
        *,
        degraded: bool = False,
    ) -> List[SearchResultPoint]:
        """Group Stage 1 vector candidates by file and return up to top_k distinct files."""
        grouped: Dict[str, List[Tuple[float, CandidatePoint]]] = {}
        file_order: List[str] = []
        for c in candidates:
            key = c.file_path
            if key not in grouped:
                grouped[key] = []
                file_order.append(key)
            grouped[key].append((c.vector_score, c))

        results: List[SearchResultPoint] = []
        for fpath in file_order[:top_k]:
            file_items = grouped[fpath]
            best_vec = max(sc for sc, _ in file_items)
            kept = [
                (sc, cand)
                for sc, cand in file_items
                if sc == best_vec or (best_vec > 0.0 and sc >= best_vec * 0.85)
            ]
            results.append(cls._merge_file_chunks(
                kept, project_path, best_score=best_vec, degraded=degraded,
            ))
        return results

    @classmethod
    def _build_reranked_results(
        cls,
        project_path: str,
        candidates: Sequence[CandidatePoint],
        scores: Sequence[RerankerScoreEntry],
        top_k: int,
        *,
        min_score: float,
    ) -> List[SearchResultPoint]:
        """Filter by min_score, dual-key sort, merge same-file hits, cap at top_k files."""
        candidate_map = {c.id: c for c in candidates}
        scored_pairs: List[Tuple[float, CandidatePoint]] = []
        for s in scores:
            c = candidate_map.get(s.id)
            if c is None or s.score < min_score:
                continue
            scored_pairs.append((s.score, c))

        scored_pairs.sort(
            key=lambda item: (item[0], item[1].vector_score),
            reverse=True,
        )

        grouped: Dict[str, List[Tuple[float, CandidatePoint]]] = {}
        file_order: List[str] = []
        for sc, cand in scored_pairs:
            key = cand.file_path
            if key not in grouped:
                grouped[key] = []
                file_order.append(key)
            grouped[key].append((sc, cand))

        results: List[SearchResultPoint] = []
        for fpath in file_order[:top_k]:
            file_items = grouped[fpath]
            best_score = max(sc for sc, _ in file_items)
            kept = [
                (sc, cand)
                for sc, cand in file_items
                if sc == best_score or (sc > 0.0 and sc >= best_score * 0.5)
            ]
            results.append(cls._merge_file_chunks(
                kept,
                project_path,
                best_score=round(best_score, 4),
                degraded=False,
            ))
        return results

    # =========================================================================
    # 2.2 Reranker agent
    # =========================================================================

    async def _run_reranker(
        self,
        query: str,
        candidates: List[CandidatePoint],
        top_k: int,
    ) -> List[RerankerScoreEntry]:
        """Run the reranker to pick top_k most relevant candidates.

        Iterates through configured providers in priority order:
        - If api_format == "jev": executes JevRerankerClient with KeyPool and retries.
        - Otherwise: executes AgentService tool-calling reranker.
        Falls back to next provider on failure.
        """
        last_error: Optional[Exception] = None

        # Support pre-registered / mocked agent names (e.g. in unit tests)
        if not self._sorted_providers and self._reranker_agent_names:
            for agent_name in self._reranker_agent_names:
                try:
                    return await self._run_agent_reranker(agent_name, query, candidates, top_k)
                except Exception as e:
                    last_error = e
                    continue
            raise RerankerError(f"All reranker providers exhausted. Last error: {last_error}")

        for idx, entry in enumerate(self._sorted_providers):
            pcfg = self._config_manager.config.agent.llm.providers.get(entry.provider)
            if not pcfg:
                logger.warning("reranker_provider_not_found_in_config", provider=entry.provider)
                continue

            if pcfg.api_format == "jev":
                try:
                    logger.info(
                        "stage2_reranker_running_jev",
                        provider=entry.provider,
                        model=entry.model,
                        queue_index=idx,
                    )
                    scores = await self._jev_client.evaluate_candidates(
                        query=query,
                        candidates=candidates,
                        entry=entry,
                        provider_cfg=pcfg,
                        top_k=top_k,
                    )
                    return scores
                except Exception as e:
                    last_error = e
                    logger.warning(
                        "jev_reranker_provider_failed",
                        provider=entry.provider,
                        model=entry.model,
                        error=str(e)[:200],
                    )
                    continue
            else:
                try:
                    logger.info(
                        "stage2_reranker_running_agent",
                        provider=entry.provider,
                        model=entry.model,
                        queue_index=idx,
                    )
                    agent_name = await self._ensure_reranker_agent(entry, idx)
                    scores = await self._run_agent_reranker(agent_name, query, candidates, top_k)
                    return scores
                except Exception as e:
                    last_error = e
                    logger.warning(
                        "agent_reranker_provider_failed",
                        provider=entry.provider,
                        model=entry.model,
                        error=str(e)[:200],
                    )
                    continue

        raise RerankerError(
            f"All reranker providers exhausted. Last error: {last_error}"
        )

    async def _run_agent_reranker(
        self,
        agent_name: str,
        query: str,
        candidates: List[CandidatePoint],
        top_k: int,
    ) -> List[RerankerScoreEntry]:
        """Execute agent-based reranker via tool calling."""
        user_message = self._build_reranker_user_message(query, candidates, top_k)
        valid_ids = {c.id for c in candidates}
        score_by_id: Dict[str, float] = {}
        ended_by_tool = False

        async def handle_submit_scores(scores: list) -> str:
            nonlocal ended_by_tool
            batch_accepted = 0
            for entry in scores:
                point_id = entry.get("id")
                if point_id is None or point_id not in valid_ids:
                    continue
                score = max(0.0, min(1.0, float(entry.get("score", 0.0))))
                prev = score_by_id.get(point_id)
                if prev is None or score > prev:
                    score_by_id[point_id] = score
                batch_accepted += 1

            unique_count = len(score_by_id)
            progress = (
                f"已接收 {batch_accepted} 条有效评分；"
                f"累计唯一有效 {unique_count}/{top_k}。"
            )
            if unique_count >= top_k:
                ended_by_tool = True
                raise AgentTaskComplete()
            return progress

        async def handle_end_task(**kwargs) -> str:
            nonlocal ended_by_tool
            ended_by_tool = True
            raise AgentTaskComplete()

        tool_handlers = {
            "submit_scores": handle_submit_scores,
            "end_task": handle_end_task,
        }

        try:
            await self._agent.run_agent(
                agent_name=agent_name,
                input_variables={},
                tool_handlers=tool_handlers,
                user_message=user_message,
            )
        except AgentTaskComplete:
            pass

        if not ended_by_tool and not score_by_id:
            raise RerankerError(
                "Reranker agent exited without calling submit_scores or end_task."
            )

        return [
            RerankerScoreEntry(id=point_id, score=score)
            for point_id, score in score_by_id.items()
        ]

    @staticmethod
    def _build_reranker_user_message(
        query: str,
        candidates: List[CandidatePoint],
        pick_n: int,
    ) -> str:
        """Build the user message for the reranker agent.

        Each candidate includes id, file_path, business_description, and
        chunk_index (when multi-chunk) for accurate relevance evaluation.
        """
        points: List[Dict[str, Any]] = []
        for c in candidates:
            item: Dict[str, Any] = {
                "id": c.id,
                "file_path": c.file_path,
                "business_description": c.business_description,
            }
            if c.chunk_index is not None:
                item["chunk_index"] = c.chunk_index
            points.append(item)

        return (
            f"用户查询：{query}\n\n"
            f"以下是从知识库中召回的 {len(candidates)} 条候选知识点（JSON）：\n"
            f"```json\n{json.dumps(points, ensure_ascii=False, indent=2)}\n```\n\n"
            f"要求：\n"
            f"1. 请先通览并全局比较全部候选的 file_path 与 business_description，在统一评分尺度下公平打分后，再一次性调用 submit_scores 提交全部筛选结果（不要分批打分或只读前几条就提前提交）。\n"
            f"2. 从中挑选真正相关的条目，最多 **N = {pick_n}** 条；宁缺毋滥，不要为凑满 {pick_n} 条强行入选无关或弱相关（score < 0.30）候选。\n"
            f"3. 同一文件若有多个相关分片（chunk_index 不同），只要各自确实与查询相关都应分别保留并打分；不相关分片忽略。"
        )

    # =========================================================================
    # 2.3 Register reranker agent definition
    # =========================================================================

    async def _register_reranker_agent(self) -> None:
        """Sort providers and store for priority dispatch."""
        reranker_cfg = self._reranker_config

        if not reranker_cfg.providers:
            logger.warning("reranker_no_providers_configured")
            return

        # Sort by priority and store for priority queue dispatch
        self._sorted_providers = sorted(reranker_cfg.providers, key=lambda e: e.priority)
        self._registered_agents = {}
        self._reranker_agent_names = []

        # Pre-register first provider if it's agent-based
        if self._sorted_providers:
            first_entry = self._sorted_providers[0]
            pcfg = self._config_manager.config.agent.llm.providers.get(first_entry.provider)
            if pcfg and pcfg.api_format != "jev":
                await self._ensure_reranker_agent(first_entry, 0)

    async def _ensure_reranker_agent(self, entry: MCPRerankerProviderEntry, idx: int) -> str:
        """Register reranker agent for an agent-based provider entry if not already registered."""
        if idx in self._registered_agents:
            return self._registered_agents[idx]

        agent_name = f"{_RERANKER_AGENT_PREFIX}_{idx}"

        system_prompt = (
            "你是一个代码库语义相关性评估专家（消费方为下游 AI 检索与分析 Agent）。\n\n"
            "## 任务\n"
            "用户会提供一个自然语言查询和一组候选知识点（JSON 数组，每个对象含 id、file_path、business_description，多片文件还会附带 chunk_index）。\n"
            "请综合路径位置与业务描述，按以下 0.0~1.0 刻度客观评估相关性，选出真正相关的条目（至多 N 条，N 由用户指定）：\n"
            "- 0.85~1.0：直接命中查询核心业务流程、关键规则、核心配置或主入口\n"
            "- 0.60~0.84：直接参与该业务链路的重要协作者、数据模型、策略校验、边界约束或关联模块\n"
            "- 0.30~0.59：有一定参考价值或边缘辅助关联\n"
            "- 0.00~0.29：无关、仅词面巧合或纯粹通用底层工具（不应入选）\n\n"
            "## 重要原则\n"
            "1. 先通读全部候选并完成全局对比，确保所有待排候选在统一尺度下公平打分后，再一次性调用 submit_scores 提交最终结果；不要只读前几条或拆批打分。\n"
            "2. 宁缺毋滥：N 是上限而非必须凑满的指标。真正相关（>= 0.30）不足 N 条时，只提交相关条目的真实分数并调用 end_task 结束。\n"
            "3. 同一文件的不同相关分片（chunk_index 不同）可同时入选并各自独立打分。\n\n"
            "## 工具使用规则\n"
            "1. 使用 submit_scores 一次性提交全局对比并排序筛选后的最终结果\n"
            "2. 每次回复只调用一个工具\n"
            "3. 累计唯一有效结果达到 N 时任务会自动结束；不足 N（或 0 条相关）时调用 end_task 主动收工\n"
        )

        tools = [
            ToolSchema(
                name="submit_scores",
                description=(
                    "在通览并全局对比全部候选知识点后，一次性提交相关候选知识点的 id 与相关性分数。"
                    "分数范围 0.0~1.0，分数越高相关性越强。"
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "scores": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "id": {
                                        "type": "string",
                                        "description": "候选知识点的 id",
                                    },
                                    "score": {
                                        "type": "number",
                                        "minimum": 0.0,
                                        "maximum": 1.0,
                                        "description": "相关性分数",
                                    },
                                },
                                "required": ["id", "score"],
                            },
                        },
                    },
                    "required": ["scores"],
                },
            ),
            ToolSchema(
                name="end_task",
                description="所有候选评分完毕后调用此工具结束任务。",
                parameters={
                    "type": "object",
                    "properties": {
                        "signal": {
                            "type": "string",
                            "enum": ["exit"],
                            "description": "固定传 exit",
                        },
                    },
                    "required": ["signal"],
                },
            ),
        ]

        agent_def = AgentDefinition(
            name=agent_name,
            description="Semantic relevance reranker for codebase search",
            system_prompt=system_prompt,
            provider=entry.provider,
            model=entry.model,
            tools=tools,
            timeout=self._reranker_config.timeout,
            max_rate_limit_retries=self._reranker_config.max_rate_limit_retries,
        )
        await self._agent.register_agent(agent_def)
        self._registered_agents[idx] = agent_name
        self._reranker_agent_names.append(agent_name)
        logger.info(
            "reranker_agent_registered",
            agent_name=agent_name,
            provider=entry.provider,
            model=entry.model,
            queue_index=idx,
        )
        return agent_name

    # =========================================================================
    # 2.4 Project info helpers
    # =========================================================================

    async def get_active_instance_info(
        self, project_path: str,
    ) -> Optional[ActiveInstanceInfo]:
        """Get active instance info for the caller's repository copy."""
        self._resolve_project_id(project_path)
        repo_key = normalize_repo_key(project_path)
        return await self._memory.get_active_instance_info(repo_key)

    # =========================================================================
    # 2.5 Knowledge query — get committed file knowledge
    # =========================================================================

    async def get_file_knowledge(
        self,
        project_path: str,
        file_paths: List[str],
    ) -> List[FileKnowledgeResult]:
        """Batch-query committed knowledge descriptions for given files.

        For each file, resolves its HEAD blob hash, computes file_version_id,
        and queries Qdrant for stored knowledge points.

        Args:
            project_path: Absolute path to the Git repository root.
            file_paths: List of file paths relative to the repository root.

        Returns:
            List of FileKnowledgeResult, one per input file_path.
        """
        assert self._git_ops is not None, "git_ops dependency required"
        assert self._qdrant_storage is not None, "qdrant_storage dependency required"

        project_id = self._resolve_project_id(project_path)

        # Get HEAD ref
        head_info = await self._git_ops.get_head_info(project_path)
        head_ref = head_info.commit_hash

        # Normalize input file_paths to canonical POSIX relative paths
        normalized_file_paths = [
            normalize_repo_relative_path(project_path, fp) for fp in file_paths
        ]

        async def _query_one(canon_fp: str) -> FileKnowledgeResult:
            outbound_fp = os.path.normpath(os.path.join(project_path, canon_fp))
            try:
                blob_hash = await self._git_ops.get_blob_hash(
                    project_path, head_ref, canon_fp, strict=True,
                )
                if blob_hash is None:
                    return FileKnowledgeResult(file_path=outbound_fp)

                fvid = compute_file_version_id(canon_fp, blob_hash)
                records = await self._qdrant_storage.get_file_points(
                    project_id, fvid,
                )
                descriptions = []
                for r in records:
                    payload = r.payload or {}
                    desc = payload.get("business_description", "")
                    if desc:
                        descriptions.append(desc)

                return FileKnowledgeResult(
                    file_path=outbound_fp, descriptions=descriptions,
                )
            except Exception as e:
                logger.warning(
                    "get_file_knowledge_error",
                    file_path=canon_fp,
                    error=str(e),
                )
                return FileKnowledgeResult(file_path=outbound_fp, error=str(e))

        results = await asyncio.gather(*[_query_one(fp) for fp in normalized_file_paths])
        return list(results)

    # =========================================================================
    # 2.6 Knowledge synchronization — add pre-commit knowledge
    # =========================================================================

    async def add_file_knowledge(
        self,
        project_path: str,
        file_path: str,
        blob_hash: str,
        knowledge_descriptions: List[str],
    ) -> AddKnowledgeResult:
        """Submit pre-commit knowledge descriptions for a single file version.

        Validates token limits, verifies the current worktree blob hash,
        generates embedding vectors, builds PointData, and submits the file
        version to KnowledgeSyncService.

        Args:
            project_path: Absolute path to the Git repository root.
            file_path: Repository-relative file path.
            blob_hash: Git blob hash for the current worktree file content.
            knowledge_descriptions: Complete knowledge descriptions for the file.

        Returns:
            AddKnowledgeResult with succeeded and failed lists.
        """
        assert self._git_ops is not None, "git_ops dependency required"
        assert self._knowledge_sync is not None, "knowledge_sync dependency required"

        project_id = self._resolve_project_id(project_path)
        repo_key = normalize_repo_key(project_path)
        token_limit = self._knowledge_submission_config.point_token_limit
        result = AddKnowledgeResult()

        canon_path = normalize_repo_relative_path(project_path, file_path)
        outbound_path = os.path.normpath(os.path.join(project_path, canon_path))

        try:
            sync_result = await self._process_add_file(
                project_id,
                project_path,
                canon_path,
                blob_hash,
                knowledge_descriptions,
                token_limit,
                repo_key=repo_key,
            )
            expected_fvid = compute_file_version_id(canon_path, blob_hash)
            if sync_result.file_version_id != expected_fvid:
                raise McpServiceError("服务返回的文件版本不一致，无法确认本次知识提交。")
            published = sync_result.published
            skipped = sync_result.skipped_existing
            cancelled = sync_result.cancelled_stale
            retry_saved = sync_result.retry_job_saved
            error = sync_result.error
            if skipped and not (published or cancelled or error or retry_saved):
                outcome = "unchanged"
            elif published and not (skipped or cancelled or error or retry_saved):
                outcome = "accepted"
            elif (
                retry_saved and error and not (published or skipped or cancelled)
                and self._knowledge_sync.can_retry_pending()
            ):
                outcome = "accepted"
            elif cancelled:
                raise McpServiceError(
                    "该文件版本已被后续提交替代，请核对当前文件并重新计算 Git blob hash 后提交。"
                )
            else:
                message = (
                    "服务未能确认可继续处理本次知识，请稍后重试相同文件版本；"
                    "无需因此重建索引。"
                )
                if error:
                    message += f"原因：{error}"
                raise McpServiceError(message)
            result.succeeded.append(
                AddFileSuccess(
                    file_path=outbound_path,
                    points_count=(
                        sync_result.points_count
                        if sync_result.points_count > 0
                        else len(knowledge_descriptions)
                    ),
                    outcome=outcome,
                )
            )
        except Exception as e:
            logger.warning(
                "add_file_knowledge_failed",
                file_path=canon_path,
                error=str(e),
            )
            result.failed.append(AddFileFailure(file_path=outbound_path, error=str(e)))

        logger.info(
            "add_file_knowledge_done",
            project_id=project_id,
            succeeded=len(result.succeeded),
            failed=len(result.failed),
        )
        return result

    async def _process_add_file(
        self,
        project_id: str,
        project_path: str,
        file_path: str,
        blob_hash: str,
        descriptions: List[str],
        token_limit: int,
        repo_key: Optional[str] = None,
    ):
        """Process a single file for add_file_knowledge.

        Verifies blob hash, checks ignore rules and file modality, validates
        tokens, generates embeddings, builds PointData list, and submits through
        KnowledgeSyncService (overwriting any existing points for the same
        file_version_id).

        Raises on any failure (token limit, file not found, etc).
        """
        assert self._git_ops is not None
        assert self._knowledge_sync is not None

        # Normalize file_path to canonical POSIX relative path
        canon_path = normalize_repo_relative_path(project_path, file_path)

        # Check ignore rules (.git/codebase-rag/ignore + global exclude_patterns)
        if hasattr(self._git_ops, "is_file_ignored") and self._git_ops.is_file_ignored(project_path, canon_path):
            raise ValueError(
                f"文件 '{canon_path}' 在排除规则中（全局 exclude_patterns 或 .git/codebase-rag/ignore）。"
                "如果确实需要添加知识点，请先通过 manage_project_ignore 工具修改排除规则。"
            )

        # Verify the client-provided blob hash against current worktree content
        # before accepting any idempotent skip.
        current_blob_hash = await self._git_ops.get_workdir_blob_hash(
            project_path, canon_path,
        )
        if current_blob_hash != blob_hash:
            raise ValueError(
                "blob_hash mismatch for "
                f"{canon_path}: client={blob_hash}, current_worktree={current_blob_hash}. "
                "请读取当前文件并重新计算 Git blob hash 后提交。"
            )

        # Detect file modality (only text + .png/.jpg/.jpeg images <= 20MB are supported)
        file_type: FileType = "text"
        raw_bytes: Optional[bytes] = None
        mime_type: Optional[str] = None
        if hasattr(self._git_ops, "get_workdir_file_bytes") and hasattr(self._git_ops, "detect_file_modality"):
            raw_bytes = await self._git_ops.get_workdir_file_bytes(project_path, canon_path)
            modality, mime_type = self._git_ops.detect_file_modality(canon_path, raw_bytes)
            if modality == "unsupported_binary":
                raise ValueError(
                    f"不支持的文件类型 '{canon_path}'：仅支持文本文件与 .png / .jpg / .jpeg 图片文件（且单张图片不超过 20MB）。"
                )
            file_type = "image" if modality == "image" else "text"

        fvid = compute_file_version_id(canon_path, blob_hash)

        # Token validation (image files consume an additional 258 tokens per point)
        image_token_extra = IMAGE_TOKEN_COST if file_type == "image" else 0
        over_limit: List[str] = []
        for idx, desc in enumerate(descriptions):
            token_count = await self._embedding.count_tokens(desc)
            total_tokens = token_count + image_token_extra
            if total_tokens > token_limit:
                over_limit.append(
                    f"[{idx}] {total_tokens} tokens > {token_limit} limit"
                )
        if over_limit:
            raise ValueError(
                "Token limit exceeded: " + "; ".join(over_limit)
                + "。请缩短所列描述或拆分后重新提交。"
            )

        # Generate embeddings (dense; for image files combine business_description + image)
        if file_type == "image" and raw_bytes is not None and mime_type is not None:
            embed_inputs: List[EmbedInputItem] = [
                MultimodalEmbedInput(
                    text=desc,
                    image_bytes=raw_bytes,
                    mime_type=mime_type,
                )
                for desc in descriptions
            ]
        else:
            embed_inputs = list(descriptions)

        embeddings = await self._embedding.embed(embed_inputs, is_query=False)
        if len(embeddings) != len(descriptions):
            raise McpServiceError("知识描述处理结果不完整，请稍后重试；本次未受理。")

        # Build PointData list
        file_name = os.path.basename(canon_path)
        points: List[PointData] = []
        for desc, emb in zip(descriptions, embeddings):
            points.append(PointData(
                file_path=canon_path,
                entity_type="file",
                entity_name=file_name,
                business_description=desc,
                blob_hash=blob_hash,
                dense_vector=emb.dense_vector,
                file_type=file_type,
            ))

        sync_result = await self._knowledge_sync.submit_points(
            project_id=project_id,
            file_path=canon_path,
            blob_hash=blob_hash,
            file_version_id=fvid,
            points=points,
            source="client_submit",
            update_latest=True,
            update_memory=True,
            replace_existing_job=True,
            overwrite_existing=True,
            repo_key=repo_key,
        )

        logger.info(
            "add_file_knowledge_submitted",
            project_id=project_id,
            file_path=canon_path,
            file_version_id=fvid[:16],
            points=len(points),
            file_type=file_type,
            published=sync_result.published,
            skipped_existing=sync_result.skipped_existing,
        )
        return sync_result

    async def read_repo_image_base64(
        self, repo_path: str, abs_file_path: str,
    ) -> Optional[Tuple[str, str]]:
        """Read an image file from the repository and return (base64_str, mime_type)."""
        try:
            if self._git_ops is not None and hasattr(self._git_ops, "get_workdir_file_bytes"):
                rel_path = normalize_repo_relative_path(repo_path, abs_file_path)
                raw_bytes = await self._git_ops.get_workdir_file_bytes(repo_path, rel_path)
                modality, mime_type = self._git_ops.detect_file_modality(rel_path, raw_bytes)
                if modality == "image" and mime_type:
                    return base64.b64encode(raw_bytes).decode("ascii"), mime_type
            if os.path.isfile(abs_file_path):
                with open(abs_file_path, "rb") as f:
                    raw_bytes = f.read()
                ext = os.path.splitext(abs_file_path)[1].lower()
                mime_type = "image/png" if ext == ".png" else "image/jpeg"
                return base64.b64encode(raw_bytes).decode("ascii"), mime_type
        except Exception as e:
            logger.warning(
                "read_repo_image_base64_failed",
                repo_path=repo_path,
                file_path=abs_file_path,
                error=str(e)[:200],
            )
        return None

    # =========================================================================
    # 2.7 Project ignore rule management (.git/codebase-rag/ignore)
    # =========================================================================

    def manage_project_ignore(
        self,
        project_path: str,
        action: str,
        patterns: Optional[List[str]] = None,
        content: Optional[str] = None,
    ) -> Dict[str, Any]:
        """View or update per-repository ignore rules in .git/codebase-rag/ignore."""
        assert self._git_ops is not None, "git_ops dependency required"
        # Ensure project_path is a valid registered Git repository root
        self._resolve_project_id(project_path)

        ignore_file = self._git_ops.get_ignore_file_path(project_path)
        act = (action or "get").strip().lower()
        if act == "get":
            rules = self._git_ops.get_ignore_rules(project_path)
            raw_content = self._git_ops.get_ignore_content(project_path)
        elif act == "add":
            if not patterns:
                raise ValueError("action='add' requires non-empty 'patterns' array.")
            rules = self._git_ops.add_ignore_rules(project_path, patterns)
            raw_content = self._git_ops.get_ignore_content(project_path)
        elif act == "remove":
            if not patterns:
                raise ValueError("action='remove' requires non-empty 'patterns' array.")
            rules = self._git_ops.remove_ignore_rules(project_path, patterns)
            raw_content = self._git_ops.get_ignore_content(project_path)
        elif act == "set":
            if content is None and patterns is not None:
                content = "\n".join(patterns)
            if content is None:
                raise ValueError("action='set' requires 'content' string or 'patterns' array.")
            rules = self._git_ops.set_ignore_content(project_path, content)
            raw_content = self._git_ops.get_ignore_content(project_path)
        else:
            raise ValueError(
                f"Unsupported action '{action}'. Must be one of: get, add, remove, set."
            )

        return {
            "git_repo_path": project_path,
            "ignore_file": ignore_file,
            "action": act,
            "rules": rules,
            "content": raw_content,
        }

    # =========================================================================
    # Internal helpers
    # =========================================================================

    def _read_project_id(self, project_path: str) -> str:
        """Read project_id from the ``.git/codebase-rag/project_id`` cache.

        The authoritative project_id is derived from the repository's root
        commit by ``ManagementApiService._resolve_project_id_with_migration``
        at registration time and written into this cache file.  MCP read
        paths consult the cache directly (sync, no git subprocess) so the
        per-call hot path stays fast.  Stale cache values are healed
        automatically the next time the project is registered.

        Contract enforcement: ``git_repo_path`` must be the Git repository
        root (the parent of ``.git/``).  Any other path fails fast with
        ``InvalidGitRepoPathError`` — the service never guesses the
        intended root (no ascension from subdirectories).

        Raises InvalidGitRepoPathError if the path has no ``.git`` entry;
        ProjectNotRegisteredError if the cache file is missing or empty
        (project has never been registered).
        """
        # ``.git`` may be a directory (normal clone) or a file (worktree);
        # os.path.exists accepts both.
        if not os.path.exists(os.path.join(project_path, ".git")):
            raise InvalidGitRepoPathError(
                f"路径 '{project_path}' 不是 Git 仓库根目录。"
                "git_repo_path 必须为 .git 所在父目录（Git 仓库根目录）的"
                "绝对路径；请修正参数后重试，服务端不会自动上溯推测仓库根。"
            )

        id_file = os.path.join(
            project_path, ".git", _PROJECT_META_DIR, _PROJECT_ID_FILE,
        )

        if not os.path.exists(id_file):
            raise ProjectNotRegisteredError(
                f"No project_id found at '{project_path}'. "
                f"Register the project via the management API first."
            )

        with open(id_file, "r", encoding="utf-8") as f:
            project_id = f.read().strip()

        if not project_id:
            raise ProjectNotRegisteredError(
                f"Empty project_id file at '{id_file}'."
            )

        return project_id

    def _resolve_project_id(self, project_path: str) -> str:
        """Read-side project resolution with moved-repo heal kick-off.

        Wraps ``_read_project_id`` and, when a heal handler is wired,
        opportunistically schedules a background moved-repository heal so
        the registered path converges to the caller's current path without
        blocking this call.  The heal is conservative and single-flight on
        the management side; on the hot path (registered path already
        matches) it is a no-op after a registry lookup.
        """
        project_id = self._read_project_id(project_path)
        self._schedule_move_heal(project_id, project_path)
        return project_id

    def _schedule_move_heal(self, project_id: str, project_path: str) -> None:
        """Fire-and-forget the moved-repo heal; never blocks the caller."""
        handler = self._move_heal_handler
        if handler is None:
            return
        task = asyncio.create_task(
            self._run_move_heal(handler, project_id, project_path),
            name=f"move_heal_kick:{project_id}",
        )
        self._heal_tasks.add(task)
        task.add_done_callback(self._heal_tasks.discard)

    async def _run_move_heal(self, handler, project_id: str, project_path: str) -> None:
        """Execute the background heal, logging instead of raising."""
        try:
            healed = await handler(project_id, project_path)
        except Exception:
            logger.exception(
                "move_heal_kickoff_failed",
                project_id=project_id,
                repo=project_path,
            )
            return
        if healed:
            logger.info(
                "moved_repo_healed_on_read",
                project_id=project_id,
                repo=project_path,
            )

    async def _heal_moved_project_quietly(
        self, project_id: str, project_path: str,
    ) -> bool:
        """Await the moved-repo heal; report failures as "not healed"."""
        handler = self._move_heal_handler
        if handler is None:
            return False
        try:
            return bool(await handler(project_id, project_path))
        except Exception:
            logger.exception(
                "move_heal_failed",
                project_id=project_id,
                repo=project_path,
            )
            return False
