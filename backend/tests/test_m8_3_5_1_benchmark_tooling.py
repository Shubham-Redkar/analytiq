"""Unit tests for M8.3.5.1 benchmark dataset generator and cgroup/proc parsers."""

from __future__ import annotations

from pathlib import Path

from scripts.benchmark_m8_3_5_1.datasets import DatasetSpec, generate_dataset
from scripts.benchmark_m8_3_5_1.monitor import (
    parse_key_value_file,
    parse_proc_cgroup,
    parse_smaps_rollup,
)


def test_parse_key_value_file() -> None:
    raw = "anon 123456\nfile 789012\noom_kill 0\nbad line here\n"
    parsed = parse_key_value_file(raw)
    assert parsed == {"anon": 123456, "file": 789012, "oom_kill": 0}


def test_parse_smaps_rollup() -> None:
    raw = (
        "00400000-ffffffffff601000 ---p 00000000 00:00 0 [rollup]\n"
        "Rss:              102400 kB\n"
        "Pss:               90000 kB\n"
        "Private_Clean:     10000 kB\n"
        "Private_Dirty:     70000 kB\n"
    )
    parsed = parse_smaps_rollup(raw)
    assert parsed["Rss"] == 102400 * 1024
    assert parsed["Pss"] == 90000 * 1024
    assert parsed["Private_Clean"] + parsed["Private_Dirty"] == 80000 * 1024


def test_parse_proc_cgroup() -> None:
    raw = "0::/system.slice/docker-abc123.scope\n"
    assert parse_proc_cgroup(raw) == "system.slice/docker-abc123.scope"
    assert parse_proc_cgroup("1:name=systemd:/user.slice\n") is None


def test_generate_dataset_deterministic_csv_and_xlsx(tmp_path: Path) -> None:
    csv_spec = DatasetSpec(key="unit_csv", fmt="csv", rows=40, columns=12, seed=77)
    xlsx_spec = DatasetSpec(key="unit_xlsx", fmt="xlsx", rows=40, columns=12, seed=77)

    gt_csv = generate_dataset(csv_spec, tmp_path)
    gt_xlsx = generate_dataset(xlsx_spec, tmp_path)

    assert Path(gt_csv.path).exists()
    assert Path(gt_xlsx.path).exists()
    assert gt_csv.row_count == 40
    assert gt_csv.column_count == 12
    assert gt_csv.sum_amount == gt_xlsx.sum_amount
    assert gt_csv.sum_quantity == gt_xlsx.sum_quantity
    assert gt_csv.active_count == gt_xlsx.active_count
    assert gt_csv.region_counts == gt_xlsx.region_counts
