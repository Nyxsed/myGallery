from pathlib import Path

import pytest

from gallery.config import Config, load_config
from gallery.db import connect
from tests.fixtures import make_collection


def write_config(directory: Path, root: Path, workers: int = 1) -> Path:
    path = directory / "config.toml"
    path.write_text(
        f"""data_dir = "{(directory / "data").as_posix()}"
models_dir = "{(directory / "models").as_posix()}"
roots = ["{root.as_posix()}"]
exclude_globs = ["**/.thumbnails/**"]
workers = {workers}
""",
        encoding="utf-8",
    )
    return path


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "img"
    make_collection(path)
    return path


@pytest.fixture
def config(tmp_path: Path, root: Path) -> Config:
    return load_config(write_config(tmp_path, root))


@pytest.fixture
def conn(config: Config):
    connection = connect(config.db_path)
    yield connection
    connection.close()
