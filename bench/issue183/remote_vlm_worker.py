"""Colab / GCP GPU VM で共有する単一ファイル VLM 推論ワーカー。

標準ライブラリと推論環境の jsonschema のみで自立動作する。
推論サーバーは 127.0.0.1 限定で起動し、1モデルごとに重みキャッシュを削除する。
"""

import argparse
import base64
import importlib.metadata
import json
import math
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
import zipfile
from datetime import UTC, datetime

from jsonschema import Draft202012Validator

CLOUD_SEND_DEADLINE = "2026-12-28T00:00:00+09:00"
VLLM_VERSION = "0.35.0"
DEFAULT_PORT = 8000
DEFAULT_MAX_TOKENS = 768
DEFAULT_HF_CACHE_DIR = "/var/tmp/vlm_hf_cache"
MIN_VRAM_GIB = 40.0
BF16_VRAM_GIB = 70.0

MODEL_PROFILES = {
    "bf16": [
        {
            "alias": "gemma4_31b",
            "repo": "google/gemma-4-31B-it",
            "revision": "842da3794eaa0b77d5f08bae87a17459d91ff475",
            "license": "apache-2.0",
            "gated": False,
            "architecture": "Gemma4ForConditionalGeneration",
            "safetensors_gib": 58.25,
            "server_mode": "vllm",
            "quantization": None,
            "dtype": "bfloat16",
            "extra_vllm_args": [
                "--max-model-len", "4096",
                "--max-num-seqs", "2",
                "--gpu-memory-utilization", "0.92",
                "--limit-mm-per-prompt", '{"image":1,"video":0,"audio":0}',
            ],
        },
        {
            "alias": "qwen3_8_27b",
            "repo": "Qwen/Qwen3.8-27B",
            "revision": "37561816e66b5b9153b1b64c10968c18c1e6f4a0",
            "license": "apache-2.0",
            "gated": False,
            "architecture": "Qwen3_5ForConditionalGeneration",
            "safetensors_gib": 51.75,
            "server_mode": "vllm",
            "quantization": None,
            "dtype": "bfloat16",
            "extra_vllm_args": [
                "--max-model-len", "4096",
                "--max-num-seqs", "2",
                "--gpu-memory-utilization", "0.92",
                "--limit-mm-per-prompt", '{"image":1,"video":0}',
            ],
        },
    ],
    "fp8": [
        {
            "alias": "gemma4_31b",
            "repo": "google/gemma-4-31B-it",
            "revision": "842da3794eaa0b77d5f08bae87a17459d91ff475",
            "license": "apache-2.0",
            "gated": False,
            "architecture": "Gemma4ForConditionalGeneration",
            "safetensors_gib": 58.25,
            "server_mode": "vllm",
            "quantization": "fp8",
            "dtype": "bfloat16",
            "extra_vllm_args": [
                "--kv-cache-dtype", "fp8",
                "--max-model-len", "4096",
                "--max-num-seqs", "2",
                "--gpu-memory-utilization", "0.92",
                "--limit-mm-per-prompt", '{"image":1,"video":0,"audio":0}',
            ],
        },
        {
            "alias": "qwen3_8_27b",
            "repo": "Qwen/Qwen3.8-27B-FP8",
            "revision": "c3a462cc3d38cf351f3b26cbd763469eeb74ef81",
            "license": "apache-2.0",
            "gated": False,
            "architecture": "Qwen3_5ForConditionalGeneration",
            "safetensors_gib": 28.75,
            "server_mode": "vllm",
            "quantization": None,
            "dtype": "auto",
            "extra_vllm_args": [
                "--kv-cache-dtype", "fp8",
                "--max-model-len", "4096",
                "--max-num-seqs", "2",
                "--gpu-memory-utilization", "0.92",
                "--limit-mm-per-prompt", '{"image":1,"video":0}',
            ],
        },
    ],
}

_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def assert_within_deadline(*, now=None, deadline=CLOUD_SEND_DEADLINE):
    """2026-12-28 JST 以降の実行を拒否する。"""
    current = now if now is not None else datetime.now(UTC)
    if current.tzinfo is None:
        raise ValueError("現在時刻にはタイムゾーンが必要です")
    limit = datetime.fromisoformat(deadline) if isinstance(deadline, str) else deadline
    if current >= limit:
        raise PermissionError("外部実行期限（2026-12-28 JST）を超過しているため停止します")


def select_precision_mode(vram_gib):
    """GPU VRAM (GiB) から精度モードを決定する。40 GiB 未満は拒否する。"""
    if vram_gib < MIN_VRAM_GIB:
        raise RuntimeError(
            f"GPU VRAM が {MIN_VRAM_GIB:.0f} GiB 未満（{vram_gib:.1f} GiB）のため停止します"
        )
    return "bf16" if vram_gib >= BF16_VRAM_GIB else "fp8"


def detect_gpu_and_precision():
    """nvidia-smi から GPU 名・総 VRAM・精度モードを取得する。"""
    out = subprocess.check_output(
        ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
        text=True,
    ).strip().splitlines()[0]
    gpu_name, vram_mib_str = [x.strip() for x in out.split(",", 1)]
    vram_gib = round(float(vram_mib_str) / 1024.0, 2)
    return gpu_name, vram_gib, select_precision_mode(vram_gib)


def _installed_vllm_version():
    try:
        return importlib.metadata.version("vllm")
    except importlib.metadata.PackageNotFoundError:
        return None


def _resolve_vllm_executable(python_exe=None):
    exe = pathlib.Path(python_exe or sys.executable)
    for name in ("vllm", "vllm.exe"):
        cand = exe.parent / name
        if cand.exists():
            return str(cand)
    return "vllm"


def _find_verdict_span(text, verdict):
    dec = json.JSONDecoder()
    n, pos = len(text), 0
    while pos < n and text[pos].isspace():
        pos += 1
    if pos >= n or text[pos] != "{":
        return None
    pos += 1
    while pos < n:
        while pos < n and text[pos].isspace():
            pos += 1
        if pos >= n or text[pos] == "}":
            return None
        try:
            key, pos = dec.raw_decode(text, pos)
        except json.JSONDecodeError:
            return None
        while pos < n and text[pos].isspace():
            pos += 1
        if pos >= n or text[pos] != ":":
            return None
        pos += 1
        while pos < n and text[pos].isspace():
            pos += 1
        vs = pos
        try:
            val, ve = dec.raw_decode(text, vs)
        except json.JSONDecodeError:
            return None
        if key == "verdict":
            if val == verdict and text[vs] == '"' and text[ve - 1] == '"':
                return (vs + 1, ve - 1)
            return None
        pos = ve
        while pos < n and text[pos].isspace():
            pos += 1
        if pos < n and text[pos] == ",":
            pos += 1
            continue
        return None
    return None


def extract_verdict_prob(choice, verdict):
    """OpenAI 互換応答の logprobs から verdict 値の生成確率を算出する。"""
    lp = choice.get("logprobs")
    content = lp.get("content") if isinstance(lp, dict) else None
    if not isinstance(content, list):
        return None
    parts, spans, cur = [], [], 0
    for item in content:
        if not isinstance(item, dict) or not isinstance(item.get("token"), str):
            return None
        token = item["token"]
        parts.append(token)
        spans.append((cur, cur + len(token), item.get("logprob")))
        cur += len(token)
    span = _find_verdict_span("".join(parts), verdict)
    if span is None:
        return None
    matched = [v for s, e, v in spans if e > span[0] and s < span[1]]
    if not matched or any(
        not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v) or v > 0
        for v in matched
    ):
        return None
    return math.exp(sum(float(v) for v in matched))


def build_server_command(cfg, *, port=DEFAULT_PORT, vllm_bin=None):
    """127.0.0.1 限定で vLLM 推論サーバーを起動するコマンド列を返す。"""
    if cfg.get("server_mode", "vllm") != "vllm":
        raise ValueError(f"未対応の server_mode です: {cfg.get('server_mode')}")
    exe = vllm_bin or _resolve_vllm_executable()
    cmd = [
        exe, "serve", cfg["repo"],
        "--revision", cfg["revision"],
        "--host", "127.0.0.1",
        "--port", str(int(port)),
        "--served-model-name", cfg["repo"],
        "--dtype", cfg.get("dtype", "bfloat16"),
        *cfg.get("extra_vllm_args", []),
    ]
    if cfg.get("quantization"):
        cmd.extend(["--quantization", cfg["quantization"]])
    return cmd


def call_one(endpoint, *, model_name, prompt, png_bytes, schema, validator,
             max_tokens=DEFAULT_MAX_TOKENS, timeout=180):
    """127.0.0.1 推論サーバーへ 1 件送信し、JSON Schema 検証と verdict_prob 抽出を行う。"""
    uri = "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii")
    body = {
        "model": model_name,
        "temperature": 0.0,
        "max_tokens": int(max_tokens),
        "logprobs": True,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": uri}},
            ],
        }],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "vlm_region_judge", "strict": True, "schema": schema},
        },
    }
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with _LOCAL_OPENER.open(req, timeout=timeout) as resp:
            envelope = json.loads(resp.read().decode("utf-8"))
        choice = envelope["choices"][0]
        raw = choice["message"]["content"]
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
        except json.JSONDecodeError as exc:
            return {
                "ok": False,
                "error": f"json_parse_error:{exc}",
                "response": None,
                "verdict_prob": None,
            }
        errs = [e.message for e in validator.iter_errors(parsed)]
        if errs:
            return {
                "ok": False,
                "error": f"schema_error:{errs[0]}",
                "response": None,
                "verdict_prob": None,
            }
        return {
            "ok": True,
            "error": None,
            "response": parsed,
            "verdict_prob": extract_verdict_prob(choice, parsed["verdict"]),
        }
    except Exception as exc:
        return {"ok": False, "error": f"call_error:{exc}", "response": None, "verdict_prob": None}


def _read_log_tail(log_path, *, max_lines=200):
    if log_path is None:
        return ""
    p = pathlib.Path(log_path)
    if not p.is_file():
        return ""
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    if not lines:
        return ""
    return "\n".join(lines[-int(max_lines):])


def _wait_health(port, proc, timeout=900, log_path=None, tail_lines=200):
    url = f"http://127.0.0.1:{int(port)}/health"
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if proc.poll() is not None:
            tail = _read_log_tail(log_path, max_lines=tail_lines)
            detail = f"\n--- server log tail ({tail_lines} lines) ---\n{tail}" if tail else ""
            raise RuntimeError(
                f"推論サーバーが起動前に終了しました (exit={proc.returncode}){detail}"
            )
        try:
            with _LOCAL_OPENER.open(url, timeout=2) as resp:
                if resp.status == 200:
                    return
        except Exception:
            pass
        time.sleep(2.0)
    tail = _read_log_tail(log_path, max_lines=tail_lines)
    detail = f"\n--- server log tail ({tail_lines} lines) ---\n{tail}" if tail else ""
    raise TimeoutError(f"推論サーバーが時間内に起動しませんでした{detail}")


def _stop_process_group(proc):
    if proc.poll() is not None:
        return
    try:
        if hasattr(os, "killpg"):
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        else:
            proc.terminate()
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        try:
            if hasattr(os, "killpg"):
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            else:
                proc.kill()
        except ProcessLookupError:
            pass
        proc.wait(timeout=10)


def wait_gpu_idle(*, timeout=60.0, poll_interval=2.0, query_fn=None):
    """GPU 上の compute プロセスがすべて終了するまで待機する。"""
    def _default_query():
        out = subprocess.check_output(
            ["nvidia-smi", "--query-compute-apps=pid", "--format=csv,noheader"],
            text=True,
        )
        return [ln.strip() for ln in out.splitlines() if ln.strip()]

    fn = query_fn or _default_query
    end = time.monotonic() + timeout
    while True:
        try:
            pids = fn()
        except FileNotFoundError:
            return
        if not pids:
            return
        if time.monotonic() >= end:
            raise TimeoutError(f"GPU プロセスが時間内に終了しませんでした: {pids}")
        time.sleep(poll_interval)


def safe_extract_zip(bundle_zip, work_dir):
    """Zip Slip を拒否しながら束 zip を展開する。"""
    root = pathlib.Path(work_dir).resolve()
    with zipfile.ZipFile(bundle_zip, "r") as zf:
        for info in zf.infolist():
            name = info.filename
            if name.startswith("/") or name.startswith("\\") or ".." in pathlib.PurePosixPath(
                name.replace("\\", "/")
            ).parts:
                raise ValueError(f"不正な zip エントリパスを拒否しました: {name}")
            target = (root / name).resolve()
            try:
                target.relative_to(root)
            except ValueError as exc:
                raise ValueError(f"展開先ディレクトリ外へのパスを拒否しました: {name}") from exc
        zf.extractall(root)


def _load_existing_jsonl(path, expected_hash):
    rows = {}
    if not path.exists():
        return rows
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        if row.get("prompt_config_hash") == expected_hash:
            rows[row["key"]] = row
    return rows


def _ensure_trailing_newline(path):
    if not path.exists() or path.stat().st_size == 0:
        return
    with path.open("rb+") as fp:
        fp.seek(-1, os.SEEK_END)
        if fp.read(1) != b"\n":
            fp.write(b"\n")


def _load_existing_meta(meta_path, *, phase, prompt_config_hash):
    if not meta_path.exists():
        return None
    try:
        prev = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if prev.get("phase") != phase or prev.get("prompt_config_hash") != prompt_config_hash:
        return None
    if not isinstance(prev.get("models"), list):
        return None
    return prev


def _merge_model_meta(existing_models, new_entry):
    merged = [m for m in existing_models if m.get("alias") != new_entry["alias"]]
    merged.append(new_entry)
    return merged


def package_results_zip(results_dir, output_zip, model_aliases):
    """run-meta.json と results-<alias>.jsonl のみを結果 zip にまとめる。"""
    res_dir = pathlib.Path(results_dir)
    out_path = pathlib.Path(output_zip)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    ordered = list(dict.fromkeys(model_aliases))
    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(res_dir / "run-meta.json", arcname="run-meta.json")
        for alias in ordered:
            p = res_dir / f"results-{alias}.jsonl"
            if p.exists():
                zf.write(p, arcname=p.name)
    return out_path


def run_bundle(bundle_zip, *, work_dir, results_dir, hf_cache_dir=DEFAULT_HF_CACHE_DIR,
               results_zip=None, models=None, model_aliases=None, gpu_info=None,
               endpoint_override=None, port=DEFAULT_PORT, max_tokens=DEFAULT_MAX_TOKENS,
               cleanup_inputs=False, now=None, deadline=CLOUD_SEND_DEADLINE):
    """匿名化束 zip を展開し、指定モデル群を順次推論して results.zip を生成する。"""
    assert_within_deadline(now=now, deadline=deadline)

    work = pathlib.Path(work_dir)
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True, exist_ok=True)
    res_dir = pathlib.Path(results_dir)
    res_dir.mkdir(parents=True, exist_ok=True)

    safe_extract_zip(bundle_zip, work)
    manifest = json.loads((work / "manifest.json").read_text(encoding="utf-8"))

    if gpu_info is not None:
        gpu_name, gpu_vram_gib, precision_mode = gpu_info
    else:
        gpu_name, gpu_vram_gib, precision_mode = detect_gpu_and_precision()

    active_models = list(models) if models is not None else list(MODEL_PROFILES[precision_mode])
    if model_aliases:
        allowed = set(model_aliases)
        active_models = [m for m in active_models if m["alias"] in allowed]
    if not active_models:
        raise ValueError("実行対象モデルが空です")

    schema = manifest["response_schema"]
    validator = Draft202012Validator(schema)
    cfg_hash = manifest["prompt_config_hash"]
    meta_path = res_dir / "run-meta.json"
    prev_meta = _load_existing_meta(
        meta_path, phase=manifest["phase"], prompt_config_hash=cfg_hash
    )
    prev_models = list(prev_meta["models"]) if prev_meta else []
    meta = {
        "phase": manifest["phase"],
        "prompt_version": manifest["prompt_version"],
        "prompt_config_hash": cfg_hash,
        "gpu_name": gpu_name,
        "gpu_vram_gib": gpu_vram_gib,
        "precision_mode": precision_mode,
        "max_tokens": int(max_tokens),
        "vllm_version": _installed_vllm_version(),
        "models": prev_models,
    }

    try:
        for cfg in active_models:
            assert_within_deadline(now=now, deadline=deadline)
            alias = cfg["alias"]
            cache = pathlib.Path(hf_cache_dir)
            out_jsonl = res_dir / f"results-{alias}.jsonl"
            existing = _load_existing_jsonl(out_jsonl, cfg_hash)
            remaining_items = [it for it in manifest["items"] if it["key"] not in existing]

            proc = None
            t_start = time.monotonic()
            t_ready = t_start
            try:
                if not remaining_items:
                    ok_cnt = sum(1 for r in existing.values() if r.get("ok"))
                else:
                    if endpoint_override:
                        endpoint = endpoint_override
                    else:
                        if cache.exists():
                            shutil.rmtree(cache)
                        cache.mkdir(parents=True, exist_ok=True)
                        env = os.environ.copy()
                        env["HF_HOME"] = str(cache)
                        venv_bin = str(pathlib.Path(sys.executable).parent)
                        env["PATH"] = f"{venv_bin}{os.pathsep}{env.get('PATH', '')}"
                        srv_log = res_dir / f"server-{alias}.log"
                        cmd = build_server_command(cfg, port=port)
                        print(
                            f"=== Starting {alias}: {cfg['repo']} @ {cfg['revision']} "
                            f"({cfg['server_mode']}) ===",
                            flush=True,
                        )
                        with srv_log.open("wb") as lf:
                            proc = subprocess.Popen(
                                cmd,
                                stdout=lf,
                                stderr=subprocess.STDOUT,
                                env=env,
                                start_new_session=True,
                            )
                        _wait_health(port, proc, timeout=900, log_path=srv_log)
                        t_ready = time.monotonic()
                        endpoint = f"http://127.0.0.1:{int(port)}/v1/chat/completions"

                    ok_cnt = sum(1 for r in existing.values() if r.get("ok"))
                    if existing:
                        _ensure_trailing_newline(out_jsonl)
                    mode = "a" if existing else "w"
                    with out_jsonl.open(mode, encoding="utf-8") as jf:
                        done_cnt = len(existing)
                        total_cnt = len(manifest["items"])
                        for item in remaining_items:
                            t0 = time.monotonic()
                            png_bytes = (work / item["image_file"]).read_bytes()
                            res = call_one(
                                endpoint,
                                model_name=cfg["repo"],
                                prompt=item["prompt"],
                                png_bytes=png_bytes,
                                schema=schema,
                                validator=validator,
                                max_tokens=max_tokens,
                            )
                            if res["ok"]:
                                ok_cnt += 1
                            done_cnt += 1
                            row = {
                                "key": item["key"],
                                "phase": manifest["phase"],
                                "model_alias": alias,
                                "prompt_config_hash": cfg_hash,
                                "image_number": item["image_number"],
                                "stratum": item["stratum"],
                                "stage": item["stage"],
                                "label": item["label"],
                                "area_ratio": item["area_ratio"],
                                "connected_components": item["connected_components"],
                                "ok": res["ok"],
                                "error": res["error"],
                                "verdict_prob": res["verdict_prob"],
                                "response": res["response"],
                                "elapsed_sec": round(time.monotonic() - t0, 3),
                            }
                            jf.write(json.dumps(row, ensure_ascii=False) + "\n")
                            jf.flush()
                            if done_cnt % 25 == 0 or done_cnt == total_cnt:
                                print(f"[{alias}] {done_cnt}/{total_cnt} ok={ok_cnt}", flush=True)
                t_end = time.monotonic()
                entry = {
                    "alias": alias,
                    "repo": cfg["repo"],
                    "revision": cfg["revision"],
                    "server_mode": cfg["server_mode"],
                    "quantization": cfg.get("quantization"),
                    "dtype": cfg.get("dtype", "bfloat16"),
                    "startup_sec": round(t_ready - t_start, 2),
                    "run_sec": round(t_end - t_ready, 2),
                    "ok_count": ok_cnt,
                    "total_count": len(manifest["items"]),
                }
                meta["models"] = _merge_model_meta(meta["models"], entry)
                meta_path.write_text(
                    json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
                (res_dir / f"done-{alias}.marker").write_text("ok\n", encoding="utf-8")
            finally:
                try:
                    if proc is not None:
                        _stop_process_group(proc)
                        wait_gpu_idle(timeout=60.0)
                finally:
                    if not endpoint_override and cache.exists():
                        shutil.rmtree(cache, ignore_errors=True)

        if results_zip:
            all_aliases = [m["alias"] for m in meta["models"]]
            package_results_zip(res_dir, results_zip, all_aliases)
    finally:
        if cleanup_inputs:
            if work.exists():
                shutil.rmtree(work, ignore_errors=True)
            bp = pathlib.Path(bundle_zip)
            if bp.exists():
                bp.unlink()

    return meta


def main(argv=None):
    parser = argparse.ArgumentParser(description="Issue #183 リモート VLM 推論ワーカー")
    parser.add_argument("--bundle", required=True)
    parser.add_argument("--results-zip", required=True)
    parser.add_argument("--work-dir", default="/dev/shm/vlm_judge/work")
    parser.add_argument("--results-dir", default="/dev/shm/vlm_judge/results")
    parser.add_argument("--hf-cache-dir", default=DEFAULT_HF_CACHE_DIR)
    parser.add_argument("--models", default="")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--max-tokens", type=int, default=DEFAULT_MAX_TOKENS)
    parser.add_argument("--cleanup-inputs", action="store_true")
    args = parser.parse_args(argv)

    aliases = [x.strip() for x in args.models.split(",") if x.strip()] or None
    meta = run_bundle(
        args.bundle,
        work_dir=args.work_dir,
        results_dir=args.results_dir,
        hf_cache_dir=args.hf_cache_dir,
        results_zip=args.results_zip,
        model_aliases=aliases,
        port=args.port,
        max_tokens=args.max_tokens,
        cleanup_inputs=args.cleanup_inputs,
    )
    print(json.dumps(meta, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
