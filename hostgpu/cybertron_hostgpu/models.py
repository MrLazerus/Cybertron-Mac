"""Model, adapter and result folders on the host: what may be in them, and whether they are still what they were.

Only weights that are plain numbers (safetensors, GGUF), JSON and the text files of a tokenizer. Nothing that could be
code: no pickle, no Python file, no settings that name code. No folder inside, no link, no second name of a file.

Beside each folder ``<id>/`` stands its record ``_<id>.json``, written when the model was added or the result was
finished: {"kind", "title", "model", "billions", "bits", "fused", "files": [{"name", "size", "sha256"}]}. A folder
without a record, or one that differs from it, is not used.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import re
import stat
import struct
from pathlib import Path

from cybertron_common.hostgpu import HostGpuError

from . import datasets

CODE_ENDINGS = (".py", ".pyc", ".so", ".dylib", ".sh", ".metal", ".metallib")
PICKLE_ENDINGS = (".bin", ".pt", ".pth", ".ckpt", ".pkl", ".pickle", ".npz", ".npy", ".h5", ".msgpack")
ENDINGS = {
    "model": (".safetensors", ".json", ".txt", ".jinja", ".model"),
    "adapter": (".safetensors", ".json"),
    "gguf": (".gguf",),
    "report": (".json",),
}
_TEXT_FILES = ("merges.txt", "vocab.txt", "chat_template.jinja", "tokenizer.model")   # .txt, .jinja and .model only so
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
# Settings that make a library load code from the model's folder. Which of them the pinned MLX-LM reads is checked by
# the contract test; all are refused.
CODE_KEYS = ("auto_map", "model_file", "trust_remote_code", "custom_pipelines", "custom_generate")
HEADER_BYTES = 100 * 1024 * 1024
_WIDTH = {"BOOL": 1, "U8": 1, "I8": 1, "F8_E4M3": 1, "F8_E5M2": 1, "U16": 2, "I16": 2, "F16": 2, "BF16": 2, "U32": 4,
          "I32": 4, "F32": 4, "U64": 8, "I64": 8, "F64": 8, "C64": 8}


def record_path(folder: Path) -> Path:
    return folder.with_name("_%s.json" % folder.name)


def files(folder: Path, kind: str) -> list:
    """The files of a folder, sorted by name, or HostGpuError when anything in it is not allowed for ``kind``."""
    try:
        if not stat.S_ISDIR(folder.lstat().st_mode):
            raise HostGpuError("This model is not an ordinary folder.")
        entries = sorted(os.scandir(folder), key=lambda entry: entry.name)
    except OSError:
        raise HostGpuError("The model is not there any more.") from None
    found = []
    for entry in entries:
        about = entry.stat(follow_symlinks=False)
        lower = entry.name.lower()
        if not stat.S_ISREG(about.st_mode) or about.st_nlink != 1:
            raise HostGpuError("The model contains a folder or a link. That is not allowed.")
        if lower.endswith(CODE_ENDINGS):
            raise HostGpuError("The model contains program code. Cybertron does not run code that comes with a model.")
        if lower.endswith(PICKLE_ENDINGS):
            raise HostGpuError("The model is in an unsafe file format. Use one with safetensors files.")
        if (not _NAME.fullmatch(entry.name) or not lower.endswith(ENDINGS[kind])
                or lower.endswith((".txt", ".jinja", ".model")) and lower not in _TEXT_FILES):
            raise HostGpuError("The model contains a file that does not belong there.")
        found.append(Path(entry.path))
    if not found:
        raise HostGpuError("The model is empty.")
    return found


def tensors(path: Path) -> dict:
    """{name: {"dtype", "shape"}} of one safetensors file. Also checks that the file is complete: every number in the
    header has to fit the file exactly, so a save that was cut off is never taken for a whole one."""
    bad = HostGpuError("A weights file is damaged or not complete.")
    with datasets.open_plain(path) as file:
        size = os.fstat(file.fileno()).st_size
        head = file.read(8)
        length = struct.unpack("<Q", head)[0] if len(head) == 8 else 0
        if not 2 <= length <= min(HEADER_BYTES, size - 8):
            raise bad
        try:
            header = json.loads(file.read(length).decode("utf-8"))
        except (ValueError, RecursionError):
            raise bad from None
    if not isinstance(header, dict):
        raise bad
    header.pop("__metadata__", None)
    places = []
    for name, entry in header.items():
        try:
            dtype, shape, (start, end) = entry["dtype"], entry["shape"], entry["data_offsets"]
            count = _WIDTH[dtype]
            for side in shape:
                if type(side) is not int or side < 0:
                    raise ValueError(name)
                count *= side
            if type(start) is not int or type(end) is not int or end - start != count:
                raise ValueError(name)
        except (KeyError, TypeError, ValueError):
            raise bad from None
        places.append((start, end))
    at = 0
    for start, end in sorted(places):
        if start != at:
            raise bad
        at = end
    if not places or 8 + length + at != size:
        raise bad
    return header


def complete(path: Path) -> bool:
    try:
        return bool(tensors(path))
    except (HostGpuError, OSError):
        return False


def _check_json(path: Path) -> object:
    with datasets.open_plain(path) as file:
        raw = file.read(HEADER_BYTES + 1)
    try:
        if len(raw) > HEADER_BYTES:
            raise ValueError
        value = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise HostGpuError("A settings file of the model could not be read.") from None
    # The vocabulary is a list of words, and any word may stand in it.
    if path.name not in ("tokenizer.json", "vocab.json", "added_tokens.json"):
        waiting = [value]
        while waiting:
            one = waiting.pop()
            if isinstance(one, dict):
                if any(one.get(key) for key in CODE_KEYS):
                    raise HostGpuError("The model's settings ask for program code. Cybertron does not run code that "
                                       "comes with a model.")
                waiting += one.values()
            elif isinstance(one, list):
                waiting += one
    return value


def inspect(folder: Path, kind: str = "model") -> dict:
    """Look at every file. {"files": [Path], "billions", "bits"}; the two numbers are of a model only (else 0)."""
    found, billions, bits = files(folder, kind), 0.0, 0
    settings = {path.name: _check_json(path) for path in found if path.suffix.lower() == ".json"}
    weights = [path for path in found if path.suffix.lower() == ".safetensors"]
    for path in found:
        if path.suffix.lower() == ".gguf":
            with datasets.open_plain(path) as file:
                if file.read(4) != b"GGUF":
                    raise HostGpuError("The GGUF file is damaged.")
    if kind in ("model", "adapter") and not weights:
        raise HostGpuError("The model has no weights.")
    everything = {}
    for path in weights:
        everything.update(tensors(path))
    if kind == "model":
        config = settings.get("config.json")
        if not isinstance(config, dict) or not isinstance(config.get("model_type"), str):
            raise HostGpuError("The model has no usable settings file.")
        bits = _bits(config)
        billions = round(_parameters(everything, bits) / 1e9, 2)
    return {"files": found, "billions": billions, "bits": bits}


def _bits(config: dict) -> int:
    for key in ("quantization", "quantization_config"):
        entry = config.get(key)
        if isinstance(entry, dict) and type(entry.get("bits")) is int and 2 <= entry["bits"] <= 8:
            return entry["bits"]
    return 16


def _parameters(everything: dict, bits: int) -> int:
    """Smaller (quantized) weights are packed into 32-bit numbers, with their scales beside them."""
    total = 0
    for name, entry in everything.items():
        count = 1
        for side in entry["shape"]:
            count *= side
        packed = entry["dtype"] == "U32" and name.removesuffix("weight") + "scales" in everything
        if name.endswith((".scales", ".biases")):
            continue
        total += count * 32 // bits if packed else count
    return total


def fingerprint(path: Path) -> dict:
    with datasets.open_plain(path) as file:
        return {"name": path.name, "size": os.fstat(file.fileno()).st_size,
                "sha256": hashlib.file_digest(file, "sha256").hexdigest()}


def same_files(folder: Path, listed: list) -> bool:
    """Whether the folder holds exactly the listed files, by size first and then by SHA-256."""
    try:
        want = {entry["name"]: (entry["size"], entry["sha256"]) for entry in listed}
        found = {entry.name: Path(entry.path) for entry in os.scandir(folder)}
        if set(found) != set(want) or any(path.lstat().st_size != want[name][0] for name, path in found.items()):
            return False
        return all(fingerprint(path)["sha256"] == want[name][1] for name, path in found.items())
    except (HostGpuError, OSError, KeyError, TypeError):
        return False


def record(folder: Path, kind: str, *, title: str = "", model: str = "", fused: bool = False,
           listed: list | None = None, more: dict | None = None) -> dict:
    """Check a new folder and write its record. ``listed``: the files of the shipped list, which it has to match."""
    found = inspect(folder, kind)
    prints = [fingerprint(path) for path in found["files"]]
    if listed is not None and sorted(prints, key=lambda entry: entry["name"]) != sorted(
            ({key: entry[key] for key in ("name", "size", "sha256")} for entry in listed), key=lambda e: e["name"]):
        raise HostGpuError("A downloaded file was not the expected one, so the model was not added.")
    about = {"kind": kind, "title": title or folder.name, "model": model, "billions": found["billions"],
             "bits": found["bits"], "fused": fused, "files": prints, **(more or {})}
    datasets.write_json(record_path(folder), about)
    return about


def known(folder: Path) -> dict | None:
    """The record of a folder when the folder is there and its files have the recorded names and sizes. Quick: the
    hashes are compared by verify()."""
    about = datasets.read_json(record_path(folder))
    try:
        if not isinstance(about, dict) or about.get("kind") not in ENDINGS:
            return None
        want = {entry["name"]: entry["size"] for entry in about["files"]}
        have = {path.name: path.lstat().st_size for path in files(folder, about["kind"])}
        return about if have == want else None
    except (HostGpuError, OSError, KeyError, TypeError):
        return None


def verify(folder: Path) -> dict:
    """Before every job: the record, after everything in the folder was compared with it and looked at again."""
    about = known(folder)
    if about is None or not same_files(folder, about["files"]):
        raise HostGpuError("The files of \"%s\" changed since they were added. Remove it and add it again."
                           % folder.name)
    inspect(folder, about["kind"])
    return about


# -- a tiny model for the practice run ----------------------------------------------------------------

_WORDS = 259                    # one token for each byte, and three special ones


def make_tiny_model(folder: Path, seed: int = 7) -> None:
    """A made-up model with random weights, small enough to train in seconds. Nothing is downloaded for it.

    Its files follow the usual layout of a Llama model. Whether the pinned MLX-LM trains it is checked by the contract
    test, which has not run yet."""
    width, heads, layers, inner = 64, 4, 2, 128
    config = {"model_type": "llama", "architectures": ["LlamaForCausalLM"], "hidden_size": width,
              "num_hidden_layers": layers, "intermediate_size": inner, "num_attention_heads": heads,
              "num_key_value_heads": heads, "rms_norm_eps": 1e-5, "vocab_size": _WORDS, "rope_theta": 10000.0,
              "max_position_embeddings": 2048, "tie_word_embeddings": False, "torch_dtype": "float32",
              "bos_token_id": 256, "eos_token_id": 257}
    shapes = {"model.embed_tokens.weight": (_WORDS, width), "model.norm.weight": (width,),
              "lm_head.weight": (_WORDS, width)}
    for number in range(layers):
        name = "model.layers.%d." % number
        shapes.update({name + "self_attn.%s_proj.weight" % part: (width, width) for part in "qkvo"})
        shapes.update({name + "mlp.gate_proj.weight": (inner, width), name + "mlp.up_proj.weight": (inner, width),
                       name + "mlp.down_proj.weight": (width, inner), name + "input_layernorm.weight": (width,),
                       name + "post_attention_layernorm.weight": (width,)})
    chance, header, body = random.Random(seed), {"__metadata__": {"format": "pt"}}, bytearray()
    for name, shape in shapes.items():
        count = shape[0] * (shape[1] if len(shape) > 1 else 1)
        # Norms start at one, as in a fresh model.
        values = [1.0] * count if len(shape) == 1 else [chance.gauss(0, 0.02) for _ in range(count)]
        start = len(body)
        body += struct.pack("<%df" % count, *values)
        header[name] = {"dtype": "F32", "shape": list(shape), "data_offsets": [start, len(body)]}
    head = json.dumps(header).encode("ascii")
    head += b" " * (-len(head) % 8)
    special = [{"id": 256 + n, "content": word, "single_word": False, "lstrip": False, "rstrip": False,
                "normalized": False, "special": True} for n, word in enumerate(("<s>", "</s>", "<pad>"))]
    alphabet = _byte_letters()
    tokenizer = {
        "version": "1.0", "truncation": None, "padding": None, "added_tokens": special, "normalizer": None,
        "pre_tokenizer": {"type": "ByteLevel", "add_prefix_space": False, "trim_offsets": True, "use_regex": True},
        "post_processor": None,
        "decoder": {"type": "ByteLevel", "add_prefix_space": False, "trim_offsets": True, "use_regex": True},
        "model": {"type": "BPE", "dropout": None, "unk_token": None, "continuing_subword_prefix": None,
                  "end_of_word_suffix": None, "fuse_unk": False, "byte_fallback": False,
                  "vocab": {letter: number for number, letter in enumerate(alphabet)}, "merges": []}}
    settings = {"tokenizer_class": "PreTrainedTokenizerFast", "bos_token": "<s>", "eos_token": "</s>",
                "pad_token": "<pad>", "model_max_length": 2048, "clean_up_tokenization_spaces": False}
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    (folder / "model.safetensors").write_bytes(struct.pack("<Q", len(head)) + head + bytes(body))
    for name, value in (("config.json", config), ("tokenizer.json", tokenizer), ("tokenizer_config.json", settings)):
        (folder / name).write_text(json.dumps(value), encoding="utf-8")


def _byte_letters() -> list:
    """The letter each byte has in byte-level tokenizers: itself when it can be printed, else one from 256 on."""
    plain = [*range(33, 127), *range(161, 173), *range(174, 256)]
    letters, more = [], 0
    for number in range(256):
        if number in plain:
            letters.append(chr(number))
        else:
            letters.append(chr(256 + more))
            more += 1
    return letters
