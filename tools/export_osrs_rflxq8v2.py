#!/usr/bin/env python3
"""Export an OSRS `cand_head` Qwen3-0.6B-Bidir `.pt` -> native `RFLXQ8V2` (`0600`).

The OSRS Reflex checkpoints score each candidate with a single `cand_head`
(`Linear(d, 1)`) applied to the hidden state at the candidate's anchor token.
Upstream `saariuslystoned/reflex` `scripts/export_qwen3_rflxq8_v2.py` expects a
`listwise_head [K+1, d]` + `copy_span_head` + `hazard_head`. This wrapper maps the
OSRS head into that byte layout without editing `reflex`:

- `listwise_head` rows `0..K-1` = identical copies of `cand_head` (anchor-gathered
  diagonal logit == `cand_head(h[anchor_c])`), row `K` (ABSTAIN) = zero weight and
  bias `-1e4` so its softmax mass is ~0 and probabilities match PyTorch.
- `copy_span_head` / `hazard_head` = zeros (unused by the OSRS daemon).
- header `temperature` = OSRS scorer temperature (default `1.25`).

The anchor-gather scoring itself needs the one-branch native patch in
`tools/native/reflex_osrs_anchor.patch` (built by `tools/native/build_reflex_osrs_native.sh`).
Weights and artifacts never enter git: output stays `0600` under `_machine-runs`.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import Any, Iterator

DEFAULT_REFLEX_ROOT = Path.home() / "Developer/repos/saariuslystoned/reflex"
K_CANDS = 48
ABSTAIN_BIAS = -1.0e4


def build_listwise_state_dict(sd: dict[str, Any], *, k_cands: int = K_CANDS, abstain_bias: float = ABSTAIN_BIAS) -> dict[str, Any]:
    """Return a copy of `sd` where `cand_head` is expanded into the RFLXQ8V2 head layout."""
    import torch

    if "cand_head.weight" not in sd or "cand_head.bias" not in sd:
        raise KeyError("checkpoint has no cand_head.{weight,bias}; not an OSRS anchor-head model")
    w = sd["cand_head.weight"].float()
    b = sd["cand_head.bias"].float().reshape(-1)
    if w.dim() != 2 or w.shape[0] != 1 or b.numel() != 1:
        raise ValueError(f"unexpected cand_head shape {tuple(w.shape)} / {tuple(b.shape)}")
    d = int(w.shape[1])
    lw = w.repeat(k_cands + 1, 1).clone()
    lw[k_cands].zero_()
    lb = b.repeat(k_cands + 1).clone()
    lb[k_cands] = float(abstain_bias)
    out = {k: v for k, v in sd.items() if not k.startswith("cand_head.")}
    out["listwise_head.weight"] = lw
    out["listwise_head.bias"] = lb
    out["copy_span_head.weight"] = torch.zeros(2, d)
    out["copy_span_head.bias"] = torch.zeros(2)
    out["hazard_head.weight"] = torch.zeros(4, d)
    out["hazard_head.bias"] = torch.zeros(4)
    return out


def _load_reflex_exporter(reflex_root: Path) -> Any:
    path = reflex_root / "scripts" / "export_qwen3_rflxq8_v2.py"
    if not path.is_file():
        raise FileNotFoundError(f"reflex exporter not found: {path}")
    spec = importlib.util.spec_from_file_location("reflex_export_qwen3_rflxq8_v2", path)
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


@contextlib.contextmanager
def _patched_torch_load(state_dict: dict[str, Any]) -> Iterator[None]:
    import torch

    orig = torch.load
    torch.load = lambda *a, **k: state_dict  # type: ignore[assignment]
    try:
        yield
    finally:
        torch.load = orig  # type: ignore[assignment]


def export(pt: Path, out: Path, *, reflex_root: Path, temperature: float) -> dict[str, Any]:
    import torch

    exporter = _load_reflex_exporter(reflex_root)
    sd = torch.load(str(pt), map_location="cpu", weights_only=True)
    sd = sd.get("model_state_dict") or sd.get("state_dict") or sd
    mapped = build_listwise_state_dict(sd)
    del sd
    tmp = out.with_name(out.name + ".partial")
    with _patched_torch_load(mapped):
        res = exporter.export_pt_to_rflxq8_v2(pt, tmp, temperature=temperature)
    os.chmod(tmp, 0o600)
    os.replace(tmp, out)
    h = hashlib.sha256()
    with open(out, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 22), b""):
            h.update(chunk)
    res.update({
        "out": str(out),
        "bytes": out.stat().st_size,
        "sha256": h.hexdigest(),
        "mode": oct(out.stat().st_mode & 0o777),
        "temperature": temperature,
        "head_mapping": "cand_head->listwise[0..K-1], abstain_bias=-1e4",
        "reflex_exporter": str(reflex_root / "scripts" / "export_qwen3_rflxq8_v2.py"),
    })
    return res


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--pt", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--reflex-root", type=Path, default=DEFAULT_REFLEX_ROOT)
    ap.add_argument("--temperature", type=float, default=1.25)
    args = ap.parse_args()
    res = export(args.pt, args.out, reflex_root=args.reflex_root, temperature=args.temperature)
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    sys.exit(main())
