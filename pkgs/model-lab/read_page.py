"""One local image to DocTags. No model or image URLs."""

import sys

import torch
from PIL import Image
from transformers import AutoModelForImageTextToText, AutoProcessor


def main():
    directory, source, length = sys.argv[1:]
    torch.set_num_threads(4)
    proc = AutoProcessor.from_pretrained(directory, local_files_only=True)
    model = AutoModelForImageTextToText.from_pretrained(
        directory, local_files_only=True
    ).eval()
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "image"},
                {"type": "text", "text": "Convert this page to docling."},
            ],
        }
    ]
    prompt = proc.apply_chat_template(
        messages, add_generation_prompt=True, tokenize=False
    )
    with Image.open(source) as image:
        inputs = proc(text=prompt, images=[image.convert("RGB")], return_tensors="pt")
    with torch.inference_mode():
        output = model.generate(**inputs, max_new_tokens=int(length), do_sample=False)
    print(
        proc.decode(output[0, inputs.input_ids.shape[1] :], skip_special_tokens=False)
    )


if __name__ == "__main__":
    main()
