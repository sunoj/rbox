# Syntax and layout checks for the durable task feature and its focused tests.
# Uses stdlib AST only; safe to run locally without compiling or contacting a build box.
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def problems(path: Path) -> list[str]:
    source = path.read_text()
    lines = source.splitlines()
    label = str(path.relative_to(ROOT))
    result = [] if len(lines) <= 300 else [f"{label}: file exceeds 300 lines"]
    result.extend(f"{label}:{index}: line exceeds 110 columns"
                  for index, line in enumerate(lines, 1) if len(line) > 110)
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.end_lineno is None or node.end_lineno - node.lineno + 1 > 50:
                result.append(f"{label}:{node.lineno}: function exceeds 50 lines")
    return result


def main() -> int:
    paths = [*(ROOT / "rbox/tasks").glob("*.py"), *(ROOT / "rbox/results").glob("*.py"),
             *(ROOT / "tests").glob("test_task_*.py"), ROOT / "tests/e2e/remote_tasks.py",
             ROOT / "tests/e2e/remote_results.py", Path(__file__).resolve()]
    paths.append(ROOT / "tests/e2e/remote_result_https.py")
    paths.append(ROOT / "rbox/observation_state.py")
    paths.append(ROOT / "rbox/task_inspection.py")
    paths.append(ROOT / "rbox/task_logs.py")
    paths.append(ROOT / "tests/e2e/remote_resume_ensure.py")
    paths.extend((ROOT / "rbox/launcher").glob("*.py"))
    paths.extend((ROOT / "rbox/task_outputs").glob("*.py"))
    paths.extend((ROOT / "rbox/delivery").glob("*.py"))
    paths.extend((ROOT / "rbox/slots").glob("*.py"))
    paths.extend((ROOT / "tests").glob("test_slots_*.py"))
    paths.append(ROOT / "tests/e2e/remote_slots.py")
    paths.extend([ROOT / "rbox/tailscale/path.py", ROOT / "tests/test_delivery_transport.py"])
    paths.extend(ROOT / "rbox" / name for name in ("sync_receive.py", "sync_progress.py", "idle_read.py"))
    errors = [error for path in paths for error in problems(path)]
    print("\n".join(errors) if errors else f"PASS: syntax and layout, {len(paths)} files")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
