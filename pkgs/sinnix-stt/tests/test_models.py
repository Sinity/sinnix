from __future__ import annotations

import argparse
import hashlib
import importlib.machinery
import importlib.util
from pathlib import Path

import pytest


@pytest.fixture
def stt(tmp_path, monkeypatch):
    path = Path(__file__).resolve().parents[3] / "scripts" / "sinnix-stt"
    loader = importlib.machinery.SourceFileLoader("sinnix_stt_models_test", str(path))
    module = importlib.util.module_from_spec(
        importlib.util.spec_from_loader(loader.name, loader)
    )
    loader.exec_module(module)
    source = tmp_path / "upstream"
    source.write_bytes(b"pinned weights")
    target = tmp_path / "models" / "deep" / "weights.onnx"
    digest = hashlib.sha256(b"pinned weights").hexdigest()
    monkeypatch.setattr(module, "MODEL_ROOT", tmp_path / "models")
    monkeypatch.setattr(module, "MODEL_SET", [(target, source.as_uri(), digest)])
    return module, source, target


def models(module, force=False):
    return module.cmd_models(argparse.Namespace(force=force))


def test_missing_weights_are_fetched_and_then_only_checked(stt, capsys):
    module, source, target = stt
    assert models(module) == 0 and target.read_bytes() == b"pinned weights"
    source.unlink()
    assert models(module) == 0 and "intact" in capsys.readouterr().out
    assert [p.name for p in target.parent.iterdir()] == ["weights.onnx"]


def test_replaced_upstream_weights_are_refused_and_ours_stay(stt, capsys):
    module, source, target = stt
    source.write_bytes(b"other weights")
    assert models(module) == 1 and not target.exists()
    target.write_bytes(b"damaged")
    assert models(module, force=True) == 1 and target.read_bytes() == b"damaged"
    assert capsys.readouterr().out.count("REFUSED") == 2
    assert [p.name for p in target.parent.iterdir()] == ["weights.onnx"]


def test_altered_weights_are_reported_and_replaced_only_on_request(stt, capsys):
    module, _, target = stt
    target.parent.mkdir(parents=True)
    target.write_bytes(b"damaged")
    assert models(module) == 1 and "ALTERED" in capsys.readouterr().out
    assert target.read_bytes() == b"damaged"
    assert models(module, force=True) == 0 and target.read_bytes() == b"pinned weights"
