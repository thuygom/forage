#!/usr/bin/env python3
"""Fine-tune and export the small local target-sentiment model.

This is an offline build tool. Production only loads the emitted INT8 ONNX model.
"""

from __future__ import annotations

import argparse
import hashlib
from importlib.metadata import version
import json
import math
import os
from pathlib import Path
import random
import re
import tempfile
import time
import urllib.request


BASE_MODEL = "monologg/koelectra-small-v3-discriminator"
BASE_MODEL_REVISION = "7488f8db0f208beff4a1f3f9bb3ed04650a89ed7"
DATASET = "amphora/korfin-asc"
DATASET_REVISION = "07cc4a29341ef26e8614ae1139847f4d4888727d"
DATASET_FILE = "data/train-00000-of-00001-44ba6365e50c2c0a.parquet"
DATASET_SHA256 = "4f41939d72c1402fcea8c2a15e8f24b578c51baf642b5a874eeeac40a017b355"
TARGET_TOKEN = "[TGT]"
LABEL_TO_ID = {"NEGATIVE": 0, "NEUTRAL": 1, "POSITIVE": 2}
ID_TO_LABEL = {0: "negative", 1: "neutral", 2: "positive"}


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download_dataset(cache_dir: Path) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    destination = cache_dir / "korfinasc.parquet"
    if destination.exists() and sha256(destination) == DATASET_SHA256:
        return destination
    url = f"https://huggingface.co/datasets/{DATASET}/resolve/{DATASET_REVISION}/{DATASET_FILE}"
    temporary = destination.with_suffix(".download")
    urllib.request.urlretrieve(url, temporary)
    if sha256(temporary) != DATASET_SHA256:
        raise RuntimeError("KorFinASC dataset checksum mismatch")
    os.replace(temporary, destination)
    return destination


def mask_target(text: str, target: str) -> str | None:
    masked, count = re.subn(re.escape(target.strip()), TARGET_TOKEN, text, flags=re.IGNORECASE)
    return masked if count else None


def prepare_frame(dataset_path: Path):
    import pandas as pd

    frame = pd.read_parquet(dataset_path, columns=["SID", "TYPE", "SRC", "ASPECT", "SENTIMENT"])
    frame = frame.dropna().copy()
    frame["masked_text"] = [mask_target(str(src), str(aspect)) for src, aspect in zip(frame.SRC, frame.ASPECT)]
    unmatched = int(frame.masked_text.isna().sum())
    frame = frame[frame.masked_text.notna()].reset_index(drop=True)
    frame["label"] = frame.SENTIMENT.map(LABEL_TO_ID)
    if frame.label.isna().any():
        raise RuntimeError("unexpected sentiment label in KorFinASC")
    frame["label"] = frame.label.astype(int)
    return frame, unmatched


def grouped_split(frame, seed: int):
    import numpy as np
    from sklearn.model_selection import StratifiedGroupKFold

    splitter = StratifiedGroupKFold(n_splits=10, shuffle=True, random_state=seed)
    folds = np.full(len(frame), -1, dtype=np.int64)
    for fold, (_train, held_out) in enumerate(splitter.split(frame, frame.label, groups=frame.SRC)):
        folds[held_out] = fold
    if (folds < 0).any():
        raise RuntimeError("grouped split did not assign every row")
    return frame[folds >= 2].copy(), frame[folds == 1].copy(), frame[folds == 0].copy()


def seed_everything(seed: int) -> None:
    import torch

    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    if torch.cuda.is_available():
        torch.cuda.manual_seed_all(seed)


def encode_frame(tokenizer, frame, max_length: int):
    import torch
    from torch.utils.data import TensorDataset

    encoded = tokenizer(
        frame.masked_text.tolist(),
        padding="max_length",
        truncation=True,
        max_length=max_length,
        return_tensors="pt",
    )
    token_type_ids = encoded.get("token_type_ids", torch.zeros_like(encoded["input_ids"]))
    labels = torch.tensor(frame.label.to_numpy(), dtype=torch.long)
    return TensorDataset(encoded["input_ids"], encoded["attention_mask"], token_type_ids, labels)


def loader(dataset, batch_size: int, *, shuffle: bool, seed: int):
    import torch
    from torch.utils.data import DataLoader

    generator = torch.Generator().manual_seed(seed)
    return DataLoader(dataset, batch_size=batch_size, shuffle=shuffle, generator=generator, num_workers=0)


def forward_inputs(batch, device):
    return {
        "input_ids": batch[0].to(device, non_blocking=True),
        "attention_mask": batch[1].to(device, non_blocking=True),
        "token_type_ids": batch[2].to(device, non_blocking=True),
    }, batch[3].to(device, non_blocking=True)


def collect_logits(model, data_loader, device):
    import numpy as np
    import torch

    logits: list[object] = []
    labels: list[object] = []
    model.eval()
    with torch.inference_mode():
        for batch in data_loader:
            inputs, target = forward_inputs(batch, device)
            logits.append(model(**inputs).logits.float().cpu().numpy())
            labels.append(target.cpu().numpy())
    return np.concatenate(logits), np.concatenate(labels)


def classification_metrics(logits, labels, types):
    from sklearn.metrics import accuracy_score, confusion_matrix, f1_score

    predictions = logits.argmax(axis=1)

    def subset(mask):
        return {
            "count": int(mask.sum()),
            "accuracy": round(float(accuracy_score(labels[mask], predictions[mask])), 4),
            "macro_f1": round(float(f1_score(labels[mask], predictions[mask], average="macro")), 4),
        }

    import numpy as np

    all_rows = np.ones(len(labels), dtype=bool)
    return {
        "overall": subset(all_rows),
        "single_entity": subset(types == "SINGLE_ENT"),
        "multiple_entity": subset(types == "MULTIPLE_ENT"),
        "confusion_matrix": confusion_matrix(labels, predictions, labels=[0, 1, 2]).tolist(),
    }


def softmax(logits):
    import numpy as np

    shifted = logits - logits.max(axis=1, keepdims=True)
    values = np.exp(shifted)
    return values / values.sum(axis=1, keepdims=True)


def fit_temperature(logits, labels) -> float:
    import numpy as np

    best_temperature = 1.0
    best_nll = math.inf
    for temperature in np.linspace(0.25, 8.0, 311):
        probabilities = softmax(logits / temperature)
        nll = -np.log(np.clip(probabilities[np.arange(len(labels)), labels], 1e-9, 1.0)).mean()
        if nll < best_nll:
            best_nll = float(nll)
            best_temperature = float(temperature)
    return round(best_temperature, 4)


def expected_calibration_error(probabilities, labels, bins: int = 10) -> float:
    import numpy as np

    confidence = probabilities.max(axis=1)
    correct = probabilities.argmax(axis=1) == labels
    error = 0.0
    edges = np.linspace(0.0, 1.0, bins + 1)
    for lower, upper in zip(edges[:-1], edges[1:]):
        mask = (confidence > lower) & (confidence <= upper)
        if mask.any():
            error += float(mask.mean()) * abs(float(correct[mask].mean()) - float(confidence[mask].mean()))
    return round(error, 4)


def train_model(model, train_loader, validation_loader, device, *, epochs: int, learning_rate: float):
    import torch
    from sklearn.metrics import f1_score

    optimizer = torch.optim.AdamW(model.parameters(), lr=learning_rate, weight_decay=0.01)
    total_steps = max(1, epochs * len(train_loader))
    warmup_steps = max(1, int(total_steps * 0.1))

    def lr_factor(step: int) -> float:
        if step < warmup_steps:
            return step / warmup_steps
        return max(0.0, (total_steps - step) / max(1, total_steps - warmup_steps))

    scheduler = torch.optim.lr_scheduler.LambdaLR(optimizer, lr_factor)
    use_amp = device.type == "cuda"
    scaler = torch.amp.GradScaler("cuda", enabled=use_amp)
    best_f1 = -1.0
    best_state = None
    history: list[dict[str, float]] = []

    for epoch in range(1, epochs + 1):
        model.train()
        total_loss = 0.0
        for batch in train_loader:
            inputs, labels = forward_inputs(batch, device)
            optimizer.zero_grad(set_to_none=True)
            with torch.autocast(device_type=device.type, dtype=torch.float16, enabled=use_amp):
                output = model(**inputs, labels=labels)
                loss = output.loss
            scaler.scale(loss).backward()
            scaler.unscale_(optimizer)
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            scaler.step(optimizer)
            scaler.update()
            scheduler.step()
            total_loss += float(loss.detach())

        validation_logits, validation_labels = collect_logits(model, validation_loader, device)
        validation_f1 = float(
            f1_score(validation_labels, validation_logits.argmax(axis=1), average="macro")
        )
        history.append(
            {
                "epoch": epoch,
                "train_loss": round(total_loss / max(1, len(train_loader)), 5),
                "validation_macro_f1": round(validation_f1, 5),
            }
        )
        print(json.dumps(history[-1], ensure_ascii=False), flush=True)
        if validation_f1 > best_f1:
            best_f1 = validation_f1
            best_state = {name: value.detach().cpu().clone() for name, value in model.state_dict().items()}

    if best_state is None:
        raise RuntimeError("training did not produce a checkpoint")
    model.load_state_dict(best_state)
    return history


def export_onnx(model, tokenizer, output_dir: Path, max_length: int) -> Path:
    import torch
    from onnxruntime.quantization import QuantType, quantize_dynamic

    class Wrapper(torch.nn.Module):
        def __init__(self, classifier):
            super().__init__()
            self.classifier = classifier

        def forward(self, input_ids, attention_mask, token_type_ids):
            return self.classifier(
                input_ids=input_ids,
                attention_mask=attention_mask,
                token_type_ids=token_type_ids,
            ).logits

    output_dir.mkdir(parents=True, exist_ok=True)
    tokenizer.model_max_length = max_length
    tokenizer.backend_tokenizer.no_padding()
    tokenizer.backend_tokenizer.enable_truncation(max_length=max_length)
    tokenizer.backend_tokenizer.save(str(output_dir / "tokenizer.json"), pretty=False)
    example = tokenizer(
        f"{TARGET_TOKEN}은 신규 공급 계약을 체결했다.",
        return_tensors="pt",
        max_length=max_length,
        truncation=True,
    )
    token_type_ids = example.get("token_type_ids", torch.zeros_like(example["input_ids"]))
    quantized_path = output_dir / "model.int8.onnx"
    with tempfile.TemporaryDirectory(prefix="article-sentiment-onnx-") as temporary_dir:
        fp32_path = Path(temporary_dir) / "model.fp32.onnx"
        torch.onnx.export(
            Wrapper(model.cpu().eval()),
            (example["input_ids"], example["attention_mask"], token_type_ids),
            fp32_path,
            input_names=["input_ids", "attention_mask", "token_type_ids"],
            output_names=["logits"],
            dynamic_axes={
                "input_ids": {0: "batch", 1: "sequence"},
                "attention_mask": {0: "batch", 1: "sequence"},
                "token_type_ids": {0: "batch", 1: "sequence"},
                "logits": {0: "batch"},
            },
            opset_version=17,
            dynamo=False,
        )
        quantize_dynamic(
            fp32_path,
            quantized_path,
            weight_type=QuantType.QInt8,
            op_types_to_quantize=["MatMul", "Gemm"],
        )
    return quantized_path


def load_onnx_and_benchmark(model_path: Path, tokenizer, texts: list[str], max_length: int):
    import numpy as np
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    options.inter_op_num_threads = 1
    started = time.perf_counter()
    session = ort.InferenceSession(model_path, sess_options=options, providers=["CPUExecutionProvider"])
    load_ms = (time.perf_counter() - started) * 1000
    encoded = tokenizer(texts[:10], padding=True, truncation=True, max_length=max_length, return_tensors="np")
    inputs = {
        "input_ids": encoded["input_ids"].astype(np.int64),
        "attention_mask": encoded["attention_mask"].astype(np.int64),
        "token_type_ids": encoded.get("token_type_ids", np.zeros_like(encoded["input_ids"])).astype(np.int64),
    }
    for _ in range(5):
        session.run(["logits"], inputs)
    timings = []
    for _ in range(50):
        started = time.perf_counter()
        session.run(["logits"], inputs)
        timings.append((time.perf_counter() - started) * 1000)
    benchmark = {
        "cpu_threads": 2,
        "batch_size": len(inputs["input_ids"]),
        "session_load_ms": round(load_ms, 2),
        "mean_batch_ms": round(float(np.mean(timings)), 2),
        "p95_batch_ms": round(float(np.percentile(timings, 95)), 2),
    }
    return session, benchmark


def collect_onnx_logits(session, tokenizer, texts: list[str], max_length: int, batch_size: int = 128):
    import numpy as np

    logits = []
    for start in range(0, len(texts), batch_size):
        encoded = tokenizer(
            texts[start : start + batch_size],
            padding=True,
            truncation=True,
            max_length=max_length,
            return_tensors="np",
        )
        input_ids = encoded["input_ids"].astype(np.int64)
        inputs = {
            "input_ids": input_ids,
            "attention_mask": encoded["attention_mask"].astype(np.int64),
            "token_type_ids": encoded.get("token_type_ids", np.zeros_like(input_ids)).astype(np.int64),
        }
        logits.append(session.run(["logits"], inputs)[0])
    return np.concatenate(logits)


def parse_args() -> argparse.Namespace:
    project_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", type=Path, default=project_root / "models" / "article_sentiment")
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=Path(tempfile.gettempdir()) / "websearch-article-sentiment-build",
    )
    parser.add_argument("--epochs", type=int, default=8)
    parser.add_argument("--batch-size", type=int, default=64)
    parser.add_argument("--learning-rate", type=float, default=5e-5)
    parser.add_argument("--max-length", type=int, default=192)
    parser.add_argument("--seed", type=int, default=42)
    return parser.parse_args()


def main() -> None:
    import numpy as np
    import torch
    from transformers import AutoModelForSequenceClassification, AutoTokenizer

    args = parse_args()
    seed_everything(args.seed)
    dataset_path = download_dataset(args.cache_dir)
    frame, unmatched = prepare_frame(dataset_path)
    train_frame, validation_frame, test_frame = grouped_split(frame, args.seed)
    print(
        json.dumps(
            {
                "usable_rows": len(frame),
                "unmatched_rows_dropped": unmatched,
                "train": len(train_frame),
                "validation": len(validation_frame),
                "test": len(test_frame),
            },
            ensure_ascii=False,
        ),
        flush=True,
    )

    tokenizer = AutoTokenizer.from_pretrained(
        BASE_MODEL,
        revision=BASE_MODEL_REVISION,
        cache_dir=args.cache_dir,
    )
    tokenizer.add_special_tokens({"additional_special_tokens": [TARGET_TOKEN]})
    model = AutoModelForSequenceClassification.from_pretrained(
        BASE_MODEL,
        revision=BASE_MODEL_REVISION,
        cache_dir=args.cache_dir,
        num_labels=3,
        id2label=ID_TO_LABEL,
        label2id={label: index for index, label in ID_TO_LABEL.items()},
    )
    model.resize_token_embeddings(len(tokenizer))
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    model.to(device)

    train_dataset = encode_frame(tokenizer, train_frame, args.max_length)
    validation_dataset = encode_frame(tokenizer, validation_frame, args.max_length)
    test_dataset = encode_frame(tokenizer, test_frame, args.max_length)
    history = train_model(
        model,
        loader(train_dataset, args.batch_size, shuffle=True, seed=args.seed),
        loader(validation_dataset, args.batch_size * 2, shuffle=False, seed=args.seed),
        device,
        epochs=args.epochs,
        learning_rate=args.learning_rate,
    )
    model_path = export_onnx(model, tokenizer, args.output_dir, args.max_length)
    session, benchmark = load_onnx_and_benchmark(
        model_path,
        tokenizer,
        test_frame.masked_text.head(10).tolist(),
        args.max_length,
    )
    validation_logits = collect_onnx_logits(
        session,
        tokenizer,
        validation_frame.masked_text.tolist(),
        args.max_length,
    )
    test_logits = collect_onnx_logits(
        session,
        tokenizer,
        test_frame.masked_text.tolist(),
        args.max_length,
    )
    validation_labels = validation_frame.label.to_numpy()
    test_labels = test_frame.label.to_numpy()
    temperature = fit_temperature(validation_logits, validation_labels)
    metrics = classification_metrics(test_logits, test_labels, test_frame.TYPE.to_numpy())
    probabilities = softmax(test_logits / temperature)
    metrics["temperature"] = temperature
    metrics["expected_calibration_error"] = expected_calibration_error(probabilities, test_labels)
    metadata = {
        "schema_version": "article_sentiment_model/v1",
        "model": "koelectra-small-v3-korfinasc-tgt-int8",
        "method": "local_target_sentiment_onnx/v1",
        "base_model": {
            "id": BASE_MODEL,
            "revision": BASE_MODEL_REVISION,
            "license": "Apache-2.0",
            "parameters": int(sum(parameter.numel() for parameter in model.parameters())),
        },
        "dataset": {
            "id": DATASET,
            "revision": DATASET_REVISION,
            "file_sha256": DATASET_SHA256,
            "license": "CC-BY-SA-4.0",
            "usable_rows": len(frame),
            "unmatched_rows_dropped": unmatched,
        },
        "input": {
            "target_token": TARGET_TOKEN,
            "max_length": args.max_length,
            "requires_target_match": True,
        },
        "labels": {str(index): label for index, label in ID_TO_LABEL.items()},
        "temperature": temperature,
        "split": {
            "strategy": "stratified_group_10_fold_by_source",
            "seed": args.seed,
            "train_rows": len(train_frame),
            "validation_rows": len(validation_frame),
            "test_rows": len(test_frame),
        },
        "training": {
            "epochs": args.epochs,
            "batch_size": args.batch_size,
            "learning_rate": args.learning_rate,
            "history": history,
        },
        "test_metrics": metrics,
        "runtime": {
            "format": "ONNX INT8 dynamic quantization",
            "model_file": model_path.name,
            "model_bytes": model_path.stat().st_size,
            "model_sha256": sha256(model_path),
            "tokenizer_file": "tokenizer.json",
            "tokenizer_bytes": (args.output_dir / "tokenizer.json").stat().st_size,
            "tokenizer_sha256": sha256(args.output_dir / "tokenizer.json"),
            "benchmark": benchmark,
        },
        "builder_versions": {
            name: version(name)
            for name in (
                "huggingface-hub",
                "numpy",
                "onnx",
                "onnxruntime",
                "pandas",
                "pyarrow",
                "scikit-learn",
                "tokenizers",
                "transformers",
            )
        } | {
            "torch": torch.__version__,
        },
    }
    (args.output_dir / "metadata.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(metadata["test_metrics"], ensure_ascii=False, indent=2), flush=True)
    print(json.dumps(metadata["runtime"], ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
