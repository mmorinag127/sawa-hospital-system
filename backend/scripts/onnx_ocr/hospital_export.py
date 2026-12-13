"""Only the hospital backend packages its learned initial-EOS output."""

import importlib.util
from pathlib import Path
import onnx
import numpy as np
from onnx import helper, numpy_helper, TensorProto


def add_adapter(weights):
    spec = importlib.util.spec_from_file_location(
        "native_adapter", Path(__file__).with_name("native_adapter.py")
    )
    adapter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(adapter)
    tensors, meta = adapter._load_adapter(Path(__file__).with_name("adapter"))
    m = onnx.load("split/decoder.onnx")
    g = m.graph
    if g.node[-2].name != "/head/MatMul":
        raise ValueError("unexpected decoder output")
    hidden = g.node[-2].input[0]
    for k, t in tensors.items():
        g.initializer.append(numpy_helper.from_array(t.numpy(), name=k))
    g.initializer.append(
        numpy_helper.from_array(np.array(0, dtype=np.int64), name="first_pos")
    )
    g.node.extend(
        [
            helper.make_node("Gather", [hidden, "first_pos"], ["h0"], axis=1),
            helper.make_node("MatMul", ["h0", "eos_weight"], ["empty_raw"]),
            helper.make_node("Add", ["empty_raw", "eos_bias"], ["empty"]),
        ]
    )
    g.output.append(
        helper.make_tensor_value_info("empty", TensorProto.FLOAT, ["batch"])
    )
    onnx.checker.check_model(m)
    onnx.save(m, weights / "decoder.onnx")
    return {"adapter_sha256": adapter.ADAPTER_SHA256, "provenance": meta}
