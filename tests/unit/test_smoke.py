from reglens import __version__
from reglens.config import get_settings


def test_version():
    assert __version__


def test_derived_paths_under_data_dir():
    s = get_settings()
    for path in (s.raw_data_dir, s.processed_data_dir, s.index_dir, s.cache_dir):
        assert path.parent == s.data_dir, path
