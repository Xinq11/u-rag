from pathlib import Path

from examples.pg_feed import PostgresFeed
from urag.types import Error, Knowledge, Source

from .support import ADMIN, OTHER, Case


class FeedIntegration(Case):
    async def test_scoped_sql_connector(self):
        sdk = self.sdk
        sdk.syncer.connectors[(ADMIN.tenant, "database")] = PostgresFeed(self.dsn, page_size=1)
        self.addAsyncCleanup(sdk.syncer.connectors[(ADMIN.tenant, "database")].close)
        spec = Source(name="source", connector="database", scope="rule-")
        other = (await sdk.create(OTHER, Knowledge(name="outside", acl=["*"])))["id"]
        with self.assertRaisesRegex(Error, "unknown_connector"):
            await sdk.save_source(OTHER, other, spec)
        async with sdk.db.pool.connection() as c:
            await c.execute((Path(__file__).parents[1] / "examples/feed.sql").read_text())
        source = await sdk.save_source(ADMIN, self.kb, spec)
        self.assertTrue((await sdk.test_source(ADMIN, self.kb, source))["ready"])
        result = await self.done(await sdk.sync(ADMIN, self.kb, source))
        self.assertEqual(result["total"], 2)
        self.assertTrue((await self.search())["evidence"])
        self.assertFalse((await self.search("合同"))["evidence"])
        async with sdk.db.pool.connection() as c:
            await c.execute("""INSERT INTO kb_feed(external_id,title,body,grants,deleted) VALUES
                ('rule-1','员工手册','','{}',true),('rule-2','合同','合同保存五年','{d:ops}',false)""")
        state = await self.done(await sdk.sync(ADMIN, self.kb, source))
        self.assertEqual(state["counts"], {"deleted": 1, "indexed": 1})
        self.assertFalse((await self.search())["evidence"])
        self.assertTrue((await self.search("合同"))["evidence"])
        self.assertEqual((await sdk.source(ADMIN, self.kb, source))["cursor_value"], "4")
