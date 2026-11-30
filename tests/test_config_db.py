import pytest

from gallery.config import ConfigError, load_config, require_roots
from gallery.db import MIGRATIONS, connect
from tests.conftest import write_config


def test_load_creates_dirs(config):
    assert config.data_dir.is_dir()
    assert config.models_dir.is_dir()
    assert ".jpg" in config.extensions


def test_missing_config(tmp_path):
    with pytest.raises(ConfigError, match="config.example.toml"):
        load_config(tmp_path / "nope.toml")


def test_unavailable_root_is_an_error(tmp_path):
    config = load_config(write_config(tmp_path, tmp_path / "absent"))
    with pytest.raises(ConfigError, match="недоступны"):
        require_roots(config.roots)


def test_data_dir_inside_root_is_rejected(tmp_path):
    with pytest.raises(ConfigError, match="не должен пересекаться"):
        load_config(write_config(tmp_path, tmp_path))
    assert not (tmp_path / "data").exists()


def test_bad_value(tmp_path, root):
    with pytest.raises(ConfigError, match="workers"):
        load_config(write_config(tmp_path, root, workers=0))


def test_migrations_are_idempotent(config):
    connect(config.db_path).close()
    conn = connect(config.db_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"images", "files", "stage_runs", "manual_tags", "embeddings"} <= tables
    conn.close()
