"""Find npm / pnpm / Yarn commands in a shell command line that install, add, update, or download-and-run packages.
Pure parsing (no I/O, nothing executed). Deliberately over-approximates: when unsure, a command is reported so the developer is asked.
Known limits (cannot be parsed from the command text): shell variables/aliases/functions standing in for the tool, `npm run <script>`
whose script installs, scripts or Makefiles, `curl | sh`, encoded commands, tools other than npm/pnpm/Yarn (bun, deno)."""
import os, re, shlex

ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
TOOLS = {"npm": "npm", "pnpm": "pnpm", "yarn": "yarn", "yarnpkg": "yarn", "npx": "npx", "pnpx": "npx"}
RUNNERS = {"npm-cli.js": "npm", "npx-cli.js": "npx", "pnpm.cjs": "pnpm", "pnpm.js": "pnpm", "yarn.js": "yarn", "yarn.cjs": "yarn"}
WRAPPERS = {"sudo", "doas", "env", "command", "exec", "time", "nice", "nohup", "builtin", "corepack", "stdbuf", "xargs", "timeout", "ionice", "setsid",
            "caffeinate", "arch", "watch", "eval", "node", "nodejs", "then", "do", "else", "elif", "if", "while", "until", "!"}
INNER = re.compile(r"""(?:^|[\s;&|(`])(?:ba|z|da|k)?sh\s+(?:-\w+\s+)*?-\w*c\w*\s+(["'])(.*?)\1|\beval\s+(["'])(.*?)\3""", re.S)

INSTALL = {"npm": {"i", "in", "ins", "inst", "insta", "instal", "install", "isnt", "isnta", "isntal", "isntall", "add", "it", "install-test", "cit", "install-ci-test",
                   "update", "up", "upgrade", "udpate"},
           "pnpm": {"i", "install", "add", "update", "up", "upgrade", "install-test", "it"},
           "yarn": {"install", "add", "up", "upgrade", "upgrade-interactive", "global"}}
UPDATE = {"update", "up", "upgrade", "udpate", "upgrade-interactive"}
FROZEN = {"npm": {"ci", "clean-install", "ic", "install-clean", "isntall-clean"}, "pnpm": set(), "yarn": set()}
EXEC = {"npm": {"exec", "x", "create", "init"}, "pnpm": {"dlx", "create"}, "yarn": {"dlx", "create"}}
SAFE = {"run", "run-script", "rum", "urn", "test", "t", "tst", "start", "stop", "restart", "ls", "list", "la", "ll", "view", "v", "info", "show", "audit", "outdated",
        "why", "explain", "pack", "publish", "config", "help", "version", "store", "rebuild", "rb", "workspaces", "node", "whoami", "login", "logout", "cache"}
FROZEN_FLAGS = {"--frozen-lockfile", "--immutable", "--frozen-lockfile=true", "--immutable=true"}
HELP_FLAGS = {"--version", "-v", "-V", "--help", "-h"}
VALUE_FLAGS = {"npm": {"--prefix", "--workspace", "-w", "--registry", "--userconfig", "--globalconfig", "--cache", "--loglevel", "--tag", "--otp", "--omit", "--include", "--save-prefix",
                       "--before", "--scope", "--location", "--lockfile-version", "--fetch-retries", "--install-strategy", "--audit-level", "--cafile", "--proxy", "--access"},
               "pnpm": {"-C", "--dir", "--filter", "-F", "--registry", "--reporter", "--loglevel", "--store-dir", "--tag", "--config", "--workspace-concurrency", "--cache-dir", "--use-node-version"},
               "yarn": {"--cwd", "--registry", "--network-timeout", "--modules-folder", "--cache-folder", "--mutex", "--proxy", "--https-proxy", "--link-folder", "--global-folder", "--prefix"},
               "npx": {"--registry", "--cache", "--userconfig", "--loglevel", "-c", "--call", "--prefix", "--workspace", "-w"}}
PKG_FLAGS = {"-p", "--package"}
BOOL_FLAGS = {"-D", "--save-dev", "-E", "--save-exact", "-g", "--global", "-S", "--save", "-O", "--save-optional", "-P", "--save-prod", "--legacy-peer-deps", "--force", "-f", "--no-save",
              "--ignore-scripts", "--prefer-offline", "--production", "--prod", "-W", "--workspace-root", "-r", "--recursive", "--dev", "--exact", "--optional", "--peer", "--no-audit", "--no-fund",
              "--silent", "-s", "-q", "--quiet", "-y", "--yes", "--offline", "--latest", "-L", "-i", "--interactive", "--no-install", "--no", "--verbose", "-d", "--json", "--dry-run", "--tilde", "-T", "--caret"}
NAME = r"(?:@[A-Za-z0-9~][\w.~-]*/)?[A-Za-z0-9~][\w.~-]*"
FULL_VERSION = re.compile(r"^\d+\.\d+\.\d+(?:[-+][\w.+-]*)?$")


def _base(tok):
    b = os.path.basename(tok.replace("\\", "/")).lower()
    return re.sub(r"\.(cmd|exe|ps1|bat)$", "", b)


def _tool(tok):
    b = _base(tok).split("@")[0]                        # corepack: pnpm@9 / yarn@4
    return TOOLS.get(b) or RUNNERS.get(b)


def _tokens(seg):
    try:
        toks = shlex.split(seg)
    except ValueError:
        toks = [t.strip("'\"") for t in seg.split()]
    out, skip = [], False
    for t in toks:                                     # drop redirections: > file, 2>&1, < file
        if skip:
            skip = False
        elif re.match(r"^\d*[<>]{1,2}$", t):
            skip = True
        elif not re.match(r"^\d*[<>]", t):
            out.append(t)
    return out


def _segments(cmd, depth=0):
    segs = []
    if depth < 3:
        for m in INNER.finditer(cmd):
            segs += _segments(m.group(2) or m.group(4) or "", depth + 1)
    flat = re.sub(r"\$\(|`|[(){}]", ";", cmd)
    segs += [p for p in re.split(r"&&|\|\||[;|&\n]", flat) if p.strip()]
    return segs


def parse_spec(tok, ambiguous=False):
    """-> {'raw','name','version','requested','registry','ambiguous'} for one package argument."""
    raw = tok
    t = tok
    if "@npm:" in t:                                   # alias: foo@npm:real@1.2.3 / foo@npm:real
        t = t.split("@npm:", 1)[1]
    elif t.startswith("npm:"):
        t = t[4:]
    m = re.match(r"^(%s)(?:@(.+))?$" % NAME, t)
    nonreg = (not m) or re.match(r"^(\.|~|/|[A-Za-z]+:)", t) or t.endswith((".tgz", ".tar.gz", ".git")) or ("/" in t and not t.startswith("@"))
    if nonreg:
        return {"raw": raw, "name": None, "version": None, "requested": None, "registry": False, "ambiguous": ambiguous}
    req = m.group(2)
    return {"raw": raw, "name": m.group(1), "version": req if req and FULL_VERSION.match(req) else None, "requested": req, "registry": True, "ambiguous": ambiguous}


def _analyze(tool, args):
    """-> {'tool','mode','specs'} or None when this invocation does not install/update/download anything."""
    vflags = VALUE_FLAGS.get(tool, set())
    items, flags, pkg_flag_vals, i, prev_unknown = [], set(), [], 0, False
    while i < len(args):
        t = args[i]
        if t.startswith("-") and len(t) > 1 and t != "--":
            name = t.split("=", 1)[0]
            flags.add(t if "=" in t else name)
            if name in PKG_FLAGS:
                v = t.split("=", 1)[1] if "=" in t else (args[i + 1] if i + 1 < len(args) else None)
                if v:
                    pkg_flag_vals.append(v)
                i += 0 if "=" in t else 1
                prev_unknown = False
            elif "=" in t:
                prev_unknown = False
            elif name in vflags:
                i += 1
                prev_unknown = False
            else:
                prev_unknown = name not in BOOL_FLAGS
        elif t != "--":
            items.append((t, prev_unknown))
            prev_unknown = False
        i += 1
    if flags & HELP_FLAGS and not items:
        return None
    frozen = bool(flags & FROZEN_FLAGS)
    specs_of = lambda toks: [parse_spec(x, amb) for x, amb in toks]

    if tool == "npx":
        if flags & {"--no-install", "--no"}:
            return None
        specs = [parse_spec(v) for v in pkg_flag_vals] + (specs_of(items[:1]) if items and not pkg_flag_vals else [])
        return {"tool": tool, "mode": "exec", "specs": specs}

    known = INSTALL[tool] | FROZEN[tool] | EXEC[tool] | SAFE
    k = None
    j = 0
    while j < len(items):
        w = items[j][0]
        if w in ("workspace", "workspaces") and tool == "yarn":
            j += 2 if w == "workspace" else 1
            continue
        if w in known:
            k = j
            break
        j += 1
    word = items[k][0] if k is not None else None
    rest = items[k + 1:] if k is not None else items
    if word in SAFE or word in FROZEN[tool]:
        return None
    if word in EXEC[tool]:
        if word == "init" and not rest and not pkg_flag_vals:
            return None
        if word in ("create", "init"):
            first = rest[0][0] if rest else None
            nm = first if first is None or first.startswith("@") or first.startswith("create-") else "create-" + first
            specs = [parse_spec(nm, rest[0][1])] if first else []
            return {"tool": tool, "mode": "exec", "specs": specs}
        return {"tool": tool, "mode": "exec", "specs": [parse_spec(v) for v in pkg_flag_vals] + specs_of(rest[:1] if not pkg_flag_vals else [])}
    if word in INSTALL[tool]:
        specs = specs_of(rest)
        if word == "global" and tool == "yarn":
            nxt = rest[0][0] if rest else ""
            if nxt in ("list", "bin", "dir"):
                return None
            specs = specs_of(rest[1:])
        if frozen and not specs:
            return None
        upd = word in UPDATE or (tool == "yarn" and word == "global" and rest and rest[0][0] in UPDATE)
        return {"tool": tool, "mode": ("update" if specs else "update-all") if upd else ("add" if specs else "install-all"), "specs": specs}
    if tool == "yarn" and word is None and not [x for x in items]:       # bare `yarn` / `yarn --cwd x` = install
        return None if frozen else {"tool": tool, "mode": "install-all", "specs": []}
    return None


def find_installs(command, _depth=0):
    """All install-like invocations in `command`. [] means the command does not install, add, update or download-and-run packages."""
    found = []
    for seg in _segments(command or ""):
        toks = _tokens(seg)
        i = 0
        while i < len(toks) and ASSIGN.match(toks[i]):
            i += 1
        if i >= len(toks):
            continue
        idx = None
        if _tool(toks[i]):
            idx = i
        elif _base(toks[i]) in WRAPPERS:
            idx = next((j for j in range(i + 1, len(toks)) if _tool(toks[j])), None)
        if idx is None:
            continue
        res = _analyze(_tool(toks[idx]), toks[idx + 1:])
        if res:
            res["segment"] = seg.strip()[:200]
            found.append(res)
    return found
