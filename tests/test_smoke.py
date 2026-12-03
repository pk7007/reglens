from reglens import __version__
from reglens.config import get_settings


def test_version():
    assert __version__


def test_paths_exist():
    s = get_settings()
    for path in (s.raw_data_dir, s.processed_data_dir, s.models_dir):
        assert path.is_dir(), path
