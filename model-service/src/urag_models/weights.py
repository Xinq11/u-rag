"""Fetch only pinned artifacts. No model code or pickle is executed here."""

import argparse
import hashlib
import http.client
import json
import os
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

GTE = "gte-zh-cls-1ee1866e-v1"
BGE = "bge-v2-m3-d9e3e081-v1"
BGE_INT8 = BGE + "-ort-int8-v1"
HOME = Path(os.getenv("MODEL_DIR", "/models"))
FILES = json.loads(Path(__file__).with_name("models.json").read_text())
BASE = {
    "gte": [
        "https://www.modelscope.cn/models/iic/nlp_gte_sentence-embedding_chinese-base/resolve/v1.1.0"
    ],
    "bge": [
        "https://www.modelscope.cn/models/BAAI/bge-reranker-v2-m3/resolve/master",
        "https://huggingface.co/BAAI/bge-reranker-v2-m3/resolve/953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e",
    ],
}


def valid(path, sha):
    if not path.is_file():
        return False
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest() == sha


WEIGHTS = {"pytorch_model.bin": 204566527, "model.safetensors": 2271071852}
STEP = 8 * 1024 * 1024


def fetch(urls, part=None):
    for attempt in range(5):
        req = urllib.request.Request(urls[attempt % len(urls)])
        if part:
            start, end, total = part
            req.add_header("Range", f"bytes={start}-{end}")
        try:
            with urllib.request.urlopen(req, timeout=45) as response:
                if part and response.headers.get("Content-Range") != f"bytes {start}-{end}/{total}":
                    raise ValueError("range mismatch")
                limit = end - start + 1 if part else 32 * 1024 * 1024
                data = response.read(limit + 1)
                if (part and len(data) != limit) or len(data) > limit:
                    raise ValueError("length mismatch")
                return data
        except (OSError, ValueError, http.client.HTTPException):
            if attempt == 4:
                raise RuntimeError("download_failed: retry to resume") from None
            time.sleep(2**attempt)


def download_file(path, urls, sha):
    total = WEIGHTS.get(path.name)
    tmp = path.with_suffix(".part")
    if not total:
        tmp.write_bytes(fetch(urls))
    else:
        # Bounded parallel reads; only a contiguous prefix is ever durable.
        start = tmp.stat().st_size if tmp.exists() else 0
        with tmp.open("ab") as f, ThreadPoolExecutor(max_workers=3) as pool:
            while start < total:
                spans = [
                    (i, min(i + STEP, total) - 1, total)
                    for i in range(start, min(start + 3 * STEP, total), STEP)
                ]
                for data in pool.map(lambda span: fetch(urls, span), spans):
                    f.write(data)
                    start += len(data)
                f.flush()
                print(path.name, start, "/", total, flush=True)
    if not valid(tmp, sha):
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"checksum_mismatch: {path.name}")
    tmp.replace(path)


def prepare(download=False):
    for rel, sha in FILES.items():
        path = HOME / rel
        if valid(path, sha):
            continue
        if not download:
            raise RuntimeError(f"model_missing_or_invalid: {rel}")
        path.parent.mkdir(parents=True, exist_ok=True)
        print("Fetching", rel, flush=True)
        urls = [f"{base}/{path.name}" for base in BASE[rel.split("/")[0]]]
        download_file(path, urls, sha)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--download", action="store_true")
    prepare(parser.parse_args().download)
    print("Verified", GTE, BGE)
