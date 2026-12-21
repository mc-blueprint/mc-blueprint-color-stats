# M4向け配布契約

Issue #87のD15-v2をM4パックビルダー（`colorstats.pack`）へ接続するための配布契約。
入力は適格openまたは確認済みanalysis_onlyから得た非表現的統計に限る。
モデル重みはopen必須。NC/academic/restricted・不明・利用停止・根拠失効は除外し件数を残す。

配布物は次のallowlistから新規生成し、内部artifactをコピーして作らない。

- 配色データ（`colorpack.json` v1）：集計色分布・材質比率・共起関係と支持情報。原画像の表現を再構成するデータを含めない。
- 正本スキーマ準拠provenance：`dataLicense: "MIT"`、重複除外後の`inputs`/`subjects`、`licenses`、`attributions`、`snapshot: {id, sha256}`、`generator: {repository, commit}`。
- 条件上必要な帰属・通知：適格 CC BY 画像の個別 `source`/`author`/`license`/`url` とデータセット注釈（COCO / COCO-Stuff / Open Images V7: `cc-by-4.0`）を漏れなく重複排除・決定的ソートして記載する。帰属不要な PDM/CC0/PD の個別作者・URLは配布しない。ダミー集約文言は禁止する。
- `DATA_LICENSE`：生成配色データ（`colorpack.json`）に適用するMIT本文、元データセット注釈および元画像がMITではない旨の明確な区分表示、ならびに帰属通知。

原本・取得縮小画像・切抜き・テクスチャ・座標マスク・CVAT画像/注釈/manifest/ZIP・内部snapshot、
source/asset/runの詳細、座標・自由文・検索履歴・署名URL・ローカルパス・OSユーザー名は配布入力と区別し、混入時はビルドを失敗させる。
新規統計利用停止は削除要求受付時に反映する。内部入力索引と削除・除外台帳を使い再ビルド可能にする。
原画像の期限清掃だけでは完成済みの非表現的統計を一律失効させない。

## M4 配色パックv1 ビルダーと検証器（Issue #191）

- ビルダー：`colorstats.pack.builder.build_colorpack` および CLI `python -m colorstats.pack.cli`
  - 検証済み固定snapshot（`snapshot.verify` 通過）と `dataset_stats.summarize_dataset_snapshot` から `colorpack.json` v1（`formatVersion: 1`, `packVersion: "1.0.0"`, `taxonomyVersion: "0.1.0"`, `vocabularyVersion: "1.0.0"`）を決定的に生成する。
  - 直接支持ゲート：
    - `palettePrior`: `subjects >= 10` かつ `nEff >= 10.0` の役割のみ採用。
    - `materialPrior`: `subjects >= 10` かつ `nEff >= 10.0` の材質のみ採用して再正規化（和 `1±1e-6`、非負、未収録材質混入ゼロ）。
    - `relationRule`: 全体 `subjects >= 10` & `nEff >= 10.0` かつ有彩色 `chromatic_subjects >= 10` & `chromatic_nEff >= 10.0` のペアのみ採用。
    - `accentRule`: 未支持時は `[]`。支持未達・未観測は人工補造せず欠損のまま残す。
  - CLIはクリーンツリー上の確定Git commit（実Git `HEAD`）を必須検査して `provenance.generator.commit` へ刻み、`colorpack.json`・`DATA_LICENSE`・支持範囲レポート（JSON/Markdown）・`sha256-manifest.json` を一括出力する（書込み前に全生成文書・レポートへ配布境界スキャンを適用）。
- 検証器：`colorstats.pack.validate` および `colorstats.pack_boundary.validate_colorpack_boundary`
  - 正本 `mcblueprint.colorpack.parse_colorpack`（契約 commit `35173055db7046eb21ef1d0a379e8dcc1c8429a3`）で構造・意味検証（重複キー・非有限数・5分位点昇順・定義域・`dh.origin ∈ [-π, π)`・材質確率和・provenance整合）を実行する。
  - D15不適格ライセンス（`-SA`/`-NC`/`-ND`）・非openモデル重み・ローカルパス（`C:\Users\...`, `/Users/...`, `/home/...`, `file://` 等）・マスク座標・撮影座標・自由文検索履歴・ダミー集約文言の混入を拒否する。
  - DB接続時は `retention.lock(session)` と `retention.check_selection(session, selection)` を同一トランザクションロック内で照合し、削除要求済み資産が混入すればビルドを失敗させる。
- #88の旧受け口 `colorstats.pack_boundary.validate_public(payload, session=..., selection=...)` と `tests/test_retention.py` の回帰は後方互換で維持する。

目的・保持期間・GitHub Issue窓口と管理手順は[保持・削除](retention.md)を参照する。
