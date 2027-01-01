"""Build the exact offline cache used by the local search worker."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

REPO = "Qdrant/Qwen3-Embedding-0.6B-onnx"
REVISION = "af95f2c416ffe9379369ad64f9113e865db6112c"
FOLDER = "models--" + REPO.replace("/", "--")
FILES = {
    "config.json": "da2b52e46d1469b9f6ff3a45e2bec36b2bb667de5ea9dd5a076e8bfe3b30cc05",
    "onnx/model.onnx": "754d6ba1c7a323d7b3af0d85b8268f8b716b0cd362ce73295e0f71d3dd831639",
    "onnx/model.onnx_data": "15d02a315e3b95296700c73d72a436e79facf4e17d919345bed730e98433bcb4",
    "special_tokens_map.json": "76862e765266b85aa9459767e33cbaf13970f327a0e88d1c65846c2ddd3a1ecd",
    "tokenizer.json": "def76fb086971c7867b829c23a26261e38d9d74e02139253b38aeb9df8b4b50a",
    "tokenizer_config.json": "1c45aaa97b2bec1d2e1ab0df53e1b2ed2f9568b871b25ca56095c0b83a5d4e93",
}


def download() -> Path:
    """Public pinned weights only. Do not use the user's Hugging Face credentials."""
    from huggingface_hub import snapshot_download

    return Path(
        snapshot_download(repo_id=REPO, revision=REVISION, allow_patterns=list(FILES), token=False)
    )


def bundle(snapshot: Path, target: Path) -> None:
    """Never copy a whole cache, its metadata or a link into the application."""
    model = target / FOLDER
    for name, expected in FILES.items():
        destination = model / "snapshots" / REVISION / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(snapshot / name, destination)
        with destination.open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() != expected:
                raise ValueError(f"离线检索模型校验失败，文件 {name}")
    (model / "refs").mkdir()
    (model / "refs" / "main").write_text(REVISION)
    shutil.copyfile(Path(__file__).with_name("Apache-2.0.txt"), target / "LICENSE.txt")
    (target / "NOTICE.txt").write_text(
        "Qwen3-Embedding-0.6B, Qwen team. ONNX conversion by Qdrant.\n"
        f"Unmodified files from https://huggingface.co/{REPO}/tree/{REVISION}\n"
        "https://huggingface.co/Qwen/Qwen3-Embedding-0.6B\n"
        "Distributed under the Apache License, Version 2.0. See LICENSE.txt.\n"
    )
