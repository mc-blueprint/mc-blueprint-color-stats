"""ゲートのない公式SAM 2・Grounding DINO重みだけを取得する。"""

import argparse
import json
from pathlib import Path

from huggingface_hub import HfApi, snapshot_download

from colorstats.analyze.segment_models import REPOSITORIES

VARIANTS = {
    "tiny": {
        "sam2": ("sam2", REPOSITORIES["sam2"], None),
        "dino": ("dino", REPOSITORIES["dino"], None),
    },
    "base": {
        "sam2": (
            "sam2-base-plus",
            "facebook/sam2.1-hiera-base-plus",
            "b7320756a13354e7530a63935656d35b2f91a290",
        ),
        "dino": (
            "dino-base",
            "IDEA-Research/grounding-dino-base",
            "12bdfa3120f3e7ec7b434d90674b3396eccf88eb",
        ),
    },
}


def _check_apache2(info, repository):
    card_license = getattr(getattr(info, "card_data", None), "license", None)
    tags = set(getattr(info, "tags", None) or ())
    if str(card_license or "").lower() != "apache-2.0" and "license:apache-2.0" not in tags:
        raise RuntimeError(f"{repository}のApache-2.0ライセンスを確認できません")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--models", type=Path, required=True)
    parser.add_argument("--variant", choices=tuple(VARIANTS), default="tiny")
    args = parser.parse_args()
    api = HfApi(token=False)
    for name in ("sam2", "dino"):
        subdir, repository, expected_revision = VARIANTS[args.variant][name]
        info = api.model_info(repository, revision=expected_revision)
        if info.gated:
            raise RuntimeError(f"{repository}はゲート付きのため取得しません")
        if expected_revision is not None and info.sha != expected_revision:
            raise RuntimeError(f"{repository}のrevisionが固定値と一致しません")
        if args.variant == "base":
            _check_apache2(info, repository)
        directory = args.models / subdir
        snapshot_download(
            repository, revision=info.sha, token=False, local_dir=directory,
            allow_patterns=["*.safetensors", "*.json", "*.txt", "*.model", "LICENSE*", "README.md"],
        )
        provenance = {"repository": repository, "revision": info.sha, "license_class": "open"}
        if args.variant == "base":
            provenance["license"] = "apache-2.0"
        (directory / "source.json").write_text(json.dumps(provenance) + "\n", encoding="utf-8")
        print(json.dumps(provenance))


if __name__ == "__main__":
    main()
