"""No HTTP API process is needed. Reuses the inference service."""

import asyncio
import os
import secrets
from contextlib import AsyncExitStack

from evidentrag.sdk import RAG
from evidentrag.types import Identity, Knowledge, Query, Text


async def main():
    admin = Identity(tenant="demo", user="owner", admin=True)
    reader = Identity(tenant="demo", user="reader", departments=["ops"])
    async with AsyncExitStack() as stack:
        models = None
        if os.getenv("USE_LOCAL") == "1":
            from evidentrag.local import Local

            models = [await stack.enter_async_context(Local())]
        rag = await stack.enter_async_context(RAG(models=models))
        kb = await rag.create(admin, Knowledge(name="员工手册-" + secrets.token_hex(6), acl=["d:ops"]))
        try:
            doc = Text(
                external_id="leave",
                title="年假",
                version=1,
                text="连续工作满十二个月即可申请带薪年假。",
            )
            task = await rag.import_texts(admin, kb["id"], [doc])
            assert (await rag.wait(admin, task))["status"] == "succeeded"
            result = await rag.search(reader, Query(kbs=[kb["id"]], query="工作多久能休年假？"))
            assert result["status"] == "hit"
            print(result["evidence"][0]["location"], result["evidence"][0]["score"])
        finally:
            await rag.delete_kb(admin, kb["id"])


if __name__ == "__main__":
    asyncio.run(main())
