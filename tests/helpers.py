import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def make_demo_db(folder) -> str:
    path = Path(folder) / "demo.db"
    subprocess.run([sys.executable, str(ROOT / "sample" / "make_sample_db.py"), str(path)],
                   check=True, capture_output=True)
    return str(path)


def tmpdir():
    return tempfile.TemporaryDirectory()
