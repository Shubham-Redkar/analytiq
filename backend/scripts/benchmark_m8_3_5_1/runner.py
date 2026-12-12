"""Reproducible M8.3.5.1 production resource profiling and Render feasibility runner."""

from __future__ import annotations

import asyncio
import contextlib
import csv
import json
import os
import secrets
import shutil
import subprocess
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import httpx
from datasets import DEFAULT_SPECS, generate_all_datasets
from monitor import ContainerResourceMonitor, inspect_container

IMAGE_NAME = "analytiq-bench-backend:m8351"
CONTAINER_PREFIX = "analytiq-bench-run"
BENCH_DB_NAME = "analytiq_bench_db"
BENCH_PORT = 8011
BASE_URL = f"http://127.0.0.1:{BENCH_PORT}"
REPO_ROOT = Path(__file__).resolve().parents[3]
RESULTS_DIR = Path(__file__).resolve().parents[1] / "results"
WORK_DIR = Path(tempfile.gettempdir()) / f"analytiq_bench_work_{os.getpid()}"


@dataclass(frozen=True)
class ResourceProfile:
    """Container resource constraint profile."""

    name: str
    description: str
    memory_bytes: int | None
    memory_swap_bytes: int | None
    cpus: float | None


PROFILES: tuple[ResourceProfile, ...] = (
    ResourceProfile(
        name="P0",
        description="Baseline (unrestricted host Docker container)",
        memory_bytes=None,
        memory_swap_bytes=None,
        cpus=None,
    ),
    ResourceProfile(
        name="P1",
        description="Render Free simulation (512,000,000 B RAM, 0 swap, 0.1 vCPU)",
        memory_bytes=512_000_000,
        memory_swap_bytes=512_000_000,
        cpus=0.1,
    ),
    ResourceProfile(
        name="P2",
        description="1 GiB RAM, 0 swap, 1 vCPU",
        memory_bytes=1_073_741_824,
        memory_swap_bytes=1_073_741_824,
        cpus=1.0,
    ),
    ResourceProfile(
        name="P3",
        description="2 GiB RAM, 0 swap, 1 vCPU",
        memory_bytes=2_147_483_648,
        memory_swap_bytes=2_147_483_648,
        cpus=1.0,
    ),
    ResourceProfile(
        name="P4",
        description="4 GiB RAM, 0 swap, 2 vCPU",
        memory_bytes=4_294_967_296,
        memory_swap_bytes=4_294_967_296,
        cpus=2.0,
    ),
)


def _read_postgres_password() -> str:
    env_path = REPO_ROOT / "backend" / ".env"
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            k, v = stripped.split("=", 1)
            if k.strip() == "POSTGRES_PASSWORD":
                return v.strip().strip('"').strip("'")
    return "changeme_local_only"


def _run_cmd(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)  # noqa: S603
    if check and res.returncode != 0:
        raise RuntimeError(
            f"Command {cmd} failed with code {res.returncode}:\n"
            f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        )
    return res


def _get_db_network() -> str:
    res = _run_cmd(
        [
            "docker",
            "inspect",
            "analytiq_db",
            "--format",
            "{{range $k,$v := .NetworkSettings.Networks}}{{$k}}{{end}}",
        ]
    )
    return res.stdout.strip() or "analytiq_default"


def _write_bench_env_file(env_file: Path, pg_password: str) -> None:
    lines = [
        "ENVIRONMENT=benchmark",
        "DEBUG=false",
        "API_HOST=0.0.0.0",
        "API_PORT=8000",
        "POSTGRES_HOST=analytiq_db",
        "POSTGRES_PORT=5432",
        f"POSTGRES_DB={BENCH_DB_NAME}",
        "POSTGRES_USER=analytiq",
        f"POSTGRES_PASSWORD={pg_password}",
        "STORAGE_DIR=/bench_storage",
        "DUCKDB_MEMORY_LIMIT=512MB",
        "MAX_UPLOAD_SIZE_BYTES=26214400",
        "MAX_PARSED_ROWS=250000",
        "MAX_PARSED_COLUMNS=200",
        "COOKIE_SECURE=false",
        "ENABLE_API_DOCS=false",
        "RATE_LIMIT_ENABLED=false",
        'TRUSTED_HOSTS=["localhost","127.0.0.1","testserver"]',
        'CORS_ORIGINS=["http://localhost:3000","http://127.0.0.1:3000"]',
        f"SECRET_KEY={secrets.token_hex(32)}",
        "LLM_PROVIDER=mock",
        "LLM_MODEL=mock-model",
        "LLM_FAILOVER_ENABLED=false",
        "ANALYSIS_USER_QUOTA_ENABLED=true",
        "LLM_GLOBAL_BUDGET_ENABLED=true",
        "GOOGLE_OAUTH_ENABLED=false",
    ]
    env_file.unlink(missing_ok=True)
    env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(env_file, 0o600)


def setup_isolated_database(env_file: Path, network: str) -> None:
    """Create isolated benchmark database and run Alembic migrations."""
    _run_cmd(
        [
            "docker",
            "exec",
            "analytiq_db",
            "psql",
            "-U",
            "analytiq",
            "-d",
            "postgres",
            "-c",
            f"DROP DATABASE IF EXISTS {BENCH_DB_NAME} WITH (FORCE);",
        ]
    )
    _run_cmd(
        [
            "docker",
            "exec",
            "analytiq_db",
            "psql",
            "-U",
            "analytiq",
            "-d",
            "postgres",
            "-c",
            f"CREATE DATABASE {BENCH_DB_NAME} OWNER analytiq;",
        ]
    )
    _run_cmd(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            network,
            "--env-file",
            str(env_file),
            IMAGE_NAME,
            "/app/.venv/bin/alembic",
            "upgrade",
            "head",
        ]
    )


def verify_zero_live_llm_calls() -> int:
    """Confirm 0 live cloud LLM attempts were recorded in benchmark DB."""
    res = _run_cmd(
        [
            "docker",
            "exec",
            "analytiq_db",
            "psql",
            "-U",
            "analytiq",
            "-d",
            BENCH_DB_NAME,
            "-t",
            "-A",
            "-c",
            "SELECT COUNT(*) FROM provider_usage_attempts;",
        ],
        check=False,
    )
    if res.returncode != 0:
        return -1
    try:
        return int(res.stdout.strip())
    except ValueError:
        return -1


def teardown_isolated_database() -> None:
    """Drop temporary benchmark database."""
    _run_cmd(
        [
            "docker",
            "exec",
            "analytiq_db",
            "psql",
            "-U",
            "analytiq",
            "-d",
            "postgres",
            "-c",
            f"DROP DATABASE IF EXISTS {BENCH_DB_NAME} WITH (FORCE);",
        ],
        check=False,
    )


def _stop_and_remove_container(name: str) -> None:
    _run_cmd(["docker", "rm", "-f", name], check=False)


def _start_container(
    profile: ResourceProfile,
    env_file: Path,
    storage_dir: Path,
    network: str,
) -> str:
    name = f"{CONTAINER_PREFIX}-{profile.name.lower()}"
    _stop_and_remove_container(name)
    storage_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(storage_dir, 0o777)  # noqa: S103

    cmd = [
        "docker",
        "run",
        "-d",
        "--name",
        name,
        "--network",
        network,
        "-p",
        f"127.0.0.1:{BENCH_PORT}:8000",
        "--env-file",
        str(env_file),
        "-v",
        f"{storage_dir}:/bench_storage",
    ]
    if profile.memory_bytes is not None:
        cmd.extend(["--memory", str(profile.memory_bytes)])
    if profile.memory_swap_bytes is not None:
        cmd.extend(["--memory-swap", str(profile.memory_swap_bytes)])
    if profile.cpus is not None:
        cmd.extend(["--cpus", str(profile.cpus)])
    cmd.append(IMAGE_NAME)
    _run_cmd(cmd)
    return name


async def _wait_for_ready(client: httpx.AsyncClient, timeout_s: float = 90.0) -> tuple[bool, float]:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout_s:
        try:
            r = await client.get(f"{BASE_URL}/api/v1/ready", timeout=5.0)
            if r.status_code == 200:
                return True, round(time.monotonic() - t0, 4)
        except httpx.HTTPError:
            pass
        await asyncio.sleep(0.2)
    return False, round(time.monotonic() - t0, 4)


async def _register_and_login(
    client: httpx.AsyncClient,
    email: str,
    password: str = "BenchPass123!",  # noqa: S107
) -> dict[str, str]:
    reg_r = await client.post(
        f"{BASE_URL}/api/v1/auth/register",
        json={"email": email, "password": password, "display_name": "Bench User"},
    )
    if reg_r.status_code not in (200, 201, 409):
        raise RuntimeError(f"Register failed ({reg_r.status_code}): {reg_r.text}")
    resp = await client.post(
        f"{BASE_URL}/api/v1/auth/login",
        json={"email": email, "password": password},
    )
    if resp.status_code == 401:
        await asyncio.sleep(0.5)
        resp = await client.post(
            f"{BASE_URL}/api/v1/auth/login",
            json={"email": email, "password": password},
        )
    if resp.status_code >= 400:
        raise RuntimeError(
            f"Login failed ({resp.status_code}) after register ({reg_r.status_code}): {resp.text}"
        )
    return dict(resp.cookies)


async def _run_scenario(
    name: str,
    container_name: str,
    storage_dir: Path,
    coro_fn: Any,
) -> dict[str, Any]:
    mon = ContainerResourceMonitor(container_name=container_name, storage_dir=storage_dir)
    mon.attach()
    mon.start()
    t0 = time.monotonic()
    ok = True
    error_msg: str | None = None
    details: dict[str, Any] = {}
    try:
        details = await coro_fn()
    except Exception as exc:
        ok = False
        error_msg = f"{type(exc).__name__}: {exc}"
    elapsed = round(time.monotonic() - t0, 4)
    summary = await mon.stop()
    if summary.container_oom_killed or summary.oom_kill_events > 0:
        ok = False
        error_msg = error_msg or "Container OOMKilled"
    return {
        "scenario": name,
        "ok": ok,
        "error": error_msg,
        "elapsed_s": elapsed,
        "details": details,
        "resources": asdict(summary),
    }


async def run_profile_suite(
    profile: ResourceProfile,
    manifest: dict[str, dict[str, Any]],
    env_file: Path,
    network: str,
) -> dict[str, Any]:
    """Run scenarios E1-E10 under a single resource profile."""
    storage_dir = WORK_DIR / "storage" / profile.name.lower()
    if storage_dir.exists():
        shutil.rmtree(storage_dir, ignore_errors=True)
    storage_dir.mkdir(parents=True, exist_ok=True)

    container_name = _start_container(profile, env_file, storage_dir, network)
    results: list[dict[str, Any]] = []
    container_crashed = False

    try:
        async with contextlib.AsyncExitStack() as stack:
            client_kwargs: dict[str, Any] = {
                "timeout": httpx.Timeout(120.0, connect=10.0),
                "headers": {"Origin": "http://localhost:3000"},
            }
            client = await stack.enter_async_context(httpx.AsyncClient(**client_kwargs))
            client_conc2 = await stack.enter_async_context(httpx.AsyncClient(**client_kwargs))
            client_conc3 = await stack.enter_async_context(httpx.AsyncClient(**client_kwargs))
            client_e8 = await stack.enter_async_context(httpx.AsyncClient(**client_kwargs))

            # E1: Startup & idle baseline
            e1_mon = ContainerResourceMonitor(
                container_name=container_name, storage_dir=storage_dir
            )
            attached = e1_mon.attach()
            e1_mon.start()
            ready_ok, startup_s = await _wait_for_ready(client, timeout_s=90.0)
            if ready_ok:
                await asyncio.sleep(2.5)
            e1_sum = await e1_mon.stop()
            c_info = inspect_container(container_name)
            results.append(
                {
                    "scenario": "E1_startup_and_idle",
                    "ok": ready_ok and not e1_sum.container_oom_killed,
                    "error": None if ready_ok else "Readiness timeout",
                    "elapsed_s": startup_s,
                    "details": {
                        "cgroup_attached": attached,
                        "startup_to_ready_s": startup_s,
                        "configured_memory_bytes": c_info.get("HostConfig", {}).get("Memory"),
                        "configured_nano_cpus": c_info.get("HostConfig", {}).get("NanoCpus"),
                    },
                    "resources": asdict(e1_sum),
                }
            )

            if not ready_ok:
                _stop_and_remove_container(container_name)
                return {
                    "profile": asdict(profile),
                    "scenarios": results,
                    "aborted": True,
                    "abort_reason": "Container failed readiness in E1",
                }

            # Auth setup (4 isolated clients/users to keep cookie jars & quotas clean)
            tag = f"{profile.name.lower()}_{uuid.uuid4().hex[:6]}"
            await _register_and_login(client, f"bench_{tag}_1@example.com")
            await _register_and_login(client_conc2, f"bench_{tag}_2@example.com")
            await _register_and_login(client_conc3, f"bench_{tag}_3@example.com")
            await _register_and_login(client_e8, f"bench_{tag}_4@example.com")

            # E2: Auth & metadata baseline
            async def _e2() -> dict[str, Any]:
                r1 = await client.get(f"{BASE_URL}/api/v1/auth/me")
                r2 = await client.get(f"{BASE_URL}/api/v1/datasets")
                r3 = await client.get(f"{BASE_URL}/api/v1/analysis/quota")
                r4 = await client.get(f"{BASE_URL}/api/v1/reports")
                for r in (r1, r2, r3, r4):
                    r.raise_for_status()
                return {
                    "status_codes": [r1.status_code, r2.status_code, r3.status_code, r4.status_code]
                }

            results.append(
                await _run_scenario("E2_auth_and_metadata", container_name, storage_dir, _e2)
            )

            uploaded_ids: dict[str, str] = {}

            async def _upload_dataset(ds_key: str, suffix: str = "") -> dict[str, Any]:
                gt = manifest[ds_key]
                fpath = Path(gt["path"])
                with fpath.open("rb") as fh:
                    files = {"file": (fpath.name, fh, "application/octet-stream")}
                    data = {"name": f"{ds_key}{suffix}"}
                    resp = await client.post(
                        f"{BASE_URL}/api/v1/datasets",
                        files=files,
                        data=data,
                    )
                resp.raise_for_status()
                body = resp.json()
                ds_id = body["id"]
                uploaded_ids[ds_key] = ds_id
                prev = await client.get(f"{BASE_URL}/api/v1/datasets/{ds_id}/preview?limit=25")
                prof = await client.get(f"{BASE_URL}/api/v1/datasets/{ds_id}/profile")
                qual = await client.get(f"{BASE_URL}/api/v1/datasets/{ds_id}/quality")
                prev.raise_for_status()
                prof.raise_for_status()
                qual.raise_for_status()
                return {
                    "dataset_id": ds_id,
                    "file_size_bytes": gt["file_size_bytes"],
                    "row_count": body.get("row_count"),
                    "column_count": body.get("column_count"),
                }

            # E3: CSV ingestion across scales
            csv_keys = [
                "small_csv",
                "medium_csv",
                "large_csv",
                "max_rows_csv",
                "wide_csv",
                "near_limit_csv",
            ]
            for ds_key in csv_keys:
                res = await _run_scenario(
                    f"E3_ingest_{ds_key}",
                    container_name,
                    storage_dir,
                    lambda k=ds_key: _upload_dataset(k),
                )
                results.append(res)
                if (
                    res["resources"]["container_oom_killed"]
                    or res["resources"]["container_exit_code"] not in (None, 0)
                    or (not res["ok"] and "ReadTimeout" in (res.get("error") or ""))
                ):
                    container_crashed = True
                    break

            # Restart container cleanly if a heavy ingestion OOM-killed it so we can test XLSX too
            if container_crashed:
                container_name = _start_container(profile, env_file, storage_dir, network)
                ready_ok, _ = await _wait_for_ready(client, timeout_s=90.0)
                container_crashed = not ready_ok

            # E4: XLSX ingestion across scales
            xlsx_keys = ["small_xlsx", "medium_xlsx", "wide_xlsx", "near_limit_xlsx"]
            for ds_key in xlsx_keys:
                if container_crashed:
                    break
                res = await _run_scenario(
                    f"E4_ingest_{ds_key}",
                    container_name,
                    storage_dir,
                    lambda k=ds_key: _upload_dataset(k),
                )
                results.append(res)
                if (
                    res["resources"]["container_oom_killed"]
                    or res["resources"]["container_exit_code"] not in (None, 0)
                    or (not res["ok"] and "ReadTimeout" in (res.get("error") or ""))
                ):
                    container_crashed = True
                    break

            if container_crashed:
                container_name = _start_container(profile, env_file, storage_dir, network)
                ready_ok, _ = await _wait_for_ready(client, timeout_s=90.0)
                container_crashed = not ready_ok

            # Ensure at least medium_csv is available for E5-E9
            if "medium_csv" not in uploaded_ids and not container_crashed:
                with contextlib.suppress(Exception):
                    await _upload_dataset("medium_csv", "_fallback")

            # E5: Analytical Query Execution (direct /query endpoint)
            for ds_key in ("small_csv", "medium_csv", "large_csv", "max_rows_csv", "wide_csv"):
                if ds_key not in uploaded_ids or container_crashed:
                    continue
                ds_id = uploaded_ids[ds_key]
                gt_rows = manifest[ds_key]["row_count"]

                async def _e5(did: str = ds_id, expected_rows: int = gt_rows) -> dict[str, Any]:
                    r = await client.post(
                        f"{BASE_URL}/api/v1/datasets/{did}/query",
                        json={"question": "How many total rows are in this dataset?"},
                    )
                    r.raise_for_status()
                    body = r.json()
                    return {
                        "status": body.get("status"),
                        "rows": body.get("rows"),
                        "expected_rows": expected_rows,
                    }

                results.append(
                    await _run_scenario(f"E5_query_{ds_key}", container_name, storage_dir, _e5)
                )

            # E6: Full mocked workflow (/analysis and /analysis/stream)
            session_id_for_report: str | None = None
            run_id_for_report: str | None = None
            if "medium_csv" in uploaded_ids and not container_crashed:
                med_id = uploaded_ids["medium_csv"]

                async def _e6_sync() -> dict[str, Any]:
                    nonlocal session_id_for_report, run_id_for_report
                    r = await client.post(
                        f"{BASE_URL}/api/v1/datasets/{med_id}/analysis",
                        json={"question": "Count total records in the dataset"},
                    )
                    r.raise_for_status()
                    body = r.json()
                    session_id_for_report = body.get("session_id")
                    run_id_for_report = body.get("request_id") or body.get("run_id")
                    return {
                        "status": body.get("status"),
                        "session_id": session_id_for_report,
                        "run_id": run_id_for_report,
                    }

                results.append(
                    await _run_scenario(
                        "E6_workflow_sync_medium", container_name, storage_dir, _e6_sync
                    )
                )

                async def _e6_sse() -> dict[str, Any]:
                    events = 0
                    async with client.stream(
                        "POST",
                        f"{BASE_URL}/api/v1/datasets/{med_id}/analysis/stream",
                        json={"question": "Count total records via stream"},
                    ) as resp:
                        resp.raise_for_status()
                        async for line in resp.aiter_lines():
                            if line.startswith("event:"):
                                events += 1
                    return {"sse_events": events}

                results.append(
                    await _run_scenario(
                        "E6_workflow_sse_medium", container_name, storage_dir, _e6_sse
                    )
                )

            # E7: Report generation and PDF/CSV export
            if session_id_for_report and run_id_for_report and not container_crashed:

                async def _e7() -> dict[str, Any]:
                    cr = await client.post(
                        f"{BASE_URL}/api/v1/reports",
                        json={
                            "analysis_session_id": session_id_for_report,
                            "run_ids": [run_id_for_report],
                            "title": f"Benchmark Report {profile.name}",
                        },
                    )
                    cr.raise_for_status()
                    rep_id = cr.json()["id"]
                    pdf_r = await client.get(f"{BASE_URL}/api/v1/reports/{rep_id}/export/pdf")
                    csv_r = await client.get(f"{BASE_URL}/api/v1/reports/{rep_id}/export/csv")
                    pdf_r.raise_for_status()
                    csv_r.raise_for_status()
                    return {
                        "report_id": rep_id,
                        "pdf_bytes": len(pdf_r.content),
                        "pdf_magic_ok": pdf_r.content.startswith(b"%PDF-"),
                        "csv_bytes": len(csv_r.content),
                    }

                results.append(
                    await _run_scenario(
                        "E7_report_create_and_export", container_name, storage_dir, _e7
                    )
                )

            # E8: Concurrency and saturation (4 concurrent /analysis requests)
            if not container_crashed:

                async def _e8() -> dict[str, Any]:
                    gt_e8 = (
                        manifest["large_csv"] if "large_csv" in manifest else manifest["medium_csv"]
                    )
                    with Path(gt_e8["path"]).open("rb") as fh:
                        up_e8 = await client_e8.post(
                            f"{BASE_URL}/api/v1/datasets",
                            files={"file": ("e8_dataset.csv", fh, "application/octet-stream")},
                        )
                    up_e8.raise_for_status()
                    e8_ds_id = up_e8.json()["id"]

                    async def _one(idx: int) -> int:
                        r = await client_e8.post(
                            f"{BASE_URL}/api/v1/datasets/{e8_ds_id}/analysis",
                            json={"question": f"Concurrent total count check {idx}"},
                        )
                        return r.status_code

                    codes = await asyncio.gather(*[_one(i) for i in range(4)])
                    gt_small = manifest["small_csv"]
                    with Path(gt_small["path"]).open("rb") as fh:
                        up_r = await client_conc2.post(
                            f"{BASE_URL}/api/v1/datasets",
                            files={"file": ("small_conc.csv", fh, "application/octet-stream")},
                        )
                    return {
                        "concurrent_analysis_status_codes": codes,
                        "concurrent_upload_status": up_r.status_code,
                        "user3_quota_status": (
                            await client_conc3.get(f"{BASE_URL}/api/v1/analysis/quota")
                        ).status_code,
                    }

                results.append(
                    await _run_scenario(
                        "E8_concurrency_and_saturation", container_name, storage_dir, _e8
                    )
                )

            # E9: Repeated execution & memory retention (10 consecutive cycles on conc2 user)
            if not container_crashed:

                async def _e9() -> dict[str, Any]:
                    gt_med = manifest["medium_csv"]
                    with Path(gt_med["path"]).open("rb") as fh:
                        up_r = await client_conc2.post(
                            f"{BASE_URL}/api/v1/datasets",
                            files={"file": ("medium_e9.csv", fh, "application/octet-stream")},
                        )
                    up_r.raise_for_status()
                    ds_id = up_r.json()["id"]
                    statuses: list[int] = []
                    for i in range(10):
                        ar = await client_conc2.post(
                            f"{BASE_URL}/api/v1/datasets/{ds_id}/analysis",
                            json={"question": f"Repeated cycle {i + 1} row count"},
                        )
                        statuses.append(ar.status_code)
                        pr = await client_conc2.get(
                            f"{BASE_URL}/api/v1/datasets/{ds_id}/preview?limit=25",
                        )
                        pr.raise_for_status()
                    return {"cycle_statuses": statuses}

                results.append(
                    await _run_scenario("E9_repeated_10_cycles", container_name, storage_dir, _e9)
                )

            # E10: Failure & cleanup recovery (malformed upload + storage cleanup check)
            if not container_crashed:

                async def _e10() -> dict[str, Any]:
                    bad_r = await client_conc3.post(
                        f"{BASE_URL}/api/v1/datasets",
                        files={"file": ("bad.csv", b"", "text/csv")},
                    )
                    return {"empty_csv_status": bad_r.status_code}

                results.append(
                    await _run_scenario(
                        "E10_failure_and_cleanup", container_name, storage_dir, _e10
                    )
                )

    finally:
        _stop_and_remove_container(container_name)
        shutil.rmtree(storage_dir, ignore_errors=True)
    return {"profile": asdict(profile), "scenarios": results, "aborted": False}


def write_outputs(payload: dict[str, Any]) -> None:
    """Write machine-readable JSON and concise CSV summary."""
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    json_path = RESULTS_DIR / "m8_3_5_1_resource_benchmark.json"
    csv_path = RESULTS_DIR / "m8_3_5_1_resource_summary.csv"

    json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(
            [
                "profile",
                "scenario",
                "ok",
                "elapsed_s",
                "memory_limit_mb",
                "cgroup_peak_mb",
                "max_rss_mb",
                "max_anon_mb",
                "max_file_mb",
                "cpu_avg_pct",
                "cpu_nr_throttled",
                "cpu_throttled_ms",
                "oom_killed",
                "storage_mb",
                "error",
            ]
        )
        for prof_entry in payload.get("profiles", []):
            pname = prof_entry["profile"]["name"]
            for sc in prof_entry.get("scenarios", []):
                r = sc["resources"]
                mb = lambda v: round(v / 1_000_000.0, 2) if v is not None else ""  # noqa: E731
                writer.writerow(
                    [
                        pname,
                        sc["scenario"],
                        sc["ok"],
                        sc["elapsed_s"],
                        mb(r.get("memory_limit_bytes")),
                        mb(r.get("cgroup_peak_bytes")),
                        mb(r.get("max_rss_bytes")),
                        mb(r.get("max_anon_bytes")),
                        mb(r.get("max_file_bytes")),
                        r.get("cpu_avg_utilization_pct") or "",
                        r.get("cpu_nr_throttled_delta") or 0,
                        round((r.get("cpu_throttled_delta_usec") or 0) / 1000.0, 2),
                        r.get("container_oom_killed") or (r.get("oom_kill_events", 0) > 0),
                        mb(r.get("max_storage_bytes")),
                        sc.get("error") or "",
                    ]
                )


async def main() -> None:
    for p in PROFILES:
        _stop_and_remove_container(f"{CONTAINER_PREFIX}-{p.name.lower()}")
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    datasets_dir = WORK_DIR / "datasets"
    env_file = WORK_DIR / "bench.env"
    pg_password = _read_postgres_password()
    _write_bench_env_file(env_file, pg_password)
    network = _get_db_network()

    print("[1/4] Generating deterministic synthetic datasets...")
    manifest = generate_all_datasets(datasets_dir, DEFAULT_SPECS)
    for k, gt in manifest.items():
        print(
            f"  - {k}: {gt['row_count']}x{gt['column_count']} "
            f"({gt['file_size_bytes'] / (1024 * 1024):.2f} MiB)"
        )

    print("[2/4] Setting up isolated PostgreSQL benchmark DB and running migrations...")
    setup_isolated_database(env_file, network)

    all_profiles: list[dict[str, Any]] = []
    try:
        for idx, profile in enumerate(PROFILES, start=1):
            print(
                f"[3/4] Running profile {idx}/{len(PROFILES)}: "
                f"{profile.name} ({profile.description})..."
            )
            res = await run_profile_suite(profile, manifest, env_file, network)
            all_profiles.append(res)
            ok_count = sum(1 for s in res["scenarios"] if s["ok"])
            print(f"  -> {profile.name} complete: {ok_count}/{len(res['scenarios'])} scenarios ok")
            write_outputs(
                {
                    "milestone": "M8.3.5.1",
                    "image": IMAGE_NAME,
                    "live_llm_attempts": verify_zero_live_llm_calls(),
                    "datasets": manifest,
                    "profiles": all_profiles,
                }
            )

        live_llm_attempts = verify_zero_live_llm_calls()
        print(f"[4/4] Verified provider_usage_attempts = {live_llm_attempts} (expected 0)")

        payload = {
            "milestone": "M8.3.5.1",
            "image": IMAGE_NAME,
            "live_llm_attempts": live_llm_attempts,
            "datasets": manifest,
            "profiles": all_profiles,
        }
        write_outputs(payload)
    finally:
        teardown_isolated_database()
        shutil.rmtree(WORK_DIR, ignore_errors=True)
        print("Cleaned up isolated benchmark DB and temporary files.")


if __name__ == "__main__":
    asyncio.run(main())
