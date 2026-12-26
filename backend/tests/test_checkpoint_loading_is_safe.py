"""torch.load without weights_only=True runs any code hidden in a model file, and the app opens model files from a folder."""
import re
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]


def test_every_model_file_is_opened_in_the_safe_mode():
    files = [*(BACKEND / "app").rglob("*.py"), *BACKEND.glob("*.py")]
    calls = [(p.name, c) for p in files
             for c in re.findall(r"= *torch\.load\((?:[^()]|\([^()]*\))*\)|\(torch\.load\((?:[^()]|\([^()]*\))*\)", p.read_text(encoding="utf-8"))]
    assert len(calls) >= 10
    assert [c for c in calls if "weights_only=True" not in c[1]] == []
