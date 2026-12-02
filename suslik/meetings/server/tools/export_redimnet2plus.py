# SPDX-License-Identifier: AGPL-3.0-only
"""Export ReDimNet2+ weights to redimnet2plus_b6.onnx (ReDimNet2+ with its mel frontend, raw waveform in).

export_public_redimnet2plus.sh runs this in a pinned environment and reproduces the public release asset byte for byte.

    git clone https://github.com/lab260ru/redimnet2-plus   # weights/pytorch_model_fsdp.bin (MIT; Apache-2.0 on Hugging Face)
    pip install torch torchaudio omegaconf hydra-core scipy onnx onnxruntime
    PYTHONPATH=redimnet2-plus python export_redimnet2plus.py redimnet2-plus/weights/pytorch_model_fsdp.bin out.onnx

The checkpoint is ReDimNet2-B6 trained with return_2d_output=True (pooling over 9 x 224 = 2016 channels).
The export is verified against PyTorch (cosine 1.000000 on 3/10/15 s inputs).
"""

import sys

import numpy as np
import onnxruntime as ort
import torch
from asv.models.redimnet2 import ReDimNet2Encoder


def main(weights: str, out: str) -> None:
    enc = ReDimNet2Encoder(model_name="b6", pretrained=False, train_type="lm", dataset="vox2",
                           model_overrides={"return_2d_output": True})
    sd = torch.load(weights, map_location="cpu")
    sd = {k.replace("_orig_mod.", "").replace("module.", ""): v for k, v in sd.items()}
    sd = {k[len("encoder."):]: v for k, v in sd.items() if k.startswith("encoder.")} or sd
    enc.load_state_dict(sd, strict=True)
    enc.eval()

    class Full(torch.nn.Module):
        def __init__(self, e):
            super().__init__()
            self.e = e

        def forward(self, w):
            return self.e(self.e.spec_frontend(w))

    full = Full(enc).eval()
    torch.onnx.export(full, (torch.randn(1, 16000 * 6),), out, input_names=["waveform"], output_names=["embedding"],
                      dynamic_axes={"waveform": {1: "samples"}}, opset_version=17, dynamo=False)
    sess = ort.InferenceSession(out, providers=["CPUExecutionProvider"])
    for secs in (3, 10, 15):
        w = torch.randn(1, 16000 * secs) * 0.1
        with torch.inference_mode():
            ref = full(w).numpy().ravel()
        got = sess.run(None, {"waveform": w.numpy()})[0].ravel()
        cos = float(ref @ got / np.linalg.norm(ref) / np.linalg.norm(got))
        assert cos > 0.9999, cos
        print(f"{secs}s: cosine(torch, onnx) = {cos:.6f}")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
