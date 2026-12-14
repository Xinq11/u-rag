"""Single inference lane shared by embedded and standalone deployments."""

import asyncio
import itertools
import os
import time
from contextlib import suppress

from .weights import BGE, BGE_INT8, GTE, HOME, prepare


class Busy(Exception):
    pass


class Engine:
    def __init__(self, reranker=BGE):
        if reranker not in (BGE, BGE_INT8):
            raise ValueError("unsupported MODEL_RERANKER")
        if reranker == BGE_INT8 and os.getenv("DEVICE", "cpu") != "cpu":
            raise ValueError("ONNX INT8 requires DEVICE=cpu")
        prepare()
        import torch
        from transformers import AutoModel, AutoModelForSequenceClassification, AutoTokenizer

        self.torch = torch
        torch.set_num_threads(int(os.getenv("TORCH_THREADS", "4")))
        self.device = os.getenv("DEVICE", "cpu")
        self.models = {}
        for name, factory in (("gte", AutoModel), ("bge", AutoModelForSequenceClassification)):
            path = HOME / name
            tokenizer = AutoTokenizer.from_pretrained(path, local_files_only=True)
            model, info = factory.from_pretrained(
                path,
                local_files_only=True,
                use_safetensors=name == "bge",
                output_loading_info=True,
                weights_only=True,
            )
            if any("pooler" not in key for key in info["missing_keys"]):
                raise RuntimeError("missing_weights")
            model.eval().to(self.device)
            if self.device.startswith("cuda"):
                model.half()
            if name == "bge" and reranker == BGE_INT8:
                from .int8 import Int8Reranker

                model = Int8Reranker(model)
            self.models[name] = tokenizer, model
        if len(self.infer(["预热"])[0]) != 768 or len(self.infer(["预热"], "测试")) != 1:
            raise RuntimeError("warmup_failed")

    def infer(self, texts, query=None):
        tokenizer, model = self.models["gte" if query is None else "bge"]
        args = (texts,) if query is None else ([query] * len(texts), texts)
        batch = tokenizer(*args, truncation=True, padding=True, max_length=512, return_tensors="pt").to(
            self.device
        )
        with self.torch.inference_mode():
            out = model(**batch)
            if query is None:
                result = self.torch.nn.functional.normalize(out.last_hidden_state[:, 0].float(), dim=-1)
            else:
                result = out.logits.float().flatten().sigmoid()
            if not self.torch.isfinite(result).all():
                raise ValueError("nonfinite")
            return result.cpu().tolist()


async def serve(engine, queue):
    while True:
        _, _, future, args = await queue.get()
        try:
            if future.cancelled():
                continue
            result = await asyncio.to_thread(engine.infer, *args)
            if not future.done():
                future.set_result(result)
        except asyncio.CancelledError:
            future.cancel()
            raise
        except Exception:
            if not future.done():
                future.set_exception(RuntimeError("inference_failed"))
        finally:
            queue.task_done()


class Local:
    embedding = GTE
    reranker = BGE
    dimension = 768

    def __init__(self):
        self.reranker = os.getenv("MODEL_RERANKER") or BGE

    async def __aenter__(self):
        engine = await asyncio.to_thread(Engine, self.reranker)
        self.queue: asyncio.PriorityQueue[
            tuple[float, int, asyncio.Future, tuple[list[str], str | None]]
        ] = asyncio.PriorityQueue(maxsize=max(1, int(os.getenv("MODEL_QUEUE", "64"))))
        self.counter = itertools.count()
        self.task = asyncio.create_task(serve(engine, self.queue))
        self.device = engine.device
        return self

    async def __aexit__(self, *args):
        self.task.cancel()
        with suppress(asyncio.CancelledError):
            await self.task
        while not self.queue.empty():
            self.queue.get_nowait()[2].cancel()
            self.queue.task_done()

    async def health(self):
        return {
            "embedding": GTE,
            "reranker": self.reranker,
            "dimension": 768,
            "ready": not self.task.done(),
            "queued": self.queue.qsize(),
            "device": self.device,
        }

    async def embed(self, texts, *, background):
        return await self.predict(texts, background=background)

    async def rerank(self, query, texts):
        return await self.predict(texts, query)

    async def predict(self, texts, query=None, background=False):
        size = int(os.getenv("RERANK_BATCH" if query else "EMBED_BATCH", "16"))
        order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
        outputs = [None] * len(texts)
        start = 0
        while start < len(order):
            # Avoid padding a dozen short passages to the length of a single long one.
            end = start + 1
            cutoff = max(96, len(texts[order[start]]) * 2)
            while end < min(len(order), start + size) and len(texts[order[end]]) <= cutoff:
                end += 1
            indices = order[start:end]
            future = asyncio.get_running_loop().create_future()
            try:
                # A bounded head start for interactive work prevents starvation under sustained load.
                priority = time.monotonic() + (0.5 if background else 0)
                self.queue.put_nowait(
                    (priority, next(self.counter), future, ([texts[i] for i in indices], query))
                )
            except asyncio.QueueFull:
                raise Busy() from None
            for index, value in zip(indices, await future, strict=True):
                outputs[index] = value
            start = end
        return outputs
