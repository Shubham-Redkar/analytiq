"""Deterministic synthetic CSV and XLSX dataset generator for M8.3.5.1 benchmarks."""

from __future__ import annotations

import csv
import random
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import openpyxl

REGIONS = ("North", "South", "East", "West")
CATEGORIES = ("Alpha", "Beta", "Gamma", "Delta")


@dataclass(frozen=True)
class DatasetSpec:
    """Specification for a synthetic benchmark dataset."""

    key: str
    fmt: str  # "csv" or "xlsx"
    rows: int
    columns: int
    seed: int = 42
    target_pad_bytes: int = 0  # Optional extra string length for near-limit tests


@dataclass
class DatasetGroundTruth:
    """Exact deterministic ground-truth statistics for validation."""

    key: str
    fmt: str
    path: str
    file_size_bytes: int
    row_count: int
    column_count: int
    sum_amount: float
    sum_quantity: int
    active_count: int
    region_counts: dict[str, int]
    region_amount_sums: dict[str, float]


DEFAULT_SPECS: tuple[DatasetSpec, ...] = (
    DatasetSpec(key="small_csv", fmt="csv", rows=1_000, columns=10, seed=101),
    DatasetSpec(key="small_xlsx", fmt="xlsx", rows=1_000, columns=10, seed=101),
    DatasetSpec(key="medium_csv", fmt="csv", rows=25_000, columns=20, seed=202),
    DatasetSpec(key="medium_xlsx", fmt="xlsx", rows=25_000, columns=20, seed=202),
    DatasetSpec(key="large_csv", fmt="csv", rows=100_000, columns=30, seed=303),
    DatasetSpec(key="max_rows_csv", fmt="csv", rows=250_000, columns=10, seed=404),
    DatasetSpec(key="wide_csv", fmt="csv", rows=10_000, columns=200, seed=505),
    DatasetSpec(key="wide_xlsx", fmt="xlsx", rows=2_000, columns=200, seed=506),
    DatasetSpec(
        key="near_limit_csv",
        fmt="csv",
        rows=150_000,
        columns=20,
        seed=606,
        target_pad_bytes=60,
    ),
    DatasetSpec(
        key="near_limit_xlsx",
        fmt="xlsx",
        rows=60_000,
        columns=20,
        seed=607,
        target_pad_bytes=80,
    ),
)


def build_headers(columns: int) -> list[str]:
    """Build deterministic schema headers with at least 10 core typed columns."""
    base = [
        "record_id",
        "amount",
        "quantity",
        "event_date",
        "created_at",
        "is_active",
        "region",
        "category",
        "sku_code",
        "notes",
    ]
    if columns <= len(base):
        return base[:columns]
    extra = [f"metric_{i:03d}" for i in range(len(base) + 1, columns + 1)]
    return base + extra


def _generate_rows(
    spec: DatasetSpec,
    headers: list[str],
) -> tuple[list[list[Any]], dict[str, Any]]:
    rng = random.Random(spec.seed)  # noqa: S311
    base_date = date(2025, 1, 1)
    base_dt = datetime(2025, 1, 1, 8, 0, 0)
    pad_str = ("x" * spec.target_pad_bytes) if spec.target_pad_bytes > 0 else ""

    sum_amount = 0.0
    sum_quantity = 0
    active_count = 0
    region_counts: dict[str, int] = dict.fromkeys(REGIONS, 0)
    region_amount_sums: dict[str, float] = dict.fromkeys(REGIONS, 0.0)

    extra_count = max(0, len(headers) - 10)
    rows: list[list[Any]] = []
    for idx in range(1, spec.rows + 1):
        # Periodic duplicate every 500th row (keeps deterministic IDs/values realistic)
        effective_idx = idx - 1 if (idx > 1 and idx % 500 == 0) else idx

        # Outlier every 2500th row
        if idx % 2500 == 0:
            amount = round(50_000.0 + (idx % 7) * 1000.0, 2)
        else:
            amount = round(((effective_idx * 17 + rng.randint(1, 99)) % 1000) / 3.0 + 10.0, 2)

        quantity = (effective_idx % 25) + 1
        ev_date = (base_date + timedelta(days=effective_idx % 365)).isoformat()
        ev_ts = (base_dt + timedelta(minutes=effective_idx % 10_000)).isoformat()
        is_active = (effective_idx % 3) != 0
        region = REGIONS[effective_idx % len(REGIONS)]
        category = CATEGORIES[(effective_idx // 4) % len(CATEGORIES)]
        sku = f"SKU-{effective_idx:06d}"
        notes: str | None = None if (idx % 10 == 0) else (f"n{effective_idx % 97}" + pad_str)

        sum_amount += amount
        sum_quantity += quantity
        if is_active:
            active_count += 1
        region_counts[region] += 1
        region_amount_sums[region] += amount

        row: list[Any] = [
            effective_idx,
            amount,
            quantity,
            ev_date,
            ev_ts,
            is_active,
            region,
            category,
            sku,
            notes,
        ]
        if extra_count > 0:
            for e_i in range(extra_count):
                row.append((effective_idx + e_i) % 100)
        rows.append(row[: len(headers)])

    stats = {
        "sum_amount": round(sum_amount, 2),
        "sum_quantity": sum_quantity,
        "active_count": active_count,
        "region_counts": region_counts,
        "region_amount_sums": {k: round(v, 2) for k, v in region_amount_sums.items()},
    }
    return rows, stats


def generate_dataset(spec: DatasetSpec, output_dir: Path) -> DatasetGroundTruth:
    """Generate a single deterministic CSV or XLSX dataset and return ground truth."""
    output_dir.mkdir(parents=True, exist_ok=True)
    headers = build_headers(spec.columns)
    rows, stats = _generate_rows(spec, headers)

    ext = spec.fmt.lower()
    out_path = output_dir / f"{spec.key}.{ext}"
    if ext == "csv":
        with out_path.open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(headers)
            for r in rows:
                writer.writerow(["" if v is None else v for v in r])
    elif ext == "xlsx":
        wb = openpyxl.Workbook(write_only=True)
        ws = wb.create_sheet(title="data")
        ws.append(headers)
        for r in rows:
            ws.append(r)
        wb.save(out_path)
        wb.close()
    else:
        raise ValueError(f"Unsupported format: {spec.fmt}")

    return DatasetGroundTruth(
        key=spec.key,
        fmt=ext,
        path=str(out_path),
        file_size_bytes=out_path.stat().st_size,
        row_count=spec.rows,
        column_count=len(headers),
        sum_amount=stats["sum_amount"],
        sum_quantity=stats["sum_quantity"],
        active_count=stats["active_count"],
        region_counts=stats["region_counts"],
        region_amount_sums=stats["region_amount_sums"],
    )


def generate_all_datasets(
    output_dir: Path,
    specs: tuple[DatasetSpec, ...] = DEFAULT_SPECS,
) -> dict[str, dict[str, Any]]:
    """Generate all configured synthetic datasets and return ground-truth metadata."""
    manifest: dict[str, dict[str, Any]] = {}
    for spec in specs:
        gt = generate_dataset(spec, output_dir)
        manifest[spec.key] = asdict(gt)
    return manifest
