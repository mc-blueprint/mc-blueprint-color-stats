"""配色パックv1・DATA_LICENSE・支持範囲レポート・SHA-256マニフェスト生成CLI。"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from colorstats.dataset.audit import load_dataset_sources_config
from colorstats.pack.builder import (
    DEFAULT_MIN_N_EFF,
    DEFAULT_MIN_SUBJECTS,
    DEFAULT_PACK_VERSION,
    DEFAULT_REPOSITORY,
    HEX40_RE,
    build_colorpack,
    load_canonical_vocabulary,
    render_pack_support_report_markdown,
)
from colorstats.pack.license_doc import generate_data_license
from colorstats.pack.validate import validate_public_document_text


def resolve_git_commit(repo_dir: Path) -> str:
    """クリーンな作業ツリー上の確定Git HEAD（40桁小文字16進）を取得する。"""
    status = subprocess.run(
        ["git", "-C", str(repo_dir), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    )
    if status.stdout.strip():
        raise ValueError(
            "作業ツリーに未コミット変更があります。確定commit（クリーンツリー）から生成してください"
        )
    rev = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    head = rev.stdout.strip()
    if not HEX40_RE.fullmatch(head):
        raise ValueError(f"HEAD のcommit SHAが不正です: {head}")
    return head


def _write_lf(path: Path, text: str) -> dict[str, Any]:
    data = text.replace("\r\n", "\n").encode("utf-8")
    path.write_bytes(data)
    return {
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
    }


def build_and_write_pack(
    snapshot_dir: Path,
    expected_hash: str,
    output_dir: Path,
    *,
    commit_sha: str,
    pack_version: str = DEFAULT_PACK_VERSION,
    repository: str = DEFAULT_REPOSITORY,
    dataset_config: dict[str, Any] | None = None,
    vocabulary: dict[str, Any] | None = None,
    min_subjects: int = DEFAULT_MIN_SUBJECTS,
    min_n_eff: float = DEFAULT_MIN_N_EFF,
    session: Any = None,
) -> dict[str, Any]:
    """配色パックv1・DATA_LICENSE・支持範囲レポート・sha256-manifest.json を一括出力する。"""
    result = build_colorpack(
        snapshot_dir,
        expected_hash,
        commit_sha=commit_sha,
        pack_version=pack_version,
        repository=repository,
        dataset_config=dataset_config,
        vocabulary=vocabulary,
        min_subjects=min_subjects,
        min_n_eff=min_n_eff,
        session=session,
    )

    license_text = generate_data_license(result.pack)
    report_json = (
        json.dumps(
            result.support_report,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
            allow_nan=False,
        )
        + "\n"
    )
    report_md = render_pack_support_report_markdown(result.support_report)

    # 書込み前に生成文書・レポートすべてに対して配布境界スキャンを実行する
    validate_public_document_text(license_text, "DATA_LICENSE")
    validate_public_document_text(report_json, "support-report.json")
    validate_public_document_text(report_md, "support-report.md")

    output_dir.mkdir(parents=True, exist_ok=True)
    files_manifest = {
        "colorpack.json": _write_lf(output_dir / "colorpack.json", result.pack_json),
        "DATA_LICENSE": _write_lf(output_dir / "DATA_LICENSE", license_text),
        "support-report.json": _write_lf(output_dir / "support-report.json", report_json),
        "support-report.md": _write_lf(output_dir / "support-report.md", report_md),
    }
    sha_manifest = {
        "formatVersion": result.pack["formatVersion"],
        "packVersion": result.pack["packVersion"],
        "taxonomyVersion": result.pack["taxonomyVersion"],
        "vocabularyVersion": result.pack["vocabularyVersion"],
        "snapshot": result.pack["provenance"]["snapshot"],
        "generator": result.pack["provenance"]["generator"],
        "files": files_manifest,
    }
    manifest_text = (
        json.dumps(sha_manifest, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False)
        + "\n"
    )
    _write_lf(output_dir / "sha256-manifest.json", manifest_text)
    return sha_manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="検証済み固定snapshotから正本スキーマ準拠の配色パックv1・DATA_LICENSE・支持範囲レポートを生成する"
    )
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--snapshot-id", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--config", type=Path, default=Path("configs/dataset_sources.yaml"))
    parser.add_argument("--dataset", default="coco_stuff_164k")
    parser.add_argument("--vocabulary", type=Path)
    parser.add_argument("--pack-version", default=DEFAULT_PACK_VERSION)
    parser.add_argument("--repository", default=DEFAULT_REPOSITORY)
    parser.add_argument("--repo-dir", type=Path, default=Path("."))
    parser.add_argument("--min-subjects", type=int, default=DEFAULT_MIN_SUBJECTS)
    parser.add_argument("--min-n-eff", type=float, default=DEFAULT_MIN_N_EFF)
    parser.add_argument("--database-url")
    args = parser.parse_args(argv)

    commit_sha = resolve_git_commit(args.repo_dir)
    ds_cfg = None
    if args.config and args.config.exists():
        cfg = load_dataset_sources_config(args.config)
        ds_cfg = (cfg.get("datasets") or {}).get(args.dataset)
    vocab = load_canonical_vocabulary(args.vocabulary)

    if args.database_url:
        engine = create_engine(args.database_url)
        try:
            with Session(engine) as session, session.begin():
                sha_manifest = build_and_write_pack(
                    args.snapshot,
                    args.snapshot_id,
                    args.output_dir,
                    commit_sha=commit_sha,
                    pack_version=args.pack_version,
                    repository=args.repository,
                    dataset_config=ds_cfg,
                    vocabulary=vocab,
                    min_subjects=args.min_subjects,
                    min_n_eff=args.min_n_eff,
                    session=session,
                )
        finally:
            engine.dispose()
    else:
        sha_manifest = build_and_write_pack(
            args.snapshot,
            args.snapshot_id,
            args.output_dir,
            commit_sha=commit_sha,
            pack_version=args.pack_version,
            repository=args.repository,
            dataset_config=ds_cfg,
            vocabulary=vocab,
            min_subjects=args.min_subjects,
            min_n_eff=args.min_n_eff,
        )

    print(json.dumps(sha_manifest, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
