import asyncio
import os
import sys

from .support import ADMIN, Case

WORKER = """
import asyncio,os
from urag import RAG
from urag.types import Options
from tests.support import Fake
from urag.connectors import Sample
class HangingPage(Sample):
    async def page(self,spec,since,token,external_id):
        if token:
            print("second_page",flush=True)
            await asyncio.Event().wait()
        return await super().page(spec,since,token,external_id)
class Hanging(Fake):
    async def embed(self,texts,*,background):
        print("model_entered",flush=True)
        await asyncio.Event().wait()
async def main():
    model = Fake() if os.environ["WORKER_MODE"]=="second_page" else Hanging()
    async with RAG(os.environ["WORKER_DSN"],models=[model],connectors={"sample":HangingPage()},options=Options(workers=1,
                 scheduler=False,tick=.05,lease_seconds=1),root=os.environ["WORKER_ROOT"]):
        await asyncio.Event().wait()
asyncio.run(main())
"""


class Restart(Case):
    async def interrupt(self, task, marker):
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            WORKER,
            env={
                **os.environ,
                "WORKER_DSN": self.dsn,
                "WORKER_ROOT": self.tmp.name,
                "WORKER_MODE": marker,
            },
            stdout=asyncio.subprocess.PIPE,
        )
        try:
            message = await asyncio.wait_for(proc.stdout.readline(), 10)
            self.assertEqual(message.decode().strip(), marker)
            self.assertEqual((await self.sdk.task(ADMIN, task))["status"], "running")
        finally:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()

    async def test_actual_kill_between_source_pages_resumes_without_duplicates(self):
        from urag.types import Source

        await self.sdk.jobs.stop()
        spec = Source(
            name="paginated",
            options={
                "documents": [
                    self.doc(str(i), text=f"星河差旅第{i}号").model_dump(mode="json") for i in range(33)
                ]
            },
        )
        source = await self.sdk.save_source(ADMIN, self.kb, spec)
        task = await self.sdk.sync(ADMIN, self.kb, source)
        await self.interrupt(task, "second_page")
        self.assertEqual((await self.sdk.task(ADMIN, task))["counts"], {"indexed": 32})
        self.assertIsNone((await self.sdk.source(ADMIN, self.kb, source))["cursor_value"])
        await self.instance(workers=1, lease_seconds=1)
        result = await self.done(task)
        self.assertEqual(result["attempts"], 2)
        self.assertEqual(result["counts"], {"indexed": 1, "skipped": 32})
        self.assertIsNotNone((await self.sdk.source(ADMIN, self.kb, source))["cursor_value"])
        self.assertEqual((await self.sdk.db.get("SELECT COUNT(*) n FROM er_edition"))["n"], 33)

    async def test_worker_process_loss_and_recovery(self):
        await self.sdk.jobs.stop()
        task = await self.sdk.import_texts(ADMIN, self.kb, [self.doc()])
        await self.interrupt(task, "model_entered")
        await self.instance(workers=1, lease_seconds=1)
        result = await self.done(task)
        self.assertEqual(result["attempts"], 2)
        self.assertEqual(len((await self.search())["evidence"]), 1)

    async def test_768_dimension_candidates(self):
        self.fake.dimension = 768
        from urag.types import Knowledge

        self.kb = (await self.sdk.create(ADMIN, Knowledge(name="pgvector", acl=["*"])))["id"]
        await self.push()
        exact = await self.search()
        self.assertEqual(len(exact["evidence"]), 1)
        self.assertEqual(self.sdk.stats.counts["dense_exact"], 1)
        self.assertIsNone(self.sdk.options.exact_max_chunks)
        self.sdk.options.exact_max_chunks = 1
        self.assertEqual(await self.search(), exact)
        self.assertEqual(self.sdk.stats.counts["dense_exact"], 2)
        self.sdk.options.exact_max_chunks = 0
        self.assertEqual(await self.search(), exact)
        self.assertEqual(self.sdk.stats.counts["dense_ann"], 0)
        self.assertEqual(self.sdk.stats.counts["ann_unavailable"], 1)
        self.assertEqual(self.sdk.stats.counts["exact_fallback"], 0)
        await self.push(self.doc("b", text="星河差旅补充"))
        self.sdk.options.exact_max_chunks = 1
        self.assertEqual(len((await self.search())["evidence"]), 2)
        self.assertEqual(self.sdk.stats.counts["ann_unavailable"], 2)
        self.sdk.options.exact_max_chunks = None
        self.assertEqual(len((await self.search())["evidence"]), 2)
        self.assertEqual(self.sdk.stats.counts["dense_exact"], 5)
