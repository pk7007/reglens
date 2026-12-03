from reglens import __version__, config


def test_version():
    assert __version__


def test_paths_exist():
    for path in (config.RAW_DATA_DIR, config.PROCESSED_DATA_DIR, config.MODELS_DIR):
        assert path.is_dir(), path
