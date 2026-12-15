# 地表roleの領域別評価

`bench.issue180.review`は固定した同じ原画像・prepと旧新segmentから、raw候補・semantic・
旧最終role・新最終roleを分けて提示する。画像採否やP6の確認を代行しない。
`build(db, manifest_path, expected_sha, output, host=...)`へ独立に固定したmanifestのSHAを渡す。
manifestには版、計画SHA、コードcommit、候補数、seed、各標本の番号・層・asset・原画像SHA・
prep/旧/新run IDを固定する。既存の出力先は拒否する。
取得時にAsset.quality.metadata.issue180_evaluationへ固定した番号・層・seed・標本数・
候補数・選択manifest SHA・計画SHA・コードcommitとも照合し、提示manifestだけの差替えを拒否する。

成功Jobと入力依存、policy版・hash、保持参照と期限、原画像・prep・semantic・有効mask・
除外maskを照合する。DBにSHAのないraw候補はDBのbbox・面積と照合し、固定済み有効mask・
除外maskの再現も確認する。旧新でraw候補・semantic・モデル・prompt・閾値が違えば停止する。
rawを含む全入力SHA、manifest・番号表・HTMLのSHAを提示ProcessingRunへ追記し、
prepと両segmentをProcessingRunInputで結び付ける。新しいテーブルは作らない。

配信検証は`validate_delivery(db, directory, presentation_run_id)`を使う。
提示IDは生成結果から保持し、未検証の番号表から得たIDへ付け替えない。
保持期限の確認後、DB固定SHAと独立した入力を再照合し、HTML全体のbyteを再生成する。
同じ標本を再提示した場合も提示IDは別になり、回答は指定した1つの提示IDだけに対応する。
暗黙に別の提示や最新の提示へ回答を付け替えない。

原画像は元byteのまま埋め込み、解析入力と同じ座標の輪郭と二値maskを表示する。
`prep._inspect()`と#122の`mobile._render()`に揃え、原画像は全体確認用の別枠にし、
輪郭・maskの写真背景にはprepを使う。prepはEXIFの回転・反転を適用せず元の画素配列を縮小し、
EXIF指定のない画像を出力する（`prep-pixels-exif-1`）。通常のJPEGのEXIF指定は
原画像のbyteを維持して受け付ける。原画像の表示方向をprep背景やmaskへ持ち込まない。
MPOの回転・反転指定は共通の`review_html._image_media()`の既存契約どおり拒否する。
複数番号12.5MB、単一番号50MBの上限、実復号、SHA、外部参照なし、CSPを既存実装で検証する。
回答対象の非空領域にキーを振り、欠測・除外理由は参考表示に分ける。

```text
全画像・全提示領域確認済み
1/raw/ground_grass/0: 正しい
1/semantic/9/0: 曖昧；境界が判断できない
1/old/ground_grass/0: 誤り；草以外を含む
1/new/ground_grass/0: 正しい
```

実際の全キーへ「正しい／誤り／曖昧」を明記する。省略・重複・余分・不正な値は拒否する。
`record_reply(db, directory, presentation_run_id, text, output)`は提示runへの入力依存を持つ
評価回答runと保持参照だけを追記する。既存assetの採否・quality・旧runは更新しない。
画像単位のprivacy_review writerには渡さない。現在の依頼は提示までで、回答記録は未実施。

新60枚の抽出・除外集合・合否基準はprivateの評価計画と固定manifestに従う。
結果が出るまでPR文面を作らず、#122標本、P6、#114比較へ接続しない。
