"""CPU inference for the fixed YomiToku 0.9.5 export. No network or native fallback."""

import hashlib

import json, numpy as np, onnxruntime as ort
from pathlib import Path
from types import SimpleNamespace as NS
from PIL import Image
from .postprocessor.dbnet_postporcessor import DBnetPostProcessor


def verified(path):
    manifest = json.loads((path.parent / "sha256.json").read_text())
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != manifest[path.name]:
            raise ValueError("OCR artifact integrity failure: " + path.name)
    return str(path)


class BaseModule:
    def __init__(self, *args, **kw):
        if kw.get("device", "cpu") not in ("cpu", None):
            raise ValueError("Only CPU ONNX execution is supported")
        path = Path(__file__).resolve().parent / "weights" / self.kind
        c = json.loads(Path(verified(path.with_suffix(".json"))).read_text())
        vis = c.get("visualize", {})
        if "font" in vis:
            vis["font"] = str(path.parent.parent / "resource/MPLUS1p-Medium.ttf")
        self._cfg = NS(data=NS(**c["data"]), visualize=NS(**vis))
        self.visualize = kw.get("visualize", False)
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        opts.inter_op_num_threads = 1
        opts.enable_cpu_mem_arena = False
        self.sess = (
            EarlyStop(path, opts)
            if self.kind == "rec"
            else ort.InferenceSession(
                verified(path.with_suffix(".onnx")),
                opts,
                providers=["CPUExecutionProvider"],
            )
        )
        if self.kind == "det":
            self.post_processor = DBnetPostProcessor(**c["params"])
        elif self.kind == "rec":
            self.tokens = c["tokens"]
            self.tokenizer = NS(
                eos_id=c["eos"], pad_id=c["pad"], bos_id=c["bos"], _itos=self.tokens
            )
        else:
            self.role = c["role"]
            self.label_mapper = dict(enumerate(c["category"]))
            self.thresh_score = c["threshold"]
            self.queries = c["queries"]

    def transforms(self, img):
        im = img.resize(tuple(self._cfg.data.img_size[::-1]), Image.Resampling.BILINEAR)
        return np.asarray(im, dtype=np.float32).transpose(2, 0, 1) / 255

    def postprocessor(self, p, size, threshold):
        logits = p["pred_logits"][0]
        scores = 1 / (1 + np.exp(-logits.ravel()))
        ix = np.argsort(-scores)[: self.queries]
        ix = ix[scores[ix] > threshold]
        b = p["pred_boxes"][0, ix // logits.shape[-1]]
        center, half = b[:, :2], b[:, 2:] / 2
        box = np.concatenate([center - half, center + half], axis=1)
        box *= np.tile(size, (1, 2))
        box = np.maximum(0, box)
        box[:, 2:] = np.minimum(box[:, 2:], size)
        return [dict(boxes=box, labels=ix % logits.shape[-1], scores=scores[ix])]

    def decode(self, p):
        ids = p.argmax(-1)
        # After EOS, discarded confidence values need no softmax.
        if len(ids):
            ends = np.where((ids == 0).any(1), (ids == 0).argmax(1) + 1, p.shape[1])
            p = p[:, : int(ends.max())]
        probs = p.max(-1)
        texts = []
        scores = []
        for row, prob in zip(ids.tolist(), probs):
            end = row.index(0) if 0 in row else len(row)
            texts.append("".join(self.tokens[i] for i in row[:end]))
            scores.append(float(prob[: end + 1].prod()))
        return texts, scores


class EarlyStop:
    """Keep batch-level EOS termination and one native refinement pass."""
    def __init__(self, path, opts):
        root = path.parent
        self.cfg = json.loads(Path(verified(path.with_suffix(".json"))).read_text())
        if self.cfg["refine"] != 1 or self.cfg["eos"] != 0:
            raise ValueError("Unsupported PARSeq export")
        self.hospital = False
        self.encoder, self.decoder = [
            ort.InferenceSession(
                verified(root / (name + ".onnx")),
                opts,
                providers=["CPUExecutionProvider"],
            )
            for name in ["encoder", "decoder"]
        ]

    def enable_hospital(self, adapter_sha):
        if (
            self.cfg.get("adapter_sha256") != adapter_sha
            or len(self.decoder.get_outputs()) != 2
        ):
            raise ValueError("Incompatible hospital OCR model")
        self.hospital = True

    def run(self, names, feed):
        c = self.cfg
        images = feed["input"]
        chunk = 16
        memory = np.concatenate(
            [
                self.encoder.run(None, {"input": images[i : i + chunk]})[0]
                for i in range(0, len(images), chunk)
            ],
            axis=0,
        )
        b = len(memory)
        n = c["steps"]
        ids = np.full((b, n), c["pad"], dtype=np.int64)
        ids[:, 0] = c["bos"]
        mask = np.triu(np.ones((n, n), dtype=bool), 1)
        pos = np.arange(n, dtype=np.int64)

        def decode(tokens, padding, indices, attention):
            outputs = self.decoder.run(
                None,
                dict(
                    memory=memory,
                    tokens=tokens,
                    padding=padding,
                    indices=indices,
                    mask=attention,
                ),
            )
            scores = outputs[0]
            if self.hospital and len(indices) == n:
                scores[:, 0, 0] = outputs[1]
            return scores

        parts = []
        for i in range(n):
            j = i + 1
            logits = decode(ids[:, :j], np.zeros((b, j), bool), pos[i:j], mask[i:j, :j])
            parts.append(logits.argmax(-1))
            if j < n:
                ids[:, j] = logits[:, 0].argmax(-1)
                if (ids == c["eos"]).any(1).all():
                    break
        logits = np.concatenate(parts, axis=1)
        # Match 0.9.5 integer row indexing exactly (not boolean indexing).
        mask[np.triu(np.ones((n, n), dtype=np.int64), 2)] = False
        for _ in range(c["refine"]):
            tokens = np.concatenate([ids[:, :1], logits[:, :-1]], axis=1)
            logits = decode(
                tokens,
                (tokens == c["eos"]).cumsum(1) > 0,
                pos,
                mask[:, : tokens.shape[1]],
            )
        # Match native TextRecognizer: all consumers receive probabilities.
        logits -= logits.max(-1, keepdims=True)
        np.exp(logits, out=logits)
        logits /= logits.sum(-1, keepdims=True)
        return [logits]
