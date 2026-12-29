import os
import subprocess
import sys
import tempfile
import unittest

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lockfile_lint.py")
WORKFLOW = ".github/workflows/ci.yml"


class LintTest(unittest.TestCase):
    def run_lint(self, files, *flags, env=None):
        with tempfile.TemporaryDirectory() as root:
            for name, content in files.items():
                path = os.path.join(root, name)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write(content)
            environ = {k: v for k, v in os.environ.items() if k != "GITHUB_STEP_SUMMARY"}
            environ.update(env or {})
            result = subprocess.run(
                [sys.executable, SCRIPT, "--root", root, *flags],
                capture_output=True, text=True, env=environ, check=False,
            )
        return result.returncode, result.stdout

    def assert_rules(self, line, expected, name=WORKFLOW):
        """`line` produces exactly the rules in `expected`."""
        code, out = self.run_lint({name: line + "\n"})
        rules = [
            row.split("title=lockfile-lint ")[1].split("::")[0]
            for row in out.splitlines() if row.startswith(("::error", "::warning"))
        ]
        self.assertEqual(rules, expected, f"{line!r}\n{out}")
        self.assertEqual(code, int(any(r.startswith("E") for r in expected)), out)

    def test_not_strict_installs_fail(self):
        cases = {
            "E1": ["npm install", "npm i", "npm i --no-audit 2>&1", "npm install --omit dev",
                   "npm --prefix web install", "sudo npm i | tee log"],
            "E2": ["yarn install", "yarn", "cd web && yarn", "yarn --ignore-scripts",
                   "yarn install --frozen-lockfile=false"],
            "E3": ["pnpm install", "pnpm i --ignore-scripts",
                   "pnpm install --no-frozen-lockfile",
                   "pnpm install --frozen-lockfile --no-frozen-lockfile"],
            "E4": ["bun install", "bun i"],
        }
        for rule, lines in cases.items():
            for line in lines:
                with self.subTest(line=line):
                    self.assert_rules(f"      run: {line}", [rule])

    def test_strict_and_unrelated_commands_pass(self):
        for line in [
            "npm ci --ignore-scripts", "yarn install --frozen-lockfile",
            "yarn install --immutable", "yarn --frozen-lockfile",
            "pnpm install --frozen-lockfile", "bun install --frozen-lockfile", "bun ci",
            "npm install -g npm@11", "npm i --global serve", "npm install ./pkg.tgz",
            "npm install playwright@1.2.3", 'npm install "$PACKAGE"',
            "npm install '@scope/pkg@>=2'", "npm init", "npm info react", "yarn build",
            "yarn --version", 'echo "Running npm install"', "echo npm i", "# npm install",
            "npm ci --ignore-scripts # not npm install",
        ]:
            with self.subTest(line=line):
                self.assert_rules(f"      run: {line}", [])

    def test_words_that_are_not_commands(self):
        for line in [
            "- name: npm install", "  description: Run yarn install", "  cache: 'yarn'",
            "  cache: yarn", "  - yarn", "  run: apt-get install -y yarn",
        ]:
            with self.subTest(line=line):
                self.assert_rules(line, [])

    def test_block_scripts_and_quoted_commands(self):
        self.assert_rules("  run: |\n    npm i\n", ["E1"])
        self.assert_rules('  run: "npm install"', ["E1"])
        self.assert_rules('RUN bash -c "yarn"', ["E2"], "Dockerfile")
        self.assert_rules("install:\n\t@npm install", ["E1"], "Makefile")

    def test_continuation_lines(self):
        self.assert_rules("RUN npm install \\\n    express", [], "Dockerfile")
        self.assert_rules("RUN apk add \\\n    yarn", [], "Dockerfile")
        code, out = self.run_lint(
            {"Dockerfile": "RUN apt-get update && \\\n    # deps\n    npm install \\\n    --no-audit\n"}
        )
        self.assertEqual(code, 1, out)
        self.assertIn("file=Dockerfile,line=3,title=lockfile-lint E1", out)

    def test_multi_command_line_fails_once(self):
        self.assert_rules("      run: cd a && npm i && npm run build", ["E1"])

    def test_exec_form_and_boolean_flag_values(self):
        self.assert_rules('RUN ["npm", "install"]', ["E1"], "Dockerfile")
        self.assert_rules('RUN ["yarn"]', ["E2"], "Dockerfile")
        self.assert_rules('RUN ["npm", "install", "express"]', [], "Dockerfile")
        self.assert_rules('RUN ["apt-get", "install", "-y", "yarn"]', [], "Dockerfile")
        self.assert_rules("      run: npm install --audit false --fund false", ["E1"])

    def test_quoted_arguments_stay_in_their_command(self):
        self.assert_rules('  run: pnpm install --filter "@acme/web" --frozen-lockfile', [])
        self.assert_rules('  run: npm --prefix "$DIR" install', ["E1"])
        self.assert_rules('  run: npm --prefix="my dir" install', ["E1"])
        self.assert_rules('  run: gh pr comment --body "npm install"', [])
        self.assert_rules('  run: bash -lc "npm --prefix \\"$DIR\\" install"', ["E1"])
        self.assert_rules('  run: echo ok && X="$(npm install)"', ["E1"])
        self.assert_rules('  run: npm install "$(cat pkg)"', [])
        self.assert_rules('  run: pnpm install --filter "$(cat f)" --frozen-lockfile', [])
        self.assert_rules('  run: npm --prefix "$(pwd)" install', ["E1"])
        self.assert_rules('  run: npm install > "$LOG"', ["E1"])
        self.assert_rules('  run: yarn > "$(mktemp)"', ["E2"])

    def test_folded_scalars(self):
        self.assert_rules("  run: >-\n    pnpm install\n    --frozen-lockfile\n", [])
        self.assert_rules("- run: >\n    npm\n    install\n", ["E1"])
        self.assert_rules("  run: >\n    npm ci --ignore-scripts\n\n    npm i\n", ["E1"])
        self.assert_rules("  run: |\n    npm\n    install\n", [])
        self.assert_rules(
            "  run: >-\n    if true; then\n      npm install\n      npm run build\n    fi\n", ["E1"])

    def test_flag_values_are_not_packages(self):
        self.assert_rules("  run: yarn --network-timeout 600000", ["E2"])
        self.assert_rules("  run: npm install --fetch-retries 3", ["E1"])

    def test_scanned_file_names(self):
        for name in ["Dockerfile", "svc/Dockerfile.prod", "a.dockerfile", "Makefile",
                     "GNUmakefile", "build.mk", ".github/scripts/i.sh", ".github/a/action.yaml"]:
            with self.subTest(name=name):
                self.assert_rules("npm install", ["E1"], name)
        for name in ["dev.sh", "docs/ci.yml", "README.md"]:
            with self.subTest(name=name):
                self.assert_rules("npm install", [], name)

    def test_vercel_and_netlify(self):
        self.assert_rules('{"installCommand": "npm install"}', ["E1"], "vercel.json")
        self.assert_rules('{"installCommand": "yarn"}', ["E2"], "web/vercel.json")
        self.assert_rules('  command = "pnpm i"', ["E3"], "netlify.toml")

    def test_no_lockfile(self):
        code, out = self.run_lint({"web/package.json": "{}"})
        self.assertEqual(code, 1, out)
        self.assertIn("::error file=web/package.json,line=1,title=lockfile-lint E5::", out)

    def test_lockfile_in_same_or_parent_directory(self):
        for lockfile in ["package-lock.json", "npm-shrinkwrap.json", "yarn.lock",
                         "pnpm-lock.yaml", "bun.lock", "bun.lockb"]:
            with self.subTest(lockfile=lockfile):
                code, out = self.run_lint({lockfile: "", "package.json": "{}",
                                           "packages/a/b/package.json": "{}"})
                self.assertEqual(code, 0, out)

    def test_lockfile_in_sibling_directory_does_not_count(self):
        code, out = self.run_lint({"a/yarn.lock": "", "b/package.json": "{}"})
        self.assertEqual(code, 1, out)

    def test_dependency_directories_are_skipped(self):
        code, out = self.run_lint({
            "node_modules/x/package.json": "{}", "vendor/y/Dockerfile": "RUN npm i\n",
        })
        self.assertEqual(code, 0, out)
        self.assertIn("0 errors, 0 warnings, 0 allowed, 0 files scanned", out)

    def test_ignore_scripts_is_a_warning(self):
        code, out = self.run_lint({WORKFLOW: "  run: npm ci\n"})
        self.assertEqual(code, 0, out)
        self.assertIn(f"::warning file={WORKFLOW},line=1,title=lockfile-lint W1::", out)
        self.assertIn("0 errors, 1 warnings", out)

    def test_allow_comment(self):
        for content in [
            "  run: npm i # lockfile-lint: allow local only\n",
            "  # lockfile-lint: allow local only\n  run: npm i\n",
        ]:
            with self.subTest(content=content):
                code, out = self.run_lint({WORKFLOW: content})
                self.assertEqual(code, 0, out)
                self.assertIn("::notice ", out)
                self.assertIn("::allowed: local only", out)

    def test_allow_comment_does_not_reach_further_or_work_without_reason(self):
        for content in [
            "# lockfile-lint: allow old\n\n  run: npm i\n",
            "  run: npm i --global x # lockfile-lint: allow old\n  run: npm i\n",
            "  run: npm i # lockfile-lint: allow\n",
        ]:
            with self.subTest(content=content):
                self.assertEqual(self.run_lint({WORKFLOW: content})[0], 1)

    def test_allow_file(self):
        code, out = self.run_lint({
            ".lockfile-lint-allow": "# header\nexamples/*/package.json # demo only\n",
            "examples/a/package.json": "{}",
        })
        self.assertEqual(code, 0, out)
        self.assertIn("::allowed: demo only", out)
        self.assertIn("0 errors, 0 warnings, 1 allowed, 1 files scanned", out)

    def test_allow_file_entry_needs_a_reason(self):
        code, _ = self.run_lint({".lockfile-lint-allow": "package.json\n", "package.json": "{}"})
        self.assertEqual(code, 1)

    def test_warn_only(self):
        code, out = self.run_lint({WORKFLOW: "  run: npm i\n"}, "--warn-only")
        self.assertEqual(code, 0, out)
        self.assertIn("::error ", out)

    def test_usage_errors(self):
        self.assertEqual(self.run_lint({}, "--nope")[0], 2)
        self.assertEqual(self.run_lint({}, "--root", "/does/not/exist")[0], 2)

    def test_step_summary(self):
        with tempfile.NamedTemporaryFile("r", encoding="utf-8") as summary:
            self.run_lint(
                {WORKFLOW: "  run: npm i\n  run: yarn # lockfile-lint: allow a|b\n"},
                env={"GITHUB_STEP_SUMMARY": summary.name},
            )
            text = summary.read()
        self.assertIn(f"| error | E1 | {WORKFLOW} | 1 |", text)
        self.assertIn(f"| allowed | E2 | {WORKFLOW} | 2 | a\\|b |", text)

    def test_file_names_cannot_inject_workflow_commands(self):
        code, out = self.run_lint({"a\n::add-mask::x/package.json": "{}"})
        self.assertEqual(code, 1, out)
        self.assertIn("::error file=a%0A%3A%3Aadd-mask%3A%3Ax/package.json,line=1,", out)

    def test_symlink_out_of_root_is_not_read(self):
        with tempfile.TemporaryDirectory() as base:
            os.mkdir(os.path.join(base, "root"))
            with open(os.path.join(base, "outside"), "w", encoding="utf-8") as handle:
                handle.write("RUN npm i\n")
            os.symlink(os.path.join(base, "outside"), os.path.join(base, "root", "Dockerfile"))
            result = subprocess.run(
                [sys.executable, SCRIPT, "--root", os.path.join(base, "root")],
                capture_output=True, text=True, check=False,
            )
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("0 files scanned", result.stdout)


if __name__ == "__main__":
    unittest.main()
