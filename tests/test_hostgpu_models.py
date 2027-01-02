"""What may be in a model folder, and that a changed one is noticed."""
from __future__ import annotations

import json
import os
import struct

import pytest

from cybertron_common.hostgpu import HostGpuError
from cybertron_hostgpu import models


@pytest.fixture
def tiny(tmp_path):
    folder = tmp_path / "tiny"
    models.make_tiny_model(folder)
    return folder


def weights(header, body=b"", length=None):
    head = json.dumps(header).encode()
    return struct.pack("<Q", len(head) if length is None else length) + head + body


def test_tiny_model_is_a_good_model(tiny, tmp_path):
    found = models.inspect(tiny)
    assert found["bits"] == 16 and {path.name for path in found["files"]} == {
        "config.json", "model.safetensors", "tokenizer.json", "tokenizer_config.json"}
    vocabulary = json.loads((tiny / "tokenizer.json").read_text())["model"]["vocab"]
    assert len(vocabulary) == 256 and vocabulary["A"] == 65 and vocabulary["\u0120"] == 32      # the usual letter for " "
    models.make_tiny_model(tmp_path / "again")
    assert (tmp_path / "again" / "model.safetensors").read_bytes() == (tiny / "model.safetensors").read_bytes()


@pytest.mark.parametrize("name, words", [
    ("pytorch_model.bin", "unsafe"), ("x.pt", "unsafe"), ("x.PTH", "unsafe"), ("x.ckpt", "unsafe"), ("x.pkl", "unsafe"),
    ("modeling.py", "program code"), ("x.dylib", "program code"), ("README.md", "does not belong"),
    ("notes.txt", "does not belong"), ("a b.json", "does not belong"), (".hidden.json", "does not belong"),
    ("model.gguf", "does not belong")])
def test_files_that_make_a_model_unusable(tiny, name, words):
    (tiny / name).write_bytes(b"{}")
    with pytest.raises(HostGpuError, match=words):
        models.inspect(tiny)


def test_folders_and_links_are_refused(tiny, tmp_path):
    (tiny / "more").mkdir()
    with pytest.raises(HostGpuError, match="folder or a link"):
        models.inspect(tiny)
    (tiny / "more").rmdir()
    (tiny / "merges.txt").symlink_to("/etc/hosts")
    with pytest.raises(HostGpuError, match="folder or a link"):
        models.inspect(tiny)
    (tiny / "merges.txt").unlink()
    os.link(tiny / "config.json", tmp_path / "second")
    with pytest.raises(HostGpuError, match="folder or a link"):
        models.inspect(tiny)
    (tmp_path / "link").symlink_to(tiny)
    with pytest.raises(HostGpuError):
        models.inspect(tmp_path / "link")


@pytest.mark.parametrize("file, change", [
    ("config.json", {"auto_map": {"AutoModel": "x.Model"}}), ("config.json", {"model_file": "x"}),
    ("config.json", {"text_config": {"auto_map": {"a": "b"}}}), ("tokenizer_config.json", {"trust_remote_code": True}),
    ("tokenizer_config.json", {"list": [{"auto_map": ["a"]}]})])
def test_settings_that_name_code_are_refused(tiny, file, change):
    path = tiny / file
    path.write_text(json.dumps({**json.loads(path.read_text()), **change}))
    with pytest.raises(HostGpuError, match="program code"):
        models.inspect(tiny)


def test_switched_off_code_settings_and_words_are_fine(tiny):
    path = tiny / "tokenizer_config.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "trust_remote_code": False}))
    (tiny / "vocab.json").write_text('{"auto_map": 5}')
    models.inspect(tiny)


@pytest.mark.parametrize("data", [
    b"", b"\0" * 8, weights({}), weights({"a": {"dtype": "F32", "shape": [2], "data_offsets": [0, 8]}}, b"\0" * 7),
    weights({"a": {"dtype": "F32", "shape": [2], "data_offsets": [0, 8]}}, b"\0" * 9),
    weights({"a": {"dtype": "F32", "shape": [3], "data_offsets": [0, 8]}}, b"\0" * 8),
    weights({"a": {"dtype": "O", "shape": [2], "data_offsets": [0, 8]}}, b"\0" * 8),
    weights({"a": {"dtype": "U8", "shape": [-2, -4], "data_offsets": [0, 8]}}, b"\0" * 8),
    weights({"a": {"dtype": "U8", "shape": [4], "data_offsets": [0, 4]},
             "b": {"dtype": "U8", "shape": [4], "data_offsets": [2, 6]}}, b"\0" * 6),
    weights({"a": {"dtype": "U8", "shape": [4], "data_offsets": [0, 4]}}, b"\0" * 4, length=1 << 60), weights([1])])
def test_damaged_weights(tmp_path, data):
    path = tmp_path / "x.safetensors"
    path.write_bytes(data)
    assert not models.complete(path)
    with pytest.raises(HostGpuError, match="damaged or not complete"):
        models.tensors(path)


def test_size_of_a_four_bit_model(tiny):
    packed = {"w.weight": {"dtype": "U32", "shape": [1000, 125], "data_offsets": [0, 500_000]},
              "w.scales": {"dtype": "F16", "shape": [1000, 2], "data_offsets": [500_000, 504_000]}}
    (tiny / "model.safetensors").write_bytes(weights(packed, b"\0" * 504_000))
    config = {**json.loads((tiny / "config.json").read_text()), "quantization": {"bits": 4, "group_size": 64}}
    (tiny / "config.json").write_text(json.dumps(config))
    assert models.inspect(tiny)["bits"] == 4
    assert models._parameters(models.tensors(tiny / "model.safetensors"), 4) == 1_000_000


def test_record_and_verify(tiny):
    assert models.known(tiny) is None                       # no record, no model
    with pytest.raises(HostGpuError):
        models.verify(tiny)
    about = models.record(tiny, "model", title="Tiny")
    assert models.known(tiny) == about and models.verify(tiny)["title"] == "Tiny"
    data = bytearray((tiny / "model.safetensors").read_bytes())
    data[-1] ^= 1                                           # the same size: only the hash can tell
    (tiny / "model.safetensors").write_bytes(data)
    assert models.known(tiny)
    with pytest.raises(HostGpuError, match="changed since"):
        models.verify(tiny)
    (tiny / "vocab.json").write_text("{}")
    assert models.known(tiny) is None


def test_shipped_list_has_to_match(tiny):
    listed = [{**models.fingerprint(path), "url": "x"} for path in models.files(tiny, "model")]
    models.record(tiny, "model", listed=listed)
    for change in (listed[1:], [{**listed[0], "sha256": "0" * 64}, *listed[1:]]):
        with pytest.raises(HostGpuError, match="not the expected one"):
            models.record(tiny, "model", listed=change)


def test_other_kinds(tmp_path, tiny):
    folder = tmp_path / "gguf"
    folder.mkdir()
    (folder / "model.gguf").write_bytes(b"GGUF1234")
    assert models.inspect(folder, "gguf")
    (folder / "model.gguf").write_bytes(b"PK\3\4")
    with pytest.raises(HostGpuError, match="damaged"):
        models.inspect(folder, "gguf")
    with pytest.raises(HostGpuError):
        models.inspect(tmp_path / "nothing", "adapter")
    (tiny / "chat_template.jinja").write_text("x")
    models.inspect(tiny)
    with pytest.raises(HostGpuError, match="does not belong"):
        models.inspect(tiny, "adapter")
