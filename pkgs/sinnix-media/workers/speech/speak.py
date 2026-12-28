"""Read lines in cloned voices. Runs in the pinned environment beside it."""

import json
import sys
import tempfile
from pathlib import Path

import numpy as np
import soundfile as sf
import torch
from omnivoice import OmniVoice

BATCH = 6


def main() -> None:
    plan = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    out = Path(plan["output"])
    torch.set_num_threads(2)
    cuda = torch.cuda.is_available()
    if not cuda and not plan["cpu"]:
        sys.exit("The GPU is not visible to this process.")
    model = OmniVoice.from_pretrained(
        plan["model"],
        device_map="cuda:0" if cuda else "cpu",
        dtype=torch.bfloat16 if cuda else torch.float32,
        load_asr=False,
    )
    settings = plan["settings"]
    with tempfile.TemporaryDirectory() as tmp:
        prompts = {}
        for name, voice in plan["voices"].items():
            audio, rate = sf.read(voice["wav"], dtype="float32", always_2d=True)
            mono = np.concatenate(
                [audio.mean(axis=1), np.zeros(round(voice["pad"] * rate), "float32")]
            )
            path = Path(tmp) / f"{len(prompts)}.wav"
            sf.write(path, mono, rate, subtype="FLOAT")
            prompts[name] = model.create_voice_clone_prompt(str(path), voice["text"])
        # Lines of similar length share a batch, which avoids padding.
        lines = sorted(plan["lines"], key=lambda r: (r["seed"], r["duration"]))
        for seed in sorted({r["seed"] for r in lines}):
            same = [r for r in lines if r["seed"] == seed]
            for i in range(0, len(same), BATCH):
                group = same[i : i + BATCH]
                torch.manual_seed(seed + i)
                made = model.generate(
                    text=[r["text"] for r in group],
                    language=plan["language"],
                    voice_clone_prompt=[prompts[r["voice"]] for r in group],
                    duration=[r["duration"] for r in group],
                    **settings,
                )
                for row, samples in zip(group, made, strict=True):
                    samples = np.asarray(samples, dtype=np.float32)
                    if (
                        samples.ndim != 1
                        or not np.isfinite(samples).all()
                        or np.abs(samples).max() < 0.001
                    ):
                        sys.exit(f"No usable sound for line {row['id']}.")
                    sf.write(
                        out / row["wav"], samples, model.sampling_rate, subtype="FLOAT"
                    )
                print(
                    f"{i + len(group)}/{len(same)} lines, seed {seed}",
                    file=sys.stderr,
                    flush=True,
                )


main()
