"""Fail closed on an old base, training stack, or incomplete export."""

import importlib.util

for name in ("torch", "torchvision", "onnx", "timm", "huggingface_hub", "safetensors"):
    if importlib.util.find_spec(name) is not None:
        raise RuntimeError("Unexpected runtime dependency: " + name)
from yomitoku import DocumentAnalyzer

analyzer = DocumentAnalyzer(configs={}, device="cpu", visualize=False)
if analyzer.text_recognizer.sess.decoder.get_providers() != ["CPUExecutionProvider"]:
    raise RuntimeError("Missing ONNX CPU provider")
