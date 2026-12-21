# 既存データセット一次実測ゲート監査レポート（Issue #189）

## 1. 監査目的と判定サマリー

Issue #189 に基づき、既存公開データセット（第 1 候補：COCO-Stuff 164K、第 2 候補：Open Images V7）の公式メタデータ実物を取得し、D15 権利ゲート・帰属必須項目・アノテーションライセンス整合・屋外建築フィルタ・保守的被写体クラスタリングによる役割/材質別 `n` / `subjects` / `nEff` を一次実測した。

| 候補データセット | 総画像数 | D15 適格画像数 | 建築部位クラス | 判定 | 主な根拠 |
| --- | ---: | ---: | --- | --- | --- |
| COCO-Stuff 164K（単独） | 123,287 | 470 (`pdm` のみ) | 一部あり (`wall-*`, `roof`, `floor-*`, `stairs`, `pavement`, `road`) | 単体では不足 | 公式 JSON に `author` 欄が存在せず、`CC BY 2.0` 全 20,327 件が `missing_attribution` で除外。`-SA/-NC/-ND` 102,490 件除外。 |
| **COCO-Stuff 164K + Open Images V7 オフライン帰属照合** | 123,287 | **2,682** (`pdm` 470 + 帰属確定 `cc-by-2.0` 2,212) | 建築 6 役割・地形 9 役割 | **採用（主要データセット）** | 外部 API 照会ゼロで Open Images V7 公式 CSV（CC BY 4.0）と Flickr `photo_id` をオフライン照合。`Author` 付与＋保守的被写体クラスタリング後も、対応クラスのある全建築 6 役割・全建築役割×材質 6 ペア・全地形 9 役割が `subjects >= 10` かつ `nEff >= 10.0` を達成（JOIN ヒット `cc-by-2.0` 2,212 枚単体でも全項目達成）。 |
| Open Images V7 (Seg 350) | 1,910,098 | 1,910,098 (`cc-by-2.0`) | **なし**（`Lighthouse`・`Skyscraper`・`Door handle` のみ） | 主要データセットとしては不採用（**オフライン帰属照合元として活用**） | `Author` / `OriginalLandingURL` / `License` は 100% 充足、メタデータ・アノテーションとも `CC BY 4.0`。Segmentation 350 クラスに建築部位・主要地形クラスがないため主データセットには不採用とし、COCO `CC BY 2.0` のオフライン帰属照合に利用する。 |

**結論**: **COCO-Stuff 164K（`PDM` 470 枚 + Open Images V7 公式メタデータ CSV によるオフライン Flickr `photo_id` 帰属照合 `CC BY 2.0` 2,212 枚 = 計 2,682 枚、2,508 subjects）を採用する。**

- 外部 API 照会ゼロ（Flickr REST API の商用事前審査要件や oEmbed 大量照会の利用規約未確定リスクを完全に回避）かつ 100% 公開オープンデータ（COCO / COCO-Stuff / Open Images V7 のいずれも `CC BY 4.0` メタデータ・アノテーション）のみで帰属と権利を確定できる。
- `CC BY-SA` データセット（GOOSE 等）への拡張は行わない。
- COCO-Stuff に対応クラスが存在しない建築 4 役割（`frame` / `trim` / `window_frame` / `accent`）については、引き続き既存の自前収集パイプライン（Wikimedia Commons / Openverse 等）で補完する。

---

## 2. COCO-Stuff 164K（COCO 2017）一次実測結果

対象公式ファイル：`instances_train2017.json`, `instances_val2017.json`, `stuff_train2017.json`, `stuff_val2017.json`（重複除く総画像数 123,287 枚、172 カテゴリ）。集計 JSON：[coco_stuff_164k_audit.json](../bench/issue189/coco_stuff_164k_audit.json)。

### 2.1 画像メタデータ構造と D15 ライセンス内訳

公式 JSON の `images` 要素のキーは `coco_url`, `date_captured`, `file_name`, `flickr_url`, `height`, `id`, `license`, `width` の 8 種のみであり、**`author` 欄が存在しない**。

| ライセンス区分 | 正規化ID | 件数 | D15 判定（単体） | オフライン照合後 | 主な除外理由 |
| --- | --- | ---: | --- | --- | --- |
| Attribution-NonCommercial-ShareAlike 2.0 | `cc-by-nc-sa-2.0` | 34,309 | 除外 | 除外 | `license_conditions`, `license_not_allowed` |
| Attribution-NonCommercial-NoDerivs 2.0 | `cc-by-nc-nd-2.0` | 33,598 | 除外 | 除外 | `license_conditions`, `license_not_allowed` |
| Attribution 2.0 (`CC BY 2.0`) | `cc-by-2.0` | 20,327 | 帰属欠落により除外 | **2,212 件適格**（Open Images V7 公式 CSV と `photo_id` 一致・ライセンス一致確認済み） | 単体時は `missing_attribution`, `missing_provenance` |
| Attribution-NonCommercial 2.0 | `cc-by-nc-2.0` | 17,027 | 除外 | 除外 | `license_conditions`, `license_not_allowed` |
| Attribution-ShareAlike 2.0 | `cc-by-sa-2.0` | 11,318 | 除外 | 除外 | `license_conditions`, `license_not_allowed` |
| Attribution-NoDerivs 2.0 | `cc-by-nd-2.0` | 6,238 | 除外 | 除外 | `license_conditions`, `license_not_allowed` |
| No known copyright restrictions | `pdm` | 470 | **適格** | **適格**（470 件） | なし（train: 465, val: 5） |
| United States Government Work | `pd` | 0 | — | — | — |

### 2.2 オフライン Flickr `photo_id` 帰属照合と屋外・最小面積通過件数

Open Images V7 公式画像 CSV（`train-images-boxable-with-rotation.csv`, `validation-images-with-rotation.csv`, `test-images-with-rotation.csv`、計 1,910,098 件・全件 `cc-by-2.0`）から `OriginalLandingURL` / `OriginalURL` の Flickr `photo_id` を抽出し、COCO 2017 `CC BY 2.0`（20,327 件、全件 `photo_id` 抽出成功）と完全オフラインで照合した。ライセンス不一致スキップは 0 件、一致確定は **2,212 件**（`Author` + `date_captured` による保守的被写体クラスタリング後 **2,038 subjects**）であった。

| 区分 | 候補画像数 | 屋内除外 | 屋外通過 | 非除外マップ対象通過 (`>= 1%`) | 役割/地形通過 (`>= 1%`) | 建築役割通過 (`>= 1%`) | 地形通過 (`>= 1%`) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `PDM` のみ（単体適格） | 470 | 68 | 402 | 358 | 356 | 177 | 250 |
| オフライン照合 `CC BY 2.0` のみ | 2,212 | 753 | 1,459 | 1,199 | 1,179 | 642 | 907 |
| **採用合算 (`PDM` + 照合 `CC BY 2.0`)** | **2,682** | **821** | **1,861** | **1,557** | **1,535** | **819** | **1,157** |
| （参考）未照合含む `PDM` + 全 `CC BY 2.0` | 20,797 | 6,909 | 13,887 | 12,001 | 11,813 | 6,046 | 9,290 |

### 2.3 採用合算（`PDM` 470 + オフライン照合 `CC BY 2.0` 2,212）の役割/材質別集計

屋内指標フィルタ（821 枚除外）および最小面積比 0.01 フィルタ（9,813 アノテーション除外）適用後の結果を示す。照合 `CC BY 2.0` 2,212 枚には `Author` と `date_captured` による保守的被写体クラスタリング（同一撮影者・1 時間以内）を適用している。なお `PDM` 470 枚は `author` 欄欠落のため独立被写体仮定となるが、**照合 `CC BY 2.0` 2,212 枚単体でも下表の全役割・全材質ペアが `subjects >= 10` かつ `nEff >= 10.0` を満たしており、`PDM` の仮定に依存せずゲート通過が確定している**。

#### 建築役割別（6 役割）

| 建築役割 | 合算 `n` | 合算 `subjects` | 合算 `nEff` | 照合 `CC BY 2.0` 単体 (`n` / `subjects` / `nEff`) | ゲート (`>= 10`) |
| --- | ---: | ---: | ---: | --- | --- |
| `wall_main` | 355 | 347 | 339.690027 | 288 / 280 / 272.842105 | **通過** |
| `wall_secondary` | 30 | 29 | 28.125000 | 28 / 27 / 26.133333 | **通過** |
| `roof` | 73 | 72 | 71.053333 | 52 / 51 / 50.074074 | **通過** |
| `foundation` (`stairs`) | 30 | 29 | 28.125000 | 24 / 23 / 22.153846 | **通過** |
| `floor` | 99 | 98 | 97.039604 | 82 / 81 / 80.047619 | **通過** |
| `path` (`pavement` / `road`) | 498 | 469 | 429.072664 | 382 / 353 / 315.852814 | **通過** |
| `frame` / `trim` / `window_frame` / `accent` | 0 | 0 | 0.000000 | 0 / 0 / 0.0 | 対象外（自前パイプラインで補完） |

#### 建築役割 × 材質別（6 ペア）

| 役割 : 材質 | 合算 `n` | 合算 `subjects` | 合算 `nEff` | 照合 `CC BY 2.0` 単体 (`n` / `subjects` / `nEff`) | ゲート (`>= 10`) |
| --- | ---: | ---: | ---: | --- | --- |
| `wall_main:brick` | 69 | 68 | 67.056338 | 58 / 57 / 56.066667 | **通過** |
| `wall_main:concrete` | 192 | 188 | 184.320000 | 165 / 161 / 157.369942 | **通過** |
| `wall_main:stone` | 20 | 20 | 20.000000 | 13 / 13 / 13.000000 | **通過** |
| `wall_main:wood` | 37 | 37 | 37.000000 | 23 / 23 / 23.000000 | **通過** |
| `floor:stone` | 15 | 15 | 15.000000 | 10 / 10 / 10.000000 | **通過** |
| `floor:wood` | 14 | 14 | 14.000000 | 12 / 12 / 12.000000 | **通過** |

#### 地形役割別（9 役割）

| 地形役割 (`材質`) | 合算 `n` | 合算 `subjects` | 合算 `nEff` | 照合 `CC BY 2.0` 単体 (`n` / `subjects` / `nEff`) | ゲート (`>= 10`) |
| --- | ---: | ---: | ---: | --- | --- |
| `vegetation_tree_canopy` (`plant`) | 682 | 654 | 623.490617 | 541 / 513 / 483.770248 | **通過** |
| `ground_grass` (`plant`) | 428 | 418 | 405.274336 | 349 / 339 / 326.544236 | **通過** |
| `vegetation_low` (`plant`) | 231 | 231 | 231.000000 | 190 / 190 / 190.000000 | **通過** |
| `ground_soil` (`soil`) | 215 | 211 | 207.286996 | 141 / 137 / 133.429530 | **通過** |
| `water` (`liquid`) | 200 | 193 | 183.486239 | 145 / 138 / 128.987730 | **通過** |
| `snow_ice` (`ice_snow`) | 120 | 115 | 110.769231 | 95 / 90 / 85.952381 | **通過** |
| `sand` (`sand`) | 88 | 88 | 88.000000 | 64 / 64 / 64.000000 | **通過** |
| `rock_scree` (`stone`) | 50 | 49 | 48.076923 | 39 / 38 / 37.097561 | **通過** |
| `rock_face` (`stone`) | 47 | 47 | 47.000000 | 36 / 36 / 36.000000 | **通過** |

---

## 3. Open Images V7 一次実測結果

対象公式ファイル：
- 画像メタデータ：`train-images-boxable-with-rotation.csv`, `validation-images-with-rotation.csv`, `test-images-with-rotation.csv`
- セグメンテーション注釈：`train-annotations-object-segmentation.csv`, `validation-annotations-object-segmentation.csv`, `test-annotations-object-segmentation.csv`
- クラス定義：`oidv7-class-descriptions.csv`, `oidv7-classes-segmentation.txt`

集計 JSON：[openimages_v7_audit.json](../bench/issue189/openimages_v7_audit.json)。

### 3.1 権利・帰属・アノテーションライセンス

- アノテーション・メタデータライセンス：Google LLC による **CC BY 4.0**（[Open Images V7 Facts & Figures](https://storage.googleapis.com/openimages/web/factsfigures_v7.html)）。
- 画像メタデータ全 1,910,098 件が `https://creativecommons.org/licenses/by/2.0/`（`cc-by-2.0`）。
- `Author` 欠落：**0 件**、`OriginalLandingURL` / `OriginalURL` 欠落：**0 件**（帰属充足率 100%）。
- セグメンテーションマスク総数：2,785,498 件（対象適格画像 997,947 枚、同一撮影者による保守的クラスタ数 60,241）。

### 3.2 Segmentation 350 クラスと建築・地形語彙の整合

Segmentation 350 クラスには建物全体マスク（`Lighthouse`: 1,425 masks / 1,389 images, `Skyscraper`: 61,486 masks / 19,688 images）と `Door handle`（710 masks / 597 images）は存在するものの、`wall_main`・`wall_secondary`・`roof`・`foundation`・`frame`・`trim`・`window_frame`・`floor`・`path` に該当する建築部位クラスおよび主要地形クラスが存在しない。唯一 `Flower`（`vegetation_low:plant`）のみ `n=27,973`, `subjects=8,326`, `nEff=708.525087` となる。したがって Open Images V7 はセグメンテーション主データセットとしては不採用とし、公式メタデータ CSV を COCO-Stuff 164K のオフライン帰属照合元として活用する。

---

## 4. 再現手順と整合確認

`configs/dataset_sources.yaml` に両データセットの許可ライセンス・`provenance`・決定的クラス対応表・オフライン帰属照合定義・除外理由を記載し、`src/colorstats/dataset/audit.py` により監査を決定的に再現できる。

```sh
uv run python -m colorstats.dataset.audit \
  --config configs/dataset_sources.yaml \
  --coco-json <coco_json_files...> \
  --coco-attribution-oi-csv <openimages_image_csv_files...> \
  --output bench/issue189/coco_stuff_164k_audit.json
```
