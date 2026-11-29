"""Package security review — data sources: npm registry, OSV (GitHub Advisories + malicious-package feed), tarball static scan.
Everything returned by a source is untrusted data. Nothing here installs or executes a package; tarballs are read in memory only."""
import gzip, io, json, re, tarfile, time, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

ALLOWED_HOSTS = {"registry.npmjs.org", "api.osv.dev"}
MAX_TARBALL = 25 * 1024 * 1024
LIFECYCLE = ("preinstall", "install", "postinstall", "prepare", "prepack", "preuninstall", "postuninstall")
INSTALL_TIME = ("preinstall", "install", "postinstall")


class FetchError(Exception):
    def __init__(self, kind, msg):
        super().__init__(msg)
        self.kind, self.msg = kind, msg


def http_fetch(url, method="GET", body=None, headers=None, timeout=20, sleep=time.sleep):
    """Default fetcher: allow-listed https hosts only, no credentials ever attached, one retry on 429/5xx."""
    u = urllib.parse.urlparse(url)
    if u.scheme != "https" or u.hostname not in ALLOWED_HOSTS:
        raise FetchError("blocked", "host not allowed: %s" % (u.hostname or "?"))
    for attempt in (0, 1):
        req = urllib.request.Request(url, data=body, method=method, headers=dict(headers or {}, **{"User-Agent": "ei-packages-review"}))
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:                  # nosec - allow-listed host
                data = r.read(MAX_TARBALL + 1)
                if len(data) > MAX_TARBALL:
                    raise FetchError("too_large", "response exceeds %d bytes" % MAX_TARBALL)
                return data
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt == 0:
                try:
                    wait = min(float(e.headers.get("Retry-After", 1)), 5)
                except (TypeError, ValueError):
                    wait = 1
                sleep(wait)
                continue
            raise FetchError("rate_limited" if e.code == 429 else "not_found" if e.code == 404 else "http", "HTTP %d" % e.code)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise FetchError("network", type(e).__name__)
    raise FetchError("network", "unreachable")


class Sources:
    """Cached, thread-safe-enough (dict writes) access to registry + OSV. `fetch(url, method, body, headers) -> bytes`."""

    def __init__(self, fetch=http_fetch, now=time.time):
        self.fetch, self.now, self._c = fetch, now, {}
        self.started = now()

    def _get_json(self, key, url, **kw):
        if key in self._c:
            hit = self._c[key]
            if isinstance(hit, FetchError):
                raise hit
            return hit
        try:
            val = json.loads(self.fetch(url, **kw).decode("utf-8", "replace"))
        except FetchError as e:
            self._c[key] = e
            raise
        except ValueError:
            self._c[key] = FetchError("bad_data", "response was not valid JSON")
            raise self._c[key]
        self._c[key] = val
        return val

    def packument(self, name, full=False):
        url = "https://registry.npmjs.org/" + urllib.parse.quote(name, safe="@")
        h = {} if full else {"Accept": "application/vnd.npm.install-v1+json"}
        return self._get_json(("pk", name, full), url, headers=h)

    def osv_ids(self, pairs):
        """{(name, version): [vuln ids]} — raises FetchError if OSV cannot be queried at all."""
        out, pairs = {}, sorted(set(pairs))
        for i in range(0, len(pairs), 500):
            chunk = pairs[i:i + 500]
            body = json.dumps({"queries": [{"package": {"name": n, "ecosystem": "npm"}, "version": v} for n, v in chunk]}).encode()
            data = self._get_json(("osvb", tuple(chunk)), "https://api.osv.dev/v1/querybatch", method="POST", body=body,
                                  headers={"Content-Type": "application/json"})
            results = data.get("results") if isinstance(data, dict) else None
            if not isinstance(results, list) or len(results) != len(chunk):
                raise FetchError("bad_data", "unexpected OSV batch response")
            for (n, v), r in zip(chunk, results):
                out[(n, v)] = [x["id"] for x in (r or {}).get("vulns", []) if isinstance(x, dict) and "id" in x]
        return out

    def osv_detail(self, vid):
        d = self._get_json(("osv", vid), "https://api.osv.dev/v1/vulns/" + urllib.parse.quote(vid, safe=""))
        sev = str((d.get("database_specific") or {}).get("severity", "UNKNOWN")).upper()
        sev = {"MODERATE": "MEDIUM"}.get(sev, sev)
        fixed = sorted({e["fixed"] for a in d.get("affected", []) if (a.get("package") or {}).get("ecosystem") == "npm"
                        for r in a.get("ranges", []) for e in r.get("events", []) if "fixed" in e})
        return {"id": vid, "severity": sev if sev in ("CRITICAL", "HIGH", "MEDIUM", "LOW") else "UNKNOWN",
                "summary": d.get("summary") or "", "aliases": d.get("aliases", [])[:5], "fixed": fixed[:5],
                "url": "https://osv.dev/vulnerability/" + urllib.parse.quote(vid, safe="")}

    def osv_details(self, ids, workers=8):
        ids = sorted(set(ids))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            def one(i):
                try:
                    return i, self.osv_detail(i), None
                except FetchError as e:
                    return i, None, e
            return {i: (d, e) for i, d, e in ex.map(one, ids)}

    def tarball(self, url):
        u = urllib.parse.urlparse(url or "")
        if u.scheme != "https" or u.hostname != "registry.npmjs.org":
            raise FetchError("blocked", "tarball host not allowed")
        if ("tb", url) not in self._c:
            try:
                self._c[("tb", url)] = self.fetch(url)
            except FetchError as e:
                self._c[("tb", url)] = e
        v = self._c[("tb", url)]
        if isinstance(v, FetchError):
            raise v
        return v


# ---- static scan of a tarball (read in memory, never extracted, never executed) ----------------
TEXT_EXT = (".js", ".cjs", ".mjs", ".json", ".sh", ".ts", ".bat", ".ps1", ".node-gyp")
INDICATORS = [  # (kind, severity, regex, meaning)
    ("download-exec", "critical", r"(curl|wget)[^\n|;]{0,200}\|\s*(sh|bash|zsh)\b|powershell[^\n]{0,80}-e(nc|ncodedcommand)\b", "downloads and runs remote code"),
    ("credential-file", "high", r"\.npmrc|\.ssh/|id_rsa|\.aws/credentials|\.docker/config|/etc/passwd|\.git-credentials", "reads credential/secret files"),
    ("eval-decoded", "high", r"eval\s*\(\s*(atob|Buffer\.from|unescape|decodeURI)|new Function\s*\(\s*(atob|Buffer\.from)", "evaluates decoded payload"),
    ("obfuscation", "high", r"\b_0x[0-9a-f]{4,}\b|(?:\\x[0-9a-f]{2}){20,}", "obfuscated identifiers/strings"),
    ("blob", "medium", r"[A-Za-z0-9+/=]{600,}", "very long encoded string"),
    ("network", "medium", r"https?\.(request|get)\s*\(|\bfetch\s*\(|net\.connect|XMLHttpRequest|dns\.resolve|WebSocket\s*\(", "network access"),
    ("process-spawn", "medium", r"child_process|\bexecSync\s*\(|\bspawn(Sync)?\s*\(", "spawns processes"),
    ("env-access", "medium", r"process\.env\b", "reads environment variables"),
]
_RX = [(k, s, re.compile(rx, re.I if k == "credential-file" else 0), m) for k, s, rx, m in INDICATORS]


def scan_tarball(blob, max_files=3000, max_file=1024 * 1024):
    """-> {'files': {path: size}, 'scripts': {...}, 'indicators': {kind: {'severity','meaning','files':[...]}}, 'truncated': bool}"""
    res = {"files": {}, "scripts": {}, "indicators": {}, "truncated": False, "package_json": {}}
    try:
        raw = gzip.decompress(blob) if blob[:2] == b"\x1f\x8b" else blob
        tf = tarfile.open(fileobj=io.BytesIO(raw))
    except (OSError, tarfile.TarError, EOFError) as e:
        raise FetchError("bad_data", "tarball unreadable (%s)" % type(e).__name__)
    with tf:
        for i, m in enumerate(tf):
            if i >= max_files:
                res["truncated"] = True
                break
            path = m.name.split("/", 1)[-1]
            if not m.isreg() or path.startswith(("/", "..")) or ".." in path.split("/"):
                continue
            res["files"][path] = m.size
            if m.size > max_file or not path.lower().endswith(TEXT_EXT):
                continue
            text = (tf.extractfile(m).read() or b"").decode("utf-8", "replace")
            if path == "package.json":
                try:
                    res["package_json"] = json.loads(text)
                    res["scripts"] = {k: v for k, v in (res["package_json"].get("scripts") or {}).items() if k in LIFECYCLE and isinstance(v, str)}
                except ValueError:
                    pass
            for kind, sev, rx, meaning in _RX:
                if rx.search(text):
                    ind = res["indicators"].setdefault(kind, {"severity": sev, "meaning": meaning, "files": []})
                    if len(ind["files"]) < 5:
                        ind["files"].append(path)
    return res
