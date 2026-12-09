import os
import sys
import tempfile
from pathlib import Path

os.environ["KOT_DATA"] = tempfile.mkdtemp(prefix="kot_test_")
os.environ.pop("ANTHROPIC_API_KEY", None)  # тесты всегда на заглушке LLM
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
