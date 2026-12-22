"""Изолированный CPU-процесс Community-1, без зависимостей GigaAM."""
import argparse
import hashlib
from importlib.metadata import version
import json
import os
from pathlib import Path
import resource
import signal
import subprocess
import sys
import time


SAMPLE_RATE = 16000
MODES = ("regular", "exclusive")
# Зеркало 8a527374977391da736e0daaef26855d949d9685.
# Четыре бинарных файла сверены с upstream 3533c8cf8e369892e6b79ff1bf80f7b0286a54ee.
WEIGHTS = {
    "config.yaml": "5ce2bfa9a938dc132cec1172592d65173cbb8f444ea1e4133f10f9391de155be",
    "embedding/pytorch_model.bin": "6f10ff60898a1d185fa22e1d11e0bfa8a92efec811f11bca48cb8cafebefd929",
    "plda/plda.npz": "9b77bcd840692710dd3496f62ecfeed8d8e5f002fd991b785079b244eab7d255",
    "plda/xvec_transform.npz": "325f1ce8e48f7e55e9c8aa47e05d2766b7c48c4b25b8de8dd751e7a4cc5fbe8f",
    "segmentation/pytorch_model.bin": "7ad24338d844fb95985486eb1a464e32d229f6d7a03c9abe60f978bacf3f816e",
}


def caches_for(result, first, last, sample_offset):
    if result is None:
        return {mode: [] for mode in MODES}
    annotations = {"regular": result.speaker_diarization,
                   "exclusive": result.exclusive_speaker_diarization}
    ids = {speaker: index for index, speaker in enumerate(sorted(
        {speaker for annotation in annotations.values() for speaker in annotation.labels()}))}
    offset = sample_offset / SAMPLE_RATE
    caches = {}
    for mode, annotation in annotations.items():
        rows = []
        for turn, _, speaker in annotation.itertracks(yield_label=True):
            start = max(float(first), offset + turn.start)
            end = min(float(last), offset + turn.end)
            if start < end:
                rows.append([start, end, ids[speaker]])
        caches[mode] = sorted(rows)
    return caches


def infer(tensor, connection, pipeline):
    first, last, _ = connection
    start, end = round(first * SAMPLE_RATE), round(last * SAMPLE_RATE)
    if not 0 <= start <= end <= len(tensor):
        raise ValueError("Границы подключения выходят за пределы PCM")
    result = (pipeline({"waveform": tensor[start:end].unsqueeze(0), "sample_rate": SAMPLE_RATE})
              if start < end else None)
    return caches_for(result, first, last, start)


class SharedEmbedding:
    """Разделяет расчёт кадров для соседних одинаковых окон в одном пакете."""

    def __init__(self, base):
        self.base = base

    def __getattr__(self, name):
        return getattr(self.base, name)

    def __call__(self, waveforms, masks=None):
        if masks is None:
            return self.base(waveforms, masks)
        import torch

        model = self.base.model_
        with torch.inference_mode():
            first = torch.ones(waveforms.shape[0], dtype=torch.bool)
            first[1:] = torch.any(waveforms[1:] != waveforms[:-1], dim=(1, 2))
            row = first.cumsum(0) - 1
            frames = model.forward_frames(waveforms[first])
            return model.forward_embedding(frames.index_select(0, row), masks).numpy()


def enable_shared_frames(pipeline, torch):
    model = pipeline._embedding.model_
    if model.training or model.hparams.dither != 0:
        raise ValueError("Для общих кадров нужна модель в режиме eval с dither=0")
    model.resnet.to(memory_format=torch.channels_last)
    pipeline._embedding = SharedEmbedding(pipeline._embedding)


def digest_file(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def load_pipeline(models, *, shared_frames=True):
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["PYANNOTE_METRICS_ENABLED"] = "0"
    import torch
    from pyannote.audio import Pipeline
    from pyannote.audio.core.task import Problem, Resolution, Specifications
    from pyannote.audio.telemetry import set_telemetry_metrics

    set_telemetry_metrics(False)
    torch.set_num_threads(4 if shared_frames else 2)
    torch.set_num_interop_threads(1)
    if version("pyannote.audio") != "4.0.0" or version("torch") != "2.8.0+cpu":
        raise ValueError("Требуются pyannote.audio 4.0.0 и PyTorch 2.8.0+cpu")
    if any(digest_file(models / path) != digest for path, digest in WEIGHTS.items()):
        raise ValueError("Контрольная сумма файла Community-1 отличается от зафиксированной")
    start = time.perf_counter()
    with torch.serialization.safe_globals([Problem, Resolution, Specifications]):
        pipeline = Pipeline.from_pretrained(models)
    pipeline.to(torch.device("cpu"))
    load_s = time.perf_counter() - start
    audio = torch.zeros(10 * SAMPLE_RATE, dtype=torch.float32)
    if any(infer(audio, (0, 10, []), pipeline).values()):
        raise ValueError("Модель нашла речь на проверочной тишине")
    if shared_frames:
        enable_shared_frames(pipeline, torch)
    return pipeline, torch, load_s


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("models", type=Path)
    parser.add_argument("wav", type=Path)
    parser.add_argument("request", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    request = json.loads(args.request.read_text(encoding="utf-8"))
    before = digest_file(args.wav)
    if request["version"] != 1 or request["wav_sha256"] != before:
        raise ValueError("изменился WAV")
    pipeline, torch, load_s = load_pipeline(args.models.resolve())

    import numpy as np

    started = time.monotonic()
    raw = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(args.wav), "-ac", "1",
         "-ar", str(SAMPLE_RATE), "-f", "f32le", "-"],
        check=True, stdout=subprocess.PIPE,
    ).stdout
    audio = torch.from_numpy(np.frombuffer(raw, dtype="<f4").copy())
    del raw
    maps = {mode: [] for mode in MODES}
    for first, last in request["connections"]:
        for mode, rows in infer(audio, (first, last, ()), pipeline).items():
            maps[mode].append(rows)
    if digest_file(args.wav) != before:
        raise ValueError("изменился WAV")
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump({**request, **maps, "load_s": load_s,
                   "inference_s": time.monotonic() - started,
                   "max_rss_kib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}, stream,
                  allow_nan=False)


def terminate(_signum, _frame):
    raise SystemExit(143)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, terminate)
    try:
        main()
    except Exception as error:
        sys.exit(f"Диаризация прервана ({type(error).__name__})")
