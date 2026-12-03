"""Central project paths and settings, read from environment / .env."""

import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(PROJECT_ROOT / ".env")

DATA_DIR = PROJECT_ROOT / "data"
RAW_DATA_DIR = DATA_DIR / "raw"
PROCESSED_DATA_DIR = DATA_DIR / "processed"
MODELS_DIR = PROJECT_ROOT / "models"

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
RANDOM_SEED = int(os.getenv("RANDOM_SEED", "42"))
