#!/usr/bin/env python3
"""Which quality gates a repository has, where each one runs, and whether its sessions pass through them.

Usage: python3 gates.py <repo-root> [--json]
"""
import json
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

from friction import LENGTH_SCRIPT, friction, print_friction

HOME = Path.home() / ".claude"
# `# shellcheck disable=SC2086` is a comment to it, not a run of it.
SHELLCHECK = r"\bshellcheck\b(?! \w[\w-]*=)"
# The ladder, cheapest first: a change should clear each rung before it reaches the next.
KINDS = [
    # `biome check` without --write fails on unformatted code too.
    ("format", r"prettier|biome (format|check|ci)\b|gofmt|gofumpt|goimports|golines|\bgci\b|golangci-lint fmt|ruff format|\bblack\b|--write"),
    ("lint", r"biome (check|lint|ci)|eslint|go vet|golangci|ruff( check)?\b|\blint\b|" + SHELLCHECK),
    ("typecheck", r"\btsc\b|typecheck|mypy|pyright|go vet|go build"),
    # `pnpm exec tsup` in a CI script is the build even where the `build` script is not called.
    # `go vet ./...` and `go test ./...` compile every package of the module, cmd/ included.
    ("build", r"\bbuild\b|\btsup\b|\btsdown\b|\besbuild\b|\bwebpack\b|\brollup -c\b|\bgo (?:vet|test)\b[^\n]*\./\.\.\."),
    # `pnpm test:e2e` and `playwright test` are no unit run: a `test` script counts only bare or as `:quiet`/`:coverage`.
    ("unit", r"\bjest\b|vitest|go test|pytest|\bunittest\b|(?<!playwright )\btest(:quiet|:coverage)?(?![\w:-])|check\.sh|test\.sh"),
    ("integration", r"integration"),
    # `tsc -p tsconfig.e2e.json` typechecks the e2e files; it runs none of them.
    ("e2e", r"playwright|(?<!tsconfig\.)\be2e\b"),
    # gocognit, funlen and the like: golangci-lint's own complexity caps, named after `golangci-lint run` by expand().
    ("budget", r"comment-budget|file-size|file-length|filecheck|size-limit|complexity|gocognit|gocyclo|cyclop|funlen|nestif|maintidx"),
    ("secrets", r"gitleaks|trufflehog|detect-secrets|secret-scan|scan-secrets"),
    ("review", r"agent-run code-review|claude -p .*review|^review$"),
]
RESERVED = {"workflow", "default", "stages", "variables", "include", "image", "services",
            "before_script", "after_script", "cache", "spec"}
# `shellcheck scripts/build.sh`, `bash -n test.sh`: the files are read, not run, so their names are no rung.
READS_FILES = re.compile(rf"({SHELLCHECK}|\b(?:ba|da|z)?sh -n\b)[^\n;&|]*")
CHECK = re.compile("|".join(p for k, p in KINDS if k in ("lint", "typecheck", "unit", "format")))
COMMIT = re.compile(r"(^|[;&|]\s*)git( -C \S+)? commit\b")
# `node tooling/check.ts`: a script that runs a wrapper file, whose string literals name what it spawns.
WRAPPER = re.compile(r"^(?:node|tsx|bun|deno run)(?: --?[\w=-]+)* (\S+\.[cm]?[jt]s)\b")
LITERAL = re.compile(r"""'([^'\n]{1,60})'|"([^"\n]{1,60})"|`([^`\n]{1,60})`""")
GO_COMPILES = re.compile(r"\bgo (?:vet|test)\b[^\n]*?\./\.\.\.")
# YAML's comment: a `#` at the start or after a space. `$#`, `${x#y}` and a URL's `#frag` stay.
COMMENT = re.compile(r"(?:^|\s)#.*$", re.M)
# A rule condition no merge request pipeline meets: it is a schedule's, the default branch's or a tag's.
OFF_MR = [
    ("schedule", r"\$CI_PIPELINE_SOURCE\s*==\s*[\"']?schedule\b|\$CI_PIPELINE_SCHEDULE_\w+\s*=~|\$CI_PIPELINE_SCHEDULE_\w+\s*=="),
    ("tag", r"^\$CI_COMMIT_TAG\s*(?:$|=~|==\s*[\"'/]|!=\s*null)"),
    ("default branch", r"\$CI_COMMIT_(?:BRANCH|REF_NAME)\s*==\s*(?:\$CI_DEFAULT_BRANCH|[\"']?(?:main|master)\b)"),
    ("web, api or trigger", r"\$CI_PIPELINE_SOURCE\s*==\s*[\"']?(?:web|api|trigger|pipeline|parent_pipeline)\b"),
]
FAILED = re.compile(r"(?:pipeline FAILED|Pipeline failed)[^\n]*?(?:jobs:|:)\s*([\w ,:.-]+)", re.I)


def main_checkout(path):
    """A worktree's sessions belong to its repository, so the audit always reads the main checkout."""
    try:
        common = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True, text=True, timeout=10, check=True,
        ).stdout.strip()
        return Path(common).parent.resolve()
    except (OSError, subprocess.SubprocessError):
        return path


def kinds_of(text):
    text = READS_FILES.sub(r"\1", text)
    return [k for k, p in KINDS if re.search(p, text, re.I)]


def package_scripts(root):
    try:
        return json.loads((root / "package.json").read_text()).get("scripts") or {}
    except (OSError, ValueError, AttributeError):
        return {}


def wrapped(root, script):
    """What `node tooling/check.ts` spawns: `tsc`, `biome check`, `--test`, from its short strings, not its comments, messages or imports."""
    m = WRAPPER.match(script)
    try:
        text = (root / m.group(1)).read_text(errors="replace")[:100_000] if m else ""
    except OSError:
        return ""
    # `import { build } from 'esbuild'` names a module, not a command it runs.
    text = re.sub(r"(?m)^\s*//.*$|^\s*/\*[\s\S]*?\*/|\bfrom\s+(['\"]).*?\1|\b(?:require|import)\((['\"]).*?\2\)", "", text)
    return " ".join("".join(s) for s in LITERAL.findall(text))


def golangci_enabled(root, section, names):
    """golangci-lint v2 `run` also fails on what its config enables: `formatters: enable: [gofmt]`, `linters: enable: [gocognit]`."""
    for name in (".golangci.yml", ".golangci.yaml", ".golangci.toml"):
        try:
            text = re.sub(r"(?m)#.*$", "", (root / name).read_text(errors="replace"))
        except OSError:
            continue
        m = re.search(rf"(?ms)^(?:{section}:|\[{section}\])\s*$(.*?)(?=^[\w\[]|\Z)", text)
        # Only an `enable` list turns one on; `settings:` alone configures one that never runs.
        enabled = m and re.search(r"(?ms)^\s*enable\s*[:=]\s*(\[.*?\]|(?:\s*- .*?$)+)", m.group(1))
        return " ".join(re.findall(rf"\b(?:{names})\b", enabled.group(1))) if enabled else ""
    return ""


def golangci_formatters(root):
    return golangci_enabled(root, "formatters", "gofmt|gofumpt|goimports|golines|gci")


def golangci_budget(root):
    """gocognit 20, funlen 150: a complexity budget that only the golangci config shows."""
    return golangci_enabled(root, "linters", "gocognit|gocyclo|cyclop|funlen|nestif|maintidx")


def go_compiles(script):
    """`go vet ./...` where no `go build` runs: the job compiles every package, so build is not missing."""
    m = GO_COMPILES.search(script)
    return m.group(0) if m and not re.search(r"\bgo build\b", script) else ""


def length_check(script):
    """`./scripts/check-file-size.sh` or `go run ./tools/filecheck .`: a file-length rule no linter config shows."""
    m = LENGTH_SCRIPT.search(script)
    return m.group(0) if m else ""


def go_tests(script):
    """`go test ./...` or `gotestsum -- ./...` at the root runs every package's tests, a file-length test included."""
    script = re.sub(r"\(\s*cd [^()]*\)", "", script)
    # After `cd lint` the rest of the job tests another directory; `cd $CI_PROJECT_DIR` stays.
    script = re.split(r"\bcd\s+(?![\"']?\$)|\bworking-directory:", script)[0]
    return any(re.search(r"\bgo test\b|\bgotestsum\b", c) and re.search(r"\s\./\.\.\.(?=\s|$)", c) and not re.search(r"\s-run\b", c)
               for c in re.split(r"\n\s*(?:- |(?=go ))|[;&|]", script))


def workspace_dirs(root):
    """The packages a workspace runner reaches: pnpm-workspace.yaml's `packages:`, or package.json's `workspaces`."""
    globs = []
    try:
        m = re.search(r"(?ms)^packages:[ \t]*\n((?:[ \t]*(?:-.*|#.*)?\n)*)", (root / "pnpm-workspace.yaml").read_text(errors="replace") + "\n")
        globs = re.findall(r"(?m)^[ \t]*-[ \t]*['\"]?([^'\"\s#]+)", m.group(1)) if m else []
    except OSError:
        pass
    if not globs:
        try:
            ws = json.loads((root / "package.json").read_text()).get("workspaces") or []
            globs = ws.get("packages") or [] if isinstance(ws, dict) else ws
        except (OSError, ValueError, AttributeError):
            pass
    return sorted({d for g in globs if isinstance(g, str) and not g.startswith("!")
                   for d in root.glob(g.rstrip("/")) if (d / "package.json").is_file()})


def workspace_task(root, name):
    """`vp run build`, `turbo run build`, `pnpm -r build`: each package's own `build`, a package.json script or a Vite+ task."""
    found = []
    for d in workspace_dirs(root):
        rel = os.path.relpath(d, root)
        if package_scripts(d).get(name):
            found.append((f"{rel}/package.json", package_scripts(d)[name]))
        for cfg in sorted(d.glob("vite.config.*")):
            m = re.search(rf"""(?:^|[\s{{,])['"]?{re.escape(name)}['"]?\s*:\s*\{{[^{{}}]*?\bcommand\s*:\s*(['"`])(.+?)\1""",
                          cfg.read_text(errors="replace"))
            if m:
                found.append((f"{rel}/{cfg.name}", m.group(2)))
    return found


# A runner that runs one task in every workspace package; its bare words after the flags name the task.
RUNNER = re.compile(r"\b(?:vp run|turbo(?: run)?|lerna run|nx run-many|pnpm (?:-r|--recursive|-F|--filter)\b)[^\n;&|]*")


def expand(text, scripts, root, followed=None, depth=0):
    """`pnpm run build` means whatever package.json says build is: `tsc && tsup` is a typecheck too.

    After `cd fake-selan`, or with `--prefix fake-selan`, `npm test` is fake-selan's package.json's `test`.
    `pnpm lint` that runs `pnpm run build` that runs `vp run build` reaches each package's `tsc`."""
    text = re.sub(r"\bgolangci-lint run\b", lambda m: f"{m.group(0)} {golangci_formatters(root)} {golangci_budget(root)}", text)
    cwd = [root]

    def script(m):
        if m.group("cd"):
            # `cd $CI_PROJECT_DIR` goes back to the root; a job's lines share one shell, so the cd holds.
            cwd[0] = root if "$" in m.group("cd") else Path(os.path.normpath(cwd[0] / m.group("cd")))
            return m.group(0)
        d = Path(os.path.normpath(cwd[0] / m.group("dir"))) if m.group("dir") else cwd[0]
        body = (package_scripts(d) if d != root else scripts).get(m.group("name"), "")
        if body and d != root and followed is not None:
            followed.append(f"`{m.group(0).strip()}` in {os.path.relpath(d, root)}/ is its package.json's `{body}`")
        inner = expand(body, package_scripts(d) if d != root else scripts, d, followed, depth + 1) if body and depth < 3 else body
        return f"{m.group(0)} {inner} {wrapped(d, body)}"

    def runner(m):
        words = [w for w in m.group(0).split()[2:] if re.fullmatch(r"[\w:-]+", w)]
        tasks = [t for w in words for t in workspace_task(root, w)]
        if tasks and followed is not None:
            followed.append(f"`{m.group(0).strip()}` runs " + ", ".join(f"{f}'s `{c}`" for f, c in tasks))
        return f"{m.group(0)} " + " ".join(c for _, c in tasks)

    text = RUNNER.sub(runner, text)
    return re.sub(r"\bcd\s+(['\"]?)(?P<cd>[^\s;&|'\"]+)\1"
                  # `bun test` and `bun build` are bun's own commands, whatever package.json calls its scripts.
                  r"|\b(?:npm|pnpm|yarn|bun(?!(?: --cwd[ =]\S+)? (?:test|build)\b))(?: -s)?(?: (?:--prefix|--dir|--cwd|-C)[ =](?P<dir>\S+))?(?: run)? (?P<name>[\w:-]+)",
                  script, text)


def off_mr(cond):
    """Where `- if: <cond>` sends a job, when that is never a merge request pipeline; None when it may be one."""
    places = []
    for alt in cond.split("||"):
        terms = [t.strip().strip("()").strip() for t in alt.split("&&")]
        place = next((k for k, p in OFF_MR for t in terms if re.search(p, t)), None)
        if place is None:
            return None
        places.append(place)
    return places


def runs_off_mr(text):
    """`devflow` runs on a schedule only, `deploy-dev` on the default branch only: neither ever gates a merge.

    Rules are read in order, first match wins; "" when a merge request pipeline can run the job."""
    m = re.search(r"(?m)^([ \t]+)rules:[ \t]*\n((?:\1[ \t]+.*\n?|[ \t]*\n)*)", text)
    if not m:
        return ""
    places = []
    # A rule is a list item at the first item's indent; a deeper `- path` belongs to its `changes:`.
    item = re.match(r"(?:[ \t]*\n)*([ \t]*)- ", m.group(2))
    for rule in re.split(rf"(?m)^{item.group(1) if item else ''}- ", m.group(2))[1:]:
        cond = re.search(r"(?m)^[ \t]*if:[ \t]*(.+?)[ \t]*$", rule)
        never = bool(re.search(r"\bwhen:\s*never\b", rule))
        if not cond:
            if re.match(r"\s*(?:!reference|<<|changes:|exists:)", rule):
                return ""  # a rule this reader cannot evaluate: assume it runs on merge requests
            return ", ".join(dict.fromkeys(places)) or "no pipeline" if never else ""
        off = off_mr(cond.group(1))
        if off is None and not never:
            return ""
        if off and not never:
            places += off
    return ", ".join(dict.fromkeys(places)) or "no pipeline"


def ci_jobs(root):
    """GitLab and GitHub jobs, parsed by indentation: enough to name a job, its script and whether it blocks."""
    jobs, scripts = [], package_scripts(root)
    gl = root / ".gitlab-ci.yml"
    blocks = {}
    if gl.is_file():
        name, body = None, []
        # `.deploy:` starts a block too: a hidden template is not the job above it, though jobs extend it.
        for line in gl.read_text(errors="replace").splitlines() + ["END:"]:
            m = re.match(r"^(\.?[A-Za-z][\w.-]*):\s*$", line)
            if m or line == "END:":
                if name and name not in RESERVED:
                    blocks[name] = body
                name, body = (m.group(1) if m else None), []
            elif name:
                # A comment is not a command: the `# gitleaks over the MR's commits` above `secrets:` is
                # read before that job starts, so it would make the job above it a secret scan.
                body.append(COMMENT.sub("", line))
    for name, body in blocks.items():
        if name.startswith("."):
            continue
        text, followed = "\n".join(body), []
        # A job with no rules of its own takes them from the template it extends.
        parent = re.search(r"(?m)^\s+extends:\s*\[?\s*['\"]?(\.[\w.-]+)", text)
        rules = text if re.search(r"(?m)^\s+rules:", text) or not parent else "\n".join(blocks.get(parent.group(1), []))
        # Everything but the job's plumbing, so a multi-line `- |` script block is read too.
        script = expand("\n".join(l for l in body if not re.match(
            r"^\s+(rules|- if:|if:|when:|image:|tags:|stage:|needs:|cache:|artifacts:|variables:|services:|- name:|name:|entrypoint:|#)", l)), scripts, root, followed)
        jobs.append({
            "ci": "gitlab", "name": name,
            "blocking": not re.search(r"allow_failure:\s*true", text),
            "manual": bool(re.search(r"when:\s*manual", text)),
            "offMR": runs_off_mr(rules + "\n"),
            "formatters": golangci_formatters(root) if "golangci-lint run" in script else "",
            "golangciBudget": golangci_budget(root) if "golangci-lint run" in script else "",
            "compiles": go_compiles(script),
            "lengthCheck": length_check(script),
            "goTests": go_tests(script),
            "followed": followed,
            # A review or secrets job's prompt mentions tests and builds; its name says what it gates.
            "kinds": [k for k in kinds_of(name) if k in ("review", "secrets")]
                     or sorted(set(kinds_of(name) + kinds_of(script))),
        })
    for wf in (root / ".github" / "workflows").glob("*.y*ml"):
        text = COMMENT.sub("", wf.read_text(errors="replace"))
        for job, body in re.findall(r"^  ([\w-]+):\n((?:    .*\n|\n)*)", text, re.M):
            jobs.append({"ci": "github", "name": job, "blocking": "continue-on-error: true" not in body,
                         "manual": False, "offMR": "", "compiles": go_compiles(body), "lengthCheck": length_check(body), "goTests": go_tests(body),
                         "kinds": sorted(set(kinds_of(job) + kinds_of(body)))})
    return [j for j in jobs if not j["manual"]]


def local_gates(root):
    """What runs without anyone asking: Claude Code hooks and git hooks."""
    hooks = []
    for f in (root / ".claude" / "settings.json", root / ".claude" / "settings.local.json"):
        try:
            data = json.loads(f.read_text()).get("hooks") or {}
        except (OSError, ValueError, AttributeError):
            continue
        for event, entries in data.items():
            for e in entries if isinstance(entries, list) else []:
                cmds = " ".join(h.get("command", "") for h in e.get("hooks") or [])
                hooks.append({"where": f"claude {event}", "kinds": kinds_of(cmds), "command": cmds[:100]})
    try:
        hooks_path = subprocess.run(["git", "-C", str(root), "config", "core.hooksPath"],
                                    capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        hooks_path = ""
    # A committed hooks directory named by core.hooksPath, then the untracked .git/hooks of this clone.
    for d in [root / hooks_path] if hooks_path else [] + [root / ".git" / "hooks"]:
        for f in d.glob("*") if d.is_dir() else []:
            if f.is_file() and not f.name.endswith(".sample"):
                hooks.append({"where": f"git {f.name}", "kinds": kinds_of(f.read_text(errors="replace")), "command": f.name})
    for d in (root / ".husky",):
        for f in d.glob("*") if d.is_dir() else []:
            if f.is_file() and not f.name.startswith("_"):
                hooks.append({"where": f"husky {f.name}", "kinds": kinds_of(f.read_text(errors="replace")), "command": f.name})
    for name in ("lefthook.yml", ".pre-commit-config.yaml"):
        f = root / name
        if f.is_file():
            hooks.append({"where": name, "kinds": kinds_of(f.read_text(errors="replace")), "command": name})
    return hooks


LOCKFILES = (("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "yarn"), ("bun.lock", "bun"), ("bun.lockb", "bun"), ("package-lock.json", "npm"))
# pnpm runs a script by its bare name, as CI and AGENTS.md write it, unless pnpm has a command of that name.
PNPM_OWN = {"add", "audit", "create", "deploy", "dlx", "env", "exec", "init", "install", "link", "list",
            "outdated", "pack", "patch", "publish", "rebuild", "remove", "setup", "store", "update", "why"}


def package_manager(root, pkg):
    """The repository's package manager: `packageManager` first, then the lockfile; of two, the one CI or the Dockerfile installs from."""
    declared = str(pkg.get("packageManager") or "").split("@")[0]
    if declared in ("npm", "pnpm", "yarn", "bun"):
        return declared
    locked = [pm for lock, pm in LOCKFILES if (root / lock).is_file()]
    return next((pm for pm in locked if len(locked) > 1 and installs(root, pm)), locked[0] if locked else "npm")


def installs(root, pm):
    """`bun install --frozen-lockfile` in CI: a pnpm-lock.yaml beside bun.lock is a leftover. `npm install -g` installs a tool."""
    files = [root / ".gitlab-ci.yml", root / "Dockerfile", *(root / ".github" / "workflows").glob("*.y*ml")]
    text = "\n".join(COMMENT.sub("", f.read_text(errors="replace")) for f in files if f.is_file())
    return bool(re.search(rf"\b{pm} (?:install|ci|i)\b(?![^\n;&|]* (?:-g|--global)\b)", text))


def run_command(pm, script):
    return f"pnpm {script}" if pm == "pnpm" and script not in PNPM_OWN else f"{pm} run {script}"


def commands(root):
    """The checks a developer can run: package.json scripts, Makefile targets, scripts/*.sh."""
    found = {}
    pkg = root / "package.json"
    if pkg.is_file():
        try:
            data = json.loads(pkg.read_text())
            pm = package_manager(root, data)
            for k, v in (data.get("scripts") or {}).items():
                kinds = sorted(set(kinds_of(k) + kinds_of(expand(v, data.get("scripts"), root)) + kinds_of(wrapped(root, v))))
                if kinds:
                    found[run_command(pm, k)] = kinds
        except ValueError:
            pass
    mk = root / "Makefile"
    if mk.is_file():
        for t in re.findall(r"^([\w-]+):", mk.read_text(errors="replace"), re.M):
            if kinds_of(t):
                found[f"make {t}"] = kinds_of(t)
    for f in (root / "scripts").glob("*.sh"):
        if kinds_of(f.name):
            found[f"scripts/{f.name}"] = kinds_of(f.name)
    return found


def sessions(root):
    encoded = re.sub(r"[/.]", "-", str(root))
    base = HOME / "projects"
    if not base.is_dir():
        return
    for d in base.iterdir():
        if d.is_dir() and d.name.startswith(encoded):
            yield from d.glob("*.jsonl")


def elsewhere_cd(cmd, root):
    """`cd ~/Repositories/other`, `cd ../other`: the command runs in another repository."""
    for target in re.findall(r"(?:^|[;&|]\s*)cd\s+(['\"]?)([^\s;&|'\"]+)\1", cmd):
        path = Path(os.path.expanduser(target[1]))
        path = path if path.is_absolute() else root / path
        try:
            path = path.resolve()
        except OSError:
            continue
        if not (path == root or str(path).startswith(str(root) + os.sep)):
            return True
    return False


def foreign(cmd, cwd, root):
    """Work in a sibling repository, named in the command or already cd'd into, is that repository's."""
    prefix, parent = str(root) + os.sep, str(root.parent) + os.sep
    return bool(re.search(re.escape(parent) + r"(?!" + re.escape(root.name) + r"[/\s'\"])", cmd)) \
        or bool(cwd and not (cwd == str(root) or cwd.startswith(prefix))) \
        or elsewhere_cd(cmd, root)


def compliance(root):
    """Commits made with no check since the last edit, --no-verify, CI failures seen, hooks that fired."""
    prefix, parent = str(root) + os.sep, str(root.parent) + os.sep
    n = commits = unchecked = noverify = 0
    ci_failed, hook_blocks, checks_run = Counter(), Counter(), Counter()
    for f in sessions(root):
        in_repo, last_edit, last_check, i = False, -1, -1, 0
        for line in open(f, encoding="utf-8", errors="replace"):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            cwd = r.get("cwd") or ""
            in_repo = in_repo or cwd == str(root) or cwd.startswith(prefix)
            c = (r.get("message") or {}).get("content")
            for b in c if isinstance(c, list) else []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_use":
                    i += 1
                    inp = b.get("input") or {}
                    cmd = str(inp.get("command") or "")
                    if foreign(cmd, cwd, root):
                        continue
                    if b.get("name") in ("Edit", "Write", "MultiEdit") or re.search(r"python3?\s+-\s*<<.*\.(replace|write)\(", cmd, re.S):
                        last_edit = i
                    if b.get("name") == "Bash":
                        if CHECK.search(cmd):
                            last_check = i
                            for k in kinds_of(cmd):
                                checks_run[k] += 1
                        if COMMIT.search(cmd):
                            commits += 1
                            unchecked += last_edit > last_check
                            noverify += "--no-verify" in cmd
                if b.get("type") == "tool_result":
                    t = b.get("content") if isinstance(b.get("content"), str) else json.dumps(b.get("content"))
                    for m in FAILED.finditer(t or ""):
                        for job in re.split(r"[,\s]+", m.group(1).strip()):
                            if job and not job.isdigit() and len(job) > 2:
                                ci_failed[job] += 1
                    if b.get("is_error") and re.search(r"\bhook\b", t or "", re.I):
                        hook_blocks[(t or "").strip().splitlines()[0][:90]] += 1
        n += in_repo
    return {"sessions": n, "commits": commits, "commitsWithoutCheck": unchecked, "noVerify": noverify,
            "checksRun": dict(checks_run), "ciFailedJobs": dict(ci_failed.most_common(8)),
            "hookBlocks": dict(hook_blocks.most_common(5))}


def merge_enforced(root):
    """Whether a red pipeline stops the merge at all: without this, every blocking job is a suggestion."""
    try:
        url = subprocess.run(["git", "-C", str(root), "remote", "get-url", "origin"],
                             capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"gitlab\.com[:/](.+?)(?:\.git)?$", url)
    if m:
        try:
            out = subprocess.run(["glab", "api", "projects/" + m.group(1).replace("/", "%2F")],
                                 capture_output=True, text=True, timeout=20).stdout
            return {"host": "gitlab", "pipelineMustSucceed": json.loads(out).get("only_allow_merge_if_pipeline_succeeds")}
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
    m = re.search(r"github\.com[:/](.+?)(?:\.git)?$", url)
    if m:
        try:
            r = subprocess.run(["gh", "api", f"repos/{m.group(1)}/branches/main/protection"],
                               capture_output=True, text=True, timeout=20)
            return {"host": "github", "pipelineMustSucceed": r.returncode == 0 and "required_status_checks" in r.stdout}
        except (OSError, subprocess.SubprocessError):
            return None
    return None


def audit(root, files):
    jobs, hooks, cmds = ci_jobs(files), local_gates(files), commands(files)
    ladder = []
    for kind, _ in KINDS:
        ladder.append({
            "kind": kind,
            "local": [c for c, ks in cmds.items() if kind in ks][:3],
            "hook": [h["where"] for h in hooks if kind in h["kinds"]],
            # The CI columns are what a merge request runs; a scheduled or default-branch job gates no merge.
            "ciBlocking": [j["name"] for j in jobs if kind in j["kinds"] and j["blocking"] and not j["offMR"]],
            "ciAdvisory": [j["name"] for j in jobs if kind in j["kinds"] and not j["blocking"] and not j["offMR"]],
            "ciOffMR": [f"{j['name']} ({j['offMR']})" for j in jobs if kind in j["kinds"] and j["offMR"]],
        })
    return {"root": str(root), "ladder": ladder, "ciJobs": jobs, "hooks": hooks,
            "mergeEnforced": merge_enforced(files), **compliance(root),
            **friction(root, files, lambda cmd, cwd: foreign(cmd, cwd, root), hooks, jobs)}


def print_report(rep):
    print(f"{rep['root']}\n{rep['sessions']} sessions\n")
    print("The ladder (where each rung runs):")
    print(f"  {'rung':<12} {'local command':<34} {'hook':<26} {'CI blocks':<22} CI advisory")
    for r in rep["ladder"]:
        cell = lambda xs, w: (", ".join(xs) or "-")[:w]
        print(f"  {r['kind']:<12} {cell(r['local'], 34):<34} {cell(r['hook'], 26):<26} {cell(r['ciBlocking'], 22):<22} {cell(r['ciAdvisory'], 30)}")
    missing = [r["kind"] for r in rep["ladder"] if not (r["local"] or r["hook"] or r["ciBlocking"] or r["ciAdvisory"] or r["ciOffMR"])]
    if missing:
        print(f"  nowhere: {', '.join(missing)}")
    for r in rep["ladder"]:
        if r["ciOffMR"] and not (r["ciBlocking"] or r["ciAdvisory"]):
            print(f"  {r['kind']} off merge requests: CI runs it only in {', '.join(r['ciOffMR'])}, none on merge requests")
    for j in rep["ciJobs"]:
        if j.get("formatters"):
            print(f"  format in {j['name']}: its `golangci-lint run` also fails on {', '.join(j['formatters'].split())}, enabled under formatters: in the golangci config")
        if j.get("golangciBudget"):
            print(f"  budget in {j['name']}: its `golangci-lint run` also fails on {', '.join(j['golangciBudget'].split())}, enabled under linters: in the golangci config")
        if j.get("compiles") and j["blocking"]:
            print(f"  build in {j['name']}: its `{j['compiles']}` fails on a compile error in any package, cmd/ included, so a `go build` job would add only linking")
        for f in j.get("followed") or []:
            print(f"  in {j['name']}: {f}")
    me = rep["mergeEnforced"]
    if me is None:
        print("Merge enforcement: unknown (no gitlab/github remote, or no glab/gh login)")
    elif me["pipelineMustSucceed"]:
        print(f"Merge enforcement: a red pipeline blocks the merge ({me['host']})")
    else:
        print(f"Merge enforcement: OFF - a red pipeline does not stop the merge ({me['host']}), so 'CI blocks' blocks nothing")
    print(f"\nCommits: {rep['commits']}, of which {rep['commitsWithoutCheck']} with no lint/typecheck/test run since the last edit; --no-verify: {rep['noVerify']}")
    print(f"Checks run by sessions: {', '.join(f'{k} {v}' for k, v in rep['checksRun'].items()) or 'none'}")
    if rep["ciFailedJobs"]:
        print(f"CI failures the sessions saw, by job: {', '.join(f'{k} {v}' for k, v in rep['ciFailedJobs'].items())}")
    if rep["hookBlocks"]:
        print("Hooks that stopped a tool call:")
        for t, v in rep["hookBlocks"].items():
            print(f"  {v:>4}x  {t}")
    print_friction(rep)


if __name__ == "__main__":
    argv = sys.argv[1:]
    # Sessions are keyed by the main checkout; files are read where the skill runs, which is current.
    files = Path(next((a for a in argv if not a.startswith("--")), os.getcwd())).resolve()
    rep = audit(main_checkout(files), files)
    if "--json" in argv:
        print(json.dumps(rep, indent=2))
    else:
        print_report(rep)
