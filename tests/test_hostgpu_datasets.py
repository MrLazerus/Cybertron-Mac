"""Datasets on the host. Samples that look like keys are put together here, never written out."""
from __future__ import annotations

import json
import os

import pytest

from cybertron_common.hostgpu import LIMITS, HostGpuError
from cybertron_hostgpu import datasets

CHAT = {"messages": [{"role": "user", "content": "Hi"}, {"role": "assistant", "content": "Hello"}]}


def write(tmp_path, *rows, name="up"):
    path = tmp_path / name
    path.write_text("".join((row if isinstance(row, str) else json.dumps(row)) + "\n" for row in rows))
    return path


@pytest.mark.parametrize("row, form", [(CHAT, "messages"), ({"prompt": "a", "completion": "b"}, "completion"),
                                       ({"text": "a"}, "text"), ({"text": "a", "source": 3}, "text")])
def test_known_forms(tmp_path, row, form):
    found = datasets.check(write(tmp_path, row, row))
    assert (found["form"], found["lines"]) == (form, 2)


@pytest.mark.parametrize("row", [
    "", "[1]", "not json", '{"text": NaN}', "[" * 5000, {"text": ""}, {"text": 5}, {"prompt": "a"}, {"completion": "a"},
    {"prompt": "a", "completion": ""}, {"messages": []}, {"messages": [{"role": "user", "content": "a"}]},
    {"messages": [{"role": "root", "content": "a"}]}, {"messages": ["a"]},
    {"messages": [{"role": "assistant", "content": ["a"]}]}, {"other": "PRIVATE-CONTENT"}])
def test_bad_lines_are_named_by_number_only(tmp_path, row):
    with pytest.raises(HostGpuError) as error:
        datasets.check(write(tmp_path, {"text": "a"}, row))
    assert "Line 2" in str(error.value) and "PRIVATE" not in str(error.value)


def test_mixed_forms_and_empty_file(tmp_path):
    with pytest.raises(HostGpuError, match="another form"):
        datasets.check(write(tmp_path, CHAT, {"text": "a"}))
    with pytest.raises(HostGpuError, match="empty"):
        datasets.check(write(tmp_path))
    (tmp_path / "latin").write_bytes(b'{"text": "\xff"}\n')
    with pytest.raises(HostGpuError, match="Line 1"):
        datasets.check(tmp_path / "latin")


def test_limits(tmp_path, monkeypatch):
    longest = LIMITS["dataset_line_kb"] * 1024
    fits = '{"text": "%s"}' % ("a" * (longest - 12))
    assert len(fits) == longest and datasets.check(write(tmp_path, fits))["lines"] == 1
    with pytest.raises(HostGpuError, match="longer than 64 KB"):
        datasets.check(write(tmp_path, fits[:-2] + 'a"}'))
    monkeypatch.setitem(LIMITS, "dataset_lines", 2)
    with pytest.raises(HostGpuError, match="more than 2 lines"):
        datasets.check(write(tmp_path, *[{"text": "a"}] * 3))
    monkeypatch.setitem(LIMITS, "dataset_mb", 0)
    with pytest.raises(HostGpuError, match="larger than"):
        datasets.check(write(tmp_path, {"text": "a"}))


def test_secrets_are_counted_and_never_told(tmp_path):
    token = "s" + "k-" + "a1B2" * 8
    hub = "g" + "hp_" + "Zx9" * 12
    block = "-----BEGIN " + "PRIVATE" + " KEY-----"
    rows = [{"text": "my key is " + token}, {"text": hub + " " + token}, {"text": block},
            {"text": "write to someone@example.org"}, {"text": "call (555) 010-1234 now"}, {"text": "call +1 555-010-1234"},
            {"text": "version 1.2.3, 12345 apples, 2027-01-01"}, '{"text": "%s"}' % token.replace("k", "\\u006b", 1)]
    found = datasets.check(write(tmp_path, *rows))
    assert found["secrets"] == {"keys": 4, "emails": 1, "phones": 2}
    assert token not in json.dumps(found) and "example.org" not in json.dumps(found)


def test_links_and_special_files_are_refused(tmp_path):
    real = write(tmp_path, {"text": "a"})
    (tmp_path / "link").symlink_to(real)
    with pytest.raises(HostGpuError):
        datasets.check(tmp_path / "link")
    os.link(real, tmp_path / "second")
    with pytest.raises(HostGpuError):
        datasets.check(real)
    os.mkfifo(tmp_path / "pipe")
    with pytest.raises(HostGpuError):
        datasets.check(tmp_path / "pipe")
    with pytest.raises(HostGpuError):
        datasets.check(tmp_path)


def test_store_replaces_only_with_a_good_file(tmp_path):
    target = tmp_path / "set.jsonl"
    assert datasets.info(target) is None
    datasets.store(write(tmp_path, {"text": "a"}), target)
    assert datasets.info(target)["lines"] == 1
    with pytest.raises(HostGpuError):
        datasets.store(write(tmp_path, "rubbish"), target)
    assert datasets.info(target)["lines"] == 1
    datasets.store(write(tmp_path, {"text": "a"}, {"text": "b"}), target)
    assert datasets.info(target)["lines"] == 2
    target.write_text('{"text": "changed by hand"}\n')
    assert datasets.info(target) is None
