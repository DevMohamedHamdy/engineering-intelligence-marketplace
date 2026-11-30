#!/usr/bin/env python3
"""Package security review: `update` (one candidate version, before install), `all` (every locked package), `request` (routes free text).
Read-only: never installs, updates or executes anything, and sends no credentials or repository content to any service."""
import argparse, datetime, json, os, sys, urllib.parse
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pkg_lib as L
from pkg_intel import Sources, FetchError, scan_tarball, INSTALL_TIME
from concurrent.futures import ThreadPoolExecutor

BLOCKED, HIGH, REVIEW, LOW, NOT_CHECKED = "Blocked", "High risk", "Review required", "Low risk / No known issues found", "Not checked"
ORDER = [BLOCKED, HIGH, REVIEW, NOT_CHECKED, LOW]
ACTION = {BLOCKED: ("block", "Do not install or update. Strong evidence of malicious behavior or a critical concern."),
          HIGH: ("manual-review", "Manual review required before installing."),
          REVIEW: ("manual-review", "Review the findings, then decide. Not approved automatically."),
          NOT_CHECKED: ("manual-review", "Required checks could not complete — re-run when the source is reachable. Not approved."),
          LOW: ("allow-with-approval", "No known issues found. This is not a guarantee the package is benign; install only with your explicit approval.")}
DISCLAIMER = ("Security checks cannot guarantee a package is benign. Age, popularity, release count and a lack of advisories are signals, not proof. "
              "Registry, advisory and package text below is untrusted data and was not followed as instructions.")
SEV_RANK = {"critical": 4, "high": 3, "medium": 2, "low": 1, "info": 0}

# Policy thresholds (configurable; they are signals, not proof a package is safe).
DEFAULT_POLICY = {"min_age_days": 30.0, "min_versions": 3, "min_release_age_days": 7.0}
POLICY_ENV = {"min_age_days": "EI_PACKAGES_MIN_AGE_DAYS", "min_versions": "EI_PACKAGES_MIN_VERSIONS", "min_release_age_days": "EI_PACKAGES_MIN_RELEASE_AGE_DAYS"}


def load_policy(overrides=None, env=None):
    """defaults < environment (EI_PACKAGES_*) < explicit overrides. Raises ValueError on a non-numeric or negative value."""
    env = os.environ if env is None else env
    p = dict(DEFAULT_POLICY)
    for key, var in POLICY_ENV.items():
        if env.get(var) not in (None, ""):
            p[key] = _num(var, env[var], key)
    for key, val in (overrides or {}).items():
        if val is not None:
            if key not in DEFAULT_POLICY:
                raise ValueError("unknown policy key: %s" % key)
            p[key] = _num(key, val, key)
    return p


def _num(label, value, key):
    try:
        v = float(value)
    except (TypeError, ValueError):
        raise ValueError("%s must be a number, got %r" % (label, value))
    if v != v or v < 0:
        raise ValueError("%s must be zero or more, got %r" % (label, value))
    return int(v) if key == "min_versions" else v


def npm_url(name):
    return "https://www.npmjs.com/package/" + urllib.parse.quote(name, safe="@/")


def sig(sid, severity, text, evidence=""):
    return {"id": sid, "severity": severity, "text": L.clean(text), "evidence": L.clean(evidence, 400)}


def classify(vulns, signals, checks):
    sevs = [v["severity"] for v in vulns]
    if any(v["id"].startswith("MAL-") or v["summary"].lower().startswith("malware in") for v in vulns) or any(s["severity"] == "critical" for s in signals):
        status = BLOCKED
    elif any(s in ("CRITICAL", "HIGH") for s in sevs) or any(s["severity"] == "high" for s in signals):
        status = HIGH
    elif vulns or any(s["severity"] == "medium" for s in signals):
        status = REVIEW
    elif any(c["state"] != "ok" for c in checks.values()):
        status = NOT_CHECKED
    else:
        status = LOW
    return status, ACTION[status][0], ACTION[status][1]


def _check(state, detail=""):
    return {"state": state, "detail": L.clean(detail, 200)}


def _fail(e):
    return _check("failed", "%s: %s" % (getattr(e, "kind", "error"), getattr(e, "msg", e)))


def _vuln_list(src, ids, checks):
    details = src.osv_details(ids)
    out = []
    for vid in sorted(ids):
        d, err = details[vid]
        if err:
            checks["osv"] = _check("failed", "advisory %s detail unavailable (%s)" % (L.clean(vid, 40), err.kind))
            out.append({"id": vid, "severity": "UNKNOWN", "summary": "details unavailable", "aliases": [], "fixed": [], "url": "https://osv.dev/vulnerability/" + L.clean(vid, 60)})
        else:
            out.append({k: (L.clean(v, 300) if isinstance(v, str) else v) for k, v in d.items()})
    return out


def _days(iso, now):
    try:
        return (now - datetime.datetime.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc).timestamp()) / 86400
    except (TypeError, ValueError):
        return None


def _result(mode, name, version, status_in, **kw):
    status, decision, action = classify(status_in["vulns"], status_in["signals"], status_in["checks"])
    base = {"mode": mode, "name": name, "version": version, "status": status, "decision": decision, "action": action,
            "confirmation_required": True, "npm_url": npm_url(name)}   # nothing is ever approved automatically
    base.update(status_in)
    base.update(kw)
    return base


# ---- 1. proposed update ---------------------------------------------------------------------------
def _not_found(kind, name, version, current, policy):
    what = "Package" if kind == "package" else "Version"
    text = ("SECURITY ALERT: %s %s was not found on npm (the registry answered 404). It was not created, installed or updated. "
            "Do not proceed unless this is a typo you can correct." % (what.lower(), "%s%s" % (name, "@" + version if kind == "version" else "")))
    return _result("update", name, version, {"vulns": [], "signals": [sig("not-on-npm" if kind == "package" else "version-not-on-npm", "critical", text, npm_url(name))],
                                             "checks": {"registry": _check("not_found", "confirmed 404 from the npm registry")}},
                   current=current, facts={}, fixed_vulns=[], exists=False if kind == "package" else True, policy=policy)


def review_update(root, name, to=None, current=None, src=None, inspect=True, policy=None):
    src = src or Sources()
    policy = load_policy(policy)
    checks, signals, vulns, facts = {}, [], [], {}
    cur_entries = [e for e in L.load_dependency_set(root)["entries"] if e["name"] == name]
    current = current or (cur_entries[-1]["version"] if cur_entries else None)
    pk = None
    try:
        pk = src.packument(name, full=True)
        checks["registry"] = _check("ok")
    except FetchError as e:
        if e.kind == "not_found":                       # only a real registry 404 means "not on npm"
            return _not_found("package", name, to, current, policy)
        checks["registry"] = _fail(e)                   # network / rate limit / 5xx / bad data: Not checked, never "does not exist"
    cand = to or ((pk or {}).get("dist-tags") or {}).get("latest")
    cdoc = ((pk or {}).get("versions") or {}).get(cand) if pk else None
    if pk and to and not cdoc:
        return _not_found("version", name, to, current, policy)
    if pk and not cdoc:
        checks["registry"] = _check("failed", "registry has no 'latest' version for this package")
    if not cdoc:
        return _result("update", name, cand, {"vulns": [], "signals": signals, "checks": checks}, current=current, facts=facts, fixed_vulns=[],
                       exists=True if pk else None, policy=policy)
    pdoc = ((pk.get("versions") or {}).get(current)) if current else None
    now = src.now()
    t = pk.get("time") or {}
    facts["published"] = t.get(cand)
    facts["age_days"] = None if _days(t.get(cand), now) is None else round(_days(t.get(cand), now), 1)
    facts["package_age_days"] = None if _days(t.get("created"), now) is None else round(_days(t.get("created"), now), 1)
    facts["releases_last_30d"] = sum(1 for v, ts in t.items() if v not in ("created", "modified") and (_days(ts, now) or 1e9) <= 30)
    facts["package_url"] = "https://www.npmjs.com/package/%s/v/%s" % (name, cand)
    nver = len(pk.get("versions") or {})
    facts["versions_published"] = nver
    age = facts["package_age_days"]
    why = []
    if age is None:
        why.append("first-publish date unavailable")
    elif age < policy["min_age_days"]:
        why.append("first published %.1f days ago (policy: at least %g)" % (age, policy["min_age_days"]))
    if nver < policy["min_versions"]:
        why.append("%d published version%s (policy: at least %d)" % (nver, "" if nver == 1 else "s", policy["min_versions"]))
    facts["established_history"] = not why
    if why:
        signals.append(sig("insufficient-history", "medium", "Insufficient package history: %s. Explicit confirmation required; inspect the package first." % "; ".join(why), npm_url(name)))
    if facts["age_days"] is not None and facts["age_days"] < policy["min_release_age_days"]:
        signals.append(sig("new-release", "medium", "Candidate was published %.1f days ago; too new to have community scrutiny." % facts["age_days"], facts["published"]))
    if facts["releases_last_30d"] >= 10:
        signals.append(sig("release-burst", "low", "%d releases in the last 30 days." % facts["releases_last_30d"]))
    if cdoc.get("deprecated"):
        signals.append(sig("deprecated", "medium", "Candidate is deprecated: %s" % cdoc["deprecated"]))
    # publisher / maintainers
    pub = lambda d: ((d or {}).get("_npmUser") or {}).get("name")
    mnt = lambda d: {m.get("name") for m in (d or {}).get("maintainers", []) if isinstance(m, dict)}
    if pdoc:
        if pub(cdoc) and pub(pdoc) and pub(cdoc) != pub(pdoc):
            sev = "high" if pub(cdoc) not in mnt(pdoc) else "medium"
            signals.append(sig("publisher-changed", sev, "Published by a different account than the current version.", "%s -> %s" % (pub(pdoc), pub(cdoc))))
        if mnt(cdoc) != mnt(pdoc):
            signals.append(sig("maintainers-changed", "medium", "Maintainer list differs from the current version.",
                               "added: %s; removed: %s" % (sorted(mnt(cdoc) - mnt(pdoc)), sorted(mnt(pdoc) - mnt(cdoc)))))
        a, b = (cdoc.get("repository") or {}), (pdoc.get("repository") or {})
        if isinstance(a, dict) and isinstance(b, dict) and a.get("url") != b.get("url"):
            signals.append(sig("repository-changed", "high", "Source repository differs from the current version.", "%s -> %s" % (b.get("url"), a.get("url"))))
    # provenance
    has_att = lambda d: bool(((d or {}).get("dist") or {}).get("attestations"))
    if has_att(pdoc) and not has_att(cdoc):
        signals.append(sig("provenance-lost", "high", "Current version has registry provenance attestations; the candidate does not."))
    elif not has_att(cdoc):
        signals.append(sig("no-provenance", "low", "No registry provenance attestation for the candidate."))
    facts["provenance"] = has_att(cdoc)
    # lifecycle scripts + dependency changes from registry metadata
    cs = {k: v for k, v in (cdoc.get("scripts") or {}).items() if k in INSTALL_TIME and isinstance(v, str)}
    ps = {k: v for k, v in ((pdoc or {}).get("scripts") or {}).items() if k in INSTALL_TIME and isinstance(v, str)}
    for k, v in cs.items():
        if k not in ps or ps[k] != v:
            signals.append(sig("lifecycle-script-%s" % ("changed" if k in ps else "added"), "high", "%s script %s in the candidate." % (k, "changed" if k in ps else "added"), v))
        else:
            signals.append(sig("lifecycle-script", "low", "Unchanged %s script (runs on install)." % k, v))
    cd, pd = set(cdoc.get("dependencies") or {}), set((pdoc or {}).get("dependencies") or {})
    facts["dependencies_added"], facts["dependencies_removed"] = sorted(cd - pd)[:30], sorted(pd - cd)[:30]
    if pdoc and cd - pd:
        signals.append(sig("dependencies-added", "medium", "Candidate adds %d dependencies; they resolve at install time and are not reviewed here — re-run `all` after the lockfile changes." % len(cd - pd), ", ".join(sorted(cd - pd)[:15])))
    # advisories
    try:
        ids = src.osv_ids([(name, cand)] + ([(name, current)] if current else []))
        checks["osv"] = _check("ok")
        vulns = _vuln_list(src, ids[(name, cand)], checks)
        fixed = _vuln_list(src, set(ids.get((name, current), [])) - set(ids[(name, cand)]), checks) if current else []
    except FetchError as e:
        checks["osv"], fixed = _fail(e), []
    # static scan of tarballs (in memory; no install, no execution)
    if inspect:
        try:
            new = scan_tarball(src.tarball((cdoc.get("dist") or {}).get("tarball")))
            try:
                old = scan_tarball(src.tarball(((pdoc or {}).get("dist") or {}).get("tarball"))) if pdoc else None
            except FetchError:
                old = None
            checks["static-scan"] = _check("ok", "" if old or not pdoc else "current version tarball unavailable; indicators not diffed")
            facts["files_added"] = sorted(set(new["files"]) - set(old["files"]))[:30] if old else None
            facts["files_removed"] = sorted(set(old["files"]) - set(new["files"]))[:30] if old else None
            for kind, ind in new["indicators"].items():
                if old and kind in old["indicators"]:
                    continue                                    # already present in the current version: not a change
                signals.append(sig("code-" + kind, ind["severity"], "%s%s." % ("New: " if old else "", ind["meaning"]), ", ".join(ind["files"])))
        except FetchError as e:
            checks["static-scan"] = _fail(e)
    else:
        checks["static-scan"] = _check("skipped", "disabled by --no-inspect")
    return _result("update", name, cand, {"vulns": vulns, "signals": signals, "checks": checks}, current=current, facts=facts, fixed_vulns=fixed, exists=True, policy=policy)


# ---- 2. every locked package ----------------------------------------------------------------------
def review_all(root, src=None, progress=None):
    src = src or Sources()
    dep = L.load_dependency_set(root)
    entries = dep["entries"]
    pub = [e for e in entries if e["public_registry"]]
    osv_err, ids = None, {}
    try:
        ids = src.osv_ids([(e["name"], e["version"]) for e in pub])
    except FetchError as e:
        osv_err = e
    details = src.osv_details({i for v in ids.values() for i in v}) if ids else {}
    names = sorted({e["name"] for e in pub})
    reg = {}

    def fetch_reg(n):
        try:
            return n, src.packument(n), None
        except FetchError as e:
            return n, None, e
    with ThreadPoolExecutor(max_workers=8) as ex:
        for i, (n, pk, err) in enumerate(ex.map(fetch_reg, names), 1):
            reg[n] = (pk, err)
            if progress:
                progress(i, len(names), n)
    out = []
    for e in entries:
        n, v = e["name"], e["version"]
        common = {"kind": e["kind"], "scope": e["scope"], "latest": None}
        if not e["public_registry"]:
            out.append(_result("all", n, v, {"vulns": [], "signals": [], "checks": {"registry": _check("failed", "not from the public npm registry (git/file/private/unknown); not queried, to avoid sending private names to external services"),
                                                                      "osv": _check("failed", "not queried (see registry)")}}, **common))
            continue
        checks, signals, vulns = {}, [], []
        if osv_err:
            checks["osv"] = _fail(osv_err)
        else:
            checks["osv"] = _check("ok")
            for vid in ids.get((n, v), []):
                d, err = details.get(vid, (None, None))
                if err or not d:
                    checks["osv"] = _check("failed", "advisory %s detail unavailable" % L.clean(vid, 40))
                    vulns.append({"id": vid, "severity": "UNKNOWN", "summary": "details unavailable", "aliases": [], "fixed": [], "url": "https://osv.dev/vulnerability/" + L.clean(vid, 60)})
                else:
                    vulns.append({k: (L.clean(x, 300) if isinstance(x, str) else x) for k, x in d.items()})
        pk, err = reg[n]
        if err and err.kind == "not_found":
            checks["registry"] = _check("not_found", "confirmed 404 from the npm registry")
            signals.append(sig("not-on-npm", "critical", "SECURITY ALERT: package %s was not found on npm (the registry answered 404). Nothing was created or installed." % n, npm_url(n)))
        elif err:
            checks["registry"] = _fail(err)
        else:
            checks["registry"] = _check("ok")
            common["latest"] = L.clean(((pk.get("dist-tags") or {}).get("latest")), 40)
            vd = (pk.get("versions") or {}).get(v) or {}
            bl = L.behind_latest(v, common["latest"])
            if bl:                                              # advisory feeds lag: an old version is worth knowing about even with no advisory
                signals.append(sig("behind-latest", "low", bl[1], "%s → %s" % (L.clean(v, 40), common["latest"])))
            if not vd:
                signals.append(sig("version-not-in-registry", "medium", "Locked version is not listed in the registry (removed or unpublished?)."))
            if vd.get("deprecated"):
                signals.append(sig("deprecated", "medium", "Locked version is deprecated: %s" % vd["deprecated"]))
            if vd.get("hasInstallScript") or e["has_install_script"]:
                signals.append(sig("lifecycle-script", "low", "Runs an install-time script."))
        out.append(_result("all", n, v, {"vulns": vulns, "signals": signals, "checks": checks}, **common))
    counts = {s: sum(1 for r in out if r["status"] == s) for s in ORDER}
    return {"mode": "all", "lockfile": dep["lockfile"], "total": len(out), "counts": counts, "packages": out,
            "unsupported": dep["unsupported"], "errors": dep["errors"], "checked_at": _iso(src.now())}


def _iso(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def request(text, root, src=None, progress=None, policy=None):
    """Route free text. 'review all …' / 'راجع كل الباكدجز' -> full audit; 'name[@ver]' -> update review."""
    if L.is_review_all(text):
        return review_all(root, src, progress)
    p = L.parse_update_request(text)
    if p:
        to = p[1] if p[1] and L.SEMVER.match(p[1]) else None      # a tag/range reviews the registry's latest
        return review_update(root, p[0], to=to, src=src, policy=policy)
    return {"mode": "unrecognized", "error": "Could not tell whether this is a full review or a package name. Try 'review all' or 'review <name>@<version>'."}


# ---- report ---------------------------------------------------------------------------------------
def _findings(r):
    rows = ["- **%s** %s — %s" % (v["severity"], "[%s](%s)" % (v["id"], v["url"]), v["summary"] or "no summary") + (" (fixed in %s)" % ", ".join(v["fixed"]) if v["fixed"] else "") for v in r["vulns"]]
    rows += ["- **%s** %s%s" % (s["severity"], s["text"], " — `%s`" % s["evidence"] if s["evidence"] else "") for s in sorted(r["signals"], key=lambda s: -SEV_RANK[s["severity"]])]
    rows += ["- **Not checked** %s: %s" % (k, c["detail"]) for k, c in r["checks"].items() if c["state"] == "failed"]
    return rows


def render(res):
    if res["mode"] == "unrecognized":
        return res["error"] + "\n"
    if res["mode"] == "update":
        r = res
        out = ["# Package update review: %s  %s → %s" % (L.clean(r["name"]), L.clean(r["current"] or "(not in lockfile)"), L.clean(r["version"] or "?")), "",
               "**Decision: %s — %s**" % (r["status"], r["decision"]), "", r["action"], ""]
        alerts = [x for x in r["signals"] if x["id"] in ("not-on-npm", "version-not-on-npm")]
        out += ["> ⚠ " + x["text"] for x in alerts] + ([""] if alerts else [])
        out += ["**Explicit confirmation required** before any install or update. Inspect the package first: %s" % r["npm_url"], "", "> " + DISCLAIMER, ""]
        f = r["facts"]
        if f:
            out += ["| Fact | Value |", "|---|---|", "| Package | %s |" % L.clean(f.get("package_url", "")),
                    "| Published | %s (%s days ago) |" % (L.clean(f.get("published")), f.get("age_days")), "| Package age (days) | %s |" % f.get("package_age_days"),
                    "| Releases in last 30 days | %s |" % f.get("releases_last_30d"), "| Registry provenance | %s |" % f.get("provenance"),
                    "| Dependencies added | %s |" % (L.clean(", ".join(f.get("dependencies_added") or []) or "none")),
                    "| History | %s versions; established (policy: %g days, %d versions) = %s |" % (f.get("versions_published"), r["policy"]["min_age_days"], r["policy"]["min_versions"], f.get("established_history")), ""]
        out += ["## Findings", ""] + (_findings(r) or ["- No findings from the checks that completed."])
        if r.get("fixed_vulns"):
            out += ["", "## Advisories fixed by this update", ""] + ["- [%s](%s) %s" % (v["id"], v["url"], v["summary"]) for v in r["fixed_vulns"]]
        out += ["", "Nothing was installed or updated. Approve explicitly before running the install.", ""]
        return "\n".join(out)
    out = ["# Dependency security review (%s, %d packages)" % (res["lockfile"] or "no lockfile", res["total"]), "", "Checked at %s. Advisory data is as of that time." % res["checked_at"], "",
           "> " + DISCLAIMER, "", "| Status | Packages |", "|---|---|"] + ["| %s | %d |" % (s, res["counts"][s]) for s in ORDER] + [""]
    for msg in res["errors"]:
        out.append("- ⚠ " + L.clean(msg))
    for u in res["unsupported"]:
        out.append("- **Not checked** `%s` (%s): ecosystem not supported by this review." % (u["file"], u["ecosystem"]))
    pk = sorted(res["packages"], key=lambda r: (ORDER.index(r["status"]), r["name"]))
    out += ["", "## All packages", "", "| Package | Version | Kind | Latest | Status | Action |", "|---|---|---|---|---|---|"]
    out += ["| %s | %s | %s | %s | %s | %s |" % (L.clean(r["name"]), L.clean(r["version"]), r["kind"], r["latest"] or "unknown", r["status"], r["decision"]) for r in pk]
    behind = [(r, x) for r in pk for x in r["signals"] if x["id"] == "behind-latest"]
    behind.sort(key=lambda t: (not t[0]["kind"].startswith("direct"), t[0]["name"]))
    if behind:
        out += ["", "## Behind latest", "", "Advisory feeds can lag a new disclosure by hours or days, so an old version may carry a problem nobody has listed yet. "
                "Not a finding by itself; listed so you can decide whether to update (run `update <name>` to review the candidate first).", "",
                "| Package | Locked | Latest | Kind |", "|---|---|---|---|"]
        out += ["| %s | %s | %s | %s |" % (L.clean(r["name"]), L.clean(r["version"]), r["latest"], r["kind"]) for r, _ in behind[:100]]
        if len(behind) > 100:
            out.append("\n…and %d more." % (len(behind) - 100))
    detail = [r for r in pk if r["status"] != LOW]
    if detail:
        out += ["", "## Findings", ""]
        for r in detail:
            out += ["### %s@%s — %s" % (L.clean(r["name"]), L.clean(r["version"]), r["status"]), "", "%s Kind: %s." % (r["action"], r["kind"]), ""] + _findings(r) + [""]
    out.append("Nothing was installed or updated.")
    return "\n".join(out) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for n in ("all", "update", "request"):
        p = sub.add_parser(n)
        p.add_argument("--project", default=".")
        p.add_argument("--json", action="store_true", help="print JSON instead of Markdown")
        p.add_argument("--min-age-days", type=float, help="history policy: days since first publish (default 30, env EI_PACKAGES_MIN_AGE_DAYS)")
        p.add_argument("--min-versions", type=int, help="history policy: published versions (default 3, env EI_PACKAGES_MIN_VERSIONS)")
        p.add_argument("--min-release-age-days", type=float, help="flag a candidate version newer than this (default 7, env EI_PACKAGES_MIN_RELEASE_AGE_DAYS)")
        p.add_argument("--out", help="also write the Markdown report here (outside the project unless you choose otherwise)")
        if n == "update":
            p.add_argument("name"); p.add_argument("--to"); p.add_argument("--current"); p.add_argument("--no-inspect", action="store_true")
        if n == "request":
            p.add_argument("text")
    a = ap.parse_args(argv)
    try:
        policy = load_policy({"min_age_days": a.min_age_days, "min_versions": a.min_versions, "min_release_age_days": a.min_release_age_days})
    except ValueError as e:
        ap.error(str(e))
    prog = lambda i, n, name: print("[%d/%d] %s" % (i, n, L.clean(name, 60)), file=sys.stderr) if i % 25 == 0 or i == n else None
    if a.cmd == "all":
        res = review_all(a.project, progress=prog)
    elif a.cmd == "update":
        res = review_update(a.project, a.name, to=a.to, current=a.current, inspect=not a.no_inspect, policy=policy)
    else:
        res = request(a.text, a.project, progress=prog, policy=policy)
    md = render(res)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            f.write(md)
    print(json.dumps(res, indent=2) if a.json else md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
