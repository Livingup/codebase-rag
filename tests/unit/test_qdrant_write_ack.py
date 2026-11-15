from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from qdrant_client import AsyncQdrantClient, models

from codebase_rag.services.qdrant_storage.errors import QdrantOperationError
from codebase_rag.services.qdrant_storage.models import PointData
from codebase_rag.services.qdrant_storage.service import QdrantStorageService


class QdrantWriteAckTest(unittest.IsolatedAsyncioTestCase):
    def make_service(self):
        service = object.__new__(QdrantStorageService)
        service._initialized = True
        service._semaphore = asyncio.Semaphore(1)
        service._client = SimpleNamespace(upsert=AsyncMock(return_value=SimpleNamespace(status='completed')))
        service._config_manager = SimpleNamespace(config=SimpleNamespace(qdrant_storage=SimpleNamespace(
            collection=SimpleNamespace(name='test', dense_vector=SimpleNamespace(name='dense')),
            upsert_batch_size=2,
            scroll_batch_size=10,
        )))
        return service

    def points(self):
        return [PointData('demo.py','file','demo.py',f'description {i}','blob',[0.1,0.2]) for i in range(3)]

    async def test_all_batches_wait_for_ack_and_preserve_payload(self):
        service = self.make_service()
        self.assertTrue(await service.upsert_file_points('project', 'version', self.points()))
        calls = service._client.upsert.await_args_list
        self.assertEqual(len(calls), 2)
        self.assertEqual([len(c.kwargs['points']) for c in calls], [2,1])
        self.assertTrue(all(c.kwargs['wait'] is True for c in calls))
        self.assertEqual(calls[0].kwargs['points'][0].payload['project_id'], 'project')
        self.assertEqual(calls[0].kwargs['points'][0].payload['file_type'], 'text')

    async def test_any_batch_error_is_not_success(self):
        service = self.make_service()
        service._client.upsert.side_effect = [SimpleNamespace(status='completed'), RuntimeError('second batch failed')]
        with self.assertRaisesRegex(QdrantOperationError, 'second batch failed'):
            await service.upsert_file_points('project', 'version', self.points())

    async def test_replace_existing_removes_prior_knowledge_sets_for_same_version(self):
        service = self.make_service()
        client = AsyncQdrantClient(':memory:')
        await client.create_collection(
            'test',
            vectors_config={'dense': models.VectorParams(size=2, distance=models.Distance.COSINE)},
        )
        service._client = client

        old_points = [
            PointData('demo.py', 'file', 'demo.py', 'old desc 0', 'blob', [0.1, 0.2]),
            PointData('demo.py', 'file', 'demo.py', 'old desc 1', 'blob', [0.3, 0.4]),
        ]
        self.assertTrue(await service.upsert_file_points('project', 'version', old_points))

        new_points = [
            PointData('demo.py', 'file', 'demo.py', 'rewritten single desc', 'blob', [0.5, 0.6]),
        ]
        self.assertTrue(
            await service.upsert_file_points('project', 'version', new_points, replace_existing=True)
        )

        # Overwrite a second time to cover both lexicographical sha256 orderings.
        newer_points = [
            PointData('demo.py', 'file', 'demo.py', 'third rewrite desc a', 'blob', [0.7, 0.8]),
            PointData('demo.py', 'file', 'demo.py', 'third rewrite desc b', 'blob', [0.9, 1.0]),
        ]
        self.assertTrue(
            await service.upsert_file_points('project', 'version', newer_points, replace_existing=True)
        )

        readable = await service.get_file_points('project', 'version')
        self.assertEqual(
            [r.payload['business_description'] for r in readable],
            ['third rewrite desc a', 'third rewrite desc b'],
        )
        all_records, _ = await client.scroll(
            collection_name='test',
            scroll_filter=models.Filter(
                must=[
                    models.FieldCondition(key='project_id', match=models.MatchValue(value='project')),
                    models.FieldCondition(key='file_version_id', match=models.MatchValue(value='version')),
                ]
            ),
            with_payload=True,
        )
        self.assertEqual(len(all_records), 2)
        await client.close()
