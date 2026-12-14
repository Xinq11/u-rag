import json
import secrets

import httpx

from urag.types import Query
from urag_server.api import create_app

from .support import ADMIN, READER, Case


class HTTP(Case):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.keys = [secrets.token_urlsafe(24) for _ in range(2)]
        self.app = create_app(self.sdk, identities=dict(zip(self.keys, [ADMIN, READER], strict=True)))
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test"
        )
        self.addAsyncCleanup(self.client.aclose)
        self.base = f"/kbs/{self.kb}"
        self.admin = {"Authorization": "Bearer " + self.keys[0]}
        self.reader = {"Authorization": "Bearer " + self.keys[1]}

    async def test_auth_errors_and_redaction(self):
        c = self.client
        self.assertEqual((await c.get("/kbs")).status_code, 401)
        self.assertEqual((await c.get("/kbs", headers=self.reader)).status_code, 403)
        r = await c.post("/search", json={"query": "SECRET", "tenant": "test"}, headers=self.reader)
        self.assertEqual(r.status_code, 422)
        self.assertNotIn("SECRET", r.text)
        self.assertIn("x-request-id", r.headers)
        r = await c.get("/kbs?limit=201", headers=self.admin)
        self.assertEqual(r.json()["code"], "invalid_page")
        self.assertEqual((await c.get("/health")).status_code, 200)
        self.assertIn("/search", (await c.get("/openapi.json")).json()["paths"])
        self.sdk.options.max_request = 16
        self.assertEqual(
            (await c.post("/search", json={"query": "x" * 128}, headers=self.admin)).status_code, 413
        )

    async def test_file_and_search_match_sdk(self):
        doc = self.doc().model_dump(exclude={"text"})
        r = await self.client.post(
            self.base + "/files",
            data={"metadata": json.dumps(doc)},
            files={"file": ("doc.txt", self.doc().text.encode(), "text/plain")},
            headers=self.admin,
        )
        self.assertEqual(r.status_code, 202, r.text)
        task = r.json()["task_id"]
        await self.done(task)
        self.assertEqual(
            (await self.client.get("/tasks/" + task, headers=self.admin)).json()["total"], 1
        )
        body = Query(kbs=[self.kb], query="星河差旅")
        result = await self.client.post("/search", json=body.model_dump(), headers=self.reader)
        self.assertEqual(result.json(), await self.sdk.search(READER, body))
        self.assertEqual(result.json()["evidence"][0]["lexical_coverage"], 1.0)
        self.assertEqual(result.json()["evidence"][0]["missing_terms"], [])
        removed = await self.client.delete(
            self.base + "/documents?external_id=a&version=2", headers=self.admin
        )
        self.assertEqual(removed.json()["status"], "deleted")
        self.assertEqual((await self.search())["evidence"], [])

    async def test_source_and_history(self):
        c = self.client
        c.headers.update(self.admin)
        r = await c.post(
            self.base + "/sources",
            json={
                "name": "s",
                "schedule": {"mode": "webhook"},
                "options": {"documents": [self.doc().model_dump(mode="json")]},
            },
        )
        url = self.base + "/sources/" + r.json()["source_id"]
        self.assertTrue((await c.post(url + "/test")).json()["ready"])
        task = (await c.post(url + "/webhook", json={}, headers={"Idempotency-Key": "test"})).json()[
            "task_id"
        ]
        await self.done(task)
        self.assertEqual((await c.get(self.base + "/tasks")).json()[0]["id"], task)
        self.assertEqual((await c.get("/tasks/" + task + "/items")).json()[0]["status"], "indexed")
        self.assertEqual((await c.delete(url)).status_code, 204)
        self.assertFalse((await self.search())["evidence"])

    async def test_full_management_contract(self):
        c = self.client
        c.headers.update(self.admin)
        created = await c.post("/kbs", json={"name": "运营", "acl": ["*"]})
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(created.json()["token_count"], 0)
        self.assertEqual(created.json()["partition"], "dedicated")
        kb = created.json()["id"]
        base = f"/kbs/{kb}"
        self.assertEqual(len((await c.get("/kbs?limit=1&offset=1")).json()), 1)
        self.assertTrue((await c.get(base)).json()["enabled"])
        self.assertFalse((await c.patch(base, json={"enabled": False})).json()["enabled"])
        self.assertEqual(
            (await c.post("/search", json={"kbs": [kb], "query": "星河"})).status_code, 403
        )
        await c.patch(base, json={"enabled": True})
        first = (await c.post(base + "/documents", json=[self.doc().model_dump()])).json()
        await self.done(first["task_id"])
        acl = (
            await c.put(
                base + "/documents/permissions",
                json={"external_id": "a", "version": 2, "acl": ["u:mgr"]},
            )
        ).json()
        await self.done(acl["task_id"])
        doc = (await c.get(base + "/documents?external_id=a")).json()[0]
        self.assertTrue(doc["searchable"])
        self.assertEqual(doc["searchable_version"], 2)
        history = base + f"/documents/{doc['id']}/versions"
        self.assertEqual([e["active"] for e in (await c.get(history)).json()], [True, False])
        await self.done((await c.post(base + "/rebuild", json={})).json()["task_id"])
        await c.delete(base + "/documents?external_id=a&version=3")
        self.assertTrue(all(not e["active"] for e in (await c.get(history)).json()))
        self.assertIn("originals", (await c.post(base + "/collect")).json())
        self.assertIn("queue", (await c.get("/metrics")).json())
        spec = {"name": "手动"}
        src = (await c.post(base + "/sources", json=spec)).json()["source_id"]
        url = base + "/sources/" + src
        await self.done((await c.post(url + "/sync", json={})).json()["task_id"])
        self.assertIsNotNone((await c.get(url)).json()["last_success"])
        self.assertEqual((await c.put(url, json={**spec, "enabled": False})).json()["source_id"], src)
        self.assertFalse((await c.get(base + "/sources")).json()[0]["enabled"])
        self.assertEqual((await c.post(url + "/sync", json={})).json()["code"], "source_paused")
        self.assertEqual((await c.delete(base)).status_code, 204)
        self.assertEqual((await c.get(base)).status_code, 404)

    async def test_cancel_retry_and_structured_logs(self):
        c = self.client
        c.headers.update(self.admin)
        await self.sdk.jobs.stop()
        events = []
        self.sdk.stats.observer = events.append
        body = [self.doc(text="PRIVATE-DOCUMENT").model_dump()]
        task = (await c.post(self.base + "/documents", json=body)).json()["task_id"]
        url = "/tasks/" + task
        self.assertEqual((await c.post(url + "/cancel")).json()["status"], "cancelled")
        retry = (await c.post(url + "/retry")).json()["task_id"]
        await self.instance(workers=1)
        await self.done(retry)
        hit = await c.post("/search", json={"kbs": [self.kb], "query": "PRIVATE-DOCUMENT"})
        self.assertEqual(hit.json()["status"], "hit")
        records = json.dumps(events)
        self.assertNotIn("PRIVATE-DOCUMENT", records)
        self.assertNotIn(self.keys[0], records)
        self.assertIn(hit.headers["x-request-id"], records)

    async def test_chunks_are_bounded_without_length(self):
        self.sdk.options.max_request = 32

        async def send():
            yield b'{"query":"'
            yield b"X" * 40
            yield b'"}'

        result = await self.client.post(
            "/search", headers={**self.reader, "content-type": "application/json"}, content=send()
        )
        self.assertEqual(result.status_code, 413, result.text)
        self.assertEqual(result.json()["code"], "request_too_large")

    async def test_injected_authenticator_rechecks_current_session(self):
        from urag.types import Identity

        current = READER

        async def resolve(token):
            if token == self.keys[1]:
                return current

        service = create_app(self.sdk, identities={}, authenticate=resolve)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=service), base_url="http://test", headers=self.reader
        ) as client:
            await self.push()
            q = {"kbs": [self.kb], "query": "星河差旅"}
            first = await client.post("/search", json=q)
            self.assertEqual(first.json()["status"], "hit")
            current = Identity(tenant=READER.tenant, user=READER.user, revision="2")
            self.assertEqual((await client.post("/search", json=q)).status_code, 403)
            current = None
            self.assertEqual((await client.post("/search", json=q)).status_code, 401)

    async def test_model_budget_includes_auth_and_search_queue(self):
        import asyncio

        from urag.inference import Remote

        await self.push()
        self.sdk.options.request_seconds = 2
        self.sdk.options.model_seconds = 10
        calls = []

        async def respond(request):
            calls.append((request.url.path, request.headers.get("X-URAG-Timeout-Ms")))
            if request.url.path == "/embed":
                await asyncio.sleep(0.05)
                return httpx.Response(200, json={"model": self.fake.embedding, "vectors": [[1] * 8]})
            return httpx.Response(200, json={"model": self.fake.reranker, "scores": [0.9]})

        remote = Remote(embedding=self.fake.embedding, dimension=8, reranker=self.fake.reranker)
        await remote.close()
        remote.client = httpx.AsyncClient(
            transport=httpx.MockTransport(respond), base_url="http://models"
        )
        self.addAsyncCleanup(remote.close)
        self.sdk.inference.models[self.fake.embedding] = remote
        gate = self.sdk.searcher.gate = asyncio.Semaphore(0)

        async def authenticate(token):
            await asyncio.sleep(0.1)
            asyncio.get_running_loop().call_later(0.1, gate.release)
            return READER

        api = create_app(self.sdk, identities={}, authenticate=authenticate)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api), base_url="http://test"
        ) as client:
            response = await client.post(
                "/search", json={"query": "星河差旅", "kbs": [self.kb]}, headers=self.reader
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([path for path, _ in calls], ["/embed", "/rerank"])
        first, second = [int(ms or 0) for _, ms in calls]
        self.assertTrue(0 < second < first <= 1810, calls)
        self.assertGreaterEqual(first - second, 45)

    async def test_http_deadline_and_overload(self):
        import asyncio

        self.sdk.options.request_seconds = 0.1

        async def slow_health():
            await asyncio.Event().wait()

        self.sdk.health = slow_health
        self.assertEqual((await self.client.get("/health")).status_code, 504)
        self.sdk.options.http_concurrency = 1
        service = create_app(self.sdk, identities={})
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=service), base_url="http://test"
        ) as client:
            started = asyncio.Event()
            release = asyncio.Event()

            async def slow():
                started.set()
                await release.wait()
                return {"ready": True, "database": True, "models": {}}

            self.sdk.options.request_seconds = 3
            self.sdk.health = slow
            req = asyncio.create_task(client.get("/health"))
            try:
                await asyncio.wait_for(started.wait(), 2)
                self.assertEqual((await client.get("/health")).status_code, 429)
            finally:
                release.set()
                await req
