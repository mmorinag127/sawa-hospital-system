"""Adapt only the pinned 0.9.5 document assembly code at build time."""
import ast, re
from pathlib import Path
import shutil, importlib.metadata

src = Path(importlib.metadata.distribution("yomitoku").locate_file("yomitoku"))
dst = Path("runtime/yomitoku")


def save(f, s):
    p = dst / f
    p.parent.mkdir(exist_ok=True, parents=True)
    p.write_text(s)


def read(f):
    return (src / f).read_text()


for (
    f
) in "constants document_analyzer reading_order layout_analyzer ocr schemas".split():
    save(f + ".py", read(f + ".py"))
for d in ["utils", "export"]:
    for p in (src / d).glob("*.py"):
        save(p.relative_to(src), p.read_text())
shutil.copytree(src / "resource", dst / "resource", dirs_exist_ok=True)
save(
    "__init__.py",
    "from .text_recognizer import TextRecognizer\nfrom .document_analyzer import DocumentAnalyzer\nfrom .ocr import OCR\n",
)
save("core.py", Path(__file__).with_name("core.py").read_text())
save(
    "base.py",
    "from pydantic import BaseModel,Extra\nfrom .export import export_json\nclass BaseSchema"
    + read("base.py").split("class BaseSchema")[1].split("class BaseModule")[0],
)
for f in [
    "data/functions.py",
    "postprocessor/dbnet_postporcessor.py",
    "data/dataset.py",
]:
    s = (
        re.sub("^(import torch|from torch.*)$", "", read(f), flags=re.M)
        .replace("torch.Tensor", "np.ndarray")
        .replace(
            "torch.as_tensor(img, dtype=torch.float)",
            "np.asarray(img,dtype=np.float32)",
        )
        .replace(".cpu().detach().numpy()", "")
        .replace(".cpu().numpy()", "")
        .replace("ParseqDataset(Dataset)", "ParseqDataset")
    )
    s = re.sub(
        r"T.Compose\(.*?\n        \)",
        r"lambda im: (np.asarray(im,dtype=np.float32).transpose(2,0,1)/255-.5)/.5",
        s,
        flags=re.S,
    )
    save(f, "import numpy as np\n" + s)


class Rewrite(ast.NodeTransformer):
    def visit_If(self, node):
        if ast.unparse(node.test) == "self.infer_onnx":
            return node.body
        return self.generic_visit(node)


for name, kind in zip(
    ["layout_parser", "table_structure_recognizer", "text_detector", "text_recognizer"],
    ["layout", "table", "det", "rec"],
):
    f = name + ".py"
    tree = ast.parse(read(f))
    out = ["from .core import BaseModule", "import numpy as np"]
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            if node.name.endswith("Catalog"):
                continue
            node.body = [ast.parse("kind=" + repr(kind)).body[0]] + [
                n
                for n in node.body
                if isinstance(n, ast.FunctionDef)
                and n.name not in ["__init__", "convert_onnx"]
            ]
        elif isinstance(node, (ast.Import, ast.ImportFrom)) and any(
            t in ast.unparse(node)
            for t in [
                "torch",
                "onnx",
                ".base ",
                ".configs ",
                ".models ",
                ".postprocessor ",
            ]
        ):
            continue
        out.append(ast.unparse(Rewrite().visit(node)))
    s = (
        "\n".join(out)
        .replace(".numpy()", "")
        .replace("torch.tensor([w, h])[None].to(self.device)", "np.array([[w,h]])")
        .replace(".to(self.device)", "")
        .replace("torch.tensor(results[0])", "results[0]")
        .replace("torch.tensor(results[1])", "results[1]")
        .replace("torch.unsqueeze", "np.expand_dims")
        .replace("torch.cat", "np.concatenate")
        .replace("self.tokenizer.decode", "self.decode")
    )
    if "torch" in s:
        raise ValueError("unexpected native dependency: " + f)
    save(f, s + "\n")
