import torch, json, types
from pathlib import Path
from yomitoku.text_recognizer import TextRecognizer

torch.set_num_threads(2)
torch.backends.mha.set_fastpath_enabled(False)
m = TextRecognizer(device="cpu", visualize=False).model.eval()
p = Path("split")
p.mkdir(exist_ok=True)
opts = dict(opset_version=17, dynamo=False)
im = torch.zeros((1, 3, 32, 800))
with torch.no_grad():
    mem = m.encode(im)
torch.onnx.export(
    m.encoder,
    im,
    str(p / "encoder.onnx"),
    input_names=["input"],
    output_names=["memory"],
    dynamic_axes={"input": {0: "batch"}, "memory": {0: "batch"}},
    **opts,
)


# Express the same attention using dynamic query and key lengths.
def attention(self, query, key, value, attn_mask=None, key_padding_mask=None, **kwargs):
    assert self.batch_first and key is value
    b = query.shape[0]
    h = self.num_heads
    d = self.head_dim
    w = self.in_proj_weight.chunk(3)
    bias = self.in_proj_bias.chunk(3)
    q, k, v = [
        torch.nn.functional.linear(x, weight, offset)
        .reshape(b, -1, h, d)
        .transpose(1, 2)
        for x, weight, offset in zip((query, key, value), w, bias)
    ]
    logits = (q * (d**-0.5)) @ k.transpose(-1, -2)
    if attn_mask is not None:
        logits = logits.masked_fill(attn_mask, float("-inf"))
    if key_padding_mask is not None:
        logits = logits.masked_fill(key_padding_mask[:, None, None, :], float("-inf"))
    out = (logits.softmax(-1) @ v).transpose(1, 2).reshape(b, -1, h * d)
    return self.out_proj(out), None


for layer in m.decoder.modules():
    if isinstance(layer, torch.nn.MultiheadAttention):
        layer.forward = types.MethodType(attention, layer)


class Decoder(torch.nn.Module):
    def __init__(self):
        super().__init__()
        self.net = m

    def forward(self, tokens, memory, padding, indices, mask):
        q = self.net.pos_queries.index_select(1, indices).expand(
            tokens.shape[0], -1, -1
        )
        return self.net.head(self.net.decode(tokens, memory, None, padding, q, mask))


assert len(m.decoder.layers) == 1
n = m.max_label_length + 1
args = (
    torch.ones(1, 4, dtype=torch.long),
    mem,
    torch.zeros(1, 4, dtype=torch.bool),
    torch.arange(3),
    torch.zeros(3, 4, dtype=torch.bool),
)
axes = {
    "tokens": {0: "batch", 1: "length"},
    "memory": {0: "batch"},
    "padding": {0: "batch", 1: "length"},
    "indices": {0: "queries"},
    "mask": {0: "queries", 1: "length"},
    "logits": {0: "batch", 1: "queries"},
}
torch.onnx.export(
    Decoder().eval(),
    args,
    str(p / "decoder.onnx"),
    input_names=list(axes)[:-1],
    output_names=["logits"],
    dynamic_axes=axes,
    **opts,
)
(p / "cfg.json").write_text(
    json.dumps(
        dict(
            bos=m.tokenizer.bos_id,
            pad=m.tokenizer.pad_id,
            eos=m.tokenizer.eos_id,
            steps=n,
            refine=m.refine_iters,
        )
    )
)
