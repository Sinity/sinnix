"""Exercise role resolution and weight checks on a synthetic catalog."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

script, tmp = sys.argv[1], Path(os.environ["TMPDIR"])
weights = b"synthetic weights"
(tmp / "gguf").mkdir()
(tmp / "gguf/a.gguf").write_bytes(weights)
artifact = {
    "store": "gguf", "file": "a.gguf", "digest": hashlib.sha256(weights).hexdigest(),
    "bytes": len(weights), "license": "test", "url": "https://example.invalid/a.gguf",
}
profile = {"artifact": "a", "service": "cpu", "transport": "rerank", "inputs": ["text"], "settings": {}}
catalog = tmp / "models.json"
catalog.write_text(json.dumps({
    "modelsRoot": str(tmp),
    "artifacts": {"a": artifact},
    "profiles": {"p": profile, "off": {**profile, "service": "disabled"}},
    "roles": {"text.rank": "p", "text.off": "off"},
    "services": {"cpu": {"endpoint": "http://127.0.0.1:1", "exclusive": None}},
}))


def run(*args):
    return subprocess.run([sys.executable, script, *args], capture_output=True, text=True,
                          env={**os.environ, "SINNIX_AI_MODELS_FILE": str(catalog)})


found = json.loads(run("resolve", "text.rank", "--json").stdout)
assert found["weights"] == artifact["digest"] and found["endpoint"] == "http://127.0.0.1:1"
for refused, reason in ((("text.rank", "--needs", "image"), "does not accept: image"),
                        (("text.off",), "does not enable"), (("nope",), "unknown role")):
    result = run("resolve", *refused)
    assert result.returncode == 1 and reason in result.stderr, result
assert run("verify", "text.rank").returncode == 0
for damage in (weights[:-1] + b"X", weights[:-1]):
    (tmp / "gguf/a.gguf").write_bytes(damage)
    result = run("verify")
    assert result.returncode == 1 and result.stdout.startswith("altered"), result
(tmp / "gguf/a.gguf").unlink()
assert run("verify").stdout.startswith("missing")
assert json.loads(run("models", "--json").stdout)[0]["roles"] == ["text.off", "text.rank"]
