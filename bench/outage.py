"""Real service interruption drill, only for a dedicated Compose project.

The script does not control Docker. Stop and restart the models container from a
second terminal at the prompts. Only the KB created by this run is removed.
"""

import asyncio
import json
import os
import secrets

import httpx


async def main():
    users = json.loads(os.environ["RAG_IDENTITIES"])
    token = next(key for key, user in users.items() if user.get("admin") and user.get("search", True))
    async with httpx.AsyncClient(
        base_url=os.getenv("API_URL", "http://api:8000"),
        timeout=60,
        headers={"Authorization": "Bearer " + token},
        trust_env=False,
    ) as api:

        async def readiness(ready):
            async with asyncio.timeout(300):
                while True:
                    response = await api.get("/health")
                    state = response.json()
                    assert state["database"]
                    if state["ready"] == ready:
                        assert response.status_code == (200 if ready else 503)
                        return
                    await asyncio.sleep(0.5)

        async def post(url, body=None):
            return (await api.post(url, json=body)).raise_for_status().json()

        async def wait(accepted, expected):
            async with asyncio.timeout(180):
                while True:
                    task = (await api.get("/tasks/" + accepted["task_id"])).raise_for_status().json()
                    if task["status"] not in ("pending", "running"):
                        assert task["status"] == expected, task["error"]
                        return task["id"]
                    await asyncio.sleep(0.1)

        await readiness(True)
        kb = (await post("/kbs", {"name": "离线演练-" + secrets.token_hex(8), "acl": ["*"]}))["id"]
        base = "/kbs/" + kb
        doc = {
            "external_id": "archive",
            "title": "档案管理",
            "text": "云杉合同档案由法务部保管十年。",
            "version": 1,
        }
        query = {"kbs": [kb], "query": "云杉合同档案", "min_score": 0.0}
        try:
            await wait(await post(base + "/documents", [doc]), "succeeded")
            print("stop models now", flush=True)
            await readiness(False)
            doc.update(version=2, text="云杉合同档案由运营部保管五年。")
            failed = await wait(await post(base + "/documents", [doc]), "failed")
            result = await post("/search", query)
            assert result["status"] == "degraded"
            assert all(
                any(reason.startswith(stage) for reason in result["reasons"])
                for stage in ("query_embed", "rerank")
            )
            assert result["evidence"][0]["version"] == 1
            assert "法务部" in result["evidence"][0]["text"]
            print("previous edition available", result["reasons"], flush=True)
            print("restart models now", flush=True)
            await readiness(True)
            restored = await post("/search", query)
            assert restored["status"] == "hit" and restored["evidence"][0]["scoring"] == "sigmoid"
            await wait(await post("/tasks/" + failed + "/retry"), "succeeded")
            result = await post("/search", query)
            assert result["status"] == "hit" and result["evidence"][0]["version"] == 2
            assert result["evidence"][0]["text"] == doc["text"]
            print("real model recovery and retry verified", flush=True)
        finally:
            (await api.delete(base)).raise_for_status()


if __name__ == "__main__":
    asyncio.run(main())
