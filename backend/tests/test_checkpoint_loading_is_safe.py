"""torch.load without weights_only=True runs any code hidden in a model file, and the app opens model files from a folder."""
import ast
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]


def test_every_model_file_is_opened_in_the_safe_mode():
    files = [*(BACKEND / "app").rglob("*.py"), *(BACKEND / "scripts" / "ml_research").rglob("*.py"), *BACKEND.glob("*.py")]
    calls = []
    unsafe = []
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "load"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "torch"
            ):
                calls.append((path.name, node.lineno))
                wo = next((kw.value for kw in node.keywords if kw.arg == "weights_only"), None)
                if not (isinstance(wo, ast.Constant) and wo.value is True):
                    unsafe.append((path.name, node.lineno))
    assert len(calls) >= 13
    assert unsafe == [], f"Unsafe torch.load calls without weights_only=True: {unsafe}"
