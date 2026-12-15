"""Issue #183 GCP Compute Engine GPU VM 自動実行 CLI（1コマンド完結・三重ガード付き）。

Windows 制御ホストから専用 VPC・/32 限定 FW・一時 GPU VM を作成し、
匿名化 bundle.zip を VM の RAM (/dev/shm) へ SCP 送信、remote_vlm_worker.py で
2 モデル順次推論・結果 zip 回収・VM/ディスク/FW/サブネット/VPC 即時削除・
残存ゼロ確認・cloud-retention-ledger.json 記録までを 1 コマンドで実行する。
"""

import argparse
import getpass
import hashlib
import ipaddress
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
import zipfile
from datetime import UTC, datetime
from pathlib import Path

from bench.issue182 import sampling
from bench.issue183 import colab_bundle, remote_vlm_worker

CLOUD_SEND_DEADLINE = remote_vlm_worker.CLOUD_SEND_DEADLINE
VLLM_VERSION = remote_vlm_worker.VLLM_VERSION
DEFAULT_IMAGE_PROJECT = "deeplearning-platform-release"
DEFAULT_IMAGE_FAMILY = "pytorch-2-9-cu129-ubuntu-2404-nvidia-580"
DEFAULT_BOOT_DISK_GB = 250
DEFAULT_REMOTE_PORT = remote_vlm_worker.DEFAULT_PORT
DEFAULT_VM_TAG = "vlm-judge-ssh-only"
DEFAULT_PURPOSE_LABEL = "vlm-judge-183"
RESOURCE_PREFIX = "vlm-judge-183-"
DEFAULT_MAX_HOURS = 2.0
HARD_MAX_HOURS = 3.0
DEFAULT_MAX_COST_USD = 15.0
DEFAULT_SSH_USER = "vlmjudge"
DEFAULT_READY_TIMEOUT_SEC = 180.0
DEFAULT_RETRY_INTERVAL_SEC = 5.0
REMOTE_VENV_DIR = "/var/tmp/vlm_judge_venv"
REMOTE_HF_CACHE_DIR = remote_vlm_worker.DEFAULT_HF_CACHE_DIR

GCP_MODELS = {
    m["alias"]: {
        "repo": m["repo"],
        "revision": m["revision"],
        "license": m["license"],
        "gated": m["gated"],
        "architecture": m["architecture"],
        "safetensors_gib": m["safetensors_gib"],
        "dtype": m["dtype"],
    }
    for m in remote_vlm_worker.MODEL_PROFILES["bf16"]
}

GCP_MACHINE_PROFILES = {
    "a2-ultragpu-1g": {
        "gpu": "NVIDIA A100 80GB x1",
        "vcpu": 12,
        "ram_gib": 170,
        "local_ssd_gib": 375,
        "spot_required": False,
        "allowed_provisioning": ("spot", "standard"),
    },
    "a3-highgpu-1g": {
        "gpu": "NVIDIA H100 80GB x1",
        "vcpu": 26,
        "ram_gib": 234,
        "local_ssd_gib": 750,
        "spot_required": True,
        "allowed_provisioning": ("spot", "flex-start"),
    },
}

CONSERVATIVE_HOURLY_USD = {
    ("a2-ultragpu-1g", "spot"): 3.20,
    ("a2-ultragpu-1g", "standard"): 6.00,
    ("a3-highgpu-1g", "spot"): 5.50,
    ("a3-highgpu-1g", "flex-start"): 5.50,
}

_SAFE_KEY_RE = colab_bundle.SAFE_KEY_RE
_STOCKOUT_MARKERS = (
    "ZONE_RESOURCE_POOL_EXHAUSTED",
    "RESOURCE_POOL_EXHAUSTED",
    "does not have enough resources available",
)
_NOT_FOUND_MARKERS = ("was not found", "NOT_FOUND", "not found")
_HOME_PATH_RE = re.compile(
    r"(?i)(?:[a-z]:\\users\\[^\\/\s\"']+|/users/[^/\s\"']+|/home/[^/\s\"']+)"
)
_LEDGER_REDACT_PATTERNS = (
    re.compile(r"(?i)(?:https?|file)://[^\s\"'<>]+"),
    re.compile(r"(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"),
    re.compile(r"(?i)[a-z]:[\\/][^\s\"'<>|]*"),
    re.compile(r"/(?:home|Users|tmp|var|mnt|etc|opt|dev)/[^\s\"'<>|]*"),
    re.compile(r"\b[A-Za-z0-9_.-]+\\[A-Za-z0-9_.-]+\b"),
)


def resolve_gcloud_bin():
    """PATH または Windows 既定導入先から gcloud 実行ファイルを解決する。"""
    found = shutil.which("gcloud")
    if found:
        return found
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        candidate = Path(local_app) / "Google/Cloud SDK/google-cloud-sdk/bin/gcloud.cmd"
        if candidate.exists():
            return str(candidate)
    return "gcloud"


def assert_cloud_send_allowed(*, now=None, deadline=CLOUD_SEND_DEADLINE):
    """2026-12-28 以降の外部送信を拒否するハードガード。"""
    remote_vlm_worker.assert_within_deadline(now=now, deadline=deadline)


def _current_os_usernames():
    names = set()
    for val in (os.environ.get("USERNAME"), os.environ.get("USER")):
        if val and len(val.strip()) >= 3:
            names.add(val.strip().lower())
    try:
        u = getpass.getuser()
        if u and len(u.strip()) >= 3:
            names.add(u.strip().lower())
    except Exception:
        pass
    return sorted(names)


def assert_no_os_username(value):
    """公開・台帳・dry-run テキストに OS ユーザー名やホームパスが含まれないことを検証する。"""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    if _HOME_PATH_RE.search(text):
        raise ValueError("ホームディレクトリパスが検出されたため出力・記録を中止しました")
    lowered = text.lower()
    for uname in _current_os_usernames():
        if re.search(rf"(?<![a-z0-9_]){re.escape(uname)}(?![a-z0-9_])", lowered):
            raise ValueError("OS ユーザー名が検出されたため出力・記録を中止しました")


def sanitize_ledger_message(text, *, max_len=240):
    """GCP stderr や例外文面から URL・UUID・パス・OS ユーザー名を除去して短く要約する。"""
    if text is None:
        return None
    s = str(text)
    for pat in _LEDGER_REDACT_PATTERNS:
        s = pat.sub("<REDACTED>", s)
    for uname in _current_os_usernames():
        s = re.sub(
            rf"(?i)(?<![a-z0-9_]){re.escape(uname)}(?![a-z0-9_])",
            "<USER>",
            s,
        )
    s = " ".join(s.split())
    if len(s) > max_len:
        return s[: max_len - 3] + "..."
    return s


def _zone_to_region(zone):
    parts = str(zone).strip().rsplit("-", 1)
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValueError(f"ゾーン形式が不正です: {zone}")
    return parts[0]


def validate_model_aliases(model_aliases):
    """実行対象モデルのエイリアス一覧を検証する。"""
    if not model_aliases:
        raise ValueError("--models には 1 つ以上のモデル名を指定してください")
    cleaned = []
    for alias in model_aliases:
        a = str(alias).strip()
        if a not in GCP_MODELS:
            raise ValueError(
                f"未登録のモデル名です: {a} (利用可能: {sorted(GCP_MODELS)})"
            )
        if a not in cleaned:
            cleaned.append(a)
    return cleaned


def validate_source_cidr(source_cidr):
    """送信元 CIDR がグローバル IPv4 の /32 単一アドレスであることを検証する。"""
    raw = str(source_cidr).strip()
    if raw in {"0.0.0.0/0", "::/0"}:
        raise ValueError("送信元CIDRに全開放（0.0.0.0/0）は指定できません")
    try:
        net = ipaddress.ip_network(raw, strict=True)
    except ValueError as err:
        raise ValueError(f"送信元CIDRの形式が不正です: {source_cidr}") from err
    if net.version != 4 or net.prefixlen != 32:
        raise ValueError(f"送信元CIDRは IPv4 /32 のみ許可されます: {source_cidr}")
    addr = net.network_address
    if not addr.is_global:
        raise ValueError(f"送信元CIDRに非グローバルIPは指定できません: {source_cidr}")
    return str(net)


def validate_runtime_and_cost(machine_type, provisioning_model, *,
                              max_hours=DEFAULT_MAX_HOURS,
                              max_cost_usd=DEFAULT_MAX_COST_USD):
    """上限時間（<=3h）・プロビジョニング種別・推定最大費用を検証して最大推定費用を返す。"""
    if machine_type not in GCP_MACHINE_PROFILES:
        raise ValueError(f"未対応のマシンタイプです: {machine_type}")
    profile = GCP_MACHINE_PROFILES[machine_type]
    if provisioning_model not in profile["allowed_provisioning"]:
        raise ValueError(
            f"{machine_type} で {provisioning_model} は許可されません "
            f"(許可: {profile['allowed_provisioning']})"
        )
    if not (0.0 < float(max_hours) <= HARD_MAX_HOURS):
        raise ValueError(f"max_hours は 0 より大きく {HARD_MAX_HOURS} 以下にしてください")
    if float(max_cost_usd) <= 0.0:
        raise ValueError("max_cost_usd は正の値が必要です")
    rate = CONSERVATIVE_HOURLY_USD[(machine_type, provisioning_model)]
    estimated_max = round(rate * float(max_hours), 2)
    if estimated_max > float(max_cost_usd):
        raise ValueError(
            f"推定最大費用 ${estimated_max:.2f} が上限 ${float(max_cost_usd):.2f} を超過しています "
            f"({machine_type}/{provisioning_model} ${rate:.2f}/h x {max_hours}h)"
        )
    return estimated_max


validate_outbound_payload = colab_bundle.validate_outbound_payload


def inspect_bundle_zip(bundle_zip_path, *, now=None, deadline=CLOUD_SEND_DEADLINE):
    """送信前の bundle.zip を全件検査（期限・余剰ファイル禁止・EXIF空・識別子非混入）する。"""
    assert_cloud_send_allowed(now=now, deadline=deadline)
    path = Path(bundle_zip_path)
    if not path.is_file():
        raise FileNotFoundError(f"束 zip が見つかりません: {path.name}")
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    zip_sha = h.hexdigest()

    sent_items = []
    with zipfile.ZipFile(path, "r") as zf:
        names = zf.namelist()
        for name in names:
            if name.startswith("/") or name.startswith("\\") or ".." in Path(name).parts:
                raise ValueError(f"束 zip に不正なパスが含まれています: {name}")
        if "manifest.json" not in names:
            raise ValueError("束 zip に manifest.json がありません")
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        sampling.assert_no_identifiers(manifest)
        items = manifest.get("items") or []
        if not items:
            raise ValueError("束 zip に推論対象アイテムが 0 件です")
        expected_entries = {"manifest.json", "remote_vlm_worker.py"}
        for item in items:
            expected_entries.add(item["image_file"])
        extra = [n for n in names if not n.endswith("/") and n not in expected_entries]
        if extra:
            raise ValueError(f"束 zip に未記載の余剰ファイルが含まれています: {extra[:5]}")
        for item in items:
            png_bytes = zf.read(item["image_file"])
            png_sha = validate_outbound_payload(
                item["key"], png_bytes, item["prompt"], now=now, deadline=deadline
            )
            if item.get("png_sha256") and item["png_sha256"] != png_sha:
                raise ValueError(f"PNG SHA-256 が manifest と不一致です: {item['key']}")
            sent_items.append({"key": item["key"], "png_sha256": png_sha})

    return {
        "bundle_name": path.name,
        "phase": manifest["phase"],
        "prompt_config_hash": manifest["prompt_config_hash"],
        "item_count": len(sent_items),
        "zip_bytes": path.stat().st_size,
        "zip_sha256": zip_sha,
        "expected_keys": [it["key"] for it in sent_items],
        "sent_items": sent_items,
    }


def build_network_create_command(*, project, network_name, gcloud_bin="gcloud"):
    """実行専用の custom VPC ネットワーク作成コマンドを返す。"""
    return [
        gcloud_bin, "compute", "networks", "create", network_name,
        f"--project={project}",
        "--subnet-mode=custom",
        "--description=Issue #183 isolated VPC for temporary VLM judge VM",
    ]


def build_subnet_create_command(*, project, network_name, subnet_name, region, ip_range,
                                gcloud_bin="gcloud"):
    """専用 VPC 内のサブネット作成コマンドを返す。"""
    return [
        gcloud_bin, "compute", "networks", "subnets", "create", subnet_name,
        f"--project={project}",
        f"--network={network_name}",
        f"--region={region}",
        f"--range={ip_range}",
    ]


def build_firewall_create_command(*, project, rule_name, source_cidr,
                                  network, tag=DEFAULT_VM_TAG,
                                  gcloud_bin="gcloud"):
    """専用 VPC 上で SSH（tcp:22）のみを特定 /32 CIDR に限定許可する FW 作成コマンドを返す。"""
    validated_cidr = validate_source_cidr(source_cidr)
    return [
        gcloud_bin, "compute", "firewall-rules", "create", rule_name,
        f"--project={project}",
        f"--network={network}",
        "--direction=INGRESS",
        "--action=ALLOW",
        "--rules=tcp:22",
        f"--source-ranges={validated_cidr}",
        f"--target-tags={tag}",
        "--description=Issue #183 temporary SSH-only access for VLM judge VM",
    ]


def build_vm_create_command(*, project, zone, vm_name, network, subnet,
                            machine_type="a2-ultragpu-1g",
                            ssh_user=DEFAULT_SSH_USER, ssh_pubkey_file,
                            spot=False, provisioning_model=None,
                            max_hours=DEFAULT_MAX_HOURS, run_id=None,
                            tag=DEFAULT_VM_TAG,
                            image_project=DEFAULT_IMAGE_PROJECT,
                            image_family=DEFAULT_IMAGE_FAMILY,
                            boot_disk_gb=DEFAULT_BOOT_DISK_GB,
                            gcloud_bin="gcloud"):
    """専用 VPC 上の GPU VM 作成コマンドを返す（SA無効・専用鍵限定・最大実行時間削除付き）。"""
    prov = (
        provisioning_model
        if provisioning_model is not None
        else ("spot" if spot else "standard")
    )
    validate_runtime_and_cost(machine_type, prov, max_hours=max_hours, max_cost_usd=1e9)
    max_sec = int(round(float(max_hours) * 3600))
    labels = f"purpose={DEFAULT_PURPOSE_LABEL}"
    if run_id:
        labels += f",run_id={run_id}"
    cmd = [
        gcloud_bin, "compute", "instances", "create", vm_name,
        f"--project={project}",
        f"--zone={zone}",
        f"--machine-type={machine_type}",
        f"--network={network}",
        f"--subnet={subnet}",
        f"--image-project={image_project}",
        f"--image-family={image_family}",
        f"--boot-disk-size={int(boot_disk_gb)}GB",
        "--boot-disk-type=pd-balanced",
        "--boot-disk-auto-delete",
        "--maintenance-policy=TERMINATE",
        "--no-service-account",
        "--no-scopes",
        f"--max-run-duration={max_sec}s",
        "--instance-termination-action=DELETE",
        f"--labels={labels}",
        f"--tags={tag}",
        "--metadata=enable-oslogin=FALSE,block-project-ssh-keys=TRUE,enable-guest-attributes=TRUE",
        f"--metadata-from-file=ssh-keys={ssh_pubkey_file}",
    ]
    if prov == "spot":
        cmd.append("--provisioning-model=SPOT")
    elif prov == "flex-start":
        cmd.extend(["--provisioning-model=FLEX_START", "--reservation-affinity=none"])
    return cmd


def build_host_key_fetch_command(*, project, zone, vm_name, gcloud_bin="gcloud"):
    """Guest Attributes から VM の SSH ホスト鍵を取得するコマンドを返す。"""
    return [
        gcloud_bin, "compute", "instances", "get-guest-attributes", vm_name,
        f"--project={project}",
        f"--zone={zone}",
        "--query-path=hostkeys/",
        "--format=json",
    ]


def extract_ed25519_host_key(guest_attributes_json):
    """get-guest-attributes の JSON 出力から ssh-ed25519 ホスト鍵を取り出す。"""
    data = (
        json.loads(guest_attributes_json)
        if isinstance(guest_attributes_json, str)
        else guest_attributes_json
    )
    items = data if isinstance(data, list) else data.get("queryValue", {}).get("items", [])
    for item in items:
        if item.get("key") == "ssh-ed25519" and item.get("value"):
            val = str(item["value"]).strip()
            return val if val.startswith("ssh-ed25519 ") else f"ssh-ed25519 {val}"
    raise ValueError("Guest Attributes から ssh-ed25519 ホスト鍵を取得できませんでした")


def _ssh_base_options(key_path, known_hosts_path):
    return [
        "-o", "StrictHostKeyChecking=yes",
        "-o", f"UserKnownHostsFile={known_hosts_path}",
        "-o", "IdentitiesOnly=yes",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=20",
        "-o", "ServerAliveInterval=30",
        "-o", "ServerAliveCountMax=3",
        "-i", str(key_path),
    ]


def build_ssh_exec_command(*, vm_ip, key_path, known_hosts_path, remote_cmd,
                           ssh_user=DEFAULT_SSH_USER):
    """StrictHostKeyChecking=yes を強制した非対話 SSH 実行コマンドを返す。"""
    return ["ssh", "-T", *_ssh_base_options(key_path, known_hosts_path),
            f"{ssh_user}@{vm_ip}", remote_cmd]


def build_scp_command(*, src, dst, key_path, known_hosts_path):
    """StrictHostKeyChecking=yes を強制した SCP 転送コマンドを返す。"""
    return ["scp", *_ssh_base_options(key_path, known_hosts_path), str(src), str(dst)]


def build_cleanup_commands(*, project, zones, vm_name, firewall_rule_name,
                           network_name, subnets, gcloud_bin="gcloud"):
    """VM・ディスク・FW・サブネット・VPC の依存順削除と残存ゼロ確認コマンド群を返す。"""
    return {
        "delete_vms": [
            (
                z,
                [
                    gcloud_bin, "compute", "instances", "delete", vm_name,
                    f"--project={project}",
                    f"--zone={z}",
                    "--delete-disks=all",
                    "--quiet",
                ],
            )
            for z in zones
        ],
        "delete_firewall": [
            gcloud_bin, "compute", "firewall-rules", "delete", firewall_rule_name,
            f"--project={project}",
            "--quiet",
        ],
        "delete_subnets": [
            (
                sub_name,
                region,
                [
                    gcloud_bin, "compute", "networks", "subnets", "delete", sub_name,
                    f"--project={project}",
                    f"--region={region}",
                    "--quiet",
                ],
            )
            for sub_name, region in reversed(subnets)
        ],
        "delete_network": [
            gcloud_bin, "compute", "networks", "delete", network_name,
            f"--project={project}",
            "--quiet",
        ],
        "verify_no_instances": [
            gcloud_bin, "compute", "instances", "list",
            f"--project={project}",
            f"--filter=name={vm_name}",
            "--format=json",
        ],
        "verify_no_disks": [
            gcloud_bin, "compute", "disks", "list",
            f"--project={project}",
            f"--filter=name~{vm_name}",
            "--format=json",
        ],
        "verify_no_firewalls": [
            gcloud_bin, "compute", "firewall-rules", "list",
            f"--project={project}",
            f"--filter=name={firewall_rule_name}",
            "--format=json",
        ],
        "verify_no_subnets": [
            gcloud_bin, "compute", "networks", "subnets", "list",
            f"--project={project}",
            f"--filter=network~/{network_name}$",
            "--format=json",
        ],
        "verify_no_networks": [
            gcloud_bin, "compute", "networks", "list",
            f"--project={project}",
            f"--filter=name={network_name}",
            "--format=json",
        ],
    }


def _atomic_write_json(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    assert_no_os_username(text)
    fd, tmp_name = tempfile.mkstemp(prefix=".ledger-", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write(text)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def record_cloud_ledger(ledger_path, *, phase, vm_name, zone, sent_items,
                        now=None, vm_deleted_at=None, residual_instances_count=None,
                        residual_disks_count=None, residual_firewalls_count=None,
                        residual_subnets_count=None, residual_networks_count=None,
                        status="sent", run_id=None, bundle_sha256=None,
                        prompt_config_hash=None, machine_type=None,
                        provisioning_model=None, estimated_max_cost_usd=None,
                        cleanup_errors=None, error=None):
    """外部送信・削除証跡を cloud-retention-ledger.json にアトミック追記する。"""
    current = now if now is not None else datetime.now(UTC)
    if current.tzinfo is None:
        raise ValueError("現在時刻にはタイムゾーンが必要です")
    for item in sent_items:
        if not _SAFE_KEY_RE.match(item["key"]):
            raise ValueError(f"台帳に許可されないキー形式です: {item['key']}")
        sampling.assert_no_identifiers(item)

    path = Path(ledger_path)
    if path.exists():
        ledger = json.loads(path.read_text(encoding="utf-8"))
    else:
        ledger = {
            "schema_version": 1,
            "external_send_deadline": CLOUD_SEND_DEADLINE,
            "original_retention_deadline": colab_bundle.ORIGINAL_RETENTION_DEADLINE,
            "entries": [],
        }

    entry = {
        "recorded_at": current.isoformat(),
        "run_id": run_id,
        "phase": phase,
        "vm_name": vm_name,
        "zone": zone,
        "machine_type": machine_type,
        "provisioning_model": provisioning_model,
        "estimated_max_cost_usd": estimated_max_cost_usd,
        "bundle_sha256": bundle_sha256,
        "prompt_config_hash": prompt_config_hash,
        "sent_count": len(sent_items),
        "sent_items": sent_items,
        "status": status,
        "vm_deleted_at": vm_deleted_at,
        "residual_instances_count": residual_instances_count,
        "residual_disks_count": residual_disks_count,
        "residual_firewalls_count": residual_firewalls_count,
        "residual_subnets_count": residual_subnets_count,
        "residual_networks_count": residual_networks_count,
        "cleanup_errors": [sanitize_ledger_message(e) for e in (cleanup_errors or [])],
        "error": sanitize_ledger_message(error),
    }
    sampling.assert_no_identifiers(entry)
    ledger["entries"].append(entry)
    _atomic_write_json(path, ledger)
    return entry


def _default_executor(cmd, *, timeout=None):
    return subprocess.run(
        cmd, capture_output=True, text=True, errors="replace", timeout=timeout, check=False
    )


def _classify_vm_create_error(stderr_text):
    """VM 作成エラーを分類する（stockout / machine_type_not_in_zone / quota_exceeded / fatal）。"""
    text = stderr_text or ""
    low = text.lower()
    if any(m in text for m in _STOCKOUT_MARKERS):
        return "stockout"
    if "does not exist in zone" in low or ("machine type" in low and "not found" in low):
        return "machine_type_not_in_zone"
    if "quota_exceeded" in low or "quota '" in low or "exceeded quota" in low:
        return "quota_exceeded"
    return "fatal"


def _is_stockout_error(stderr_text):
    return _classify_vm_create_error(stderr_text) == "stockout"


def _is_not_found_error(stderr_text):
    text = stderr_text or ""
    return any(m in text for m in _NOT_FOUND_MARKERS)


def _parse_json_list(stdout):
    try:
        parsed = json.loads(stdout or "[]")
        return parsed if isinstance(parsed, list) else None
    except json.JSONDecodeError:
        return None


def _parse_json_list_len(stdout):
    parsed = _parse_json_list(stdout)
    return len(parsed) if parsed is not None else -1


def _lock_private_key_acl(key_path, executor):
    """秘密鍵を所有者読み取り専用・継承無効に制限する（Windows は icacls、POSIX は chmod 600）。"""
    if os.name == "nt":
        user = os.environ.get("USERNAME") or getpass.getuser()
        res = executor([
            "icacls", str(key_path), "/inheritance:r", "/grant:r", f"{user}:R",
        ])
        if res.returncode != 0:
            summary = sanitize_ledger_message(res.stderr or f"exit={res.returncode}")
            raise RuntimeError(f"秘密鍵の ACL 制限（icacls）に失敗しました: {summary}")
    else:
        os.chmod(key_path, 0o600)


def _build_remote_venv_setup_cmd(*, remote_python=None):
    """VM 上で Python >= 3.12 を解決し venv + vLLM 固定版を構築するシェルコマンドを返す。"""
    py_candidates = []
    if remote_python:
        py_candidates.append(shlex.quote(remote_python))
    py_candidates.extend(["/opt/conda/bin/python3", "python3.12", "python3.13", "python3"])
    cand_str = " ".join(py_candidates)
    ver_check = (
        'import sys; assert sys.version_info >= (3, 12), '
        'f"Python>=3.12 required, got {sys.version}"'
    )
    return (
        "set -e; "
        f"VENV_DIR={shlex.quote(REMOTE_VENV_DIR)}; "
        "PY_BIN=\"\"; "
        f"for cand in {cand_str}; do "
        "if command -v \"$cand\" >/dev/null 2>&1 && "
        "\"$cand\" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else 1)' "
        "2>/dev/null; then PY_BIN=\"$cand\"; break; fi; "
        "done; "
        "if [ -z \"$PY_BIN\" ]; then "
        "echo 'ERROR: Python >= 3.12 not found on VM' >&2; exit 1; "
        "fi; "
        "if [ ! -f \"$VENV_DIR/.deps_ready\" ]; then "
        "if [ ! -f /usr/include/python3.12/Python.h ] || ! command -v g++ >/dev/null 2>&1; then "
        "sudo DEBIAN_FRONTEND=noninteractive apt-get update -qq && "
        "sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "
        "python3.12-venv python3-venv python3.12-dev build-essential; "
        "fi; "
        "rm -rf \"$VENV_DIR\"; "
        "if ! \"$PY_BIN\" -m venv \"$VENV_DIR\" 2>/dev/null; then "
        "sudo DEBIAN_FRONTEND=noninteractive apt-get update -qq && "
        "sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "
        "python3.12-venv python3-venv python3.12-dev build-essential && "
        "rm -rf \"$VENV_DIR\" && \"$PY_BIN\" -m venv \"$VENV_DIR\"; "
        "fi; "
        f"\"$VENV_DIR/bin/python\" -c '{ver_check}' && "
        f"\"$VENV_DIR/bin/pip\" install -q vllm=={VLLM_VERSION} "
        "huggingface_hub jsonschema pillow && "
        "touch \"$VENV_DIR/.deps_ready\"; "
        "else "
        f"\"$VENV_DIR/bin/python\" -c '{ver_check}'; "
        "fi"
    )


def _build_remote_bootstrap_and_run_cmd(
    model_alias, *, max_tokens=remote_vlm_worker.DEFAULT_MAX_TOKENS, remote_python=None
):
    quoted_alias = shlex.quote(model_alias)
    setup = _build_remote_venv_setup_cmd(remote_python=remote_python)
    return (
        f"{setup}; "
        "mkdir -p -m 0700 /dev/shm/vlm_judge/work /dev/shm/vlm_judge/results; "
        f"\"{REMOTE_VENV_DIR}/bin/python\" /dev/shm/vlm_judge/remote_vlm_worker.py "
        "--bundle /dev/shm/vlm_judge/bundle.zip "
        "--results-zip /dev/shm/vlm_judge/results.zip "
        "--work-dir /dev/shm/vlm_judge/work "
        "--results-dir /dev/shm/vlm_judge/results "
        f"--hf-cache-dir {shlex.quote(REMOTE_HF_CACHE_DIR)} "
        f"--models {quoted_alias} "
        f"--max-tokens {int(max_tokens)}"
    )


def _check_existing_managed_resources(project, gcloud, executor):
    """同一プロジェクト内の孤立・稼働中 Issue #183 管理リソースを名前・ラベル併用で検査する。"""
    r_vm = executor([
        gcloud, "compute", "instances", "list",
        f"--project={project}", "--format=json",
    ])
    r_disk = executor([
        gcloud, "compute", "disks", "list",
        f"--project={project}", "--format=json",
    ])
    r_fw = executor([
        gcloud, "compute", "firewall-rules", "list",
        f"--project={project}", "--format=json",
    ])
    r_sub = executor([
        gcloud, "compute", "networks", "subnets", "list",
        f"--project={project}", "--format=json",
    ])
    r_net = executor([
        gcloud, "compute", "networks", "list",
        f"--project={project}", "--format=json",
    ])

    vms_all = _parse_json_list(r_vm.stdout) if r_vm.returncode == 0 else None
    disks_all = _parse_json_list(r_disk.stdout) if r_disk.returncode == 0 else None
    fws_all = _parse_json_list(r_fw.stdout) if r_fw.returncode == 0 else None
    subs_all = _parse_json_list(r_sub.stdout) if r_sub.returncode == 0 else None
    nets_all = _parse_json_list(r_net.stdout) if r_net.returncode == 0 else None

    def _is_managed(item):
        name = str(item.get("name", ""))
        labels = item.get("labels") or {}
        return labels.get("purpose") == DEFAULT_PURPOSE_LABEL or name.startswith(RESOURCE_PREFIX)

    vms = [x for x in vms_all if _is_managed(x)] if vms_all is not None else None
    disks = [x for x in disks_all if _is_managed(x)] if disks_all is not None else None
    fws = (
        [x for x in fws_all if str(x.get("name", "")).startswith(f"{RESOURCE_PREFIX}fw-")]
        if fws_all is not None
        else None
    )
    subs = (
        [x for x in subs_all if str(x.get("name", "")).startswith(f"{RESOURCE_PREFIX}sub-")]
        if subs_all is not None
        else None
    )
    nets = (
        [x for x in nets_all if str(x.get("name", "")).startswith(f"{RESOURCE_PREFIX}net-")]
        if nets_all is not None
        else None
    )
    return {
        "instances": len(vms) if vms is not None else -1,
        "disks": len(disks) if disks is not None else -1,
        "firewalls": len(fws) if fws is not None else -1,
        "subnets": len(subs) if subs is not None else -1,
        "networks": len(nets) if nets is not None else -1,
    }


def _retry_delete(cmd, label, executor, cleanup_errors, *, attempts=2):
    last_err = ""
    for _ in range(attempts):
        try:
            res = executor(cmd)
        except Exception as exc:
            last_err = str(exc)
            continue
        if res.returncode == 0 or _is_not_found_error(res.stderr):
            return True
        last_err = sanitize_ledger_message(res.stderr or f"exit={res.returncode}")
    cleanup_errors.append(f"{label}: {last_err}")
    return False


def execute_run(*, project, zones, bundle_zip, results_zip, ledger_path, source_cidr,
                machine_type="a2-ultragpu-1g", provisioning_model="spot",
                model_aliases=("gemma4_31b", "qwen3_8_27b"),
                max_hours=DEFAULT_MAX_HOURS, max_cost_usd=DEFAULT_MAX_COST_USD,
                partial_dir=None, remote_python=None, dry_run=False,
                executor=None, gcloud_bin=None,
                now=None, deadline=CLOUD_SEND_DEADLINE,
                ready_timeout_sec=DEFAULT_READY_TIMEOUT_SEC,
                retry_interval_sec=DEFAULT_RETRY_INTERVAL_SEC,
                sleep_fn=time.sleep):
    """VM 作成 → 推論 → 回収 → 削除 → 残存ゼロ確認 → 台帳記録を 1 関数で完結させる。"""
    # 1) 課金前ハードガード（期限・CIDR・モデル・時間/費用・束検査）
    assert_cloud_send_allowed(now=now, deadline=deadline)
    validated_cidr = validate_source_cidr(source_cidr)
    validated_models = validate_model_aliases(model_aliases)
    estimated_max_cost = validate_runtime_and_cost(
        machine_type, provisioning_model, max_hours=max_hours, max_cost_usd=max_cost_usd
    )
    if not zones:
        raise ValueError("候補ゾーンを 1 つ以上指定してください")
    region_order = list(dict.fromkeys(_zone_to_region(z) for z in zones))
    bundle_info = inspect_bundle_zip(bundle_zip, now=now, deadline=deadline)

    ts = (now if now is not None else datetime.now(UTC)).strftime("%Y%m%d-%H%M%S")
    suffix = secrets.token_hex(3)
    run_id = f"vlmjudge-{ts}-{suffix}"
    vm_name = f"{RESOURCE_PREFIX}{suffix}"
    network_name = f"{RESOURCE_PREFIX}net-{suffix}"
    subnets = [
        (f"{RESOURCE_PREFIX}sub-{suffix}-{reg}", reg, f"10.240.{idx}.0/28")
        for idx, reg in enumerate(region_order)
    ]
    subnet_by_region = {reg: sub_name for sub_name, reg, _ in subnets}
    fw_name = f"{RESOURCE_PREFIX}fw-{suffix}"
    tag = f"vlm-judge-ssh-{suffix}"
    # dry-run では OS ユーザー名入りパスを出力しないため "gcloud" に正規化
    gcloud_for_plan = "gcloud" if dry_run else (gcloud_bin or resolve_gcloud_bin())
    gcloud = gcloud_bin or resolve_gcloud_bin()

    planned_commands = {
        "check_existing_vms": [
            gcloud_for_plan, "compute", "instances", "list",
            f"--project={project}",
            f"--filter=labels.purpose={DEFAULT_PURPOSE_LABEL}",
            "--format=json",
        ],
        "create_network": build_network_create_command(
            project=project, network_name=network_name, gcloud_bin=gcloud_for_plan
        ),
        "create_subnets": [
            build_subnet_create_command(
                project=project, network_name=network_name, subnet_name=sub_name,
                region=reg, ip_range=ip_range, gcloud_bin=gcloud_for_plan,
            )
            for sub_name, reg, ip_range in subnets
        ],
        "create_firewall": build_firewall_create_command(
            project=project, rule_name=fw_name, source_cidr=validated_cidr,
            network=network_name, tag=tag, gcloud_bin=gcloud_for_plan,
        ),
        "create_vm_first_zone": build_vm_create_command(
            project=project, zone=zones[0], vm_name=vm_name,
            network=network_name, subnet=subnet_by_region[_zone_to_region(zones[0])],
            machine_type=machine_type, provisioning_model=provisioning_model,
            ssh_pubkey_file="<temp_ssh_keys.txt>", max_hours=max_hours,
            run_id=run_id, tag=tag, gcloud_bin=gcloud_for_plan,
        ),
        "fetch_host_key": build_host_key_fetch_command(
            project=project, zone=zones[0], vm_name=vm_name, gcloud_bin=gcloud_for_plan,
        ),
        "scp_bundle": build_scp_command(
            src="<bundle.zip>", dst=f"{DEFAULT_SSH_USER}@<VM_IP>:/dev/shm/vlm_judge/bundle.zip",
            key_path="<temp_id_ed25519>", known_hosts_path="<temp_known_hosts>",
        ),
        "remote_runs": [
            build_ssh_exec_command(
                vm_ip="<VM_IP>", key_path="<temp_id_ed25519>",
                known_hosts_path="<temp_known_hosts>",
                remote_cmd=_build_remote_bootstrap_and_run_cmd(
                    alias, remote_python=remote_python
                ),
            )
            for alias in validated_models
        ],
        "scp_results": build_scp_command(
            src=f"{DEFAULT_SSH_USER}@<VM_IP>:/dev/shm/vlm_judge/results.zip",
            dst="<results.zip>", key_path="<temp_id_ed25519>",
            known_hosts_path="<temp_known_hosts>",
        ),
        "cleanup": build_cleanup_commands(
            project=project, zones=[zones[0]], vm_name=vm_name,
            firewall_rule_name=fw_name, network_name=network_name,
            subnets=[(s, r) for s, r, _ in subnets], gcloud_bin=gcloud_for_plan,
        ),
    }

    if dry_run:
        out = {
            "dry_run": True,
            "run_id": run_id,
            "vm_name": vm_name,
            "network_name": network_name,
            "subnets": [s for s, _, _ in subnets],
            "firewall_rule_name": fw_name,
            "project": project,
            "zones": list(zones),
            "machine_type": machine_type,
            "provisioning_model": provisioning_model,
            "vllm_version": VLLM_VERSION,
            "boot_disk_gb": DEFAULT_BOOT_DISK_GB,
            "source_cidr": validated_cidr,
            "max_hours": float(max_hours),
            "estimated_max_cost_usd": estimated_max_cost,
            "max_cost_usd": float(max_cost_usd),
            "deadline": deadline,
            "bundle": {
                k: bundle_info[k]
                for k in ("bundle_name", "phase", "item_count", "zip_bytes",
                          "zip_sha256", "prompt_config_hash")
            },
            "models": validated_models,
            "commands": planned_commands,
        }
        assert_no_os_username(out)
        return out

    exec_fn = executor or _default_executor

    # 2) 多重起動・孤立リソース確認（-1 含め 0 以外はすべて拒否）
    existing = _check_existing_managed_resources(project, gcloud, exec_fn)
    if any(v != 0 for v in existing.values()):
        raise RuntimeError(
            f"既存または孤立リソース（または一覧取得失敗）を検出したため停止します: {existing} "
            "(先に cleanup を実行してください)"
        )

    worker_local = Path(__file__).resolve().parent / "remote_vlm_worker.py"
    if not worker_local.is_file():
        raise FileNotFoundError("bench/issue183/remote_vlm_worker.py が見つかりません")

    partial_root = (
        Path(partial_dir)
        if partial_dir is not None
        else Path(results_zip).parent / f".partial-{run_id}"
    )

    network_attempted = False
    attempted_subnets = []
    fw_attempted = False
    attempted_zones = []
    vm_created_zone = None
    sent_to_cloud = False
    status = "failed_and_deleted"
    error_msg = None
    partial_saved = []
    partial_warnings = []
    run_started_mono = time.monotonic()

    with tempfile.TemporaryDirectory(prefix="vlmjudge-") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        key_path = tmp_dir / "id_ed25519"
        pub_path = tmp_dir / "id_ed25519.pub"
        ssh_keys_meta = tmp_dir / "ssh_keys.txt"
        known_hosts = tmp_dir / "known_hosts"

        prev_handlers = {}
        try:
            # 3) 使い捨て Ed25519 鍵生成 + Windows ACL 制限
            kg = exec_fn([
                "ssh-keygen", "-t", "ed25519", "-N", "", "-f", str(key_path),
                "-C", DEFAULT_SSH_USER,
            ])
            if kg.returncode != 0:
                raise RuntimeError(f"一時 SSH 鍵生成に失敗しました: {kg.stderr}")
            if not pub_path.is_file():
                raise RuntimeError("一時 SSH 公開鍵ファイルが生成されませんでした")
            _lock_private_key_acl(key_path, exec_fn)
            pubkey_str = pub_path.read_text(encoding="utf-8").strip()
            ssh_keys_meta.write_text(f"{DEFAULT_SSH_USER}:{pubkey_str}\n", encoding="utf-8")

            # 4) 専用 VPC ネットワーク・サブネット・/32 限定 FW 作成
            network_attempted = True
            net_res = exec_fn(build_network_create_command(
                project=project, network_name=network_name, gcloud_bin=gcloud
            ))
            if net_res.returncode != 0:
                raise RuntimeError(f"専用 VPC 作成に失敗しました: {net_res.stderr}")

            for sub_name, reg, ip_range in subnets:
                attempted_subnets.append((sub_name, reg))
                sub_res = exec_fn(build_subnet_create_command(
                    project=project, network_name=network_name, subnet_name=sub_name,
                    region=reg, ip_range=ip_range, gcloud_bin=gcloud,
                ))
                if sub_res.returncode != 0:
                    raise RuntimeError(
                        f"専用サブネット作成に失敗しました ({reg}): {sub_res.stderr}"
                    )

            fw_attempted = True
            fw_res = exec_fn(build_firewall_create_command(
                project=project, rule_name=fw_name, source_cidr=validated_cidr,
                network=network_name, tag=tag, gcloud_bin=gcloud,
            ))
            if fw_res.returncode != 0:
                raise RuntimeError(f"FW 作成に失敗しました: {fw_res.stderr}")

            # 5) 複数ゾーン順次フォールバックで VM 作成
            zone_errors = []
            skipped_regions = set()
            for zone in zones:
                reg = _zone_to_region(zone)
                if reg in skipped_regions:
                    zone_errors.append(f"{zone}: skipped(region_quota_exceeded)")
                    continue
                attempted_zones.append(zone)
                vm_cmd = build_vm_create_command(
                    project=project, zone=zone, vm_name=vm_name,
                    network=network_name, subnet=subnet_by_region[reg],
                    machine_type=machine_type, provisioning_model=provisioning_model,
                    ssh_pubkey_file=str(ssh_keys_meta), max_hours=max_hours,
                    run_id=run_id, tag=tag, gcloud_bin=gcloud,
                )
                vm_res = exec_fn(vm_cmd)
                if vm_res.returncode == 0:
                    vm_created_zone = zone
                    break
                last_err = vm_res.stderr or ""
                # 部分作成が残らないよう切替前にベストエフォート削除
                exec_fn([
                    gcloud, "compute", "instances", "delete", vm_name,
                    f"--project={project}", f"--zone={zone}", "--delete-disks=all", "--quiet",
                ])
                err_kind = _classify_vm_create_error(last_err)
                zone_errors.append(f"{zone}: {err_kind}")
                if err_kind in ("stockout", "machine_type_not_in_zone"):
                    continue
                if err_kind == "quota_exceeded":
                    skipped_regions.add(reg)
                    continue
                raise RuntimeError(f"VM 作成に失敗しました ({zone}): {last_err}")
            if vm_created_zone is None:
                status = "failed_stockout_all_zones"
                summary = "; ".join(zone_errors)
                raise RuntimeError(
                    f"全候補ゾーンで VM を作成できませんでした: {summary}"
                )

            # 6) 外部 IP 取得 + Guest Attributes ホスト鍵ポーリング取得
            ip_res = exec_fn([
                gcloud, "compute", "instances", "describe", vm_name,
                f"--project={project}", f"--zone={vm_created_zone}",
                "--format=get(networkInterfaces[0].accessConfigs[0].natIP)",
            ])
            if ip_res.returncode != 0 or not (ip_res.stdout or "").strip():
                raise RuntimeError(f"VM 外部 IP 取得に失敗しました: {ip_res.stderr}")
            vm_ip = ip_res.stdout.strip().splitlines()[0].strip()

            host_key = None
            hk_deadline = time.monotonic() + float(ready_timeout_sec)
            last_hk_err = ""
            while True:
                hk_res = exec_fn(build_host_key_fetch_command(
                    project=project, zone=vm_created_zone, vm_name=vm_name, gcloud_bin=gcloud,
                ))
                if hk_res.returncode == 0:
                    try:
                        host_key = extract_ed25519_host_key(hk_res.stdout)
                        break
                    except ValueError as exc:
                        last_hk_err = str(exc)
                else:
                    last_hk_err = hk_res.stderr or f"exit={hk_res.returncode}"
                if time.monotonic() >= hk_deadline:
                    raise RuntimeError(
                        f"Guest Attributes ホスト鍵取得がタイムアウトしました: {last_hk_err}"
                    )
                sleep_fn(float(retry_interval_sec))
            known_hosts.write_text(f"{vm_ip} {host_key}\n", encoding="utf-8")

            # 7) 送信直前期限ガード + 初回 SSH 待機リトライ (/dev/shm 準備)
            assert_cloud_send_allowed(now=now, deadline=deadline)
            ssh_deadline = time.monotonic() + float(ready_timeout_sec)
            last_ssh_err = ""
            while True:
                mk_res = exec_fn(build_ssh_exec_command(
                    vm_ip=vm_ip, key_path=key_path, known_hosts_path=known_hosts,
                    remote_cmd=(
                        "mkdir -p -m 0700 /dev/shm/vlm_judge/work /dev/shm/vlm_judge/results"
                    ),
                ))
                if mk_res.returncode == 0:
                    break
                last_ssh_err = mk_res.stderr or f"exit={mk_res.returncode}"
                if time.monotonic() >= ssh_deadline:
                    raise RuntimeError(f"VM SSH 準備がタイムアウトしました: {last_ssh_err}")
                sleep_fn(float(retry_interval_sec))

            # 8) bundle.zip / worker / 再開用中間 JSONL を /dev/shm へ SCP 送信
            sent_to_cloud = True
            sc_bundle = exec_fn(build_scp_command(
                src=bundle_zip,
                dst=f"{DEFAULT_SSH_USER}@{vm_ip}:/dev/shm/vlm_judge/bundle.zip",
                key_path=key_path, known_hosts_path=known_hosts,
            ))
            if sc_bundle.returncode != 0:
                raise RuntimeError(f"bundle.zip の SCP 送信に失敗しました: {sc_bundle.stderr}")

            sc_worker = exec_fn(build_scp_command(
                src=worker_local,
                dst=f"{DEFAULT_SSH_USER}@{vm_ip}:/dev/shm/vlm_judge/remote_vlm_worker.py",
                key_path=key_path, known_hosts_path=known_hosts,
            ))
            if sc_worker.returncode != 0:
                raise RuntimeError(f"worker の SCP 送信に失敗しました: {sc_worker.stderr}")

            # --partial-dir に既存 JSONL / run-meta.json があれば事前復元して再開
            if partial_dir is not None and partial_root.is_dir():
                for fname in (
                    ["run-meta.json"] + [f"results-{a}.jsonl" for a in validated_models]
                ):
                    src_p = partial_root / fname
                    if src_p.is_file():
                        sc_p = exec_fn(build_scp_command(
                            src=src_p,
                            dst=f"{DEFAULT_SSH_USER}@{vm_ip}:/dev/shm/vlm_judge/results/{fname}",
                            key_path=key_path, known_hosts_path=known_hosts,
                        ))
                        if sc_p.returncode != 0:
                            raise RuntimeError(
                                f"再開用中間ファイル {fname} の転送に失敗しました: {sc_p.stderr}"
                            )

            # 9) モデル順次実行（残り時間を減算して timeout 指定）+ 中間 JSONL 保全
            for idx, alias in enumerate(validated_models):
                elapsed = time.monotonic() - run_started_mono
                remaining_sec = int(float(max_hours) * 3600 - elapsed)
                if remaining_sec <= 0:
                    raise TimeoutError("実行時間上限に到達したため次モデルを中止します")
                run_res = exec_fn(
                    build_ssh_exec_command(
                        vm_ip=vm_ip, key_path=key_path, known_hosts_path=known_hosts,
                        remote_cmd=_build_remote_bootstrap_and_run_cmd(
                            alias, remote_python=remote_python
                        ),
                    ),
                    timeout=remaining_sec,
                )
                if run_res.returncode != 0:
                    raise RuntimeError(f"モデル {alias} の推論に失敗しました: {run_res.stderr}")
                if idx < len(validated_models) - 1:
                    partial_root.mkdir(parents=True, exist_ok=True)
                    for fname in (f"results-{alias}.jsonl", "run-meta.json"):
                        dst_p = partial_root / fname
                        p_sc = exec_fn(build_scp_command(
                            src=f"{DEFAULT_SSH_USER}@{vm_ip}:/dev/shm/vlm_judge/results/{fname}",
                            dst=dst_p, key_path=key_path, known_hosts_path=known_hosts,
                        ))
                        if p_sc.returncode == 0:
                            partial_saved.append(str(dst_p))
                        else:
                            partial_warnings.append(
                                f"中間回収失敗({fname}): {p_sc.stderr or p_sc.returncode}"
                            )

            # 10) 最終 results.zip 回収 + 即時照合
            out_zip = Path(results_zip)
            out_zip.parent.mkdir(parents=True, exist_ok=True)
            get_res = exec_fn(build_scp_command(
                src=f"{DEFAULT_SSH_USER}@{vm_ip}:/dev/shm/vlm_judge/results.zip",
                dst=out_zip, key_path=key_path, known_hosts_path=known_hosts,
            ))
            if get_res.returncode != 0:
                raise RuntimeError(f"results.zip の回収に失敗しました: {get_res.stderr}")

            colab_bundle.import_colab_results(
                out_zip,
                expected_keys=bundle_info["expected_keys"],
                expected_prompt_config_hash=bundle_info["prompt_config_hash"],
                model_aliases=validated_models,
            )
            status = "succeeded_and_deleted"
        except KeyboardInterrupt:
            status = "aborted_and_deleted"
            error_msg = "KeyboardInterrupt"
            raise
        except (TimeoutError, subprocess.TimeoutExpired) as exc:
            status = "timeout_and_deleted"
            if isinstance(exc, subprocess.TimeoutExpired):
                error_msg = f"TimeoutExpired: timeout={exc.timeout}s"
            else:
                error_msg = sanitize_ledger_message(str(exc))
            raise
        except Exception as exc:
            error_msg = sanitize_ledger_message(str(exc))
            raise
        finally:
            # SIGINT / SIGTERM を一時保留して削除を完遂する
            for sig_name in ("SIGINT", "SIGTERM"):
                sig_obj = getattr(signal, sig_name, None)
                if sig_obj is not None:
                    try:
                        prev_handlers[sig_obj] = signal.getsignal(sig_obj)
                        signal.signal(sig_obj, signal.SIG_IGN)
                    except (ValueError, OSError):
                        pass

            cleanup_errors = []
            ledger_error = None
            residual_instances = 0
            residual_disks = 0
            residual_firewalls = 0
            residual_subnets = 0
            residual_networks = 0
            vm_deleted_at = None
            all_zero = True
            any_cloud_attempted = bool(
                sent_to_cloud
                or attempted_zones
                or fw_attempted
                or attempted_subnets
                or network_attempted
            )
            try:
                if any_cloud_attempted:
                    cmds = build_cleanup_commands(
                        project=project,
                        zones=list(dict.fromkeys(attempted_zones)),
                        vm_name=vm_name,
                        firewall_rule_name=fw_name,
                        network_name=network_name,
                        subnets=list(dict.fromkeys(attempted_subnets)),
                        gcloud_bin=gcloud,
                    )
                    # 1) 試行済み全ゾーンの VM 削除
                    for z, del_cmd in cmds["delete_vms"]:
                        _retry_delete(del_cmd, f"delete_vm({z})", exec_fn, cleanup_errors)
                    # 2) 孤立ディスク削除
                    if attempted_zones:
                        try:
                            d_list = exec_fn(cmds["verify_no_disks"])
                            if d_list.returncode == 0:
                                for d in _parse_json_list(d_list.stdout) or []:
                                    d_name = d.get("name")
                                    d_zone = str(d.get("zone", "")).rsplit("/", 1)[-1]
                                    if d_name and d_zone:
                                        _retry_delete(
                                            [
                                                gcloud, "compute", "disks", "delete", d_name,
                                                f"--project={project}", f"--zone={d_zone}",
                                                "--quiet",
                                            ],
                                            f"delete_disk({d_name})",
                                            exec_fn,
                                            cleanup_errors,
                                        )
                        except Exception as exc:
                            cleanup_errors.append(
                                f"list_disks: {sanitize_ledger_message(exc)}"
                            )
                    # 3) FW 削除
                    if fw_attempted:
                        _retry_delete(
                            cmds["delete_firewall"], "delete_firewall", exec_fn, cleanup_errors
                        )
                    # 4) サブネット削除
                    for sub_name, _reg, del_sub_cmd in cmds["delete_subnets"]:
                        _retry_delete(
                            del_sub_cmd, f"delete_subnet({sub_name})", exec_fn, cleanup_errors
                        )
                    # 5) VPC ネットワーク削除
                    if network_attempted:
                        _retry_delete(
                            cmds["delete_network"], "delete_network", exec_fn, cleanup_errors
                        )

                    # 残存ゼロ確認（個別保護）
                    for key_name, cmd_key in (
                        ("instances", "verify_no_instances"),
                        ("disks", "verify_no_disks"),
                        ("firewalls", "verify_no_firewalls"),
                        ("subnets", "verify_no_subnets"),
                        ("networks", "verify_no_networks"),
                    ):
                        try:
                            vr = exec_fn(cmds[cmd_key])
                            cnt = _parse_json_list_len(vr.stdout) if vr.returncode == 0 else -1
                        except Exception as exc:
                            cleanup_errors.append(
                                f"{cmd_key}: {sanitize_ledger_message(exc)}"
                            )
                            cnt = -1
                        if key_name == "instances":
                            residual_instances = cnt
                        elif key_name == "disks":
                            residual_disks = cnt
                        elif key_name == "firewalls":
                            residual_firewalls = cnt
                        elif key_name == "subnets":
                            residual_subnets = cnt
                        elif key_name == "networks":
                            residual_networks = cnt

                    all_zero = (
                        residual_instances == 0
                        and residual_disks == 0
                        and residual_firewalls == 0
                        and residual_subnets == 0
                        and residual_networks == 0
                        and not cleanup_errors
                    )
                    if all_zero:
                        vm_deleted_at = (
                            now if now is not None else datetime.now(UTC)
                        ).isoformat()
                    else:
                        vm_deleted_at = None
                        status = (
                            "cleanup_incomplete"
                            if status == "succeeded_and_deleted"
                            else "failed_and_cleanup_incomplete"
                        )

                    try:
                        record_cloud_ledger(
                            ledger_path,
                            phase=bundle_info["phase"],
                            vm_name=vm_name,
                            zone=vm_created_zone,
                            sent_items=bundle_info["sent_items"] if sent_to_cloud else [],
                            now=now,
                            vm_deleted_at=vm_deleted_at,
                            residual_instances_count=residual_instances,
                            residual_disks_count=residual_disks,
                            residual_firewalls_count=residual_firewalls,
                            residual_subnets_count=residual_subnets,
                            residual_networks_count=residual_networks,
                            status=status,
                            run_id=run_id,
                            bundle_sha256=bundle_info["zip_sha256"],
                            prompt_config_hash=bundle_info["prompt_config_hash"],
                            machine_type=machine_type,
                            provisioning_model=provisioning_model,
                            estimated_max_cost_usd=estimated_max_cost,
                            cleanup_errors=cleanup_errors,
                            error=error_msg,
                        )
                    except Exception as exc:
                        ledger_error = sanitize_ledger_message(exc)
                        cleanup_errors.append(f"record_cloud_ledger: {ledger_error}")
            finally:
                for sig_obj, handler in prev_handlers.items():
                    try:
                        signal.signal(sig_obj, handler)
                    except (ValueError, OSError):
                        pass

            if any_cloud_attempted and (not all_zero or ledger_error is not None):
                raise RuntimeError(
                    "リソース削除・残存ゼロ確認または台帳記録が完了しませんでした: "
                    f"instances={residual_instances}, disks={residual_disks}, "
                    f"firewalls={residual_firewalls}, subnets={residual_subnets}, "
                    f"networks={residual_networks}, ledger_error={ledger_error}, "
                    f"errors={cleanup_errors}"
                )

    return {
        "dry_run": False,
        "run_id": run_id,
        "vm_name": vm_name,
        "network_name": network_name,
        "zone": vm_created_zone,
        "status": status,
        "results_zip": str(results_zip),
        "partial_saved": partial_saved,
        "partial_warnings": partial_warnings,
        "residual_instances_count": residual_instances,
        "residual_disks_count": residual_disks,
        "residual_firewalls_count": residual_firewalls,
        "residual_subnets_count": residual_subnets,
        "residual_networks_count": residual_networks,
    }


def execute_cleanup(*, project, ledger_path=None, executor=None, gcloud_bin=None, now=None):
    """残存した Issue #183 の VM・ディスク・FW・サブネット・VPC を依存順で掃討する。"""
    exec_fn = executor or _default_executor
    gcloud = gcloud_bin or resolve_gcloud_bin()
    errors = []

    def _list_json(cmd, label):
        res = exec_fn(cmd)
        if res.returncode != 0:
            errors.append(f"{label}: {res.stderr or res.returncode}")
            return None
        parsed = _parse_json_list(res.stdout)
        if parsed is None:
            errors.append(f"{label}: invalid_json")
            return None
        return parsed

    # 1) VM 削除
    deleted_vms = []
    vms = _list_json(
        [
            gcloud, "compute", "instances", "list",
            f"--project={project}", f"--filter=labels.purpose={DEFAULT_PURPOSE_LABEL}",
            "--format=json",
        ],
        "list_instances",
    )
    for vm in vms or []:
        name = vm.get("name")
        zone = str(vm.get("zone", "")).rsplit("/", 1)[-1]
        if name and zone:
            ok = _retry_delete(
                [
                    gcloud, "compute", "instances", "delete", name,
                    f"--project={project}", f"--zone={zone}", "--delete-disks=all", "--quiet",
                ],
                f"delete_vm({name})",
                exec_fn,
                errors,
            )
            if ok:
                deleted_vms.append({"name": name, "zone": zone})

    # 2) 孤立ディスク削除
    deleted_disks = []
    disks = _list_json(
        [
            gcloud, "compute", "disks", "list",
            f"--project={project}", "--format=json",
        ],
        "list_disks",
    )
    for d in disks or []:
        name = str(d.get("name", ""))
        labels = d.get("labels") or {}
        if not (
            labels.get("purpose") == DEFAULT_PURPOSE_LABEL or name.startswith(RESOURCE_PREFIX)
        ):
            continue
        zone = str(d.get("zone", "")).rsplit("/", 1)[-1]
        if name and zone:
            ok = _retry_delete(
                [
                    gcloud, "compute", "disks", "delete", name,
                    f"--project={project}", f"--zone={zone}", "--quiet",
                ],
                f"delete_disk({name})",
                exec_fn,
                errors,
            )
            if ok:
                deleted_disks.append({"name": name, "zone": zone})

    # 3) FW ルール削除（Windows cmd.exe の ^ 消失を避けるため Python 側 startswith で絞る）
    deleted_fws = []
    fws = _list_json(
        [gcloud, "compute", "firewall-rules", "list", f"--project={project}", "--format=json"],
        "list_firewalls",
    )
    for fw in fws or []:
        name = str(fw.get("name", ""))
        if not name.startswith(f"{RESOURCE_PREFIX}fw-"):
            continue
        ok = _retry_delete(
            [
                gcloud, "compute", "firewall-rules", "delete", name,
                f"--project={project}", "--quiet",
            ],
            f"delete_firewall({name})",
            exec_fn,
            errors,
        )
        if ok:
            deleted_fws.append(name)

    # 4) 専用サブネット削除
    deleted_subnets = []
    subs = _list_json(
        [gcloud, "compute", "networks", "subnets", "list", f"--project={project}", "--format=json"],
        "list_subnets",
    )
    for s in subs or []:
        name = str(s.get("name", ""))
        if not name.startswith(f"{RESOURCE_PREFIX}sub-"):
            continue
        region = str(s.get("region", "")).rsplit("/", 1)[-1]
        if region:
            ok = _retry_delete(
                [
                    gcloud, "compute", "networks", "subnets", "delete", name,
                    f"--project={project}", f"--region={region}", "--quiet",
                ],
                f"delete_subnet({name})",
                exec_fn,
                errors,
            )
            if ok:
                deleted_subnets.append({"name": name, "region": region})

    # 5) 専用 VPC ネットワーク削除
    deleted_nets = []
    nets = _list_json(
        [gcloud, "compute", "networks", "list", f"--project={project}", "--format=json"],
        "list_networks",
    )
    for n in nets or []:
        name = str(n.get("name", ""))
        if not name.startswith(f"{RESOURCE_PREFIX}net-"):
            continue
        ok = _retry_delete(
            [
                gcloud, "compute", "networks", "delete", name,
                f"--project={project}", "--quiet",
            ],
            f"delete_network({name})",
            exec_fn,
            errors,
        )
        if ok:
            deleted_nets.append(name)

    # 残存ゼロ確認（NB-2: 名前プレフィックス・サブネット含む全5種）
    rem = _check_existing_managed_resources(project, gcloud, exec_fn)
    rem_subs = rem["subnets"]
    all_zero = all(v == 0 for v in rem.values()) and not errors

    if ledger_path is not None:
        record_cloud_ledger(
            ledger_path,
            phase="cleanup",
            vm_name="cleanup-sweep",
            zone=None,
            sent_items=[],
            now=now,
            vm_deleted_at=(now if now is not None else datetime.now(UTC)).isoformat()
            if all_zero
            else None,
            residual_instances_count=rem["instances"],
            residual_disks_count=rem["disks"],
            residual_firewalls_count=rem["firewalls"],
            residual_subnets_count=rem_subs,
            residual_networks_count=rem["networks"],
            status="cleanup_ok" if all_zero else "cleanup_incomplete",
            cleanup_errors=errors,
        )

    result = {
        "ok": all_zero,
        "deleted_vms": deleted_vms,
        "deleted_disks": deleted_disks,
        "deleted_firewalls": deleted_fws,
        "deleted_subnets": deleted_subnets,
        "deleted_networks": deleted_nets,
        "residual_instances_count": rem["instances"],
        "residual_disks_count": rem["disks"],
        "residual_firewalls_count": rem["firewalls"],
        "residual_subnets_count": rem_subs,
        "residual_networks_count": rem["networks"],
        "errors": errors,
    }
    if not all_zero:
        raise RuntimeError(f"孤立リソース掃討が完了しませんでした: {result}")
    return result


def execute_preflight(*, project, bundle_zip, executor=None, gcloud_bin=None, now=None,
                      deadline=CLOUD_SEND_DEADLINE, which_fn=shutil.which):
    """課金ゼロの事前検査（期限・束・ローカル必須ツール・孤立リソース）を行う。"""
    assert_cloud_send_allowed(now=now, deadline=deadline)
    bundle_info = inspect_bundle_zip(bundle_zip, now=now, deadline=deadline)
    missing_tools = [t for t in ("ssh", "scp", "ssh-keygen") if not which_fn(t)]
    gcloud = gcloud_bin or resolve_gcloud_bin()
    exec_fn = executor or _default_executor
    existing = _check_existing_managed_resources(project, gcloud, exec_fn)
    ok = (not missing_tools) and all(v == 0 for v in existing.values())
    return {
        "ok": ok,
        "deadline": deadline,
        "bundle": {
            k: bundle_info[k]
            for k in ("bundle_name", "phase", "item_count", "zip_sha256", "prompt_config_hash")
        },
        "missing_tools": missing_tools,
        "existing_resources": existing,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Issue #183 GCP GPU VM 自動実行 CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="VM作成・推論・回収・削除・台帳記録を1コマンドで実行")
    p_run.add_argument("--project", required=True)
    p_run.add_argument("--zone", default=None, help="単一ゾーン指定（--zones の省略形）")
    p_run.add_argument("--zones", default=None, help="カンマ区切りの候補ゾーン一覧")
    p_run.add_argument(
        "--machine-type", default="a2-ultragpu-1g", choices=sorted(GCP_MACHINE_PROFILES)
    )
    p_run.add_argument(
        "--provisioning-model", default="spot", choices=("spot", "standard", "flex-start")
    )
    p_run.add_argument("--bundle", "--bundle-zip", dest="bundle_zip", required=True)
    p_run.add_argument("--results-zip", required=True)
    p_run.add_argument("--ledger", required=True)
    p_run.add_argument(
        "--source-cidr", required=True, help="送信元グローバル IPv4 /32 (例: 1.2.3.4/32)"
    )
    p_run.add_argument("--models", default="gemma4_31b,qwen3_8_27b")
    p_run.add_argument("--partial-dir", default=None, help="再開用の中間 JSONL ディレクトリ")
    p_run.add_argument("--remote-python", default=None, help="VM 上で優先使用する Python パス")
    p_run.add_argument("--max-hours", type=float, default=DEFAULT_MAX_HOURS)
    p_run.add_argument("--max-cost-usd", type=float, default=DEFAULT_MAX_COST_USD)
    p_run.add_argument("--dry-run", action="store_true")

    p_pre = sub.add_parser("preflight", help="課金ゼロの事前検査（期限・束・ツール・孤立リソース）")
    p_pre.add_argument("--project", required=True)
    p_pre.add_argument("--bundle", "--bundle-zip", dest="bundle_zip", required=True)

    p_cln = sub.add_parser("cleanup", help="残存した Issue #183 VM・ディスク・FW・VPC を掃討")
    p_cln.add_argument("--project", required=True)
    p_cln.add_argument("--ledger", default=None, help="掃討結果を記録する台帳 JSON パス")

    args = parser.parse_args(argv)

    if args.cmd == "run":
        raw_zones = args.zones or args.zone
        if not raw_zones:
            raise ValueError("--zone または --zones を指定してください")
        zones = [z.strip() for z in raw_zones.split(",") if z.strip()]
        models = [m.strip() for m in args.models.split(",") if m.strip()]
        res = execute_run(
            project=args.project,
            zones=zones,
            bundle_zip=args.bundle_zip,
            results_zip=args.results_zip,
            ledger_path=args.ledger,
            source_cidr=args.source_cidr,
            machine_type=args.machine_type,
            provisioning_model=args.provisioning_model,
            model_aliases=models,
            max_hours=args.max_hours,
            max_cost_usd=args.max_cost_usd,
            partial_dir=args.partial_dir,
            remote_python=args.remote_python,
            dry_run=args.dry_run,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    if args.cmd == "preflight":
        res = execute_preflight(project=args.project, bundle_zip=args.bundle_zip)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        if not res["ok"]:
            raise SystemExit(1)
        return

    if args.cmd == "cleanup":
        res = execute_cleanup(project=args.project, ledger_path=args.ledger)
        print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
