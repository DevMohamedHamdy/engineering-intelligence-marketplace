# Statuses and signals

| Status | Triggered by | Decision |
|---|---|---|
| Blocked | **registry 404** (package, or the requested version, confirmed not on npm); OSV `MAL-*` / "Malware in…" advisory; a critical code indicator (download-and-execute) | block |
| High risk | CRITICAL/HIGH advisory affecting the version; publisher or repository changed; provenance lost; lifecycle script added/changed; credential-file access, decoded `eval`, obfuscation | manual-review |
| Review required | **insufficient history** (first published < 30 days ago or < 3 published versions; configurable); any other advisory (medium/low/unknown); deprecated; release < 7 days old; maintainers changed; dependencies added; new network/process/env use | manual-review |
| Not checked | a required check failed and nothing worse was found (registry, OSV, tarball, private/git source) | manual-review |
| Low risk / No known issues found | every check completed, no finding above "low" | allow-with-approval (never automatic) |

A registry error that is not a 404 (network, 429, 5xx, malformed response) is never Blocked and never reported as "not found": it is Not checked. Every status, including Low, requires explicit confirmation before installing.

Precedence: Blocked > High > Review > Not checked > Low. A failed check is always listed in the findings even when a higher status wins.

Low-severity signals (behind latest, unchanged install script, no provenance, release burst) are shown but do not change the status. Static indicators are regex heuristics: evidence for a human to read, not a verdict. Indicators already present in the current version are not reported as changes.

Network: GET `registry.npmjs.org/<name>` (abbreviated for `all`, full for `update`) and tarballs from the same host; POST `api.osv.dev/v1/querybatch`, GET `api.osv.dev/v1/vulns/<id>`. One retry on 429/5xx (honors `Retry-After`, max 5 s). Responses are cached for the run only; each report prints its `Checked at` time and nothing is persisted, so stale advisory data is never presented as current.
