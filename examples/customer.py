"""Run against the Compose API and DB. Creates and removes only its own sample KB."""

import asyncio
import json
import os
import secrets

import httpx

from evidentrag.sdk import RAG
from evidentrag.types import Identity, Options, Query


async def main():
    identities = json.loads(os.environ["RAG_IDENTITIES"])
    admin = next(k for k, v in identities.items() if v.get("admin"))
    employee = next(k for k, v in identities.items() if not v.get("admin"))
    reader = Identity(**identities[employee])
    auth = {"Authorization": "Bearer " + employee}
    async with httpx.AsyncClient(
        base_url=os.getenv("API_URL", "http://api:8000"),
        headers={"Authorization": "Bearer " + admin},
        trust_env=False,
        timeout=60,
    ) as http:

        async def request(method, path, **kwargs):
            response = await http.request(method, path, **kwargs)
            if response.is_error:
                raise RuntimeError(response.status_code, response.json().get("code"))
            if response.content:
                return response.json()

        async def wait(result):
            async with asyncio.timeout(180):
                while True:
                    task = await request("GET", "/tasks/" + result["task_id"])
                    if task["status"] not in ("pending", "running"):
                        print(task["kind"], task["status"], task["counts"])
                        if task["status"] != "succeeded":
                            raise RuntimeError(task["error"])
                        return
                    await asyncio.sleep(0.1)

        kb = (
            await request(
                "POST", "/kbs", json={"name": "星河演示-" + secrets.token_hex(6), "acl": ["d:ops"]}
            )
        )["id"]
        base = "/kbs/" + kb
        try:
            spec = {
                "name": "内部公告",
                "connector": "sample",
                "scope": "notice-",
                "schedule": {"mode": "interval", "seconds": 3600, "timezone": "Asia/Shanghai"},
                "options": {
                    "documents": [
                        {
                            "external_id": "notice-1",
                            "title": "餐厅",
                            "version": 1,
                            "text": "早餐在二楼食堂供应。",
                            "acl": ["u:owner"],
                            "metadata": {"private": "only"},
                        }
                    ]
                },
            }
            source = (await request("POST", base + "/sources", json=spec))["source_id"]
            path = f"{base}/sources/{source}"
            assert (await request("POST", path + "/test"))["ready"]
            await wait(await request("POST", path + "/sync", json={}))
            metadata = {
                "external_id": "travel-1",
                "version": 1,
                "title": "国内差旅",
                "acl": ["d:ops"],
                "format": "md",
                "link": "https://example.org/travel",
                "metadata": {"city": "上海"},
            }
            text = "# 国内差旅\n## 住宿标准\n上海出差住宿费每人每晚上限为八百元，凭发票报销。"
            await wait(
                await request(
                    "POST",
                    base + "/files",
                    data={"metadata": json.dumps(metadata)},
                    files={"file": ("travel.md", text.encode(), "text/markdown")},
                )
            )
            q = Query(kbs=[kb], query="去上海出差住酒店能报销多少钱？", filters={"city": "上海"})

            async def search():
                return await request("POST", "/search", headers=auth, json=q.model_dump())

            first = await search()
            hit = first["evidence"][0]
            assert first["status"] == "hit" and hit["location"]["heading"] == ["国内差旅", "住宿标准"]
            assert "八百元" in hit["text"] and hit["version"] == 1
            async with RAG(
                options=Options(workers=0, scheduler=False, cache_size=0), initialize=False
            ) as sdk:
                direct = await sdk.search(reader, q)
                assert direct == first, "SDK and HTTP evidence differ"
            print("SDK = HTTP", hit["location"], hit["score"])
            private = {"kbs": [kb], "query": "早餐在哪里？", "filters": {"private": "only"}}
            assert (await request("POST", "/search", json=private))["evidence"]
            assert not (await request("POST", "/search", headers=auth, json=private))["evidence"]
            revised = {**metadata, "text": text.replace("八百元", "九百元"), "version": 2}

            async def push():
                return await request(
                    "POST",
                    base + "/documents",
                    json=[revised],
                    headers={"Idempotency-Key": "travel-v2"},
                )

            accepted = await push()
            assert accepted == await push()
            await wait(accepted)
            assert "九百元" in (await search())["evidence"][0]["text"]
            await request(
                "DELETE", base + "/documents", params={"external_id": "travel-1", "version": 3}
            )
            assert (await search())["status"] == "no_evidence"
            print("withdrawal verified")
        finally:
            await request("DELETE", base)


if __name__ == "__main__":
    asyncio.run(main())
