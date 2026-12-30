"""Small deterministic tests without model downloads. Run as part of the Nix build."""

import hashlib
import math
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import lab
import numpy as np


class Fixture(lab.Engine):
    def __init__(self):
        self.context = 32
        self.key = "base4"
        self.lib = self

    def reset_state(self):
        self.seen = []

    def eog(self, token):
        return False

    def encode(self, text, first):
        return list(text.encode())

    def piece(self, t):
        return bytes([t])

    def forward(self, ids):
        self.seen.extend(ids)
        weights = np.ones(256)
        weights[(self.seen[-1] + 1) % 256] = 257
        return np.log(weights / 512)


class Tests(unittest.TestCase):
    def test_exact_low_probability_suffix(self):
        engine = Fixture()
        record = engine.run({"prefix": "a", "suffix": "bż"})
        self.assertAlmostEqual(
            record["logprob"], math.log(257 / 512) - 2 * math.log(512)
        )
        self.assertEqual(record["text"], "bż")
        self.assertEqual(engine.seen, list("abż".encode())[:-1])
        self.assertEqual(record["tokens"][0]["top"][0][0], ord("b"))
        self.assertAlmostEqual(record["bits"], -record["logprob"] / math.log(2))

    def test_generate_and_score(self):
        engine = Fixture()
        first = engine.run({"prefix": "a", "temperature": 0, "length": 4})
        self.assertEqual(first["text"], "bcde")
        self.assertEqual(
            first["tokens"], engine.run({"prefix": "a", "suffix": "bcde"})["tokens"]
        )
        self.assertEqual(engine.run({"prefix": "a", "suffix": ""})["bits"], 0)
        with self.assertRaises(ValueError):
            engine.run({"prefix": "a", "length": 32})

    def test_pinned_inventory(self):
        with tempfile.TemporaryDirectory() as d, patch.object(lab, "ROOT", Path(d)):
            root = Path(d) / "test"
            root.mkdir()
            (root / "data").write_bytes(b"abc")
            spec = {"files": {"data": [3, hashlib.sha256(b"abc").hexdigest()]}}
            with patch.dict(lab.MODELS, {"test": spec}):
                self.assertTrue(lab.ready("test", True))
                (root / "data").write_bytes(b"bad")
                self.assertFalse(lab.ready("test", True))


if __name__ == "__main__":
    unittest.main()
