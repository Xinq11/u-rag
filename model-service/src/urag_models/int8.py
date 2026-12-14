"""Build one CPU graph for the pinned XLM-RoBERTa reranker from verified tensors."""

import hashlib
import json
import os
import tempfile
from pathlib import Path

import numpy as np
import onnx
import onnxruntime as ort
import torch
from filelock import FileLock
from onnx import TensorProto as T
from onnx import helper as h
from onnx import numpy_helper
from safetensors import safe_open
from transformers.modeling_outputs import SequenceClassifierOutput

from .weights import BGE_INT8, FILES, valid


def export(source, folder, config):
    """Stream weights to external data. Never materialize the FP32 model or a >2 GB protobuf."""
    nodes: list = []
    initializers: list = []

    def op(kind, *args, **attrs):
        name = f"v{len(nodes)}"
        nodes.append(h.make_node(kind, list(args), [name], **attrs))
        return name

    def const(value):
        name = f"w{len(initializers)}"
        array = np.asarray(value)
        if array.nbytes < 65536:
            tensor = numpy_helper.from_array(array, name)
        else:
            offset = out.tell()
            out.write(memoryview(np.ascontiguousarray(array)).cast("B"))
            tensor = T(
                name=name,
                dims=list(array.shape),
                data_type=h.np_dtype_to_tensor_dtype(array.dtype),
                data_location=T.EXTERNAL,
            )
            for key, v in (("location", "weights.bin"), ("offset", offset), ("length", array.nbytes)):
                tensor.external_data.add(key=key, value=str(v))
        initializers.append(tensor)
        return name

    def weight(name):
        return const(source.get_tensor(name))

    def norm(x, key):
        return op(
            "LayerNormalization",
            x,
            weight(key + ".weight"),
            weight(key + ".bias"),
            epsilon=config["layer_norm_eps"],
        )

    def linear(x, key, quantized=True):
        weights = source.get_tensor(key + ".weight")
        if quantized:
            # One scale per output channel, one per input token. No reductions over
            # batch or sequence: even the padding of a longer neighbor is irrelevant.
            scale = np.maximum(np.max(np.abs(weights), axis=1), np.float32(1e-10)) / np.float32(127)
            matrix = const(np.rint(weights.T / scale).clip(-127, 127).astype(np.int8))
            if x not in activations:
                peak = op("ReduceMax", op("Abs", x), axes=[-1], keepdims=1)
                step = op("Div", op("Max", peak, const(np.float32(1e-10))), const(np.float32(127)))
                integer = op("Cast", op("Round", op("Div", x, step)), to=T.INT8)
                activations[x] = (integer, step)
            integer, step = activations[x]
            dot = op(
                "MatMulIntegerToFloat",
                integer,
                matrix,
                const(np.float32(1)),
                const(scale),
                domain="com.microsoft",
            )
            y = op("Mul", dot, step)
        else:
            y = op("MatMul", x, const(weights.T))
        return op("Add", y, weight(key + ".bias"))

    width = config["hidden_size"]
    heads = config["num_attention_heads"]
    dim = width // heads
    activations = {}
    with (folder / "weights.bin").open("wb") as out:
        prefix = "roberta.embeddings."
        token = op("Gather", weight(prefix + "word_embeddings.weight"), "input_ids")
        segment = const(source.get_tensor(prefix + "token_type_embeddings.weight")[0])
        position = op(
            "Add",
            op("CumSum", "attention_mask", const(np.int64(1))),
            const(np.int64(config["pad_token_id"])),
        )
        pos = op("Gather", weight(prefix + "position_embeddings.weight"), position)
        x = norm(op("Add", op("Add", token, segment), pos), prefix + "LayerNorm")
        pad = op("Sub", const(np.float32(1)), op("Cast", "attention_mask", to=T.FLOAT))
        mask = op("Mul", op("Unsqueeze", pad, const([1, 2])), const(np.float32(-1e4)))
        split, join = const([0, 0, heads, dim]), const([0, 0, width])
        for i in range(config["num_hidden_layers"]):
            base = f"roberta.encoder.layer.{i}."

            def project(name, axes, hidden=x, prefix=base):
                y = linear(hidden, prefix + "attention.self." + name)
                return op("Transpose", op("Reshape", y, split), perm=axes)

            q = project("query", [0, 2, 1, 3])
            k = project("key", [0, 2, 3, 1])
            v = project("value", [0, 2, 1, 3])
            scores = op("Div", op("MatMul", q, k), const(np.float32(dim**0.5)))
            attn = op("Softmax", op("Add", scores, mask), axis=-1)
            values = op("Transpose", op("MatMul", attn, v), perm=[0, 2, 1, 3])
            y = linear(op("Reshape", values, join), base + "attention.output.dense")
            x = norm(op("Add", x, y), base + "attention.output.LayerNorm")
            hidden = linear(x, base + "intermediate.dense")
            erf = op("Erf", op("Div", hidden, const(np.float32(2**0.5))))
            gelu = op(
                "Mul", op("Mul", hidden, const(np.float32(0.5))), op("Add", erf, const(np.float32(1)))
            )
            x = norm(op("Add", x, linear(gelu, base + "output.dense")), base + "output.LayerNorm")
        first = op("Gather", x, const(np.int64(0)), axis=1)
        x = op("Tanh", linear(first, "classifier.dense", False))
        logits = linear(x, "classifier.out_proj", False)
    inputs = [
        h.make_tensor_value_info(name, T.INT64, ["batch", "tokens"])
        for name in ("input_ids", "attention_mask")
    ]
    outputs = [h.make_tensor_value_info(logits, T.FLOAT, ["batch", 1])]
    graph = h.make_graph(nodes, "urag-bge", inputs, outputs, initializer=initializers)
    model = h.make_model(
        graph, opset_imports=[h.make_opsetid("", 17), h.make_opsetid("com.microsoft", 1)], ir_version=10
    )
    (folder / "model.onnx").write_bytes(model.SerializeToString())
    onnx.checker.check_model(str(folder / "model.onnx"))


def load_int8(path, *, threads=None):
    config = json.loads((path / "config.json").read_text())
    signature = repr(("fused", BGE_INT8, sorted(FILES.items()), onnx.__version__, ort.__version__))
    root = Path(os.getenv("INT8_CACHE") or Path.home() / ".cache" / "urag")
    folder = root / hashlib.sha256(signature.encode()).hexdigest()
    folder.mkdir(parents=True, exist_ok=True)
    files = ("model.onnx", "weights.bin")
    tag = folder / "checksums"
    with FileLock(str(folder / "build.lock")):
        sums = tag.read_text().split() if tag.exists() else []
        if len(sums) != len(files) or not all(
            valid(folder / k, v) for k, v in zip(files, sums, strict=True)
        ):
            with tempfile.TemporaryDirectory(dir=folder) as tmp:
                staging = Path(tmp)
                with safe_open(path / "model.safetensors", framework="numpy") as weights:
                    export(weights, staging, config)
                sums = []
                for name in files:
                    with (staging / name).open("rb") as f:
                        sums.append(hashlib.file_digest(f, "sha256").hexdigest())
                    (staging / name).replace(folder / name)
                (staging / tag.name).write_text(" ".join(sums))
                (staging / tag.name).replace(tag)
        return Int8Reranker(folder / "model.onnx", threads=threads)


class Int8Reranker:
    def __init__(self, path, *, threads=None):
        options = ort.SessionOptions()
        options.intra_op_num_threads = threads or torch.get_num_threads()
        options.inter_op_num_threads = 1
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        self.session = ort.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])

    def __call__(self, input_ids, attention_mask):
        (logits,) = self.session.run(
            None, dict(input_ids=input_ids.numpy(), attention_mask=attention_mask.numpy())
        )
        return SequenceClassifierOutput(logits=torch.from_numpy(logits))
