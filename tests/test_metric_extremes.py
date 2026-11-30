from gallery.metrics_stage import run_metrics
from gallery.scan import scan
from gallery.thumbs import run_thumbs
from tests.conftest import write_config
from tools.metric_extremes import _selections, build_page, main


def test_page_has_every_metric_and_working_thumbs(conn, config, tmp_path):
    scan(conn, config)
    run_thumbs(conn, config)
    run_metrics(conn, config)
    output = config.data_dir / "reports" / "page.html"
    names = build_page(conn, config, output, count=2)
    page = output.read_text(encoding="utf-8")
    assert len(names) == 19
    # 17 обычных метрик по 2 + 2 карточки; у флагов нули не заполняют группу единиц.
    assert page.count("<figure>") >= 17 * 4
    sources = {part.split('"')[0] for part in page.split('<img src="')[1:]}
    assert all((output.parent / source).is_file() for source in sources)


def test_flag_groups_do_not_mix_values():
    rows = [{"value": v} for v in (0, 0, 0, 1)]
    zeros, ones = _selections("is_grayscale", rows, 10)
    assert [row["value"] for row in zeros[1]] == [0, 0, 0]
    assert [row["value"] for row in ones[1]] == [1]


def test_refuses_to_write_into_collection(tmp_path, root):
    path = write_config(tmp_path, root)
    target = root / "page.html"
    assert main(["--config", str(path), "--output", str(target)]) == 2
    assert not target.exists()
