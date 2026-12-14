"""CPU-only BGE encoder. Convert verified weights in private temporary storage."""

import tempfile
from pathlib import Path

import onnxruntime as ort
import torch
from onnxruntime.quantization import QuantType, quantize_dynamic
from transformers.modeling_outputs import SequenceClassifierOutput


class _Block(torch.nn.Module):
    def __init__(self, layers):
        super().__init__()
        self.layers = layers

    def forward(self, x, mask):
        for layer in self.layers:
            x = layer(x, attention_mask=mask)[0]
        return x


def _session(layers, width, options):
    # A single FP32 export exceeds the protobuf limit. Export four layers
    # at a time to bound peak memory, then discard both files.
    with tempfile.TemporaryDirectory() as directory:
        source = Path(directory) / "fp32.onnx"
        target = Path(directory) / "int8.onnx"
        torch.onnx.export(
            _Block(layers).eval(),
            (torch.zeros(2, 14, width), torch.zeros(2, 1, 14, 14)),
            str(source),
            input_names=["x", "mask"],
            output_names=["y"],
            opset_version=17,
            dynamic_axes={
                "x": {0: "batch", 1: "seq"},
                "mask": {0: "batch", 2: "seq", 3: "seq"},
                "y": {0: "batch", 1: "seq"},
            },
        )
        quantize_dynamic(str(source), str(target), weight_type=QuantType.QInt8)
        return ort.InferenceSession(str(target), options, providers=["CPUExecutionProvider"])


class Int8Reranker:
    def __init__(self, model):
        options = ort.SessionOptions()
        options.intra_op_num_threads = torch.get_num_threads()
        options.inter_op_num_threads = 1
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        self.embeddings = model.roberta.embeddings
        self.classifier = model.classifier
        layers = model.roberta.encoder.layer
        self.sessions = [
            _session(layers[i : i + 4], model.config.hidden_size, options)
            for i in range(0, len(layers), 4)
        ]

    def __call__(self, input_ids, attention_mask):
        hidden = self.embeddings(input_ids=input_ids).numpy()
        # Same additive padding mask as XLM-RoBERTa, for all attention heads.
        pad = (1.0 - attention_mask[:, None, None, :].float()) * torch.finfo(torch.float32).min
        mask = pad.expand(-1, 1, input_ids.shape[1], -1).contiguous().numpy()
        for session in self.sessions:
            hidden = session.run(None, {"x": hidden, "mask": mask})[0]
        return SequenceClassifierOutput(logits=self.classifier(torch.from_numpy(hidden)))
