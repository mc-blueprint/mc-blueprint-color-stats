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

## 評価

合成入力の成功は精度改善の証明ではない。新しい60枚について、ユーザーが各提示領域を
「正しい／誤り／曖昧」で判定し、raw候補・semantic・最終roleを分けて比較する。
画素単位の正解注釈は作らず、領域判定から画素精度を推定しない。
#122標本を流用・差替えせず、旧原画像も利用しない。

誤採用を増やさないことに加え、正しい採択を保留へ落とした分を欠測として報告する。
単に全領域をvoidにして合格としない。実標本の評価までは未評価とし、PRを作成しない。
