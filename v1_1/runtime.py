"""Locate a user's upstream checkout or installation."""
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
PRODUCT_ROOT = Path(os.getenv("VIBE_RESEARCH_HOME", ROOT / "Vibe-Research")).expanduser().resolve()
PYTHON = Path(os.getenv("VIBE_RESEARCH_PYTHON", sys.executable)).expanduser().absolute()
FETCH_SCRIPT = PRODUCT_ROOT / ".agents" / "skills" / "data-access" / "scripts" / "fetch_endpoint.py"
