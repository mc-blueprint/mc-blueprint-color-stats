"""Issue #183 GCP VM 自動実行 CLI と共通推論コアのオフライン単体テスト。"""

import http.server
import io
import json
import os
import signal
import subprocess
import sys
import threading
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest
from bench.issue183 import colab_bundle, gcp_runner, remote_vlm_worker
from PIL import Image

JST = timezone(timedelta(hours=9))
OK_NOW = datetime(2026, 12, 20, 12, 0, 0, tzinfo=JST)
AFTER_DEADLINE = datetime(2026, 12, 28, 0, 5, 0, tzinfo=JST)


def _clean_png_bytes():
    arr = np.full((48, 64, 3), 80, dtype=np.uint8)
    buf = io.BytesIO()
    Image.fromarray(arr, mode="RGB").save(buf, format="PNG")
    return buf.getvalue()


def _make_test_bundle(tmp_path):
    mask = np.zeros((48, 64), dtype=bool)
    mask[10:35, 15:45] = True
    prep = _clean_png_bytes()
    items = [
        {
            "key": "1/old/tree/0",
            "image_number": 1,
            "stratum": "soil_grass",
            "stage": "old",
            "label": "tree",
            "mask": mask,
            "prep_bytes": prep,
        },
        {
            "key": "2/old/ground_grass/0",
            "image_number": 2,
            "stratum": "soil_grass",
            "stage": "old",
            "label": "ground_grass",
            "mask": mask,
            "prep_bytes": prep,
        },
    ]
    bundle_zip = tmp_path / "phase2_bundle.zip"
    info = colab_bundle.build_bundle_zip(
        items,
        bundle_zip,
        phase="phase2_v2",
        prompt_version="v2",
        include_worker=True,
        now=OK_NOW,
    )
    return bundle_zip, info


def _write_valid_results_zip(
    dst_path,
    prompt_config_hash,
    keys,
    aliases=("gemma4_31b", "qwen3_8_27b"),
    all_failed=False,
):
    with zipfile.ZipFile(dst_path, "w") as zf:
        zf.writestr("run-meta.json", json.dumps({
            "phase": "phase2_v2",
            "prompt_config_hash": prompt_config_hash,
            "models": [{"alias": a} for a in aliases],
        }))
        for alias in aliases:
            lines = []
            for k in keys:
                lines.append(json.dumps({
                    "key": k,
                    "phase": "phase2_v2",
                    "model_alias": alias,
                    "prompt_config_hash": prompt_config_hash,
                    "image_number": int(k.split("/")[0]),
                    "stratum": "soil_grass",
                    "stage": "old",
                    "label": "tree",
                    "area_ratio": 0.2,
                    "connected_components": 1,
                    "ok": not all_failed,
                    "error": "call_error:boom" if all_failed else None,
                    "verdict_prob": None if all_failed else 0.98,
                    "response": None if all_failed else {
                        "observed_content": "樹木",
                        "semantic_consistency": "correct",
                        "over_detection": "none",
                        "under_detection": "none",
                        "boundary_accuracy": "accurate",
                        "verdict": "correct",
                        "confidence": "high",
                        "reason_ja": "一致",
                    },
                    "elapsed_sec": 0.1,
                }, ensure_ascii=False))
            zf.writestr(f"results-{alias}.jsonl", "\n".join(lines) + "\n")


def _cp(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def test_standalone_import_gcp_runner_no_circular_error():
    proc = subprocess.run(
        [sys.executable, "-c", "import bench.issue183.gcp_runner as g; print(g.VLLM_VERSION)"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert remote_vlm_worker.VLLM_VERSION in proc.stdout


def test_guards_deadline_cidr_models_and_cost():
    gcp_runner.assert_cloud_send_allowed(now=OK_NOW)
    with pytest.raises(PermissionError):
        gcp_runner.assert_cloud_send_allowed(now=datetime(2026, 12, 28, 0, 0, 0, tzinfo=JST))

    assert gcp_runner.validate_source_cidr("1.2.3.4/32") == "1.2.3.4/32"
    for bad in ("0.0.0.0/0", "::/0", "203.0.113.0/24", "192.168.1.10/32", "127.0.0.1/32"):
        with pytest.raises(ValueError):
            gcp_runner.validate_source_cidr(bad)

    assert gcp_runner.validate_model_aliases(["gemma4_31b"]) == ["gemma4_31b"]
    for bad_models in ([], ["unknown_model"]):
        with pytest.raises(ValueError):
            gcp_runner.validate_model_aliases(bad_models)

    est = gcp_runner.validate_runtime_and_cost(
        "a2-ultragpu-1g", "spot", max_hours=2.0, max_cost_usd=15.0
    )
    assert est == 6.4
    with pytest.raises(ValueError):
        gcp_runner.validate_runtime_and_cost(
            "a2-ultragpu-1g", "spot", max_hours=3.5, max_cost_usd=50.0
        )
    with pytest.raises(ValueError):
        gcp_runner.validate_runtime_and_cost(
            "a2-ultragpu-1g", "standard", max_hours=2.0, max_cost_usd=10.0
        )
    with pytest.raises(ValueError):
        gcp_runner.validate_runtime_and_cost(
            "a3-highgpu-1g", "standard", max_hours=1.0, max_cost_usd=50.0
        )


def test_validate_outbound_payload_and_bundle_extra_file_and_zip_slip(tmp_path):
    png = _clean_png_bytes()
    sha = gcp_runner.validate_outbound_payload(
        "12/old/ground_grass/0", png, "ラベル: 草地", now=OK_NOW
    )
    assert len(sha) == 64
    with pytest.raises(ValueError):
        gcp_runner.validate_outbound_payload(
            "12/old/ground_grass/0", png, "41238c8c-2cf6-47ac-8b46-21dac46f2ec3", now=OK_NOW
        )
    with pytest.raises(ValueError):
        gcp_runner.validate_outbound_payload(
            "12/old/ground_grass/0", png, "https://example.com/a.jpg", now=OK_NOW
        )

    # 余剰ファイル混入 zip を拒否
    bundle_zip, _ = _make_test_bundle(tmp_path)
    tampered = tmp_path / "tampered.zip"
    with zipfile.ZipFile(bundle_zip, "r") as zin, zipfile.ZipFile(tampered, "w") as zout:
        for name in zin.namelist():
            zout.writestr(name, zin.read(name))
        zout.writestr("secret.txt", b"extra")
    with pytest.raises(ValueError, match="余剰ファイル"):
        gcp_runner.inspect_bundle_zip(tampered, now=OK_NOW)

    # Zip Slip を拒否
    slip_zip = tmp_path / "slip.zip"
    with zipfile.ZipFile(slip_zip, "w") as zf:
        zf.writestr("../escape.txt", b"bad")
    with pytest.raises(ValueError, match="不正な"):
        remote_vlm_worker.safe_extract_zip(slip_zip, tmp_path / "out")


def test_gcp_command_builders_isolated_vpc_and_flex_start():
    net_cmd = gcp_runner.build_network_create_command(project="proj-1", network_name="net-1")
    assert "--subnet-mode=custom" in net_cmd
    sub_cmd = gcp_runner.build_subnet_create_command(
        project="proj-1", network_name="net-1", subnet_name="sub-1",
        region="us-central1", ip_range="10.240.0.0/28",
    )
    assert "--network=net-1" in sub_cmd
    fw_cmd = gcp_runner.build_firewall_create_command(
        project="proj-1", rule_name="fw-1", source_cidr="1.2.3.4/32", network="net-1"
    )
    assert "--rules=tcp:22" in fw_cmd
    assert "--network=net-1" in fw_cmd
    vm_cmd = gcp_runner.build_vm_create_command(
        project="proj-1", zone="us-central1-a", vm_name="vlm-vm",
        network="net-1", subnet="sub-1",
        machine_type="a3-highgpu-1g", ssh_pubkey_file="key.pub",
        provisioning_model="flex-start", max_hours=2.0,
    )
    assert "--no-service-account" in vm_cmd
    assert "--no-scopes" in vm_cmd
    assert "--boot-disk-size=250GB" in vm_cmd
    assert "--provisioning-model=FLEX_START" in vm_cmd
    assert "--reservation-affinity=none" in vm_cmd


def test_dry_run_hides_os_username_and_uses_isolated_vpc(tmp_path):
    bundle_zip, info = _make_test_bundle(tmp_path)
    out = gcp_runner.execute_run(
        project="demo-project",
        zones=["us-central1-a", "us-central1-b"],
        bundle_zip=bundle_zip,
        results_zip=tmp_path / "out.zip",
        ledger_path=tmp_path / "ledger.json",
        source_cidr="1.2.3.4/32",
        machine_type="a2-ultragpu-1g",
        provisioning_model="spot",
        max_hours=2.0,
        max_cost_usd=15.0,
        dry_run=True,
        now=OK_NOW,
    )
    assert out["dry_run"] is True
    assert out["bundle"]["zip_sha256"] == info["zip_sha256"]
    assert out["commands"]["create_network"][0] == "gcloud"
    assert out["commands"]["create_vm_first_zone"][0] == "gcloud"
    assert f"vllm=={remote_vlm_worker.VLLM_VERSION}" in out["commands"]["remote_runs"][0][-1]
    assert "--max-tokens 768" in out["commands"]["remote_runs"][0][-1]
    gcp_runner.assert_no_os_username(out)


def _make_mock_executor(results_zip, prompt_hash, keys, *, mode="normal"):
    calls = []
    state = {"vm_attempts": 0, "ssh_runs": 0, "hk_attempts": 0, "mk_attempts": 0}

    def exec_fn(cmd, timeout=None):
        calls.append(list(cmd))
        joined = " ".join(cmd)
        if cmd[0] == "ssh-keygen":
            idx = cmd.index("-f") + 1
            Path(cmd[idx]).write_text("PRIVATE", encoding="utf-8")
            Path(cmd[idx] + ".pub").write_text(
                "ssh-ed25519 AAAAC3NzaTest vlmjudge\n", encoding="utf-8"
            )
            return _cp(0)
        if cmd[0] == "icacls":
            return _cp(0)
        if "instances" in cmd and "list" in cmd:
            if mode == "existing_vm":
                return _cp(0, json.dumps([{"name": "vlm-judge-183-old", "zone": "us-central1-a"}]))
            if mode == "existing_bad_json":
                return _cp(0, "NOT_JSON")
            if mode == "delete_fail" and "--filter=name=" in joined:
                return _cp(0, json.dumps([{"name": "still-alive"}]))
            return _cp(0, "[]")
        if "disks" in cmd and "list" in cmd:
            return _cp(0, "[]")
        if "firewall-rules" in cmd and "list" in cmd:
            return _cp(0, "[]")
        if "subnets" in cmd and "list" in cmd:
            return _cp(0, "[]")
        if "networks" in cmd and "list" in cmd:
            return _cp(0, "[]")
        if "networks" in cmd and "create" in cmd and "subnets" not in cmd:
            if mode == "network_fail":
                return _cp(1, "", "QUOTA_EXCEEDED: NETWORKS")
            return _cp(0)
        if "subnets" in cmd and "create" in cmd:
            if mode == "subnet_fail":
                return _cp(1, "", "SUBNET_CREATE_ERROR")
            return _cp(0)
        if "firewall-rules" in cmd and "create" in cmd:
            return _cp(0)
        if "instances" in cmd and "create" in cmd:
            state["vm_attempts"] += 1
            if mode == "create_interrupt":
                raise KeyboardInterrupt("interrupted during create")
            if mode == "stockout_then_ok" and state["vm_attempts"] == 1:
                return _cp(1, "", "ZONE_RESOURCE_POOL_EXHAUSTED")
            if mode == "stockout_all":
                return _cp(1, "", "ZONE_RESOURCE_POOL_EXHAUSTED")
            return _cp(0)
        if "instances" in cmd and "delete" in cmd:
            if mode == "delete_fail":
                return _cp(1, "", "PERMISSION_DENIED")
            return _cp(0)
        if "instances" in cmd and "describe" in cmd:
            return _cp(0, "198.51.100.77\n")
        if "get-guest-attributes" in cmd:
            state["hk_attempts"] += 1
            if mode == "retry_ready" and state["hk_attempts"] < 2:
                return _cp(1, "", "NOT_FOUND")
            return _cp(0, json.dumps([{"key": "ssh-ed25519", "value": "AAAAC3NzaHostKey"}]))
        if cmd[0] == "ssh" and "mkdir -p" in joined and "remote_vlm_worker.py" not in joined:
            state["mk_attempts"] += 1
            if mode == "retry_ready" and state["mk_attempts"] < 2:
                return _cp(255, "", "Connection refused")
            return _cp(0)
        if cmd[0] == "ssh" and "remote_vlm_worker.py" in joined:
            state["ssh_runs"] += 1
            if mode == "oom":
                return _cp(1, "", "torch.OutOfMemoryError")
            if mode == "preempt_second" and state["ssh_runs"] == 2:
                return _cp(255, "", "Connection closed by remote host")
            if mode == "timeout":
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=10)
            if mode == "keyboard_interrupt":
                raise KeyboardInterrupt("user cancelled")
            return _cp(0)
        if cmd[0] == "scp" and str(results_zip) == cmd[-1]:
            bad_hash = "0" * 64 if mode == "bad_hash" else prompt_hash
            _write_valid_results_zip(
                results_zip, bad_hash, keys, all_failed=(mode == "all_failed")
            )
            return _cp(0)
        return _cp(0)

    return exec_fn, calls


def test_execute_run_normal_end_to_end_and_retry_ready_and_acl(tmp_path):
    bundle_zip, info = _make_test_bundle(tmp_path)
    results_zip = tmp_path / "results.zip"
    ledger = tmp_path / "cloud-retention-ledger.json"
    exec_fn, calls = _make_mock_executor(
        results_zip,
        info["prompt_config_hash"],
        ["1/old/tree/0", "2/old/ground_grass/0"],
        mode="retry_ready",
    )
    res = gcp_runner.execute_run(
        project="demo-project",
        zones=["us-central1-a", "us-central1-b"],
        bundle_zip=bundle_zip,
        results_zip=results_zip,
        ledger_path=ledger,
        source_cidr="1.2.3.4/32",
        executor=exec_fn,
        gcloud_bin="gcloud",
        now=OK_NOW,
        ready_timeout_sec=10.0,
        retry_interval_sec=0.0,
        sleep_fn=lambda _: None,
    )
    assert res["status"] == "succeeded_and_deleted"
    assert res["residual_instances_count"] == 0
    assert res["residual_networks_count"] == 0
    joined = [" ".join(c) for c in calls]
    if os.name == "nt":
        assert any(c[0] == "icacls" and "/inheritance:r" in c for c in calls)
    assert any("networks create" in s for s in joined)
    assert any("subnets create" in s for s in joined)
    assert any("networks delete" in s for s in joined)
    entries = json.loads(ledger.read_text(encoding="utf-8"))["entries"]
    assert entries[-1]["status"] == "succeeded_and_deleted"
    assert entries[-1]["sent_count"] == 2
    assert sum(1 for s in joined if "get-guest-attributes" in s) == 2
    assert sum(1 for s in joined if "mkdir -p -m 0700" in s and "remote_vlm_worker" not in s) == 2


@pytest.mark.parametrize(
    "mode,exc_type,expected_status",
    [
        ("oom", RuntimeError, "failed_and_deleted"),
        ("preempt_second", RuntimeError, "failed_and_deleted"),
        ("stockout_all", RuntimeError, "failed_stockout_all_zones"),
        ("timeout", subprocess.TimeoutExpired, "timeout_and_deleted"),
        ("keyboard_interrupt", KeyboardInterrupt, "aborted_and_deleted"),
        ("create_interrupt", KeyboardInterrupt, "aborted_and_deleted"),
        ("bad_hash", ValueError, "failed_and_deleted"),
        ("all_failed", ValueError, "failed_and_deleted"),
        ("network_fail", RuntimeError, "failed_and_deleted"),
        ("subnet_fail", RuntimeError, "failed_and_deleted"),
    ],
)
def test_execute_run_failure_modes_always_cleanup_and_record_ledger(
    tmp_path, mode, exc_type, expected_status
):
    bundle_zip, info = _make_test_bundle(tmp_path)
    results_zip = tmp_path / "results.zip"
    ledger = tmp_path / "cloud-retention-ledger.json"
    exec_fn, calls = _make_mock_executor(
        results_zip,
        info["prompt_config_hash"],
        ["1/old/tree/0", "2/old/ground_grass/0"],
        mode=mode,
    )
    with pytest.raises(exc_type):
        gcp_runner.execute_run(
            project="demo-project",
            zones=["us-central1-a", "us-central1-b"],
            bundle_zip=bundle_zip,
            results_zip=results_zip,
            ledger_path=ledger,
            source_cidr="1.2.3.4/32",
            executor=exec_fn,
            gcloud_bin="gcloud",
            now=OK_NOW,
            retry_interval_sec=0.0,
            sleep_fn=lambda _: None,
        )
    joined = [" ".join(c) for c in calls]
    assert any("networks delete" in s for s in joined)
    if mode not in ("network_fail", "subnet_fail"):
        assert any("firewall-rules delete" in s for s in joined)
        assert any("instances delete" in s for s in joined)
    entries = json.loads(ledger.read_text(encoding="utf-8"))["entries"]
    assert entries[-1]["status"] == expected_status
    assert entries[-1]["residual_instances_count"] == 0
    assert entries[-1]["residual_networks_count"] == 0


def test_execute_run_delete_failure_marks_cleanup_incomplete_and_raises(tmp_path):
    bundle_zip, info = _make_test_bundle(tmp_path)
    results_zip = tmp_path / "results.zip"
    ledger = tmp_path / "cloud-retention-ledger.json"
    exec_fn, _ = _make_mock_executor(
        results_zip,
        info["prompt_config_hash"],
        ["1/old/tree/0", "2/old/ground_grass/0"],
        mode="delete_fail",
    )
    with pytest.raises(RuntimeError, match="残存ゼロ確認または台帳記録が完了しませんでした"):
        gcp_runner.execute_run(
            project="demo-project",
            zones=["us-central1-a"],
            bundle_zip=bundle_zip,
            results_zip=results_zip,
            ledger_path=ledger,
            source_cidr="1.2.3.4/32",
            executor=exec_fn,
            gcloud_bin="gcloud",
            now=OK_NOW,
        )
    entry = json.loads(ledger.read_text(encoding="utf-8"))["entries"][-1]
    assert entry["status"] == "cleanup_incomplete"
    assert entry["vm_deleted_at"] is None
    assert entry["residual_instances_count"] == 1
    assert entry["cleanup_errors"]


@pytest.mark.parametrize("mode", ["existing_vm", "existing_bad_json"])
def test_execute_run_blocks_duplicate_launch(tmp_path, mode):
    bundle_zip, info = _make_test_bundle(tmp_path)
    exec_fn, calls = _make_mock_executor(
        tmp_path / "r.zip", info["prompt_config_hash"], ["1/old/tree/0"], mode=mode
    )
    with pytest.raises(RuntimeError, match="既存または孤立リソース"):
        gcp_runner.execute_run(
            project="demo-project",
            zones=["us-central1-a"],
            bundle_zip=bundle_zip,
            results_zip=tmp_path / "r.zip",
            ledger_path=tmp_path / "ledger.json",
            source_cidr="1.2.3.4/32",
            executor=exec_fn,
            gcloud_bin="gcloud",
            now=OK_NOW,
        )
    assert not any("instances create" in " ".join(c) for c in calls)


def test_sigterm_is_protected_during_cleanup_and_ledger_works_after_deadline(
    tmp_path, monkeypatch
):
    bundle_zip, info = _make_test_bundle(tmp_path)
    results_zip = tmp_path / "results.zip"
    ledger = tmp_path / "ledger.json"
    exec_fn, _ = _make_mock_executor(
        results_zip,
        info["prompt_config_hash"],
        ["1/old/tree/0", "2/old/ground_grass/0"],
        mode="normal",
    )
    sig_calls = []
    orig_signal = signal.signal

    def spy_signal(sig, handler):
        sig_calls.append((sig, handler))
        return orig_signal(sig, handler)

    monkeypatch.setattr(signal, "signal", spy_signal)
    gcp_runner.execute_run(
        project="demo-project",
        zones=["us-central1-a"],
        bundle_zip=bundle_zip,
        results_zip=results_zip,
        ledger_path=ledger,
        source_cidr="1.2.3.4/32",
        executor=exec_fn,
        gcloud_bin="gcloud",
        now=OK_NOW,
    )
    if hasattr(signal, "SIGTERM"):
        assert any(s == signal.SIGTERM and h == signal.SIG_IGN for s, h in sig_calls)

    # 期限超過後でも削除証跡の台帳記録は成功する（B-8）
    entry = gcp_runner.record_cloud_ledger(
        ledger,
        phase="phase2_v2",
        vm_name="vlm-judge-183-late",
        zone="us-central1-a",
        sent_items=[],
        now=AFTER_DEADLINE,
        vm_deleted_at=AFTER_DEADLINE.isoformat(),
        status="succeeded_and_deleted",
    )
    assert entry["status"] == "succeeded_and_deleted"


def test_execute_run_partial_dir_resume_uploads_existing_jsonl(tmp_path):
    bundle_zip, info = _make_test_bundle(tmp_path)
    results_zip = tmp_path / "results.zip"
    ledger = tmp_path / "ledger.json"
    partial_dir = tmp_path / "partial"
    partial_dir.mkdir()
    (partial_dir / "results-gemma4_31b.jsonl").write_text("{}\n", encoding="utf-8")
    (partial_dir / "run-meta.json").write_text("{}\n", encoding="utf-8")
    exec_fn, calls = _make_mock_executor(
        results_zip,
        info["prompt_config_hash"],
        ["1/old/tree/0", "2/old/ground_grass/0"],
        mode="normal",
    )
    res = gcp_runner.execute_run(
        project="demo-project",
        zones=["us-central1-a"],
        bundle_zip=bundle_zip,
        results_zip=results_zip,
        ledger_path=ledger,
        source_cidr="1.2.3.4/32",
        partial_dir=partial_dir,
        executor=exec_fn,
        gcloud_bin="gcloud",
        now=OK_NOW,
    )
    assert res["status"] == "succeeded_and_deleted"
    joined = [" ".join(c) for c in calls]
    assert any("results-gemma4_31b.jsonl" in s and "/dev/shm/vlm_judge/results/" in s
               for s in joined)


def test_execute_cleanup_and_preflight(tmp_path):
    bundle_zip, _ = _make_test_bundle(tmp_path)
    ledger = tmp_path / "ledger.json"
    cleaned = {"done": False}
    calls = []

    def exec_fn(cmd, timeout=None):
        calls.append(list(cmd))
        joined = " ".join(cmd)
        assert "^" not in joined
        if "instances" in cmd and "list" in cmd:
            data = [] if cleaned["done"] else [
                {"name": "vlm-judge-183-aaa", "zone": "projects/p/zones/us-central1-a"}
            ]
            return _cp(0, json.dumps(data))
        if "disks" in cmd and "list" in cmd:
            data = [] if cleaned["done"] else [
                {"name": "vlm-judge-183-aaa", "zone": "us-central1-a"}
            ]
            return _cp(0, json.dumps(data))
        if "firewall-rules" in cmd and "list" in cmd:
            data = [] if cleaned["done"] else [
                {"name": "vlm-judge-183-fw-aaa"}, {"name": "default-allow-ssh"}
            ]
            return _cp(0, json.dumps(data))
        if "subnets" in cmd and "list" in cmd:
            data = [] if cleaned["done"] else [
                {"name": "vlm-judge-183-sub-aaa-us-central1", "region": "us-central1"}
            ]
            return _cp(0, json.dumps(data))
        if "networks" in cmd and "list" in cmd:
            data = [] if cleaned["done"] else [
                {"name": "vlm-judge-183-net-aaa"}, {"name": "default"}
            ]
            return _cp(0, json.dumps(data))
        if "networks" in cmd and "delete" in cmd and "subnets" not in cmd:
            cleaned["done"] = True
            return _cp(0)
        return _cp(0)

    res = gcp_runner.execute_cleanup(
        project="demo-project", ledger_path=ledger, executor=exec_fn, gcloud_bin="gcloud",
        now=OK_NOW,
    )
    assert res["ok"] is True
    assert len(res["deleted_vms"]) == 1
    assert len(res["deleted_disks"]) == 1
    assert res["deleted_firewalls"] == ["vlm-judge-183-fw-aaa"]
    assert res["deleted_networks"] == ["vlm-judge-183-net-aaa"]
    assert not any("default-allow-ssh" in " ".join(c) for c in calls)

    # preflight は孤立ゼロ・ツールありで ok=True、ツール欠落で ok=False
    pf_ok = gcp_runner.execute_preflight(
        project="demo-project", bundle_zip=bundle_zip, executor=exec_fn, gcloud_bin="gcloud",
        now=OK_NOW, which_fn=lambda name: f"/usr/bin/{name}",
    )
    assert pf_ok["ok"] is True
    pf_ng = gcp_runner.execute_preflight(
        project="demo-project", bundle_zip=bundle_zip, executor=exec_fn, gcloud_bin="gcloud",
        now=OK_NOW, which_fn=lambda name: None if name == "scp" else f"/usr/bin/{name}",
    )
    assert pf_ng["ok"] is False
    assert pf_ng["missing_tools"] == ["scp"]


def test_remote_vlm_worker_sequential_two_models_merges_run_meta_and_gpu_wait(tmp_path):
    bundle_zip, info = _make_test_bundle(tmp_path)
    out_zip = tmp_path / "results.zip"
    res_dir = tmp_path / "res"

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            payload = {
                "observed_content": "樹木",
                "semantic_consistency": "correct",
                "over_detection": "none",
                "under_detection": "none",
                "boundary_accuracy": "accurate",
                "verdict": "correct",
                "confidence": "high",
                "reason_ja": "一致",
            }
            content_str = json.dumps(payload, ensure_ascii=False)
            resp = {
                "choices": [{
                    "message": {"content": content_str},
                    "logprobs": {"content": [{"token": content_str, "logprob": -0.02}]},
                }]
            }
            raw = json.dumps(resp, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format, *args):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        endpoint = f"http://127.0.0.1:{port}/v1/chat/completions"
        # B-4 検証: 2 モデルを別々に順次実行しても run-meta.json がマージされ両方が残る
        remote_vlm_worker.run_bundle(
            bundle_zip,
            work_dir=tmp_path / "work1",
            results_dir=res_dir,
            hf_cache_dir=tmp_path / "cache",
            results_zip=out_zip,
            model_aliases=["gemma4_31b"],
            gpu_info=("NVIDIA A100-SXM4-80GB", 80.0, "bf16"),
            endpoint_override=endpoint,
            max_tokens=768,
            now=OK_NOW,
        )
        meta2 = remote_vlm_worker.run_bundle(
            bundle_zip,
            work_dir=tmp_path / "work2",
            results_dir=res_dir,
            hf_cache_dir=tmp_path / "cache",
            results_zip=out_zip,
            model_aliases=["qwen3_8_27b"],
            gpu_info=("NVIDIA A100-SXM4-80GB", 80.0, "bf16"),
            endpoint_override=endpoint,
            max_tokens=768,
            now=OK_NOW,
        )
    finally:
        srv.shutdown()
        srv.server_close()

    assert [m["alias"] for m in meta2["models"]] == ["gemma4_31b", "qwen3_8_27b"]
    imported = colab_bundle.import_colab_results(
        out_zip,
        expected_keys=["1/old/tree/0", "2/old/ground_grass/0"],
        expected_prompt_config_hash=info["prompt_config_hash"],
    )
    assert set(imported["logs"]) == {"gemma4_31b", "qwen3_8_27b"}

    # GPU プロセス終了待機（懸念4）
    seq = iter([["1234"], []])
    remote_vlm_worker.wait_gpu_idle(timeout=5.0, poll_interval=0.0, query_fn=lambda: next(seq))

    # B-3: venv 内の vllm 絶対パス解決
    fake_bin = tmp_path / "venv" / "bin"
    fake_bin.mkdir(parents=True)
    fake_py = fake_bin / "python"
    fake_vllm = fake_bin / "vllm"
    fake_py.write_text("", encoding="utf-8")
    fake_vllm.write_text("", encoding="utf-8")
    assert remote_vlm_worker._resolve_vllm_executable(fake_py) == str(fake_vllm)


def test_nb1_remote_bootstrap_resolves_python312_and_checks_version():
    cmd = gcp_runner._build_remote_bootstrap_and_run_cmd(
        "gemma4_31b", remote_python="/custom/bin/python3.12"
    )
    assert "/custom/bin/python3.12 /opt/conda/bin/python3 python3.12 python3.13 python3" in cmd
    assert "sys.version_info >= (3, 12)" in cmd
    assert ".deps_ready" in cmd
    assert f"vllm=={remote_vlm_worker.VLLM_VERSION}" in cmd


def test_nb2_detects_unlabeled_orphan_disk_and_subnet(tmp_path):
    # ラベルなし孤立ブートディスク・孤立サブネットが確実に検出されることを検証
    def exec_fn(cmd, timeout=None):
        joined = " ".join(cmd)
        if "disks" in cmd and "list" in cmd:
            if "--filter=labels.purpose=" in joined:
                return _cp(0, "[]")
            return _cp(0, json.dumps([
                {"name": "vlm-judge-183-orphan", "zone": "us-central1-a"},
                {"name": "unrelated-disk", "zone": "us-central1-a"},
            ]))
        if "subnets" in cmd and "list" in cmd:
            return _cp(0, json.dumps([
                {"name": "vlm-judge-183-sub-orphan-us-central1", "region": "us-central1"},
                {"name": "default", "region": "us-central1"},
            ]))
        return _cp(0, "[]")

    rem = gcp_runner._check_existing_managed_resources("demo-project", "gcloud", exec_fn)
    assert rem["disks"] == 1
    assert rem["subnets"] == 1
    assert rem["instances"] == 0

    bundle_zip, _ = _make_test_bundle(tmp_path)
    with pytest.raises(RuntimeError, match="既存または孤立リソース"):
        gcp_runner.execute_run(
            project="demo-project",
            zones=["us-central1-a"],
            bundle_zip=bundle_zip,
            results_zip=tmp_path / "out.zip",
            ledger_path=tmp_path / "ledger.json",
            source_cidr="1.2.3.4/32",
            executor=exec_fn,
            gcloud_bin="gcloud",
            now=OK_NOW,
        )


def test_i1_i2_gcp_stderr_with_url_uuid_and_username_still_records_ledger(tmp_path):
    bundle_zip, info = _make_test_bundle(tmp_path)
    results_zip = tmp_path / "results.zip"
    ledger = tmp_path / "ledger.json"
    base_exec, _ = _make_mock_executor(
        results_zip, info["prompt_config_hash"], ["1/old/tree/0", "2/old/ground_grass/0"]
    )
    noisy_stderr = (
        "ERROR: https://www.googleapis.com/compute/v1/projects/demo-project/zones/us-central1-a "
        "request 41238c8c-2cf6-47ac-8b46-21dac46f2ec3 failed on C:\\Users\\someone\\file.txt "
        "HOST\\someone"
    )

    def noisy_exec(cmd, timeout=None):
        if "instances" in cmd and "create" in cmd:
            return _cp(1, "", noisy_stderr)
        return base_exec(cmd, timeout=timeout)

    with pytest.raises(RuntimeError, match="VM 作成に失敗"):
        gcp_runner.execute_run(
            project="demo-project",
            zones=["us-central1-a"],
            bundle_zip=bundle_zip,
            results_zip=results_zip,
            ledger_path=ledger,
            source_cidr="1.2.3.4/32",
            executor=noisy_exec,
            gcloud_bin="gcloud",
            now=OK_NOW,
        )
    entries = json.loads(ledger.read_text(encoding="utf-8"))["entries"]
    assert len(entries) == 1
    assert entries[0]["status"] == "failed_and_deleted"
    assert "googleapis.com" not in (entries[0]["error"] or "")
    assert "41238c8c-2cf6-47ac-8b46-21dac46f2ec3" not in (entries[0]["error"] or "")

    # I-2: 非 UTF-8（CP932）バイト列を出力するコマンドでも _default_executor が落ちない
    cp932_res = gcp_runner._default_executor([
        sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'\\x8f\\x88\\x97\\x9d\\n')"
    ])
    assert cp932_res.returncode == 0
    assert cp932_res.stdout is not None


def test_i3_stockout_zone_switch_and_strict_deletion_order(tmp_path):
    bundle_zip, info = _make_test_bundle(tmp_path)
    results_zip = tmp_path / "results.zip"
    ledger = tmp_path / "ledger.json"
    exec_fn, calls = _make_mock_executor(
        results_zip,
        info["prompt_config_hash"],
        ["1/old/tree/0", "2/old/ground_grass/0"],
        mode="stockout_then_ok",
    )
    res = gcp_runner.execute_run(
        project="demo-project",
        zones=["us-central1-a", "us-east4-c"],
        bundle_zip=bundle_zip,
        results_zip=results_zip,
        ledger_path=ledger,
        source_cidr="1.2.3.4/32",
        executor=exec_fn,
        gcloud_bin="gcloud",
        now=OK_NOW,
        retry_interval_sec=0.0,
        sleep_fn=lambda _: None,
    )
    assert res["zone"] == "us-east4-c"
    assert res["status"] == "succeeded_and_deleted"
    joined = [" ".join(c) for c in calls]
    # 1ゾーン目在庫切れ後に切替前削除が走っていること
    idx_create_1 = next(i for i, s in enumerate(joined) if "instances create" in s)
    idx_del_pre = next(
        i for i, s in enumerate(joined)
        if i > idx_create_1 and "instances delete" in s and "us-central1-a" in s
    )
    idx_create_2 = next(
        i for i, s in enumerate(joined)
        if i > idx_del_pre and "instances create" in s and "us-east4-c" in s
    )
    assert idx_create_1 < idx_del_pre < idx_create_2
    # finally での依存順削除: VM -> FW -> サブネット -> VPC
    idx_final_vm = max(i for i, s in enumerate(joined) if "instances delete" in s)
    idx_final_fw = next(i for i, s in enumerate(joined) if "firewall-rules delete" in s)
    idx_final_sub = max(i for i, s in enumerate(joined) if "subnets delete" in s)
    idx_final_net = next(
        i for i, s in enumerate(joined) if "networks delete" in s and "subnets" not in s
    )
    assert idx_final_vm < idx_final_fw < idx_final_sub < idx_final_net


def test_i3_second_region_subnet_failure_cleans_up_first_subnet_and_vpc(tmp_path):
    bundle_zip, info = _make_test_bundle(tmp_path)
    base_exec, _ = _make_mock_executor(
        tmp_path / "r.zip", info["prompt_config_hash"], ["1/old/tree/0"]
    )
    calls = []
    sub_count = {"n": 0}

    def exec_fn(cmd, timeout=None):
        calls.append(list(cmd))
        if "subnets" in cmd and "create" in cmd:
            sub_count["n"] += 1
            if sub_count["n"] == 2:
                return _cp(1, "", "QUOTA_EXCEEDED: SUBNETWORKS")
            return _cp(0)
        return base_exec(cmd, timeout=timeout)

    with pytest.raises(RuntimeError, match="専用サブネット作成に失敗"):
        gcp_runner.execute_run(
            project="demo-project",
            zones=["us-central1-a", "us-east4-c"],
            bundle_zip=bundle_zip,
            results_zip=tmp_path / "r.zip",
            ledger_path=tmp_path / "ledger.json",
            source_cidr="1.2.3.4/32",
            executor=exec_fn,
            gcloud_bin="gcloud",
            now=OK_NOW,
        )
    joined = [" ".join(c) for c in calls]
    idx_sub_del = next(
        i for i, s in enumerate(joined) if "subnets delete" in s and "us-central1" in s
    )
    idx_net_del = next(
        i for i, s in enumerate(joined) if "networks delete" in s and "subnets" not in s
    )
    assert idx_sub_del < idx_net_del


def test_i3_worker_resume_skips_completed_and_fixes_missing_newline(tmp_path):
    bundle_zip, info = _make_test_bundle(tmp_path)
    res_dir = tmp_path / "res"
    res_dir.mkdir()
    out_zip = tmp_path / "results.zip"
    # 1 件目のみ完了済み・末尾改行なしの JSONL を配置
    first_row = {
        "key": "1/old/tree/0",
        "phase": "phase2_v2",
        "model_alias": "gemma4_31b",
        "prompt_config_hash": info["prompt_config_hash"],
        "image_number": 1,
        "stratum": "soil_grass",
        "stage": "old",
        "label": "tree",
        "area_ratio": 0.2,
        "connected_components": 1,
        "ok": True,
        "error": None,
        "verdict_prob": 0.99,
        "response": {
            "observed_content": "樹木",
            "semantic_consistency": "correct",
            "over_detection": "none",
            "under_detection": "none",
            "boundary_accuracy": "accurate",
            "verdict": "correct",
            "confidence": "high",
            "reason_ja": "一致",
        },
        "elapsed_sec": 0.1,
    }
    (res_dir / "results-gemma4_31b.jsonl").write_text(
        json.dumps(first_row, ensure_ascii=False), encoding="utf-8"
    )
    post_count = {"n": 0}

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            post_count["n"] += 1
            _ = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            content_str = json.dumps(first_row["response"], ensure_ascii=False)
            raw = json.dumps({
                "choices": [{
                    "message": {"content": content_str},
                    "logprobs": {"content": [{"token": content_str, "logprob": -0.01}]},
                }]
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, format, *args):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        remote_vlm_worker.run_bundle(
            bundle_zip,
            work_dir=tmp_path / "work",
            results_dir=res_dir,
            hf_cache_dir=tmp_path / "cache",
            results_zip=out_zip,
            model_aliases=["gemma4_31b"],
            gpu_info=("NVIDIA A100-SXM4-80GB", 80.0, "bf16"),
            endpoint_override=f"http://127.0.0.1:{srv.server_address[1]}/v1/chat/completions",
            now=OK_NOW,
        )
    finally:
        srv.shutdown()
        srv.server_close()

    # 2 件中 1 件はスキップされ、残り 1 件のみ推論されたこと
    assert post_count["n"] == 1
    imported = colab_bundle.import_colab_results(
        out_zip,
        expected_keys=["1/old/tree/0", "2/old/ground_grass/0"],
        expected_prompt_config_hash=info["prompt_config_hash"],
    )
    assert set(imported["logs"]["gemma4_31b"]) == {"1/old/tree/0", "2/old/ground_grass/0"}


def test_slice_bundle_creates_clean_subset_zip(tmp_path):
    bundle_zip, info = _make_test_bundle(tmp_path)
    smoke_zip = tmp_path / "smoke1_bundle.zip"
    sliced = colab_bundle.slice_bundle_zip(
        bundle_zip, smoke_zip, limit=1, phase="phase2_v2_smoke3", now=OK_NOW
    )
    assert sliced["item_count"] == 1
    assert sliced["phase"] == "phase2_v2_smoke3"
    assert sliced["prompt_config_hash"] == info["prompt_config_hash"]
    inspected = gcp_runner.inspect_bundle_zip(smoke_zip, now=OK_NOW)
    assert inspected["item_count"] == 1
    assert inspected["expected_keys"] == ["1/old/tree/0"]


def test_image_family_is_ubuntu_2404_and_venv_fallback_included():
    assert gcp_runner.DEFAULT_IMAGE_FAMILY == "pytorch-2-9-cu129-ubuntu-2404-nvidia-580"
    vm_cmd = gcp_runner.build_vm_create_command(
        project="demo-project",
        zone="us-central1-a",
        vm_name="vlm-vm",
        network="net-1",
        subnet="sub-1",
        machine_type="a3-highgpu-1g",
        ssh_pubkey_file="key.pub",
        provisioning_model="spot",
        max_hours=1.0,
    )
    assert "--image-family=pytorch-2-9-cu129-ubuntu-2404-nvidia-580" in vm_cmd
    setup_cmd = gcp_runner._build_remote_venv_setup_cmd()
    assert "python3.12-venv" in setup_cmd
    assert "python3.12-dev" in setup_cmd
    assert "build-essential" in setup_cmd
    assert "/usr/include/python3.12/Python.h" in setup_cmd
    assert "sys.version_info >= (3, 12)" in setup_cmd


def test_zone_machine_type_not_found_and_region_quota_skip(tmp_path):
    bundle_zip, info = _make_test_bundle(tmp_path)
    results_zip = tmp_path / "results.zip"
    ledger = tmp_path / "ledger.json"
    base_exec, _ = _make_mock_executor(
        results_zip, info["prompt_config_hash"], ["1/old/tree/0", "2/old/ground_grass/0"]
    )
    created_attempts = []

    def exec_fn(cmd, timeout=None):
        if "instances" in cmd and "create" in cmd:
            z = next(c.split("=", 1)[1] for c in cmd if c.startswith("--zone="))
            created_attempts.append(z)
            if z == "us-central1-a":
                return _cp(1, "", "Machine type 'a3-highgpu-1g' does not exist in zone")
            if z == "us-central1-b":
                return _cp(1, "", "The resource machine type 'a3-highgpu-1g' was not found")
            if z == "us-east4-a":
                return _cp(1, "", "QUOTA_EXCEEDED: Quota 'PREEMPTIBLE_NVIDIA_H100_GPUS' exceeded")
            return _cp(0)
        return base_exec(cmd, timeout=timeout)

    res = gcp_runner.execute_run(
        project="demo-project",
        zones=["us-central1-a", "us-central1-b", "us-east4-a", "us-east4-b", "europe-west4-b"],
        bundle_zip=bundle_zip,
        results_zip=results_zip,
        ledger_path=ledger,
        source_cidr="1.2.3.4/32",
        machine_type="a3-highgpu-1g",
        provisioning_model="spot",
        max_hours=1.0,
        max_cost_usd=10.0,
        executor=exec_fn,
        gcloud_bin="gcloud",
        now=OK_NOW,
    )
    assert res["zone"] == "europe-west4-b"
    assert res["status"] == "succeeded_and_deleted"
    # us-east4-a で QUOTA_EXCEEDED が出たため us-east4-b は試行せずスキップされる
    assert created_attempts == ["us-central1-a", "us-central1-b", "us-east4-a", "europe-west4-b"]


def test_all_zones_failed_reports_per_zone_reasons(tmp_path):
    bundle_zip, info = _make_test_bundle(tmp_path)
    base_exec, _ = _make_mock_executor(
        tmp_path / "r.zip", info["prompt_config_hash"], ["1/old/tree/0"]
    )
    ledger = tmp_path / "ledger.json"

    def exec_fn(cmd, timeout=None):
        if "instances" in cmd and "create" in cmd:
            z = next(c.split("=", 1)[1] for c in cmd if c.startswith("--zone="))
            if z == "us-central1-a":
                return _cp(1, "", "Machine type does not exist in zone")
            if z == "us-central1-b":
                return _cp(1, "", "QUOTA_EXCEEDED")
            return _cp(1, "", "ZONE_RESOURCE_POOL_EXHAUSTED")
        return base_exec(cmd, timeout=timeout)

    with pytest.raises(RuntimeError) as exc_info:
        gcp_runner.execute_run(
            project="demo-project",
            zones=["us-central1-a", "us-central1-b", "us-central1-c", "us-east4-a"],
            bundle_zip=bundle_zip,
            results_zip=tmp_path / "r.zip",
            ledger_path=ledger,
            source_cidr="1.2.3.4/32",
            machine_type="a3-highgpu-1g",
            provisioning_model="spot",
            max_hours=1.0,
            max_cost_usd=10.0,
            executor=exec_fn,
            gcloud_bin="gcloud",
            now=OK_NOW,
        )
    msg = str(exc_info.value)
    assert "us-central1-a: machine_type_not_in_zone" in msg
    assert "us-central1-b: quota_exceeded" in msg
    assert "us-central1-c: skipped(region_quota_exceeded)" in msg
    assert "us-east4-a: stockout" in msg
    entry = json.loads(ledger.read_text(encoding="utf-8"))["entries"][-1]
    assert entry["status"] == "failed_stockout_all_zones"
    assert "us-central1-c: skipped(region_quota_exceeded)" in (entry["error"] or "")


def test_wait_health_includes_server_log_tail_on_early_exit(tmp_path):
    srv_log = tmp_path / "server-gemma4_31b.log"
    lines = [f"line-{i}" for i in range(250)]
    lines.append("CUDA error: driver version is insufficient")
    srv_log.write_text("\n".join(lines) + "\n", encoding="utf-8")

    class _ExitedProc:
        returncode = 1

        def poll(self):
            return 1

    with pytest.raises(RuntimeError) as exc_info:
        remote_vlm_worker._wait_health(8000, _ExitedProc(), timeout=5, log_path=srv_log)
    msg = str(exc_info.value)
    assert "exit=1" in msg
    assert "CUDA error: driver version is insufficient" in msg
    assert "line-249" in msg
    assert "line-0" not in msg
