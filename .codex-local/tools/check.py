"""Local checks only; no installation, external service calls or acceptance database."""

import argparse
import importlib.metadata
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parents[2]
REQUIRED = (
    "AGENTS.override.md",
    ".codex-local/AGENTS.md",
    ".codex-local/AI编码规范.md",
    ".codex-local/代码索引.md",
    ".codex-local/验证指南.md",
    ".codex-local/tools/check.py",
    ".codex-local/tools/test_check.py",
)
LINK = re.compile(r"!?\[[^\]\n]*\]\((<[^>\n]+>|[^\s)]+)\)")


def check_docs(root):
    for name in REQUIRED:
        if not (root / name).is_file():
            raise ValueError(f"Missing Harness file: {name}")
    documents = [root / "AGENTS.override.md", *sorted((root / ".codex-local").rglob("*.md"))]
    count = 0
    for document in documents:
        for match in LINK.finditer(document.read_text(encoding="utf-8")):
            target = urlsplit(match.group(1).strip("<>"))
            if target.scheme in {"https", "http", "mailto"} or not target.path:
                continue
            path = (document.parent / unquote(target.path)).resolve()
            if target.scheme or not path.is_relative_to(root.resolve()) or not path.exists():
                raise ValueError(f"Invalid local link in {document.relative_to(root)}: {match.group(1)}")
            count += 1
    print(f"PASS: {len(documents)} Harness documents, {count} local paths", flush=True)


def preflight(root):
    if sys.version_info < (3, 12):
        raise ValueError("Python 3.12+ required; use the project .venv interpreter")
    if os.name != "posix":
        raise ValueError("Current business runtime requires POSIX/fcntl; Windows is unverified")
    for line in (root / "requirements.lock").read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        name, expected = line.strip().split("==", 1)
        actual = importlib.metadata.version(name)
        if actual != expected:
            raise ValueError(f"Python dependency {name}: installed {actual}, lock requires {expected}")
    runner = root / "services/pi-runner"
    package = json.loads((runner / "package.json").read_text(encoding="utf-8"))
    node = shutil.which("node")
    if not node:
        raise ValueError("Node missing from PATH; prepare the documented environment")
    actual = subprocess.run([node, "--version"], capture_output=True, text=True, check=True, timeout=10).stdout.strip()
    minimum = package["engines"]["node"]
    if not re.fullmatch(r">=\d+\.\d+\.\d+", minimum) or not re.fullmatch(r"v\d+\.\d+\.\d+", actual):
        raise ValueError(f"Unsupported Node version constraint/result: {minimum} / {actual}")
    if tuple(map(int, actual[1:].split("."))) < tuple(map(int, minimum[2:].split("."))):
        raise ValueError(f"Node {minimum} required, found {actual}")
    for name, expected in package["dependencies"].items():
        installed = runner / "node_modules" / name / "package.json"
        actual_package = json.loads(installed.read_text(encoding="utf-8"))
        if actual_package["version"] != expected:
            raise ValueError(f"Node dependency {name}: installed {actual_package['version']}, requires {expected}")
    print(f"PASS: Python {sys.version.split()[0]}, Node {actual}, locked dependencies", flush=True)


COMMAND_TIMEOUT = 300
# 全量离线测试约 9 分钟（GitHub 托管机器上更慢），单独给足时间；可用环境变量调整。
TEST_TIMEOUT_DEFAULT = 1800


def test_timeout():
    value = os.environ.get("VSA_CHECK_TEST_TIMEOUT", "")
    return int(value) if value.isdigit() and int(value) > 0 else TEST_TIMEOUT_DEFAULT


def run_command(command, root, timeout=COMMAND_TIMEOUT):
    print(f"RUN: {shlex.join(map(str, command))}", flush=True)
    try:
        result = subprocess.run(command, cwd=root, env=os.environ | {"PYTHONDONTWRITEBYTECODE": "1"}, timeout=timeout)
    except subprocess.TimeoutExpired:
        print(f"FAIL: command timed out after {timeout} seconds", file=sys.stderr)
        return 124
    if result.returncode:
        print(f"FAIL: command exited {result.returncode}", file=sys.stderr)
    return result.returncode


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--docs-only", action="store_true", help="Check Harness files and local Markdown paths only")
    args = parser.parse_args(argv)
    try:
        check_docs(ROOT)
        if args.docs_only:
            return 0
        preflight(ROOT)
        commands = [
            [sys.executable, "-B", "-m", "unittest", "discover", "-s", ".codex-local/tools", "-p", "test_check.py", "-v"],
            [shutil.which("node"), "--check", "services/pi-runner/runner.mjs"],
        ]
        with tempfile.TemporaryDirectory(prefix="visual-style-harness-") as directory:
            commands = [(command, COMMAND_TIMEOUT) for command in commands]
            commands.append(([sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                              "--basetemp", str(Path(directory) / "pytest"), "tests"], test_timeout()))
            for command, timeout in commands:
                code = run_command(command, ROOT, timeout)
                if code:
                    return code
        print("PASS: local Harness and offline business tests; real services/visual quality unverified", flush=True)
        return 0
    except (ValueError, OSError, importlib.metadata.PackageNotFoundError, subprocess.SubprocessError) as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
