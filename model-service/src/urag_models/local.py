"""Independent embedding and ranking queues for both deployment modes."""

import asyncio
import itertools
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .weights import BGE, BGE_INT8, GTE, HOME, prepare


class Busy(Exception):
    pass


def cpu_threads(requested):
    # TORCH_THREADS is the combined compute budget for both CPU workers.
    budget = max(1, requested)
    if hasattr(os, "sched_getaffinity"):
        budget = min(budget, len(os.sched_getaffinity(0)))
    try:
        quota, period = Path("/sys/fs/cgroup/cpu.max").read_text().split()
        if quota != "max":
            budget = min(budget, max(1, int(quota) // int(period)))
    except (OSError, ValueError, ZeroDivisionError):
        pass
    return budget


class Engine:
    def __init__(self, reranker=BGE):
        if reranker not in (BGE, BGE_INT8):
            raise ValueError("unsupported MODEL_RERANKER")
        if reranker == BGE_INT8 and os.getenv("DEVICE", "cpu") != "cpu":
            raise ValueError("ONNX INT8 requires DEVICE=cpu")
        prepare()
        import torch
        from transformers import AutoModel, AutoModelForSequenceClassification, AutoTokenizer

        self.quantized = reranker == BGE_INT8
        self.torch = torch
        self.device = os.getenv("DEVICE", "cpu")
        requested = int(os.getenv("TORCH_THREADS", "4"))
        # Only one CPU microbatch runs at once. Either backend can use all
        # available cores without changing process-wide settings during inference.
        threads = cpu_threads(requested) if self.device == "cpu" else requested
        torch.set_num_threads(threads)
        self.models = {}
        for name, factory in (("gte", AutoModel), ("bge", AutoModelForSequenceClassification)):
            path = HOME / name
            tokenizer = AutoTokenizer.from_pretrained(path, local_files_only=True)
            if name == "bge" and reranker == BGE_INT8:
                from .int8 import load_int8

                self.models[name] = tokenizer, load_int8(path, threads=threads)
                continue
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
            self.models[name] = tokenizer, model
        if len(self.infer(["预热"])[0]) != 768 or len(self.infer(["预热"], "测试")) != 1:
            raise RuntimeError("warmup_failed")

    def infer(self, texts, query=None):
        tokenizer, model = self.models["gte" if query is None else "bge"]
        args = (
            (texts,)
            if query is None
            else (query if isinstance(query, list) else [query] * len(texts), texts)
        )
        if query is not None and self.quantized:
            # Stable token-length buckets keep the attention reduction shape
            # independent of companions. Tiny FP changes can cross rounding boundaries.
            encoded = tokenizer(*args, truncation=True, max_length=512, padding=False)
            buckets: dict[int, list[int]] = {}
            for pos, ids in enumerate(encoded["input_ids"]):
                buckets.setdefault(
                    next(w for w in (32, 48, 64, 96, 128, 192, 256, 384, 512) if len(ids) <= w), []
                ).append(pos)
            result = [0.0] * len(texts)
            for width, indices in buckets.items():
                rows = [{k: v[i] for k, v in encoded.items()} for i in indices]
                padded = tokenizer.pad(
                    rows, padding="max_length", max_length=width, return_tensors="pt"
                )
                logits = model(**padded).logits.float().flatten()
                if not self.torch.isfinite(logits).all():
                    raise ValueError("nonfinite")
                for i, score in zip(indices, logits.sigmoid().tolist(), strict=True):
                    result[i] = score
            return result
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


def batch_limit(query, reranker):
    if query:
        default = "4" if os.getenv("DEVICE", "cpu") == "cpu" else "16"
        return max(1, int(os.getenv("RERANK_BATCH", default)))
    return max(1, int(os.getenv("EMBED_BATCH", "16")))


def infer_live(engine, group):
    # The CPU executor may have waited behind a batch from the other queue.
    # Recheck cancellation at dispatch, before flattening a mixed batch.
    batch = [(f, t, q) for _, _, f, (t, q) in group if not f.cancelled()]
    if not batch:
        return [], []
    inputs = [x for _, t, _ in batch for x in t]
    queries = [q for _, t, q in batch for _ in t] if batch[0][2] else None
    result = engine.infer(inputs, queries)
    if len(result) != len(inputs):
        raise ValueError("invalid_batch")
    return batch, result


async def serve(engine, queue, reranker, executor=None):
    delay = max(0, min(20, float(os.getenv("MODEL_BATCH_WAIT_MS", "0")))) / 1000
    while True:
        first = await queue.get()
        group = [first]
        try:
            if first[2].cancelled():
                continue
            texts, query = first[3]
            size = batch_limit(query, reranker)
            count = len(texts)
            longest = max(map(len, texts)) + len(query or "")
            if count < size and delay and queue.empty():
                await asyncio.sleep(delay)
            held = []
            # Never block on an incompatible item. Restore unselected work with
            # its original age before the next await. Zero wait still drains backlog.
            while count < size and not queue.empty():
                other = queue.get_nowait()
                more, q = other[3]
                length = max(map(len, more)) + len(q or "")
                if (
                    bool(q) != bool(query)
                    or count + len(more) > size
                    or max(length, longest) > max(96, 2 * min(length, longest))
                ):
                    held.append(other)
                    continue
                group.append(other)
                longest = max(length, longest)
                count += len(more)
            for other in held:
                queue.task_done()
                queue.put_nowait(other)
            batch, result = await asyncio.get_running_loop().run_in_executor(
                executor, infer_live, engine, group
            )
            offset = 0
            for future, t, _ in batch:
                if not future.done():
                    future.set_result(result[offset : offset + len(t)])
                offset += len(t)
        except asyncio.CancelledError:
            for _, _, future, _ in group:
                future.cancel()
            raise
        except Exception:
            for _, _, future, _ in group:
                if not future.done():
                    future.set_exception(RuntimeError("inference_failed"))
        finally:
            for _ in group:
                queue.task_done()


class Local:
    embedding = GTE
    reranker = BGE
    dimension = 768

    def __init__(self):
        self.reranker = os.getenv("MODEL_RERANKER") or BGE

    async def __aenter__(self):
        engine = await asyncio.to_thread(Engine, self.reranker)
        self.counter = itertools.count()
        self.device = engine.device
        capacity = max(1, int(os.getenv("MODEL_QUEUE", "64")))
        self.queues: dict[str, asyncio.PriorityQueue] = {}
        self.executors: list[ThreadPoolExecutor] = []
        self.tasks = []
        for name in ("embed", "rerank"):
            queue: asyncio.PriorityQueue = asyncio.PriorityQueue(maxsize=capacity)
            if self.executors and self.device == "cpu":
                pool = self.executors[0]
            else:
                pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="urag-" + name)
                self.executors.append(pool)
            self.queues[name] = queue
            self.tasks.append(asyncio.create_task(serve(engine, queue, self.reranker, pool)))
        return self

    async def __aexit__(self, *args):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        for queue in self.queues.values():
            while not queue.empty():
                queue.get_nowait()[2].cancel()
                queue.task_done()
        await asyncio.gather(*(asyncio.to_thread(pool.shutdown) for pool in self.executors))

    async def health(self):
        return {
            "embedding": GTE,
            "reranker": self.reranker,
            "dimension": 768,
            "ready": all(not t.done() for t in self.tasks),
            "queued": sum(q.qsize() for q in self.queues.values()),
            "device": self.device,
        }

    async def embed(self, texts, *, background):
        return await self.predict(texts, background=background)

    async def rerank(self, query, texts):
        return await self.predict(texts, query)

    async def predict(self, texts, query=None, background=False):
        size = batch_limit(query, self.reranker)
        order = sorted(range(len(texts)), key=lambda i: len(texts[i]))
        outputs = [None] * len(texts)
        batches = []
        start = 0
        while start < len(order):
            end = start + 1
            cutoff = max(96, len(texts[order[start]]) * 2)
            while end < min(len(order), start + size) and len(texts[order[end]]) <= cutoff:
                end += 1
            batches.append(order[start:end])
            start = end
        # Reserve a bounded window atomically on the event loop. Cancel all
        # unconsumed futures on failure so no work survives an abandoned request.
        queue = self.queues["embed" if query is None else "rerank"]
        capacity = queue.maxsize
        for offset in range(0, len(batches), capacity):
            window = batches[offset : offset + capacity]
            if queue.qsize() + len(window) > capacity:
                raise Busy()
            futures = []
            try:
                for indices in window:
                    future = asyncio.get_running_loop().create_future()
                    futures.append(future)
                    priority = time.monotonic() + (0.5 if background else 0)
                    queue.put_nowait(
                        (priority, next(self.counter), future, ([texts[i] for i in indices], query))
                    )
                results = await asyncio.gather(*futures)
                for indices, values in zip(window, results, strict=True):
                    for index, value in zip(indices, values, strict=True):
                        outputs[index] = value
            finally:
                for pending in futures:
                    pending.cancel()
        return outputs
