# 粗い地表親と細分roleの採択（Issue #180）

## 版と採択

`segment`のmethodを明示的に`oneformer-ground-evidence-v2`にすると、
`region-policy-v2`／`ade-role-parents-v3`で処理する。
`oneformer-ground-evidence-v3`を指定すると、`region-policy-v3`／`ade-role-parents-v3`で処理し、
v2の制約に加えて旧許容表（`ade-role-parents-v2`）で複数roleが同時支持した画素（`old_count > 1`）を
単独roleへ自動昇格させず`conflict`保留を維持する（新たな閾値パラメータは追加しない）。
既存の`oneformer-region-v1`／`region-policy-v1`／`ade-role-parents-v2`、`region-policy-v2`、
および可視壁材policyの処理・hashは変更しない。過去runの更新や移行はしない。

| 地表role | 支持するOneFormerモデルID（0始まり） |
| --- | --- |
| ground_grass | 9（grass） |
| sand | 46（sand） |
| path_natural | 52（path）、91（dirt track） |
| ground_soil、rock_face、rock_scree、snow_ice | なし |

採択候補はraw候補maskと上記semanticの交差である。field・earth・mountain・hill・
land等だけでは細分を保証しない。rockも岩面と崩石を区別しないため支持に使わない。
候補が単独であることや高scoreは採択根拠にしない。raw候補そのものは保存し続ける。

旧対応表で支持されたが新版で支持されず、他roleにも採択されない部分を
`coarse_support`としてvoidに残す。残存異role交差は`conflict`とし、
それ以外の候補のsemantic不支持を`semantic_mismatch`とする。
`coarse_support`は成功run内の除外理由であり、assetの採否を更新する操作ではない。
壁と木の同親集約、sky/person除外、その他roleの対応は旧版と同じである。

score最大、一律優先順、閾値緩和、境界膨張、許容表の一律拡大は行わない。
入力・モデル・prompt・候補閾値・復元格子を固定し、policyと対応表SHAを設定hash・
ProcessingRun・artifactに含める。新版のclass-info識別はJSON内容で固定し、
改行形式でhashが変わらない。旧版の識別方法は変えない。

## 正規runと後続

`docs/segment.md`のQueue/Workerと`ops.deploy.m3_analysis`の別設定freeze/runを使う。
新版methodでも固定prep run・入力SHAと配置済みOneFormer/DINO/SAM2を要求する。
新版と旧版のsegment runは相互に再利用できない。shade/colorは版・対応表・
入力／出力SHAを検証した有効maskを使い、rawへの代替を行わない。
#122の固定されたP6品質契約を新版へ切り替えるものではない。

#181は木／岩の候補生成、prompt／モデル比較、岩表面の独立した支持根拠を担当する。
共有するconstrainと対応表の変更は#180の確定commit後に行い、既存版を上書きしない。

## Issue #181 の v4 バリアントと候補モデル識別

`v4` 系は以下の 5 版を追加し、既存 `v1`/`v2`/`v3`/可視壁材の処理・対応表・`policy_hash` および既存 `tiny` モデルの `config_hash` は不変に保つ。

| method | version | 親対応表 | `mountain`/`hill` 非競合 `tree` 救済 |
| --- | --- | --- | --- |
| `oneformer-ground-evidence-v4-tree` | `region-policy-v4-tree` | `ade-role-parents-v3` | 有効（`[16, 68]` 限定） |
| `oneformer-ground-evidence-v4-rock-face` | `region-policy-v4-rock-face` | `ade-role-parents-v4-face`（`rock_face: [34]`） | 無効 |
| `oneformer-ground-evidence-v4-rock-both` | `region-policy-v4-rock-both` | `ade-role-parents-v4-both`（`rock_face/rock_scree: [34]`） | 無効 |
| `oneformer-ground-evidence-v4-full-face` | `region-policy-v4-full-face` | `ade-role-parents-v4-face` | 有効（`[16, 68]` 限定） |
| `oneformer-ground-evidence-v4-full-both` | `region-policy-v4-full-both` | `ade-role-parents-v4-both` | 有効（`[16, 68]` 限定） |

- `tree` 救済有効版では、親 role 単位（`real_terrain/tree`）で raw 候補を集約し、他親 role の raw 候補が重ならない画素に限り OneFormer `16: mountain` / `68: hill` 上の `tree` を支持する。
- `v4` 全版で `v3` と同じ旧競合維持（`legacy_conflict_retained_pixels`）と 6 集合完全排他分割を維持する。
- `segment` は `source.json` が存在する場合に許可一覧（`ALLOWED_REPOSITORIES`）と `license_class == "open"` を検証してリポジトリを識別する。`m3_analysis` の `settings.segment.model_subdirs` は `payload` へ転記せず、モデルディレクトリ解決と再利用照合のみに使う。

## 評価

合成入力の成功は精度改善の証明ではない。新しい60枚について、ユーザーが各提示領域を
「正しい／誤り／曖昧」で判定し、raw候補・semantic・最終roleを分けて比較する。
画素単位の正解注釈は作らず、領域判定から画素精度を推定しない。
#122標本を流用・差替えせず、旧原画像も利用しない。

誤採用を増やさないことに加え、正しい採択を保留へ落とした分を欠測として報告する。
単に全領域をvoidにして合格としない。実標本の評価までは未評価とし、PRを作成しない。

## Issue #181 評価結果（48 枚・1,200 点＋最終領域ブラインド目視）

事前固定計画（`plan_sha256: cc95e024999bdc86d0b19c103c5efbc75f1e3e1c1873185f9be8483f7f8f30a2`、計画変更 01/02 凍結済み、基準変更なし）に基づき、独立な 48 枚（6 層×8 枚、1,200 点）で `C0`〜`C3` × 6 方針のアブレーションとブラインド最終領域目視（重複排除 81 ユニット／展開 108 レコード）を実施した。

- **最終判定**：`PASS_TREE_ONLY`（段階採用：木軸のみ採用、岩面・崩石は `v3` 空支持に据置き）
- **採用構成**：`C1 / P0`（`oneformer-ground-evidence-v3` / `region-policy-v3` / `policy_hash: beb66f73550cc8ad683a90d6194202ac10cc61410c5e081447cc591967cf2a27`、既存 `tiny` 重み維持）
  - 変更 prompt（4 ラベル、他 16 ラベルは現行既定値）：`vegetation_tree_canopy="trees and forest foliage"`、`tree_trunk="tree trunk and branches"`、`rock_face="bare rock cliff face"`、`rock_scree="scree gravel and loose boulders"`
  - `configs/segment_stats.yaml` は #122 P6 契約維持のため変更しない。`ops.deploy.m3_analysis` の別設定 freeze/run で指定する。

| 項目 | `C0 / P0`（ベースライン） | `C1 / P0`（採用） | 判定 |
| --- | --- | --- | --- |
| G1（完全性・曖昧上限） | 1,200 点（曖昧 46 <= 240、木正例 195、非木 959）、目視 81 ユニット（曖昧 0 <= 16） | 同左 | PASS |
| 軸 T：木 点被覆（保守的） | 74/195 (37.95%) | 91/195 (46.67%, +8.72 pt >= +8.0 pt) | PASS |
| 軸 T：木 点 FPR（保守的） | 9/959 (0.94%) | 10/959 (1.04%, +0.10 pt <= +1.0 pt) | PASS |
| 軸 T：画像別診断（25 枚） | — | 改善 7 / 不変 17 / 悪化 1、95% CI `[+1.36%, +19.67%]` | 参考 |
| G2：`tree` 領域誤り数（全層非増加） | 4/27（正答率 85.19%） | 1/27（正答率 96.30%） | PASS |
| G2：監視 6 role 全体誤り数（全 role・全層非増加） | 11/54（正答率 79.63%） | 8/54（正答率 85.19%） | PASS |
| G3：`mountain`/`hill` 上の岩採択 | 0 画素 | 0 画素 | PASS |
| G4：安全条件・既存正例退行 | — | 退行 2 <= 3 | PASS |
| 軸 R：岩面採択回復 | 0/0 | 0/0（`P0` 据置き） | 未達（据置き） |

- **所見**：`C1` prompt により `tree` 正例 195 点の `raw_miss` が `51 → 33` に減少し、`v3` 方針・`tiny` 重みのまま木軸を達成した。一方、`rock_face` 正例 243 点は raw 候補が 210 点（86.4%）を捉えたものの OneFormer `34: rock, stone` の被覆が 4.94% に留まり 81.48% が `16: mountain` / `68: hill` に吸収された（`coarse_support = 191`）ため未達・据置きとした。
- **v4 5 版・モデル識別の保持**：本番 DB に append-only 登録した評価 192 run の再現性・監査性を維持するため、`v4` 5 版と `C3` モデル識別コードは保持する（既存 `v1`/`v2`/`v3`/`visible_wall` の `policy_hash` と `tiny` の `config_hash` は不変）。
