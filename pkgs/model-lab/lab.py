"""Local model experiments. All inference paths use local data only."""

import argparse
import ctypes as ct
import hashlib
import json
import math
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
MODELS = json.loads((HERE / "models.json").read_text())
ROOT = Path(os.environ.get("SINNIX_LAB_ROOT", "/realm/library/model/research"))
ENV = (
    Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
    / "sinnix/chronos"
)
GGUF = {
    k: next(n for n in v["files"] if n.endswith(".gguf") and "mmproj" not in n)
    for k, v in MODELS.items()
    if any(n.endswith(".gguf") for n in v["files"])
}


LANGUAGE = {
    **GGUF,
    "gemma4": "Gemma 4 E4B · pretrained · CPU BF16",
    "gemma1": "Gemma 3 1B · pretrained · CPU",
    **{
        k: "Pythia 410M · " + k.replace("pythia-", "step ").replace("pythia", "final")
        for k in MODELS
        if k.startswith("pythia")
    },
}


def ready(key, verify=False):
    for name, (size, digest) in MODELS[key]["files"].items():
        path = ROOT / key / name
        if not path.is_file() or path.stat().st_size != size:
            return False
        if verify:
            with path.open("rb") as f:
                if len(digest) == 64:
                    actual = hashlib.file_digest(f, "sha256").hexdigest()
                else:
                    actual = hashlib.sha1(
                        f"blob {size}\0".encode() + f.read(), usedforsecurity=False
                    ).hexdigest()
                if actual != digest:
                    print("Digest mismatch:", path, file=sys.stderr)
                    return False
    return True


def inventory(args):
    failed = False
    for key in args.keys or MODELS:
        if key not in MODELS:
            raise ValueError(f"Unknown model: {key}")
        spec = MODELS[key]
        if args.action == "fetch" and not ready(key, True):
            subprocess.run(
                [
                    "hf",
                    "download",
                    spec["repo"],
                    *spec["files"],
                    "--revision",
                    spec["revision"],
                    "--local-dir",
                    ROOT / key,
                ],
                check=False,
            )
        ok = ready(key, args.action != "list")
        failed |= not ok
        print(
            f"{key:12} {'ready' if ok else 'missing or invalid':18} {spec['repo']}  {ROOT / key}",
            flush=True,
        )
    return int(failed and args.action != "list")


class Engine:
    def __init__(self, key, layers, context):
        self.key = key
        self.context = context
        self.lib = lib = ct.CDLL(str(HERE / "bridge.so"))
        lib.forward.restype = ct.POINTER(ct.c_float)
        self.n = lib.load_weights(os.fsencode(ROOT / key / GGUF[key]), layers, context)
        if self.n <= 0:
            raise ValueError("Model failed to load. Try fewer GPU layers.")

    def encode(self, text, first):
        raw = text.encode()
        ids = (ct.c_int * (len(raw) + 16))()
        n = self.lib.encode_text(raw, len(raw), ids, len(ids), int(first))
        if n < 0:
            raise ValueError("Tokenization failed")
        return list(ids[:n])

    def piece(self, t):
        buf = ct.create_string_buffer(1024)
        n = self.lib.piece(int(t), buf, len(buf))
        if n < 0:
            buf = ct.create_string_buffer(-n)
            n = self.lib.piece(int(t), buf, len(buf))
        if n < 0:
            raise ValueError("Invalid token")
        return buf.raw[:n]

    def forward(self, ids):
        for start in range(0, len(ids), 256):
            block = ids[start : start + 256]
            ptr = self.lib.forward((ct.c_int * len(block))(*block), len(block))
            if not ptr:
                raise ValueError("Failed to evaluate token batch")
        scores = np.ctypeslib.as_array(ptr, shape=(self.n,)).astype(np.float64)
        scores -= scores.max()
        return scores - np.log(np.exp(scores).sum())

    def run(self, request):
        prefix = request["prefix"]
        before = self.encode(prefix, True)
        if not before:
            raise ValueError("Supply a prefix for a model without BOS")
        suffix = request.get("suffix")
        forced = None
        if suffix is not None:
            forced = self.encode(suffix, False)
            if b"".join(map(self.piece, forced)) != suffix.encode():
                raise ValueError(
                    "Suffix does not round-trip as literal bytes at this boundary"
                )
        length = len(forced) if forced is not None else int(request.get("length", 48))
        temp = float(request.get("temperature", 0.85))
        seed = int(request.get("seed", 1))
        if not 0 <= temp <= 10 or length < 0 or length + len(before) > self.context:
            raise ValueError(
                f"Temperature must be 0–10 and total length at most {self.context} tokens"
            )
        rng = np.random.default_rng(seed)
        self.lib.reset_state()
        rows = []
        out = bytearray()
        pending = before
        for i in range(length):
            lp = self.forward(pending)
            best = np.argpartition(-lp, 5)[:5]
            best = best[np.argsort(-lp[best])]
            if forced is not None:
                token = forced[i]
            elif temp == 0:
                token = int(best[0])
            else:
                p = np.exp((lp - lp.max()) / temp)
                token = int(rng.choice(self.n, p=p / p.sum()))
            if forced is None and self.lib.eog(token):
                break
            piece = self.piece(token)
            rows.append(
                {
                    "id": token,
                    "text": piece.decode(errors="replace"),
                    "bytes": piece.hex(),
                    "logprob": float(lp[token]),
                    "top": [
                        [int(j), self.piece(j).decode(errors="replace"), float(lp[j])]
                        for j in best
                    ],
                }
            )
            out.extend(piece)
            pending = [token]
        total = math.fsum(t["logprob"] for t in rows)
        return {
            "model": self.key,
            "revision": MODELS[self.key]["revision"],
            "prefix": prefix,
            "prefix_tokens": len(before),
            "text": out.decode(errors="replace"),
            "tokens": rows,
            "logprob": total,
            "bits": -total / math.log(2),
            "seed": seed,
            "temperature": temp,
            "mode": "score" if forced is not None else "complete",
        }


class Checkpoint(Engine):
    """The same sampler and inspector over the original Transformers checkpoints."""

    def __init__(self, key, layers, context):
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer

        torch.set_num_threads(4)
        self.torch = torch
        self.key = key
        if key == "gemma4":
            from transformers import Gemma4ForConditionalGeneration

            self.model = Gemma4ForConditionalGeneration.from_pretrained(
                ROOT / key, local_files_only=True, dtype="auto"
            ).eval()
        else:
            self.model = AutoModelForCausalLM.from_pretrained(
                ROOT / key, local_files_only=True
            ).eval()
        self.tokenizer = AutoTokenizer.from_pretrained(
            ROOT / key, local_files_only=True
        )
        self.context = min(
            context, self.model.config.get_text_config().max_position_embeddings
        )
        self.lib = self
        # The GPT-NeoX byte-level BPE maps non-printable bytes above U+00FF.
        visible = [*range(33, 127), *range(161, 173), *range(174, 256)]
        hidden = [i for i in range(256) if i not in visible]
        self.byte_map = {chr(i): i for i in visible}
        self.byte_map.update({chr(256 + i): b for i, b in enumerate(hidden)})

    def encode(self, text, first):
        return self.tokenizer.encode(text, add_special_tokens=first)

    def piece(self, t):
        text = self.tokenizer.convert_ids_to_tokens(int(t))
        if text is None:
            return b""
        if self.key.startswith("gemma"):
            if len(text) == 6 and text.startswith("<0x") and text.endswith(">"):
                return bytes.fromhex(text[3:5])
            return text.replace("▁", " ").encode()
        return bytes(self.byte_map[c] for c in text)

    def eog(self, t):
        return t == self.tokenizer.eos_token_id or t >= len(self.tokenizer)

    def reset_state(self):
        self.cache = None

    def forward(self, ids):
        with self.torch.inference_mode():
            result = self.model(
                self.torch.tensor([ids]),
                cache=self.cache,
                use_cache=True,
                logits_to_keep=1,
            )
            self.cache = result.cache
            return result.logits[0, -1].double().log_softmax(0).numpy()


def worker(args):
    engine = (Engine if args.model in GGUF else Checkpoint)(
        args.model, args.layers, args.context
    )
    for line in sys.stdin:
        try:
            request = json.loads(line)
            results = [
                engine.run({**request, "seed": int(request.get("seed", 1)) + i})
                for i in range(int(request.get("count", 1)))
            ]
            print(json.dumps(results, allow_nan=False), flush=True)
        except (ValueError, TypeError, KeyError) as exc:
            print(json.dumps({"error": str(exc)}), flush=True)


class Session:
    def __init__(self, args):
        self.args = args
        self.lock = threading.Lock()
        self.process = None
        self.timer = None

    def close(self):
        if self.process:
            try:
                self.process.stdin.close()
            except BrokenPipeError:
                pass
            self.process.wait()
            self.process.stdout.close()
            self.process = None

    def idle(self, proc):
        with self.lock:
            if self.process is proc and self.timer is threading.current_thread():
                self.close()

    def infer(self, request):
        key = request["model"]
        if key not in LANGUAGE or not ready(key):
            raise ValueError("Weights unavailable")
        if not 1 <= int(request.get("count", 1)) <= 16:
            raise ValueError("Choose 1–16 branches")
        with self.lock:
            if self.timer:
                self.timer.cancel()
            if (
                self.process is None
                or self.process.poll() is not None
                or self.key != key
            ):
                self.close()
                self.key = key
                layers = self.args.layers
                if layers is None:
                    layers = {"moe": 14, "base9": 28}.get(key, 999)
                cmd = [
                    sys.executable,
                    __file__,
                    "worker",
                    "--model",
                    key,
                    "--layers",
                    str(layers),
                    "--context",
                    str(self.args.context),
                ]
                if key not in GGUF:
                    if not (ENV / "bin/python").exists():
                        raise ValueError("Run sinnix ai lab setup for the CPU models")
                    cmd[0] = str(ENV / "bin/python")
                    layers = 0
                if layers:
                    cmd = ["sinnix", "ai", "batch", "--wait", "180", "--", *cmd]
                self.process = subprocess.Popen(
                    cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
                )
            proc = self.process
            try:
                proc.stdin.write(json.dumps(request) + "\n")
                proc.stdin.flush()
                line = proc.stdout.readline()
                if not line:
                    raise ValueError(
                        f"Inference stopped ({proc.wait()}). Check GPU admission and available memory."
                    )
                result = json.loads(line)
                if isinstance(result, dict):
                    raise ValueError(result["error"])
                return result
            finally:
                self.timer = threading.Timer(45, self.idle, [proc])
                self.timer.daemon = True
                self.timer.start()


def serve(args, session):
    host = f"127.0.0.1:{args.port}"

    class Handler(BaseHTTPRequestHandler):
        def send_data(self, data, code=200):
            html = isinstance(data, bytes)
            body = data if html else json.dumps(data).encode()
            self.send_response(code)
            self.send_header(
                "Content-Type",
                "text/html; charset=utf-8" if html else "application/json",
            )
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.headers.get("Host") != host:
                return self.send_error(403)
            if self.path == "/":
                self.send_data((HERE / "index.html").read_bytes())
            elif self.path == "/models":
                self.send_data(
                    {key: name for key, name in LANGUAGE.items() if ready(key)}
                )
            else:
                self.send_error(404)

        def do_POST(self):
            if (
                self.path != "/infer"
                or self.headers.get("Host") != host
                or self.headers.get("Origin") != "http://" + host
                or self.headers.get_content_type() != "application/json"
            ):
                return self.send_error(403)
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 1048576:
                    raise ValueError("Invalid request length")
                self.send_data(session.infer(json.loads(self.rfile.read(size))))
            except (TypeError, KeyError, ValueError, OSError) as exc:
                self.send_data({"error": str(exc)}, 400)

    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        print("http://" + host, flush=True)
        server.serve_forever()


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="action", required=True)
    for act in ("list", "verify", "fetch"):
        sub.add_parser(act).add_argument("keys", nargs="*")
    sub.add_parser("setup")
    vision = sub.add_parser("vision")
    vision.add_argument("prompt")
    vision.add_argument("--image", type=Path)
    vision.add_argument("--audio", type=Path)
    vision.add_argument("--length", type=int, default=512)
    read = sub.add_parser("read")
    read.add_argument("image")
    read.add_argument("--length", type=int, default=2048)
    forecast = sub.add_parser("forecast")
    forecast.add_argument(
        "--model", choices=["chronos2", "chronos3"], default="chronos2"
    )
    forecast.add_argument("--horizon", type=int, required=True)
    forecast.add_argument("--backtest", type=int, default=0, metavar="WINDOWS")
    forecast.add_argument(
        "--metric",
        choices=[
            "mem_avail_mb",
            "swap_used_mb",
            "load_1m",
            "gpu_util_pct",
            "cpu_package_w",
            "cpu_psi_some_avg10",
        ],
    )
    forecast.add_argument("--season", type=int, default=1)
    for act in ("worker", "loom", "score", "complete"):
        command = sub.add_parser(act)
        command.add_argument("--layers", type=int)
        command.add_argument("--context", type=int, default=4096)
        if act == "loom":
            command.add_argument(
                "--port", type=int, default=int(os.environ["LAB_PORT"])
            )
            continue
        command.add_argument("--model", choices=LANGUAGE, default="base4")
        if act != "worker":
            command.add_argument("prefix")
        if act == "score":
            command.add_argument("suffix")
        if act == "complete":
            command.add_argument("--seed", type=int, default=1)
            command.add_argument("--temperature", type=float, default=0.85)
            command.add_argument("--count", type=int, default=1)
            command.add_argument("--length", type=int, default=48)
    args = parser.parse_args()
    if args.action in ("list", "verify", "fetch"):
        return inventory(args)
    if args.action == "setup":
        subprocess.run(
            [
                "uv",
                "venv",
                "--allow-existing",
                "--python",
                os.environ["LAB_PYTHON"],
                ENV,
            ],
            check=True,
        )
        subprocess.run(
            [
                "uv",
                "pip",
                "sync",
                "--python",
                ENV / "bin/python",
                "--torch-backend",
                "cpu",
                HERE / "requirements.txt",
            ],
            check=True,
        )
        return 0
    if args.action == "vision":
        if not ready("gemma4it"):
            raise ValueError("Run sinnix ai lab fetch gemma4it")
        directory = ROOT / "gemma4it"
        projector = next(n for n in MODELS["gemma4it"]["files"] if "mmproj" in n)
        cmd = [
            "sinnix",
            "ai",
            "batch",
            "--wait",
            "180",
            "--",
            os.environ["LAB_MTMD"],
            "--offline",
            "--jinja",
            "-m",
            directory / GGUF["gemma4it"],
            "--mmproj",
            directory / projector,
            "-c",
            "4096",
            "-n",
            str(args.length),
            "-p",
            args.prompt,
        ]
        for flag, source in (("--image", args.image), ("--audio", args.audio)):
            if source:
                cmd.extend([flag, source.resolve(strict=True)])
        result = subprocess.run(
            cmd, capture_output=False, stdout=subprocess.PIPE, text=True, check=False
        )
        if result.returncode:
            return result.returncode
        answer = result.stdout.rsplit("<channel|>", 1)[-1]
        if "<|channel>thought" in answer:
            raise ValueError("Answer cut off before visible output. Increase --length.")
        print(answer.strip())
        return 0
    if args.action == "read":
        if not ready("docling") or not (ENV / "bin/python").exists():
            raise ValueError("Run sinnix ai lab setup and sinnix ai lab fetch docling")
        os.environ["HF_HUB_OFFLINE"] = "1"
        os.execv(
            ENV / "bin/python",
            [
                str(ENV / "bin/python"),
                str(HERE / "read_page.py"),
                str(ROOT / "docling"),
                args.image,
                str(args.length),
            ],
        )
    if args.action == "forecast":
        if not ready(args.model) or not (ENV / "bin/python").exists():
            raise ValueError(
                "Run sinnix ai lab setup and fetch the selected Chronos model"
            )
        os.environ["HF_HUB_OFFLINE"] = "1"
        os.execv(
            ENV / "bin/python",
            [
                str(ENV / "bin/python"),
                str(HERE / "forecast.py"),
                str(ROOT / args.model),
                str(args.horizon),
                str(args.backtest),
                str(args.season),
                args.metric or "",
            ],
        )
    if args.action == "worker":
        os.environ["HF_HUB_OFFLINE"] = "1"
        return worker(args)
    session = Session(args)
    try:
        if args.action == "loom":
            serve(args, session)
        else:
            print(json.dumps(session.infer(vars(args)), ensure_ascii=False))
    finally:
        with session.lock:
            session.close()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError) as error:
        sys.exit(str(error))
