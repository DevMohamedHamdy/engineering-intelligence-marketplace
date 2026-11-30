"""Package security review — shared parsing: request routing, manifests, lockfiles, sanitizing. Stdlib only, never runs a package manager."""
import glob, json, os, re, unicodedata

PUBLIC_HOSTS = {"registry.npmjs.org", "registry.yarnpkg.com"}
LOCKFILES = ("package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock")
UNSUPPORTED = {"Podfile.lock": "CocoaPods", "Gemfile.lock": "RubyGems", "poetry.lock": "PyPI", "Pipfile.lock": "PyPI",
               "requirements.txt": "PyPI", "Cargo.lock": "crates.io", "composer.lock": "Packagist", "go.sum": "Go modules"}
SEMVER = re.compile(r"^\d+\.\d+\.\d+")
_STABLE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
NAME = r"(?:@[a-z0-9][\w.-]*/)?[a-z0-9][\w.-]*"

# ---- request routing ------------------------------------------------------------------------
_ALL_EN = re.compile(r"^(please )?(review|audit|check|scan) (all|every)( of)?( the)?( packages?| dependencies| deps| libs| libraries| modules)?$"
                     r"|^(full )?(dependency|package|dependencies|packages) (audit|review)$")
_ALL_AR = re.compile(r"^(راجع|افحص|دقق|فحص|مراجعه) (كل|جميع)( (ال)?(باكدجز|باكجات|باكج|حزم|حزمه|مكتبات|اعتماديات|dependencies|packages))?$")


def _norm(text):
    t = unicodedata.normalize("NFKC", text or "").lower()
    t = re.sub(r"[ً-ٟـ]", "", t).replace("ة", "ه")   # Arabic diacritics/tatweel; ta marbuta
    t = re.sub(r"[.!?؟،,;:\"'`]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def is_review_all(text):
    """True for 'review all (packages)' in English or Arabic — a full audit, never a package literally named 'all'."""
    t = _norm(text)
    return bool(_ALL_EN.match(t) or _ALL_AR.match(t))


def parse_update_request(text):
    """'review lodash@4.17.21' / 'update axios to 1.7.0' / 'check @scope/pkg' -> (name, version|None) or None."""
    t = re.sub(r"[`'\"]", "", text or "").strip()
    t = re.sub(r"^(please\s+)?(review|check|audit|update|upgrade|bump|install|add)\s+(the\s+)?(package\s+)?", "", t, flags=re.I)
    m = re.match(r"^(%s)(?:@([^\s@]+))?(?:\s+(?:to|->)\s+(?:v(?:ersion)?\s*)?(\d[\w.+-]*))?\s*$" % NAME, t, re.I)
    if not m:
        return None
    return m.group(1), (m.group(2) or m.group(3))


def behind_latest(locked, latest):
    """None, or (gap, text) when a stable `locked` version is older than the stable `latest`; gap is major|minor|patch.
    Prereleases and anything not plain x.y.z are never compared."""
    a, b = _STABLE.match(locked or ""), _STABLE.match(latest or "")
    if not (a and b):
        return None
    a, b = tuple(map(int, a.groups())), tuple(map(int, b.groups()))
    if a >= b:
        return None
    gap = "major" if a[0] < b[0] else "minor" if a[1] < b[1] else "patch"
    n = b[0] - a[0] if gap == "major" else b[1] - a[1] if gap == "minor" else b[2] - a[2]
    return gap, "Locked %s is %d %s version%s behind the registry's latest %s." % (locked, n, gap, "" if n == 1 else "s", latest)


# ---- output hygiene (registry/advisory text is untrusted data) -------------------------------
_SECRET = re.compile(r"(npm_[A-Za-z0-9]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|//[^\s/]+/:_authToken=\S+|(?i:bearer)\s+\S+|://[^/\s:@]+:[^/\s@]+@)")


def clean(value, limit=300):
    """Plain, single-line, bounded text safe to embed in a Markdown table; secrets masked."""
    s = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value))
    s = _SECRET.sub("[redacted]", s).replace("|", "\\|").replace("`", "'")
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= limit else s[:limit - 1] + "…"


# ---- manifests -------------------------------------------------------------------------------
def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def direct_dependencies(root):
    """{name: 'prod'|'dev'|'optional'|'peer'} from the root package.json and its workspaces."""
    manifests = [os.path.join(root, "package.json")]
    pkg = _read_json(manifests[0]) or {}
    ws = pkg.get("workspaces") or []
    ws = ws.get("packages", []) if isinstance(ws, dict) else ws
    for pat in ws:
        for d in glob.glob(os.path.join(root, pat)):
            if "node_modules" not in d and os.path.isfile(os.path.join(d, "package.json")):
                manifests.append(os.path.join(d, "package.json"))
    out = {}
    for mf in manifests:
        data = _read_json(mf) or {}
        for field, kind in (("dependencies", "prod"), ("devDependencies", "dev"), ("optionalDependencies", "optional"), ("peerDependencies", "peer")):
            for n in (data.get(field) or {}):
                if kind == "prod" or n not in out:
                    out[n] = kind
    return out


# ---- lockfiles --------------------------------------------------------------------------------
def _entry(name, version, resolved="", dev=False, optional=False, install=False, public=None):
    if public is None:
        host = re.match(r"^https?://([^/]+)/", resolved or "")
        public = (not resolved) or bool(host and host.group(1) in PUBLIC_HOSTS)
    public = public and bool(SEMVER.match(version or ""))
    return {"name": name, "version": version, "dev": dev, "optional": optional, "has_install_script": install, "public_registry": public}


def parse_npm_lock(data):
    out = []
    if isinstance(data.get("packages"), dict):                       # lockfile v2/v3
        for key, v in data["packages"].items():
            if not key or v.get("link") or "node_modules/" not in key:
                continue
            name = v.get("name") or key.rsplit("node_modules/", 1)[1]
            out.append(_entry(name, v.get("version", ""), v.get("resolved", ""), v.get("dev", False), v.get("optional", False), v.get("hasInstallScript", False)))
    else:                                                            # v1: nested "dependencies"
        def walk(deps):
            for name, v in (deps or {}).items():
                out.append(_entry(name, v.get("version", ""), v.get("resolved", ""), v.get("dev", False), v.get("optional", False)))
                walk(v.get("dependencies"))
        walk(data.get("dependencies"))
    return out


def parse_yarn_lock(text):
    out = []
    for block in re.split(r"\n\s*\n", text):
        lines = [l for l in block.splitlines() if l.strip() and not l.lstrip().startswith("#")]
        if not lines or not lines[0].endswith(":") or lines[0].startswith((" ", "__metadata")):
            continue
        spec = lines[0][:-1].split(",")[0].strip().strip('"')
        name = spec.rsplit("@", 1)[0] if spec.rfind("@") > 0 else spec
        name = re.sub(r"@npm:.*$", "", name) if "@npm:" in name else name
        ver = res = ""
        for l in lines[1:]:
            m = re.match(r"\s+version:?\s+\"?([^\"\s]+)\"?", l)
            ver = m.group(1) if m else ver
            m = re.match(r"\s+(?:resolved|resolution):?\s+\"?([^\"\s]+)\"?", l)
            res = m.group(1) if m else res
        if ver and "@workspace:" not in res:
            berry = bool(res) and "://" not in res          # yarn berry "resolution: name@npm:1.2.3"
            out.append(_entry(name, ver, "" if berry else res, public=res.startswith(name + "@npm:") if berry else None))
    return out


def parse_pnpm_lock(text):
    out, in_pkgs, cur = [], False, None
    for line in text.splitlines():
        if re.match(r"^\S", line):
            in_pkgs = line.startswith("packages:")
            cur = None
            continue
        if not in_pkgs:
            continue
        m = re.match(r"^  ['\"]?/?([^'\":\s][^'\":]*?)['\"]?:\s*$", line)
        if m:
            key = re.sub(r"\(.*$", "", m.group(1))
            if "@" in key[1:]:
                name, ver = key.rsplit("@", 1)
            elif "/" in key:                                         # pnpm v5: /name/1.2.3
                name, ver = key.rsplit("/", 1)
            else:
                continue
            cur = _entry(name, ver)
            out.append(cur)
        elif cur is not None:
            if re.search(r"\btarball:|\btype: git|\brepo:", line):
                cur["public_registry"] = False
            if re.match(r"^\s+dev: true", line):
                cur["dev"] = True
            if re.match(r"^\s+optional: true", line):
                cur["optional"] = True
            if re.match(r"^\s+requiresBuild: true", line):
                cur["has_install_script"] = True
    return out


def load_dependency_set(root):
    """Everything the lockfile pins, deduplicated, tagged direct/transitive. Returns {entries, lockfile, unsupported, errors}."""
    direct = direct_dependencies(root)
    res = {"entries": [], "lockfile": None, "unsupported": [], "errors": []}
    for lf in LOCKFILES:
        path = os.path.join(root, lf)
        if not os.path.isfile(path):
            continue
        try:
            if lf.endswith(".json"):
                raw = parse_npm_lock(_read_json(path) or {})
            else:
                with open(path, encoding="utf-8") as f:
                    text = f.read()
                raw = parse_yarn_lock(text) if lf == "yarn.lock" else parse_pnpm_lock(text)
        except (OSError, UnicodeDecodeError) as e:
            res["errors"].append("%s: unreadable (%s)" % (lf, type(e).__name__))
            continue
        res["lockfile"] = lf
        seen = {}
        for e in raw:
            if not e["name"] or (e["name"], e["version"]) in seen:
                continue
            kind = direct.get(e["name"])
            e["kind"] = ("direct-" + kind) if kind else "transitive"
            e["scope"] = "dev" if e["dev"] else "optional" if e["optional"] else "prod"
            seen[(e["name"], e["version"])] = e
        res["entries"] = sorted(seen.values(), key=lambda e: (e["name"], e["version"]))
        break
    if not res["lockfile"]:
        res["errors"].append("no supported lockfile (%s) found in %s" % (", ".join(LOCKFILES), root))
    for fn, eco in UNSUPPORTED.items():
        if os.path.isfile(os.path.join(root, fn)):
            res["unsupported"].append({"file": fn, "ecosystem": eco})
    return res
