import hashlib
import json
import sys

import torch
from pathlib import Path
from omegaconf import OmegaConf
from yomitoku.layout_parser import LayoutParser
from yomitoku.table_structure_recognizer import TableStructureRecognizer
from yomitoku.text_detector import TextDetector
from yomitoku.text_recognizer import TextRecognizer
from importlib.metadata import version

assert version("yomitoku") == "0.9.5"
torch.set_num_threads(2)
torch.backends.mha.set_fastpath_enabled(False)
dest = Path("models")
dest.mkdir(exist_ok=True)
models = {
    "det": TextDetector,
    "layout": LayoutParser,
    "table": TableStructureRecognizer,
    "rec": TextRecognizer,
}


@torch.no_grad()
def export(name):
    x = models[name](device="cpu", visualize=False)
    cfg = OmegaConf.to_container(x._cfg, resolve=True)
    opts = {
        "visualize": cfg.get("visualize", {}),
        "data": cfg["data"],
        "repo": cfg["hf_hub_repo"],
    }
    if name == "rec":
        opts["tokens"] = x.tokenizer._itos
        (dest / "rec.json").write_text(json.dumps(opts, ensure_ascii=False))
        return
    elif name == "det":
        opts["params"] = cfg["post_process"]
    else:
        opts.update(
            category=cfg["category"],
            role=cfg.get("role", []),
            threshold=cfg["thresh_score"],
            queries=cfg["RTDETRTransformerv2"]["num_queries"],
        )
    out = dest / (name + ".onnx")
    dims = [256, 256] if name == "det" else cfg["data"]["img_size"]
    names = ["pred_logits", "pred_boxes"] if name in ("layout", "table") else ["output"]
    axes = {"input": {0: "batch"}, **{k: {0: "batch"} for k in names}}
    if name == "det":
        axes["input"].update({2: "height", 3: "width"})
    print(name, dims, opts["repo"], flush=True)
    torch.onnx.export(
        x.model,
        torch.randn(1, 3, *dims),
        str(out),
        opset_version=17,
        input_names=["input"],
        output_names=names,
        dynamic_axes=axes,
        dynamo=False,
    )
    with out.open("rb") as stream:
        opts["sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
    out.with_suffix(".json").write_text(json.dumps(opts, ensure_ascii=False))
    print("done", name, out.stat().st_size, flush=True)


if __name__ == "__main__":
    export(sys.argv[1])
