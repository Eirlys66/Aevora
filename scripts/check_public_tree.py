"""Check the staged public tree before committing. Never publish automatically."""
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT).decode()


def main():
    files = set(git("ls-files", "-z").strip("\0").split("\0"))
    problems = []
    for name in sorted(files):
        path = Path(name)
        if (set(path.parts) & {"audit", "data", "backups", ".aws", ".codex", "node_modules", ".venv"}
                or name.startswith(("docs/assets/internal/", "docs/archive/", "backend/tests_report/"))
                or (path.name.startswith(".env") and name != ".env.example")
                or path.suffix in {".pem", ".db", ".sqlite", ".key"}
                or (name.startswith("frontend/public/") and path.suffix == ".json")):
            problems.append(f"Review private or generated file: {name}")
        if path.suffix in {".md", ".html"}:
            for url in re.findall(r'(?:\]\(|href="|src=")([^")]+)', git("show", ":" + name)):
                if url.startswith(("https:", "http:", "#", "/")):
                    continue
                target = (ROOT / path.parent / url.split("#")[0]).resolve()
                if url.split("#")[0].endswith("/"):
                    target = target / "index.html"
                if not target.is_relative_to(ROOT) or str(target.relative_to(ROOT)) not in files:
                    problems.append(f"{name}: missing {url}")
        if name.startswith("backend/tests/quick/") and name.endswith(".txt"):
            for line in git("show", ":" + name).splitlines():
                if line.startswith("tests/") and "backend/" + line.split("::")[0] not in files:
                    problems.append(f"{name}: missing {line}")
    for line in git("show", ":deploy/exec-ro-mounts.conf").splitlines():
        if not line or line.startswith("#"):
            continue
        rel = line.removeprefix("/opt/Aevora/")
        if rel == line or not any(f == rel or f.startswith(rel + "/") for f in files):
            problems.append(f"Unknown mount: {line}")
    if problems:
        raise SystemExit("\n".join(problems))
    print(f"Public tree checks passed ({len(files)} tracked files)")


if __name__ == "__main__":
    main()
