"""Local, opt-in Chinese embeddings plus deterministic literal retrieval."""
import hashlib
import math
import os
import re
import tempfile
import unicodedata
from functools import lru_cache
from importlib.util import find_spec
from pathlib import Path

import httpx

MODEL = "Xenova/bge-small-zh-v1.5"
REVISION = "75c43b069aac4d136ba6bc1122f995fedcfd2781"
FILES = {
    "tokenizer.json": "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26",
    "onnx/model_quantized.onnx": "15b717c382bcb518ba457b93ea6850ede7f4f1cd8937454aa06972366cd19bcc",
}


def model_dir():
    return Path(os.getenv("CONTEXTMESH_MODEL_DIR", "~/.cache/contextmesh/bge-small-zh-v1.5")).expanduser()


def verified(path, expected):
    return path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == expected


def dependencies_present():
    return all(find_spec(package) for package in ("numpy", "onnxruntime", "tokenizers"))


def install_model():
    if not dependencies_present():
        raise RuntimeError('请先在源码目录运行 pip install ".[semantic]"。')
    target = model_dir()
    target.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target) as staging:
        for name, expected in FILES.items():
            dest = target / Path(name).name
            if verified(dest, expected):
                continue
            temp = Path(staging) / dest.name
            url = f"https://huggingface.co/{MODEL}/resolve/{REVISION}/{name}"
            try:
                with httpx.stream("GET", url, follow_redirects=True, timeout=90) as response:
                    response.raise_for_status()
                    with temp.open("wb") as output:
                        for block in response.iter_bytes():
                            output.write(block)
            except httpx.HTTPError as exc:
                raise RuntimeError(f"下载 {name} 失败，请检查 Hugging Face 连接后重试。") from exc
            if not verified(temp, expected):
                raise ValueError(f"{name} 校验失败，已取消安装。")
            temp.replace(dest)
    encoder.cache_clear()
    encoder().vector("安装验证")
    return target


class Encoder:
    def __init__(self, directory):
        try:
            import numpy
            import onnxruntime
            from tokenizers import Tokenizer
        except ImportError as exc:
            raise RuntimeError('请安装语义检索依赖，运行 pip install ".[semantic]"。') from exc
        self.np = numpy
        self.tokenizer = Tokenizer.from_file(str(directory / "tokenizer.json"))
        self.tokenizer.enable_truncation(max_length=512)
        self.tokenizer.no_padding()
        config = onnxruntime.SessionOptions()
        config.intra_op_num_threads = 2
        config.log_severity_level = 3
        self.session = onnxruntime.InferenceSession(
            str(directory / "model_quantized.onnx"), config, providers=["CPUExecutionProvider"])
        self.document = lru_cache(maxsize=4096)(self.vector)

    def vector(self, text):
        tokens = self.tokenizer.encode(text)
        features = {"input_ids": tokens.ids, "attention_mask": tokens.attention_mask,
                    "token_type_ids": tokens.type_ids}
        inputs = {key: self.np.asarray([value], dtype="int64") for key, value in features.items()}
        cls = self.session.run(["last_hidden_state"], inputs)[0][0, 0]
        return cls / max(self.np.linalg.norm(cls), 1e-12)


@lru_cache(maxsize=1)
def encoder():
    directory = model_dir()
    if not dependencies_present() or not (directory / "model_quantized.onnx").exists():
        return None
    for name, expected in FILES.items():
        if not verified(directory / Path(name).name, expected):
            raise RuntimeError("本地模型文件不完整，请重新运行 contextmesh setup-model。")
    return Encoder(directory)


def normalize(text):
    return unicodedata.normalize("NFKC", text).casefold().strip()


def terms(text):
    words = set()
    for chunk in re.findall(r"[\u3400-\u9fff]+|[a-z0-9]+", text):
        if len(chunk) <= 2 or chunk.isascii():
            words.add(chunk)
        else:
            words.update(chunk[i:i+2] for i in range(len(chunk)-1))
    return words


def rank(query, records, model, limit=5):
    """Retrieve candidates only. A score is never a scope or approval decision."""
    text = normalize(query)
    if not text:
        return []
    tokens = terms(text)
    query_vector = model.vector(query) if model and records else None
    hits = []
    for record in records:
        doc = record["topic"] + " " + record["decision"]
        literal = normalize(doc + " " + record["source"])
        words = terms(literal)
        overlap = tokens & words
        lexical = len(overlap) / math.sqrt(max(1, len(words) * len(tokens)))
        exact = text in literal
        similarity = None
        if query_vector is not None:
            # Keep late conditions in long decisions searchable, with overlap at boundaries.
            passages = [doc] if len(doc) <= 480 else [
                record["topic"] + " " + record["decision"][i:i+280]
                for i in range(0, len(record["decision"]), 240)]
            similarity = max(float(query_vector @ model.document(p)) for p in passages)
        semantic = similarity is not None and similarity >= 0.55
        if not (exact or semantic or (overlap and lexical >= 0.14)):
            continue
        score = float(exact) + lexical + (max(0, similarity - 0.4) if similarity is not None else 0)
        hits.append({"record": record, "score": round(score, 5), "exact": exact,
                     "terms": sorted(overlap), "similarity": round(similarity, 4) if similarity is not None else None})
    hits.sort(key=lambda hit: (-hit["score"], hit["record"]["id"]))
    return hits[:limit]
