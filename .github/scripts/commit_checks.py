import json
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG = Path(os.environ.get("FOUNDATION_GITHOOKS_CONFIG") or HERE / "repos.json")

C_LIKE = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".go", ".rs", ".java", ".cs", ".kt", ".swift", ".php",
          ".c", ".h", ".cpp", ".vue", ".svelte", ".scss", ".less"}
CSS = {".css"}
HASH = {".py", ".sh", ".bash", ".ps1", ".psm1", ".rb", ".r"}
SQL = {".sql"}
SKIP_PATH = re.compile(r"(^|/)(node_modules|vendor|dist|build|\.next|out|coverage|drizzle/meta)/|\.min\.(js|css)$|"
                       r"(package-lock\.json|pnpm-lock\.yaml|yarn\.lock|bun\.lockb?)$")
ALLOWED_COMMENT = re.compile(
    r"eslint|@ts-|prettier-ignore|biome-ignore|istanbul|c8 ignore|v8 ignore|noqa|type:\s*ignore|pyright:|mypy:"
    r"|pylint:|ruff:|fmt:\s*(off|on|skip)|^#!|-\*-\s*coding|^#\s*requires\b|^#\s*(end)?region\b|^///\s*<reference"
    r"|^//go:|^//\s*\+build|pragma|spdx-license|copyright|@license|@preserve|gate:|@vitest-environment"
    r"|@jest-environment|webpack\w*:|cspell:|shellcheck|@jsx|tslint:|stylelint-|deno-|svelte-ignore|@refresh"
    r"|^#\s*(syntax|escape)=|hadolint|nosec|nolint|@flow|sourceMappingURL|@generated|@vite-ignore|@vitest-",
    re.I,
)
SECRET_FILE = re.compile(r"(^|/)(\.env(\.[\w.-]+)?|[\w.-]+\.(pem|key|pfx|p12)|seed\.local\.json|secrets\.toml)$", re.I)
SAFE_SECRET_FILE = re.compile(r"\.env\.(example|sample|template)$", re.I)
COMPOSE_FILE = re.compile(r"(^|/)(docker-)?compose[\w.-]*\.ya?ml$", re.I)
DOCKERFILE = re.compile(r"(^|/)Dockerfile[\w.-]*$|\.dockerfile$", re.I)
OPEN_PORT = re.compile(r"^\s*-\s*[\"']?(?:0\.0\.0\.0:)?\d+(?:-\d+)?:\d+(?:-\d+)?(?:/\w+)?[\"']?\s*$")
ANY_HOST = re.compile(r"0\.0\.0\.0")
CONVENTIONAL = re.compile(r"^(feat|fix|docs|style|refactor|perf|test|tests|build|ci|chore|revert)(\([^)]+\))?!?: \S")
SCOPED = re.compile(r"^[^\s:#][^:\n]{0,60}: \S")
PASS_MESSAGE = re.compile(r"^(Merge |Revert \"|fixup! |squash! |amend! )")
NO_BASE = re.compile(r"^0*$")
RANGE = ["--cached"]


def git(*args, cwd=None):
    out = subprocess.run(["git", "-c", "core.quotepath=off", *args], capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=cwd)
    return out.stdout


def norm(p):
    return p.replace("\\", "/").rstrip("/").lower()


def repo_settings():
    common = git("rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    root = norm(common[:-5] if common.lower().endswith("/.git") else common)
    try:
        table = json.loads(CONFIG.read_text(encoding="utf-8"))
    except Exception:
        return None
    for key, value in table.items():
        if norm(key) == root:
            return value
    return None


def staged():
    raw = git("diff", *RANGE, "--name-status", "-z", "-M")
    parts = [p for p in raw.split("\0") if p]
    items, i = [], 0
    while i < len(parts):
        status = parts[i]
        if status[0] in "RC":
            items.append((status[0], parts[i + 1], parts[i + 2]))
            i += 3
        else:
            items.append((status[0], parts[i + 1], parts[i + 1]))
            i += 2
    return items


def added_lines():
    raw = git("diff", *RANGE, "-U0", "--no-color", "--no-ext-diff", "--diff-filter=ACMR")
    current, out = None, []
    for line in raw.splitlines():
        if line.startswith("+++ "):
            current = line[6:] if line.startswith("+++ b/") else None
        elif line.startswith("+") and current:
            out.append((current, line[1:]))
    return out


def comment_text(path, line):
    ext = Path(path).suffix.lower()
    s = line.strip()
    if ext in C_LIKE and (s.startswith("//") or s.startswith("/*")):
        return s
    if ext in CSS and s.startswith("/*"):
        return s
    if (ext in HASH or DOCKERFILE.search(path)) and (s.startswith("#") or (ext in {".ps1", ".psm1"} and s.startswith("<#"))):
        return s
    if ext in SQL and (s.startswith("--") or s.startswith("/*")):
        return s
    return None


def check_comments(lines):
    found = []
    for path, line in lines:
        if SKIP_PATH.search(path):
            continue
        text = comment_text(path, line)
        if text and not ALLOWED_COMMENT.search(text):
            found.append(f"{path}: {text[:80]}")
    if found:
        return ["No comments in code (see AGENTS.md). Remove these new comment lines; a constraint worth "
                "recording becomes a check or a test:"] + [f"  {f}" for f in found[:20]]
    return []


def check_secret_files(items):
    bad = [new for status, _, new in items if status in "ACMR" and SECRET_FILE.search(new) and not SAFE_SECRET_FILE.search(new)]
    if bad:
        return ["Secret files are never committed. Unstage them (git restore --staged <file>):"] + [f"  {b}" for b in bad]
    return []


def check_gitleaks():
    try:
        out = subprocess.run(["gitleaks", "git", "--pre-commit", "--staged", "--redact", "--no-banner", "-l", "warn"],
                             capture_output=True, text=True, encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return ["gitleaks is not installed, so the secret scan could not run. Install it."]
    if out.returncode != 0:
        report = (out.stdout + out.stderr).strip().splitlines()
        return ["gitleaks found what looks like a secret in the staged changes (values redacted):"] + [f"  {r}" for r in report[-25:]]
    return []


def check_forbidden(items, rules):
    prefixes = [p.lower() for p in rules.get("paths", [])]
    exts = {e.lower() for e in rules.get("extensions", [])}
    allow = {a.lower() for a in rules.get("allow", [])}
    bad = []
    for status, _, new in items:
        if status not in "ACR":
            continue
        low = new.lower()
        if low in allow:
            continue
        if any(low.startswith(p) for p in prefixes) or Path(low).suffix in exts:
            bad.append(new)
    if bad:
        return ["These paths are never committed in this repo (see its AGENTS.md):"] + [f"  {b}" for b in bad[:20]]
    return []


def check_main_checkout():
    git_dir = norm(git("rev-parse", "--absolute-git-dir").strip())
    common = norm(git("rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    if git_dir == common:
        return ["Never commit in the main checkout of this app (its AGENTS.md). Commit from a worktree instead."]
    return []


def check_migrations(items, rules):
    folder = rules["dir"].strip("/").lower() + "/"
    bad = []
    for status, old, new in items:
        for path in {old, new} if status == "R" else {new}:
            low = path.lower()
            if low.startswith(folder) and low.endswith(".sql") and "/" not in low[len(folder):] and status in "MDR":
                bad.append(f"{path} (changed after it was committed)")
            if rules.get("no_meta") and low.startswith(folder + "meta/"):
                bad.append(f"{path} (drizzle-kit generate output; this repo never runs it)")
    if bad:
        return ["Migrations only add: a committed migration is never edited, renamed or deleted. Write a new one:"] + [
            f"  {b}" for b in sorted(set(bad))]
    return []


def check_frozen(items, frozen):
    hit = [new for _, _, new in items if new in frozen]
    if hit:
        return ["These files are not edited in this repo (see its AGENTS.md):"] + [f"  {h}" for h in hit]
    return []


def check_local_only(lines):
    bad = []
    for path, line in lines:
        if COMPOSE_FILE.search(path):
            if OPEN_PORT.search(line):
                bad.append(f"{path}: {line.strip()[:70]} (publish as 127.0.0.1:<host>:<container>)")
        elif not DOCKERFILE.search(path) and not path.lower().endswith(".md") and ANY_HOST.search(line):
            bad.append(f"{path}: {line.strip()[:70]}")
    if bad:
        return ["Servers bind to 127.0.0.1 only (see AGENTS.md):"] + [f"  {b}" for b in bad[:20]]
    return []


def pre_commit(settings, ci=False):
    checks = set(settings.get("checks", []))
    items = staged()
    lines = added_lines() if checks & {"comments", "local_only"} else []
    problems = []
    if "main_checkout" in checks and not ci:
        problems += check_main_checkout()
    if "secrets" in checks:
        problems += check_secret_files(items)
        if not ci:
            problems += check_gitleaks()
    if "forbidden" in checks:
        problems += check_forbidden(items, settings.get("forbidden", {}))
    if "migrations" in checks:
        problems += check_migrations(items, settings.get("migrations", {"dir": "drizzle"}))
    if "frozen" in checks:
        problems += check_frozen(items, set(settings.get("frozen", [])))
    if "comments" in checks:
        problems += check_comments(lines)
    if "local_only" in checks:
        problems += check_local_only(lines)
    return problems


def message_problem(style, first):
    if not style or not first or PASS_MESSAGE.search(first):
        return []
    if style == "conventional" and not CONVENTIONAL.search(first):
        return [f"Commit messages here are Conventional Commits, e.g. 'fix(sync): keep the last row'. Got: {first[:80]}"]
    if style == "scoped" and not SCOPED.search(first):
        return [f"Commit messages here are '<scope>: <plain sentence>', e.g. 'docs/map: add stride'. Got: {first[:80]}"]
    return []


def commit_msg(settings, msg_file):
    text = Path(msg_file).read_text(encoding="utf-8", errors="replace")
    first = next((l.strip() for l in text.splitlines() if l.strip() and not l.startswith("#")), "")
    return message_problem(settings.get("message"), first)


def ci_base(base):
    for ref in (base, "HEAD~1"):
        if ref and not NO_BASE.search(ref) and git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").strip():
            return ref
    return None


def ci(base_arg, config_path):
    settings = json.loads(Path(config_path).read_text(encoding="utf-8"))
    base = ci_base(base_arg)
    if not base:
        print("No base commit to compare against; nothing to check.")
        return []
    RANGE[:] = [f"{base}...HEAD"]
    problems = pre_commit(settings, ci=True)
    for subject in git("log", "--no-merges", "--format=%s", f"{base}..HEAD").splitlines():
        problems += message_problem(settings.get("message"), subject.strip())
    return problems


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    stage = sys.argv[1] if len(sys.argv) > 1 else "pre-commit"
    if stage == "ci":
        problems = ci(sys.argv[2] if len(sys.argv) > 2 else "", sys.argv[3] if len(sys.argv) > 3 else ".github/commit-checks.json")
    else:
        settings = repo_settings()
        if not settings:
            return 0
        problems = commit_msg(settings, sys.argv[2]) if stage == "commit-msg" else pre_commit(settings)
    if problems:
        print("Stopped by the commit checks:", file=sys.stderr)
        for p in problems:
            print(p, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
