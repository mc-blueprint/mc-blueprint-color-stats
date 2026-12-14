# Issue #183 GCP Compute Engine GPU VM 自動実行手順（Windows 制御ホスト）

対象モデル（非量子化 BF16、公式重み、Apache 2.0、非 gated、`bench/issue183/remote_vlm_worker.py` と共通）：
- Model-A：`google/gemma-4-31B-it`（rev `842da3794eaa0b77d5f08bae87a17459d91ff475`、約 58.25 GiB）
- Model-B：`Qwen/Qwen3.8-27B`（rev `37561816e66b5b9153b1b64c10968c18c1e6f4a0`、約 51.75 GiB）
- 推論サーバー：`vllm==0.35.0`（Ubuntu 24.04 DLVM `pytorch-2-9-cu129-ubuntu-2404-nvidia-580`、250 GB ブートディスク上の `/var/tmp/vlm_judge_venv` および `/var/tmp/vlm_hf_cache` を使用）

安全・保持制約：
- 制御ホストは Windows。実行ごとに専用のカスタム VPC ネットワーク・サブネットを作成し、`default` VPC には一切触れない。
- FW は専用 VPC 上で送信元 `<GLOBAL_IP>/32` からの `tcp:22` のみ許可。VM は `--no-service-account --no-scopes`、使い捨て Ed25519 鍵（Windows では `icacls` で所有者読み取り専用・継承無効）、推論ポートは VM 内 `127.0.0.1:8000` 限定。
- 匿名化済み `bundle.zip` のみを VM の RAM（`/dev/shm`）へ SCP 転送し、永続ディスクや GCS へ画像を保存しない。
- 三重の削除・費用・期限ガード：① `try / finally`（`SIGINT`/`SIGTERM` 保護）による依存順削除（VM → 孤立ディスク → FW → サブネット → VPC）＋残存ゼロ検証、② `--max-run-duration`＋`--instance-termination-action=DELETE`（既定 2h・上限 3h）、③ `cleanup` 孤立リソース掃討、および `2026-12-28T00:00:00+09:00` 送信期限ハードガード。

---

## 1. ユーザー事前作業（初回のみ・Windows PowerShell）

※ `gcloud` が PATH にない場合は `%LOCALAPPDATA%\Google\Cloud SDK\google-cloud-sdk\bin` を PATH に追加するか、`gcloud.cmd` を指定してください。

```powershell
# 1) ログインと対象プロジェクト設定（application-default login は不要）
gcloud auth login
gcloud config set project <YOUR_PROJECT_ID>

# 2) Compute Engine API の有効化（請求先アカウントがリンク済みであること）
gcloud services enable compute.googleapis.com

# 3) 利用予定リージョンの GPU クォータ確認（>= 1 であること。0 なら Cloud Console で申請）
gcloud compute regions describe us-central1 --format="table(quotas.metric,quotas.limit,quotas.usage)" | Select-String -Pattern "A100_80GB|H100"
```

- A100 80GB Spot（推奨）：`PREEMPTIBLE_NVIDIA_A100_80GB_GPUS >= 1`
- A100 80GB On-Demand：`NVIDIA_A100_80GB_GPUS >= 1`（かつ `GPUS_ALL_REGIONS >= 1`）
- H100 80GB Spot / Flex-Start：`PREEMPTIBLE_NVIDIA_H100_GPUS >= 1`

---

## 2. 課金ゼロの事前検査（preflight / dry-run）

```powershell
# ツール・束・孤立リソース確認（課金ゼロ）
python -m bench.issue183.gcp_runner preflight `
  --project <YOUR_PROJECT_ID> `
  --bundle <PATH_TO_BUNDLE_ZIP>

# 実行コマンド列・費用上限の事前確認（課金ゼロ）
python -m bench.issue183.gcp_runner run `
  --project <YOUR_PROJECT_ID> `
  --zones us-central1-a,us-central1-b,us-central1-c,us-east4-a,us-east4-b,us-east4-c,europe-west4-b,europe-west4-c `
  --machine-type a3-highgpu-1g `
  --provisioning-model spot `
  --bundle <PATH_TO_BUNDLE_ZIP> `
  --results-zip <PATH_TO_RESULTS_ZIP> `
  --ledger <PATH_TO_CLOUD_RETENTION_LEDGER_JSON> `
  --source-cidr <YOUR_GLOBAL_IPV4>/32 `
  --max-hours 1.5 `
  --max-cost-usd 10.0 `
  --dry-run
```

---

## 3. 1 コマンド自動実行（承認後）

上記 `run` コマンドから `--dry-run` を外すだけで、「期限・束・孤立リソース検査 → 使い捨て鍵・専用 VPC/サブネット・`/32` FW 作成 → ゾーン順次 VM 作成 → Guest Attributes ホスト鍵待機登録（`StrictHostKeyChecking=yes`） → `/dev/shm` SCP 送信 → 2 モデル順次推論（中間 JSONL 退避付き） → 結果回収・照合 → VM/ディスク/FW/サブネット/VPC 依存順削除 → 残存ゼロ確認 → 台帳記録」まで一気通貫で完了します。

### 途中中断からの再開（Model-A 回収済み等）

中間 JSONL が保存されたディレクトリを `--partial-dir <PARTIAL_DIR>` で渡して再実行すると、完了済みキーを自動スキップし未処理分のみ推論して統合 `results.zip` を生成します。

---

## 4. 異常終了時の孤立リソース掃討（必要時のみ）

```powershell
python -m bench.issue183.gcp_runner cleanup `
  --project <YOUR_PROJECT_ID> `
  --ledger <PATH_TO_CLOUD_RETENTION_LEDGER_JSON>
```

---

## 5. 手動 Colab フォールバック手順（既存 `phase2_bundle.zip` 使用時）

1. Google Colab で `vlm_judge_colab.ipynb` を開き、GPU ランタイム（A100 80GB 推奨、40 GiB 未満は自動停止）を接続する（**Google Drive はマウントしない**）。
2. `/content` に **`phase2_bundle.zip`** と **`remote_vlm_worker.py`** の 2 ファイルをアップロードする（`--include-worker` 付きで新規作成した束の場合は束 zip のみで可）。
3. セル 1（`vllm==0.35.0` 等導入）→ セル 2（2 モデル順次推論、`max_tokens=768`）→ セル 3（`colab-results.zip` ダウンロード）→ セル 4（`/content` 全削除、`CLEANUP_OK` 確認）を順に実行し、ランタイムを接続解除して終了する。
