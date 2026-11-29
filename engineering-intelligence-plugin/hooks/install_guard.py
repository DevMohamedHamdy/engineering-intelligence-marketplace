"""EI package install guard (PreToolUse hook on Bash) — before npm / pnpm / Yarn install, add, update (or npx/dlx) runs, check the packages.

For every package named in the command: query the npm registry (exact name), check its history against the policy (first published
>= 30 days ago AND >= 3 published versions by default; configurable via EI_PACKAGES_MIN_AGE_DAYS / EI_PACKAGES_MIN_VERSIONS), and
check OSV advisories.
  * deny  — a confirmed npm 404 (package or version not on npm) or a Blocked result (malicious-package advisory). Never created or installed.
  * ask   — everything else, always: shows the status, the reasons and the exact npm URL. There is no "allow": an established package gets a
            lower risk status but installing it still needs the developer's confirmation here. Registry/network failures are "Not checked",
            never "does not exist".
Commands that install nothing (npm run, npm test, npm ci, --frozen-lockfile, --immutable …) are silent. Never installs, edits or fetches code.
Limits: sees only Claude's own Bash tool calls; if this hook crashes or times out the harness proceeds (fail-open). See skills/packages/SKILL.md.
"""
import functools, json, pathlib, sys, time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "skills" / "packages" / "scripts"))
import pkg_guard as G, pkg_review as R, pkg_lib as L  # noqa: E402
from pkg_intel import Sources, http_fetch  # noqa: E402

MAX_REVIEWS = 10
BUDGET_SECONDS = 40
HEAD = "EI package guard (advisory data as of now). This is not an approval and not a safety guarantee."


def _line(spec, res):
    if res["status"] == R.BLOCKED and any(s["id"] in ("not-on-npm", "version-not-on-npm") for s in res["signals"]):
        return "%s: BLOCKED. %s" % (spec["raw"], next(s["text"] for s in res["signals"] if s["id"] in ("not-on-npm", "version-not-on-npm")))
    reasons = [s["text"] for s in res["signals"] if s["severity"] != "low"] + ["%s %s" % (v["id"], v["severity"]) for v in res["vulns"]]
    failed = ["%s: %s" % (k, c["detail"]) for k, c in res["checks"].items() if c["state"] == "failed"]
    out = "%s@%s: %s" % (res["name"], res["version"] or "?", res["status"])
    if reasons:
        out += " | " + "; ".join(reasons[:4])
    if failed:
        out += " | Not checked: " + "; ".join(failed)
    return out + " | inspect: " + res["npm_url"]


def decide(event, src=None, policy=None, clock=time.monotonic):
    """-> None (not an install) or {'decision': 'ask'|'deny', 'reason': str}."""
    cmd = ((event.get("tool_input") or {}).get("command")) or ""
    installs = G.find_installs(cmd)
    if not installs:
        return None
    src = src or Sources(fetch=functools.partial(http_fetch, timeout=8))
    root = event.get("cwd") or "."
    policy = R.load_policy(policy)
    started, reviews, deny, lines = clock(), 0, False, []
    for ins in installs:
        what = {"add": "adds", "update": "updates", "install-all": "installs everything in package.json (can change the lockfile)",
                "update-all": "updates every dependency", "exec": "downloads and runs"}[ins["mode"]]
        lines.append("`%s` %s%s." % (ins["segment"], what, " (%s)" % ", ".join(s["raw"] for s in ins["specs"]) if ins["specs"] else ""))
        if not ins["specs"]:
            lines.append("  Nothing named, so nothing can be reviewed here; run `review all` afterwards.")
        for spec in ins["specs"]:
            if not spec["registry"]:
                lines.append("  %s: not from the npm registry (git/file/URL/tarball); cannot be reviewed here. Inspect the source yourself." % spec["raw"])
                continue
            if reviews >= MAX_REVIEWS or clock() - started > BUDGET_SECONDS:
                lines.append("  %s: not reviewed (limit reached): Not checked." % spec["raw"])
                continue
            reviews += 1
            res = R.review_update(root, spec["name"], to=spec["version"], src=src, inspect=False, policy=policy)
            if spec["requested"] and not spec["version"]:
                lines.append("  note: %s asks for '%s'; reviewed the registry's latest version, the resolved one may differ." % (spec["name"], L.clean(spec["requested"], 40)))
            not_on_npm = res["status"] == R.BLOCKED and any(s["id"] in ("not-on-npm", "version-not-on-npm") for s in res["signals"])
            if res["status"] == R.BLOCKED and not (not_on_npm and spec["ambiguous"]):
                deny = True
            elif not_on_npm:
                lines.append("  note: '%s' follows a flag the guard does not recognise; it may be that flag's value, not a package." % spec["raw"])
            lines.append("  " + _line(spec, res))
    head = HEAD + (" BLOCKED: not run." if deny else " Confirmation required.")
    return {"decision": "deny" if deny else "ask", "reason": head + "\n" + "\n".join(lines)}


def main(stdin=None, stdout=None, src=None):
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    try:
        out = decide(json.loads(stdin.read() or "{}"), src=src)
    except Exception as e:  # a broken check must never let an install through silently
        out = {"decision": "ask", "reason": "EI package guard could not run (%s) — nothing was verified." % type(e).__name__}
    if out:
        stdout.write(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": out["decision"],
                                                        "permissionDecisionReason": out["reason"]}}) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
