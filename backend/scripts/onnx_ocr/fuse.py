from pathlib import Path
import onnx
from onnx import helper, numpy_helper

m = onnx.load("split/encoder.onnx")
g = m.graph
index = {n.name: n for n in g.node}
for i in range(12):
    pre = f"/blocks/blocks.{i}/attn/"
    assert numpy_helper.to_array(index[pre + "Constant_3"].attribute[0].t).item() == 8
    qkv = index[pre + "qkv/MatMul"]
    bias = index[pre + "qkv/Add"].input[0]
    assert bias.endswith(".qkv.bias")
    end = index[pre + "Reshape_1"]
    end.CopyFrom(
        helper.make_node(
            "Attention",
            [*qkv.input, bias],
            list(end.output),
            name=pre + "fused",
            domain="com.microsoft",
            num_heads=8,
        )
    )
needed = {o.name for o in g.output}
nodes = []
for n in reversed(g.node):
    if needed.intersection(n.output):
        needed.update(n.input)
        nodes.append(n)
del g.node[:]
g.node.extend(reversed(nodes))
m.opset_import.append(helper.make_opsetid("com.microsoft", 1))
onnx.checker.check_model(m)
onnx.save(m, "fused.onnx")
