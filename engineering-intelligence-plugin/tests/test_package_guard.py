"""Install guard: command parsing (bypass variations) and the PreToolUse hook's deny / ask decisions."""
import io, json, pathlib, subprocess, sys, unittest

HERE = pathlib.Path(__file__).resolve().parent
PLUGIN = HERE.parent
sys.path.insert(0, str(HERE)); sys.path.insert(0, str(PLUGIN / "skills" / "packages" / "scripts")); sys.path.insert(0, str(PLUGIN / "hooks"))
import pkg_guard as G, pkg_review as R, install_guard as H  # noqa: E402
from test_packages import Fake, iso, osv, project, NPM_LOCK, I  # noqa: E402

INSTALLS = [
    "npm install lodash", "npm i -D lodash@4.17.21 @s/p", "npm add x", "npm isntall x", "npm in x", "npm install-test x", "npm update", "npm up lodash", "npm i", "npm install --save-dev x",
    "npm --prefix app i x", "npm --foo bar install x", "npm -g i x", "npm i x --force --legacy-peer-deps",
    "pnpm add x", "pnpm i x", "pnpm -C app add x", "pnpm --filter web add x", "pnpm -r add x", "pnpm update", "pnpm up x", "pnpm install", "pnpm dlx cowsay", "pnpm create vite", "pnpm install --frozen-lockfile=false",
    "yarn", "yarn install", "yarn add x", "yarn --cwd app add x", "yarn up x", "yarn upgrade", "yarn upgrade-interactive", "yarn global add x", "yarn dlx x", "yarn workspace web add x", "yarn create next-app", "yarnpkg add x",
    "npx cowsay", "npx -p cowsay cowsay hi", "npx -y create-react-app app", "npm exec x", "npm x x", "npm create vite", "npm init vite", "pnpx cowsay",
    "sudo npm i x", "sudo -u bob npm i x", "FOO=1 BAR=2 npm i x", "env CI=1 npm i x", "command npm i x", "exec npm i x", "/usr/local/bin/npm i x", "./node_modules/.bin/npm i x", "npm.cmd i x", "C:\\\\nodejs\\\\npm.cmd i x",
    "corepack pnpm add x", "corepack pnpm@9 add x", "corepack yarn add x", "NPM i x".lower(),
    "cd app && npm i x", "echo hi; npm i x", "true || npm i x", "(npm i x)", "{ npm i x; }", "$(npm i x)", "`npm i x`", "echo $(npm i x)", "false & npm i x", "ls | xargs npm i", "cd a\nnpm i x",
    "bash -c 'npm i x'", "sh -c \"cd a && npm i x\"", "zsh -lc 'npm i x'", "bash -ec \"npm i x\"", "eval 'npm i x'", "eval npm i x", "env bash -c 'npm i x'", "if true; then npm i x; fi", "for d in a b; do npm i x; done",
    "nohup npm i x &", "timeout 60 npm i x", "time npm i x", "xargs npm i", "npm i x > out.txt 2>&1", "npm i x | tee log", "node ./node_modules/npm/bin/npm-cli.js install x", "npm update lodash --save",
]
NOT_INSTALLS = [
    "npm run build", "npm test", "npm ls", "npm view lodash", "npm run install-deps", "npm ci", "npm clean-install", "npm --prefix app ci", "pnpm install --frozen-lockfile", "pnpm i --frozen-lockfile",
    "yarn install --immutable", "yarn --immutable", "yarn build", "yarn test", "yarn -v", "pnpm run dev", "pnpm exec jest", "pnpm build", "npx --no-install jest", "npm init", "npm init -y", "echo hello",
    "git commit -m \"npm install later\"", "ls node_modules", "which npm", "command -v npm", "npm audit", "npm outdated", "yarn list", "yarn global list", "node app.js", "git push", "cat package.json | grep npm",
    "npm publish", "npm config get registry", "npm run lint && npm test", "cd app && yarn build", "pnpm --filter web run dev",
]


class ParserTests(unittest.TestCase):
    def test_every_install_form_is_detected(self):
        missed = [c for c in INSTALLS if not G.find_installs(c)]
        self.assertEqual(missed, [])

    def test_non_install_commands_are_not_flagged(self):
        flagged = [c for c in NOT_INSTALLS if G.find_installs(c)]
        self.assertEqual(flagged, [])

    def test_specs(self):
        (ins,) = G.find_installs("npm i -D lodash@4.17.21 @s/p@^2 ./local git+https://x/y.git foo@npm:bar@1.0.0 --foo val")
        by = {s["raw"]: s for s in ins["specs"]}
        self.assertEqual((ins["mode"], by["lodash@4.17.21"]["name"], by["lodash@4.17.21"]["version"]), ("add", "lodash", "4.17.21"))
        self.assertEqual((by["@s/p@^2"]["name"], by["@s/p@^2"]["version"], by["@s/p@^2"]["requested"]), ("@s/p", None, "^2"))
        self.assertFalse(by["./local"]["registry"]); self.assertFalse(by["git+https://x/y.git"]["registry"])
        self.assertEqual((by["foo@npm:bar@1.0.0"]["name"], by["foo@npm:bar@1.0.0"]["version"]), ("bar", "1.0.0"))
        self.assertTrue(by["val"]["ambiguous"]); self.assertFalse(by["lodash@4.17.21"]["ambiguous"])      # token after an unknown flag may be its value

    def test_modes(self):
        m = lambda c: G.find_installs(c)[0]["mode"]
        self.assertEqual([m("npm i"), m("npm update"), m("npm up x"), m("yarn"), m("npx x"), m("pnpm dlx x"), m("yarn add x")],
                         ["install-all", "update-all", "update", "install-all", "exec", "exec", "add"])
        self.assertEqual(G.find_installs("npm create vite")[0]["specs"][0]["name"], "create-vite")
        self.assertEqual(G.find_installs("pnpm --filter a add x")[0]["specs"][0]["name"], "x")           # --filter's value is not a package

    def test_flag_values_are_not_taken_as_packages(self):
        names = lambda c: [s["name"] for s in G.find_installs(c)[0]["specs"]]
        self.assertEqual(names("npm --prefix app --registry https://r.example i x"), ["x"])
        self.assertEqual(names("yarn --cwd app add x"), ["x"]); self.assertEqual(names("npm i x -w web"), ["x"])

    def test_multiple_installs_in_one_command(self):
        self.assertEqual([i["tool"] for i in G.find_installs("cd a && npm i x && yarn add y; pnpm add z")], ["npm", "yarn", "pnpm"])


def ev(cmd, cwd="."): return {"tool_input": {"command": cmd}, "cwd": cwd}


class HookTests(unittest.TestCase):
    def setUp(self):
        self.f = Fake(); self.t, self.root = project(NPM_LOCK, name="package-lock.json"); self.addCleanup(self.t.cleanup)
        self.f.add("old", {"1.0.0": {"_t": iso(300)}, "1.1.0": {"_t": iso(200)}, "1.2.0": {"_t": iso(100)}}, created=400)
        self.f.add("young", {"1.0.0": {"_t": iso(3)}}, created=3)

    def decide(self, cmd, **kw): return H.decide(ev(cmd, str(self.root)), src=self.f.src(), **kw)

    def test_non_install_is_silent(self):
        self.assertIsNone(self.decide("npm run build")); self.assertEqual(self.f.calls, [])

    def test_confirmed_404_is_denied_with_alert(self):
        d = self.decide("npm i ghost-pkg")
        self.assertEqual(d["decision"], "deny"); self.assertIn("SECURITY ALERT", d["reason"]); self.assertIn("not found on npm", d["reason"]); self.assertIn("not run", d["reason"])

    def test_missing_version_is_denied(self):
        self.assertEqual(self.decide("npm i old@9.9.9")["decision"], "deny")

    def test_network_rate_limit_and_service_errors_ask_never_deny(self):
        for err in (I.FetchError("network", "URLError"), I.FetchError("rate_limited", "HTTP 429"), I.FetchError("http", "HTTP 503"), I.FetchError("bad_data", "x")):
            self.f.registry_down, self.f.registry_error = True, err
            d = self.decide("npm i ghost-pkg"); self.assertEqual(d["decision"], "ask", err.kind)
            self.assertIn("Not checked", d["reason"]); self.assertNotIn("not found on npm", d["reason"]); self.assertNotIn("SECURITY ALERT", d["reason"])

    def test_new_package_asks_with_exact_npm_url(self):
        d = self.decide("npm i young")
        self.assertEqual(d["decision"], "ask"); self.assertIn("https://www.npmjs.com/package/young", d["reason"]); self.assertIn("Confirmation required", d["reason"])
        self.assertIn("insufficient package history", d["reason"].lower())

    def test_established_package_still_asks_never_allows(self):
        d = self.decide("npm i old")
        self.assertEqual(d["decision"], "ask"); self.assertIn("https://www.npmjs.com/package/old", d["reason"]); self.assertNotIn("insufficient package history", d["reason"].lower())
        self.assertIn("not an approval", d["reason"])

    def test_no_install_command_ever_yields_allow_or_silence(self):
        self.f.vulns = {("old", "1.2.0"): ["GHSA-x"]}; self.f.details = {"GHSA-x": osv("GHSA-x", "LOW")}
        for cmd in ["npm i old", "npm i young", "npm i ghost-pkg", "npm i", "yarn add old@1.2.0", "npx old", "pnpm add ./local", "npm i a b c"]:
            d = self.decide(cmd); self.assertIn(d["decision"], ("ask", "deny"), cmd)

    def test_malicious_advisory_is_denied(self):
        self.f.vulns = {("old", "1.2.0"): ["MAL-1"]}; self.f.details = {"MAL-1": osv("MAL-1", "CRITICAL", "Malicious code in old")}
        self.assertEqual(self.decide("npm i old")["decision"], "deny")

    def test_update_of_existing_dependency_and_new_dependency_both_gated(self):
        self.f.add("lodash", {"4.17.19": {}, "4.17.20": {}, "4.17.21": {}})
        for cmd in ("npm update lodash", "npm i lodash@4.17.21", "npm i young"):
            self.assertEqual(self.decide(cmd)["decision"], "ask", cmd)

    def test_bare_install_and_non_registry_specs_ask_without_network(self):
        d = self.decide("npm install"); self.assertEqual(d["decision"], "ask"); self.assertEqual(self.f.calls, [])
        d = self.decide("npm i github:foo/bar ./local"); self.assertEqual(d["decision"], "ask"); self.assertIn("cannot be reviewed", d["reason"]); self.assertEqual(self.f.calls, [])

    def test_unrecognised_flag_value_404_asks_instead_of_denying(self):
        d = self.decide("npm i old --some-new-flag ghost-value")
        self.assertEqual(d["decision"], "ask"); self.assertIn("may be that flag's value", d["reason"])

    def test_denial_wins_when_any_package_is_blocked(self):
        self.assertEqual(self.decide("npm i old young ghost-pkg")["decision"], "deny")

    def test_review_limit_and_time_budget_are_reported_not_skipped_silently(self):
        d = self.decide("npm i " + " ".join("p%d" % i for i in range(H.MAX_REVIEWS + 2)))
        self.assertIn("not reviewed (limit reached)", d["reason"])
        ticks = iter([0, 100, 200, 300]); d = self.decide("npm i old young", clock=lambda: next(ticks))
        self.assertEqual(d["decision"], "ask"); self.assertIn("not reviewed (limit reached): Not checked", d["reason"])

    def test_policy_thresholds_apply_in_the_hook(self):
        d = self.decide("npm i young", policy={"min_age_days": 1, "min_versions": 1})
        self.assertNotIn("insufficient package history", d["reason"].lower())

    def test_every_bypass_variation_reaches_the_guard(self):
        for cmd in INSTALLS:
            if "ghost" in cmd: continue
            self.assertIsNotNone(self.decide(cmd), cmd)

    def test_main_protocol_and_crash_asks(self):
        out = io.StringIO(); H.main(io.StringIO(json.dumps(ev("npm i ghost-pkg", str(self.root)))), out, src=self.f.src())
        o = json.loads(out.getvalue())["hookSpecificOutput"]; self.assertEqual((o["hookEventName"], o["permissionDecision"]), ("PreToolUse", "deny"))
        out = io.StringIO(); H.main(io.StringIO(json.dumps(ev("npm run build"))), out); self.assertEqual(out.getvalue(), "")
        class Boom:
            now = staticmethod(lambda: 0)
            def packument(self, *a, **k): raise RuntimeError("boom")
        out = io.StringIO(); H.main(io.StringIO(json.dumps(ev("npm i old", str(self.root)))), out, src=Boom())
        o = json.loads(out.getvalue())["hookSpecificOutput"]; self.assertEqual(o["permissionDecision"], "ask"); self.assertIn("nothing was verified", o["permissionDecisionReason"])
        out = io.StringIO(); H.main(io.StringIO("not json"), out)
        self.assertEqual(json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecision"], "ask")           # unreadable event: fail safe, never silent

    def test_hook_source_cannot_install_anything(self):
        src = (PLUGIN / "hooks" / "install_guard.py").read_text()
        for bad in ("subprocess", "os.system", "os.popen"): self.assertNotIn(bad, src)


class WiringTests(unittest.TestCase):
    def test_hook_is_registered_on_bash_pretooluse(self):
        d = json.loads((PLUGIN / "hooks" / "hooks.json").read_text())
        cmds = [h["command"] for m in d["hooks"]["PreToolUse"] if m["matcher"] == "Bash" for h in m["hooks"]]
        self.assertTrue(any("install_guard.py" in c for c in cmds)); self.assertTrue(any("push_guard.py" in c for c in cmds))      # existing guard kept
        self.assertTrue((PLUGIN / "hooks" / "install_guard.py").is_file())

    def test_script_runs_as_the_harness_runs_it(self):
        run = lambda cmd: subprocess.run([sys.executable, "-I", str(PLUGIN / "hooks" / "install_guard.py")], input=json.dumps(ev(cmd, "/tmp")),
                                         capture_output=True, text=True, timeout=30)
        r = run("npm run build"); self.assertEqual((r.returncode, r.stdout), (0, ""))
        r = run("sudo npm install"); o = json.loads(r.stdout)["hookSpecificOutput"]
        self.assertEqual((r.returncode, o["permissionDecision"]), (0, "ask"))


if __name__ == "__main__":
    unittest.main()
