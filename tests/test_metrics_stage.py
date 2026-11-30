from dataclasses import replace

import pytest

from gallery import stages
from gallery.cli import main
from gallery.metrics_stage import STAGE, describe, run_metrics
from gallery.scan import scan
from tests.conftest import write_config

VALID = 5  # картинки тестовой коллекции без битой


def count(conn, sql: str) -> int:
    return conn.execute(sql).fetchone()[0]


def snapshot(root) -> dict:
    return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}


@pytest.fixture
def scanned(conn, config):
    scan(conn, config)
    return conn


def test_computes_once(scanned, config):
    summary = run_metrics(scanned, config)
    assert (summary.computed, summary.skipped, summary.errors) == (VALID, 0, 0)
    assert count(scanned, "SELECT COUNT(*) FROM metrics") == VALID * 19
    again = run_metrics(scanned, config)
    assert (again.computed, again.skipped, again.errors) == (0, VALID, 0)


def test_limit_continues_from_where_it_stopped(scanned, config):
    assert run_metrics(scanned, config, limit=2).computed == 2
    assert run_metrics(scanned, config).computed == VALID - 2


def test_force_recomputes_and_removes_obsolete_names(scanned, config):
    run_metrics(scanned, config)
    scanned.execute(
        "INSERT INTO metrics SELECT id, 'obsolete', 1 "
        " FROM images WHERE status = 'ok' ORDER BY id LIMIT 1"
    )
    assert run_metrics(scanned, config, limit=2, force=True).computed == 2
    assert count(scanned, "SELECT COUNT(*) FROM metrics WHERE name = 'obsolete'") == 0
    assert run_metrics(scanned, config).computed == 0


def test_version_bump_recomputes_and_hides_old_values(scanned, config, monkeypatch):
    run_metrics(scanned, config)
    monkeypatch.setitem(stages.STAGES, STAGE, "next")
    assert describe(scanned) == []
    assert run_metrics(scanned, config).computed == VALID


def test_decode_error_is_recorded_and_not_retried(scanned, config, root):
    data = (root / "flat.png").read_bytes()
    (root / "flat.png").write_bytes(data[: len(data) // 2])  # испортили после scan
    first = run_metrics(scanned, config)
    assert (first.computed, first.errors) == (VALID - 1, 1)
    assert run_metrics(scanned, config).errors == 0
    assert run_metrics(scanned, config, retry_errors=True).errors == 1


def test_vanished_file_stays_in_queue(scanned, config, root):
    (root / "flat.png").unlink()
    summary = run_metrics(scanned, config)
    assert (summary.computed, summary.errors) == (VALID - 1, 1)
    assert len(list(stages.pending(scanned, STAGE))) == 1


def test_describe(scanned, config):
    run_metrics(scanned, config)
    rows = {row.name: row for row in describe(scanned)}
    assert len(rows) == 19
    row = rows["edge_density"]
    assert row.count == VALID
    assert row.minimum <= row.p10 <= row.median <= row.p90 <= row.maximum


def test_process_pool_leaves_originals_untouched(scanned, config, root):
    before = snapshot(root)
    assert run_metrics(scanned, replace(config, workers=2)).computed == VALID
    assert snapshot(root) == before


def test_cli(tmp_path, root, capsys):
    path = str(write_config(tmp_path, root))
    assert main(["--config", path, "scan"]) == 0
    assert main(["--config", path, "metrics", "--describe"]) == 0
    assert "Метрик пока нет" in capsys.readouterr().out
    assert main(["--config", path, "metrics"]) == 0
    assert main(["--config", path, "metrics", "--describe"]) == 0
    output = capsys.readouterr().out
    assert "computed: 5" in output
    assert "gradient_smoothness" in output
