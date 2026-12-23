#!/usr/bin/env python3
"""Unit tests for scripts/checks.py. Run: python3 scripts/test_checks.py"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

MODULE_PATH = Path(__file__).with_name("checks.py")
SPEC = importlib.util.spec_from_file_location("checks", MODULE_PATH)
checks = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(checks)


class ParseVerdictTest(unittest.TestCase):
    def test_raw_json(self):
        raw = json.dumps(
            {"verdict": "FAIL", "reason": "Missing tests", "suggestions": []}
        )
        parsed = checks.parse_verdict(raw)
        self.assertEqual(parsed["verdict"], "FAIL")
        self.assertEqual(parsed["summary"], "Missing tests")
        self.assertTrue(parsed["complete"])

    def test_claude_envelope_with_fences(self):
        inner = (
            "```json\n"
            '{"verdict":"PASS","reason":"Looks good","suggestions":[]}\n'
            "```"
        )
        raw = json.dumps({"result": inner, "type": "result"})
        parsed = checks.parse_verdict(raw)
        self.assertEqual(parsed["verdict"], "PASS")
        self.assertEqual(parsed["findings"], [])

    def test_nextcli_wrapped_response(self):
        inner = '{"verdict":"FAIL","reason":"Secret in source","suggestions":[{"file":"a.ts","line":4,"replacement":"const key = process.env.KEY","comment":"Move it"}]}'
        raw = json.dumps(
            {
                "response": inner,
                "status": "success",
                "note": "wrapped",
            }
        )
        parsed = checks.parse_verdict(raw)
        finding = parsed["findings"][0]
        self.assertEqual(finding["file"], "a.ts")
        self.assertEqual(finding["line"], 4)
        self.assertNotIn("start_line", finding)
        self.assertEqual(finding["title"], "Move it")
        self.assertIn("```\nconst key = process.env.KEY\n```", finding["details"])

    def test_opencode_events(self):
        body = json.dumps(
            {
                "verdict": "FAIL",
                "reason": "Drop column",
                "suggestions": [
                    {
                        "file": "db.sql",
                        "start_line": 2,
                        "line": 3,
                        "replacement": "-- split\n",
                        "comment": "Split the migration",
                    }
                ],
            }
        )
        raw = "\n".join(
            [
                json.dumps({"type": "text", "part": {"text": "thinking"}}),
                json.dumps({"type": "text", "part": {"text": body}}),
            ]
        )
        parsed = checks.parse_verdict(raw)
        self.assertEqual(parsed["findings"][0]["start_line"], 2)
        self.assertEqual(parsed["findings"][0]["line"], 3)

    def test_pass_drops_suggestions(self):
        raw = json.dumps(
            {
                "verdict": "PASS",
                "reason": "ok",
                "suggestions": [
                    {
                        "file": "a.ts",
                        "line": 1,
                        "replacement": "x",
                        "comment": "nope",
                    }
                ],
            }
        )
        parsed = checks.parse_verdict(raw)
        self.assertEqual(parsed["findings"], [])

    def test_findings_format(self):
        raw = json.dumps(
            {
                "verdict": "FAIL",
                "summary": "One bug.",
                "complete": False,
                "findings": [
                    {
                        "file": "src/a.ts",
                        "line": "12",
                        "title": "Off by one",
                        "details": "Use `<`.\n\n```ts\nfor (i = 0; i < n; i++)\n```",
                    },
                    {"file": "src/b.ts", "details": "Whole-file issue. More text."},
                    {"line": 3, "title": "No file"},
                ],
            }
        )
        parsed = checks.parse_verdict(raw)
        self.assertFalse(parsed["complete"])
        self.assertEqual(len(parsed["findings"]), 2)
        self.assertEqual(parsed["findings"][0]["line"], 12)
        self.assertIsNone(parsed["findings"][1]["line"])
        self.assertEqual(parsed["findings"][1]["title"], "Whole-file issue.")

    def test_a_verdict_with_no_findings_did_not_review_a_diff(self):
        verdict = {"verdict": "FAIL", "complete": False, "findings": []}
        self.assertTrue(checks.reviewed_nothing(verdict, "diff --git a/a b/a\n"))
        self.assertFalse(checks.reviewed_nothing(verdict, "   "))
        with_findings = {
            "verdict": "FAIL",
            "complete": False,
            "findings": [{"file": "a.ts", "title": "Bug", "details": "x"}],
        }
        self.assertFalse(
            checks.reviewed_nothing(with_findings, "diff --git a/a b/a\n")
        )
        finished = {"verdict": "FAIL", "complete": True, "findings": []}
        self.assertFalse(checks.reviewed_nothing(finished, "diff --git a/a b/a\n"))

    def test_prompt_says_a_missing_path_is_not_an_empty_diff(self):
        text = checks.render_prompt("Look for bugs.", "diff --git a/a b/a\n")
        self.assertIn("does not depend on a tool call succeeding", text)
        self.assertIn("diff --git a/a b/a", text)
        retry = checks.render_prompt(
            "Look for bugs.", "diff", empty_review=True
        )
        self.assertIn("did not review the diff", retry)

    def test_invalid_returns_none(self):
        self.assertIsNone(checks.parse_verdict("not json at all"))

    def test_verdict_case_does_not_matter(self):
        # Run 42669709525: a review at its cost cap answered "pass" and was
        # thrown away as having no verdict.
        for written, expected in (("pass", "PASS"), (" Fail ", "FAIL")):
            raw = json.dumps(
                {"verdict": written, "summary": "ok", "complete": False, "findings": []}
            )
            parsed = checks.parse_verdict(raw)
            self.assertEqual(parsed["verdict"], expected)
            self.assertFalse(parsed["complete"])

    def test_a_non_string_verdict_is_still_rejected(self):
        self.assertIsNone(checks.parse_verdict('{"verdict": 1, "findings": []}'))
        self.assertIsNone(checks.parse_verdict('{"verdict": "maybe", "findings": []}'))

    def test_last_valid_object_wins(self):
        raw = (
            '{"verdict":"FAIL","reason":"first","suggestions":[]}\n'
            'notes\n{"verdict":"PASS","reason":"second","suggestions":[]}'
        )
        parsed = checks.parse_verdict(raw)
        self.assertEqual(parsed["summary"], "second")


class FrontmatterTest(unittest.TestCase):
    def test_split_openrouter_model_id(self):
        provider, model = checks.split_model(
            "openrouter/anthropic/claude-sonnet-4-5", "openai"
        )
        self.assertEqual(provider, "openrouter")
        self.assertEqual(model, "anthropic/claude-sonnet-4-5")

    def test_model_id_without_known_provider_keeps_default(self):
        provider, model = checks.split_model(
            "anthropic/claude-sonnet-4-5", "openrouter"
        )
        self.assertEqual(provider, "anthropic")
        self.assertEqual(model, "claude-sonnet-4-5")

    def test_paths_skip_and_match(self):
        frontmatter = {"paths": ["**/migrations/**", "**/*.sql"]}
        self.assertFalse(
            checks.check_applies(frontmatter, ["src/app.ts", "README.md"])
        )
        self.assertTrue(
            checks.check_applies(frontmatter, ["db/migrations/001_init.sql"])
        )
        self.assertTrue(checks.check_applies(frontmatter, None))
        self.assertTrue(checks.check_applies({}, ["src/app.ts"]))

    def test_parse_paths_list(self):
        text = """---
name: Migration Safety
description: Flag destructive database migrations
model: deepseek/deepseek-v4-pro
paths:
  - "**/migrations/**"
  - "**/*.sql"
---

Body here.
"""
        data, body = checks.parse_frontmatter(text)
        self.assertEqual(data["paths"], ["**/migrations/**", "**/*.sql"])
        self.assertEqual(data["model"], "deepseek/deepseek-v4-pro")
        self.assertIn("Body here.", body)
        provider, model = checks.split_model(data["model"], "openai")
        self.assertEqual(provider, "deepseek")
        self.assertEqual(model, "deepseek-v4-pro")


class ConfigTest(unittest.TestCase):
    def test_opencode_compatible_provider(self):
        config = checks.opencode_config(
            "openai-compatible",
            "deepseek-v4-pro",
            "secret",
            "https://api.oneprovider.dev/v1",
        )
        provider = config["provider"]["openai-compatible"]
        self.assertEqual(provider["npm"], "@ai-sdk/openai-compatible")
        self.assertEqual(provider["options"]["apiKey"], "secret")
        self.assertEqual(
            provider["options"]["baseURL"], "https://api.oneprovider.dev/v1"
        )
        self.assertEqual(config["permission"]["edit"], "deny")
        self.assertEqual(config["permission"]["bash"]["*"], "deny")
        self.assertEqual(config["permission"]["bash"]["git diff*"], "allow")

    def test_opencode_named_provider_omits_npm(self):
        config = checks.opencode_config("anthropic", "claude-sonnet-4-5", "secret", "")
        self.assertNotIn("npm", config["provider"]["anthropic"])
        self.assertNotIn("baseURL", config["provider"]["anthropic"]["options"])

    def test_nextcli_maps_compatible_provider_to_openai(self):
        text = checks.nextcli_config(
            "openai-compatible",
            'model "quoted"',
            "sk-secret",
            "https://api.example.com/v1",
        )
        self.assertIn("provider: openai", text)
        self.assertIn('model: "model \\"quoted\\""', text)
        self.assertIn('apiKey: "sk-secret"', text)
        self.assertIn('apiBase: "https://api.example.com/v1"', text)

    def test_nextcli_omits_output_cap_by_default(self):
        text = checks.nextcli_config("deepseek", "deepseek-v4.1-flash", "k", "")
        self.assertNotIn("maxTokens", text)

    def test_nextcli_writes_output_cap(self):
        text = checks.nextcli_config(
            "deepseek", "deepseek-v4.1-flash", "k", "", max_output_tokens=32000
        )
        self.assertIn("    defaultCompletionOptions:\n      maxTokens: 32000\n", text)

    def test_nextcli_config_reads_output_cap_from_env(self):
        env = {
            **os.environ,
            "CHECKS_PROVIDER": "deepseek",
            "CHECKS_MODEL": "deepseek-v4.1-flash",
            "PROVIDER_API_KEY": "k",
            "CHECKS_MAX_OUTPUT_TOKENS": "32000",
        }
        result = subprocess.run(
            ["python3", "-I", str(MODULE_PATH), "nextcli-config"],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("maxTokens: 32000", result.stdout)

        env["CHECKS_MAX_OUTPUT_TOKENS"] = "lots"
        result = subprocess.run(
            ["python3", "-I", str(MODULE_PATH), "nextcli-config"],
            env=env, capture_output=True, text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("max-output-tokens", result.stderr)

    def test_conclusion(self):
        self.assertEqual(checks.conclusion_for("PASS", "neutral"), "success")
        self.assertEqual(checks.conclusion_for("PASS", "neutral", complete=False), "neutral")
        self.assertEqual(checks.conclusion_for("FAIL", "neutral", complete=False), "failure")
        self.assertEqual(checks.conclusion_for("SKIP", "failure"), "success")
        self.assertEqual(checks.conclusion_for("FAIL", "neutral"), "failure")
        self.assertEqual(checks.conclusion_for("ERROR", "neutral"), "neutral")
        self.assertEqual(checks.conclusion_for("ERROR", "failure"), "failure")
        self.assertEqual(checks.conclusion_for("INCOMPLETE", "failure"), "neutral")


INSTALL_SCRIPT = Path(__file__).with_name("install-agent.sh")

# Stubs log their argv (one call per line) to $STUB_LOG.
NPM_STUB = """#!/usr/bin/env bash
echo "npm $*" >> "$STUB_LOG"
if [ "$1" = install ]; then
  printf '#!/usr/bin/env bash\\necho "%s"\\n' "${3##*@}" > "$STUB_BIN/cn"
  chmod +x "$STUB_BIN/cn"
fi
"""
GIT_STUB = """#!/usr/bin/env bash
echo "git $*" >> "$STUB_LOG"
if [ "$3" = checkout ]; then
  mkdir -p "$2/extensions/cli/dist"
  printf '#!/usr/bin/env bash\\necho 0.0.0-dev\\n' > "$2/extensions/cli/dist/cn.js"
fi
"""


class InstallAgentTest(unittest.TestCase):
    # The @nextcli/cli version install-agent.sh installs by default.
    DEFAULT_NEXTCLI = "0.22.0"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.bin = root / "bin"
        self.bin.mkdir()
        self.log = root / "calls.log"
        self.log.touch()
        self.home = root / "home"
        self.home.mkdir()
        self.src = root / "src"
        for name, body in (("npm", NPM_STUB), ("git", GIT_STUB)):
            stub = self.bin / name
            stub.write_text(body)
            stub.chmod(0o755)

    def tearDown(self):
        self.tmp.cleanup()

    def install_cn(self, version: str):
        cn = self.bin / "cn"
        cn.write_text(f"#!/usr/bin/env bash\necho {version}\n")
        cn.chmod(0o755)

    def run_install(self, **env: str):
        full_env = {
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "HOME": str(self.home),
            "STUB_LOG": str(self.log),
            "STUB_BIN": str(self.bin),
            "CHECKS_AGENT": "nextcli",
            "CHECKS_NEXTCLI_SRC_DIR": str(self.src),
            **env,
        }
        # CHECKS_AGENT=None leaves it unset, to exercise the script's default.
        if full_env.get("CHECKS_AGENT") is None:
            full_env.pop("CHECKS_AGENT", None)
        result = subprocess.run(
            ["bash", str(INSTALL_SCRIPT)], env=full_env, capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result, self.log.read_text().splitlines()

    def test_default_version_is_pinned(self):
        result, calls = self.run_install()
        self.assertEqual(calls, [f"npm install -g @nextcli/cli@{self.DEFAULT_NEXTCLI}"])
        self.assertEqual(result.stdout.strip(), self.DEFAULT_NEXTCLI)

    def test_an_unset_agent_installs_nextcli(self):
        # The default agent is nextcli: only it enforces the cost, turn and
        # time limits. An unset or empty CHECKS_AGENT must install cn.
        for unset in (None, ""):
            with self.subTest(checks_agent=unset):
                result, calls = self.run_install(CHECKS_AGENT=unset)
                self.assertEqual(
                    calls, [f"npm install -g @nextcli/cli@{self.DEFAULT_NEXTCLI}"]
                )
                self.assertEqual(result.stdout.strip(), self.DEFAULT_NEXTCLI)

    def test_agent_version_pins_nextcli(self):
        _, calls = self.run_install(CHECKS_AGENT_VERSION="0.2.0")
        self.assertEqual(calls, ["npm install -g @nextcli/cli@0.2.0"])

    def test_matching_installed_cn_is_kept(self):
        self.install_cn(self.DEFAULT_NEXTCLI)
        result, calls = self.run_install()
        self.assertEqual(calls, [])
        self.assertEqual(result.stdout.strip(), self.DEFAULT_NEXTCLI)

    def test_mismatched_installed_cn_is_reinstalled(self):
        self.install_cn("0.1.0")
        result, calls = self.run_install()
        self.assertEqual(calls, [f"npm install -g @nextcli/cli@{self.DEFAULT_NEXTCLI}"])
        self.assertEqual(result.stdout.strip(), self.DEFAULT_NEXTCLI)

    def test_commit_sha_ref_is_fetched(self):
        sha = "0123456789abcdef0123456789abcdef01234567"
        self.install_cn("0.1.1")  # an installed cn does not skip the source build
        _, calls = self.run_install(
            CHECKS_NEXTCLI_REF=sha, CHECKS_NEXTCLI_REPOSITORY="https://example.test/nextcli.git"
        )
        src = str(self.src)
        self.assertEqual(
            calls,
            [
                f"git -C {src} init --quiet",
                f"git -C {src} remote add origin https://example.test/nextcli.git",
                f"git -C {src} fetch --depth 1 origin {sha}",
                f"git -C {src} checkout --quiet FETCH_HEAD",
                "npm run build:local-deps",
                "npm run build",
            ],
        )
        self.assertTrue((self.home / ".local" / "bin" / "cn").is_symlink())



class CommentAndLimitTest(unittest.TestCase):
    def tearDown(self):
        os.environ.pop("PROVIDER_API_KEY", None)

    def test_render_comment_links_partial_note_redaction_and_mentions(self):
        os.environ["PROVIDER_API_KEY"] = "sk-supersecretvalue"
        body = checks.render_comment(
            [
                (
                    "review",
                    {
                        "verdict": "FAIL",
                        "summary": "Found sk-supersecretvalue and ping @alice",
                        "complete": False,
                        "limit": "cost",
                        "usage": {"cost": 0.4, "priced": "exact"},
                        "findings": [
                            {
                                "file": "src/a.ts",
                                "line": 12,
                                "title": "Off by one",
                                "details": "See @bob and `keep@code`.",
                            }
                        ],
                    },
                )
            ],
            "nextcli-dev/nextcli",
            "abcdef1234567890",
            "1",
        )
        self.assertIn("<!-- nextcli-checks -->", body)
        self.assertIn(
            "[`src/a.ts:12`](https://github.com/nextcli-dev/nextcli/blob/abcdef1234567890/src/a.ts#L12)",
            body,
        )
        self.assertIn("**Partial review.**", body)
        self.assertIn("cost limit", body)
        self.assertIn("[REDACTED]", body)
        self.assertNotIn("sk-supersecretvalue", body)
        self.assertNotIn("@alice", body)
        self.assertNotIn("@bob", body)
        self.assertIn("`keep@code`", body)
        self.assertIn("cost $0.40", body)
        self.assertIn("limit $1.00 per check", body)

    def test_cost_says_where_its_prices_came_from(self):
        cost = lambda **usage: checks._format_cost({"cost": 0.4, **usage})  # noqa: E731
        self.assertEqual(cost(priced="exact"), "$0.40")
        self.assertEqual(cost(), "$0.40")
        self.assertEqual(
            cost(priced="catalog", catalogDate="2026-11-15"), "$0.40 (catalog price, models.dev 2026-11-15)"
        )
        self.assertEqual(
            cost(priced="estimated", catalogDate="2026-11-15"), "$0.40 (estimated, models.dev 2026-11-15)"
        )
        self.assertEqual(cost(priced="fallback"), "$0.40 (estimated)")
        self.assertEqual(cost(priced="something-new"), "$0.40 (estimated)")
        # The date is posted in the comment, so only a date is shown.
        self.assertEqual(cost(priced="catalog", catalogDate="[x](https://e.test)"), "$0.40 (catalog price)")
        self.assertEqual(cost(priced=["catalog"]), "$0.40 (estimated)")

    def test_comment_cost_takes_the_least_exact_price_and_the_oldest_date(self):
        def comment(*usages):
            results = [(f"c{i}", {"verdict": "PASS", "summary": "s", "usage": u}) for i, u in enumerate(usages)]
            return checks.render_comment(results, "o/r", "abc1234", "2")

        catalog = {"cost": 0.3, "priced": "catalog", "catalogDate": "2026-11-15"}
        older = {"cost": 0.1, "priced": "catalog", "catalogDate": "2026-11-08"}
        estimated = {"cost": 0.2, "priced": "estimated"}
        exact = {"cost": 0.4, "priced": "exact"}
        self.assertIn("cost $0.40, limit $2.00 per check", comment(exact))
        self.assertIn("cost $0.70 (catalog price, models.dev 2026-11-15), limit $2.00", comment(catalog, exact))
        self.assertIn("cost $0.40 (catalog price, models.dev 2026-11-08)", comment(catalog, older))
        self.assertIn("cost $0.50 (estimated, models.dev 2026-11-15)", comment(catalog, estimated))
        # One check's cost line in the check run says the same
        body = checks.check_run_body({"verdict": "PASS", "summary": "s", "usage": catalog}, "success", "")
        self.assertIn("Cost: $0.30 (catalog price, models.dev 2026-11-15)", body["output"]["summary"])

    def test_time_limit_is_named_in_the_partial_note_and_the_limit_message(self):
        summary = checks.read_run_summary('{"status":"limit","limit":"time","usage":{"cost":0.5}}\n')
        annotated = checks.annotate_verdict(
            {"verdict": "PASS", "summary": "fine so far", "complete": True, "findings": []}, summary, True
        )
        self.assertEqual(annotated["limit"], "time")
        self.assertFalse(annotated["complete"])
        self.assertIn("It reached its time limit before it finished", checks.partial_note(annotated))
        self.assertEqual(
            checks.limit_message(summary, "2", ""),
            "The agent stopped at its time limit before it returned a result.",
        )
        # The other limits keep their wording
        self.assertIn("its turn limit", checks.partial_note({"verdict": "INCOMPLETE", "limit": "turns"}))
        self.assertIn("its token limit", checks.partial_note({"verdict": "INCOMPLETE", "limit": "tokens"}))
        self.assertIn("did not finish", checks.partial_note({"verdict": "INCOMPLETE"}))

    def test_render_comment_truncates(self):
        body = checks.render_comment(
            [
                (
                    "review",
                    {
                        "verdict": "FAIL",
                        "summary": "big",
                        "findings": [
                            {"file": "a.ts", "title": "t", "details": "x" * 70_000}
                        ],
                    },
                )
            ],
            "o/r",
            "abc1234",
            "",
        )
        self.assertLessEqual(len(body), checks.GITHUB_TEXT_LIMIT)
        self.assertIn("cut to fit in a comment", body)

    def test_incomplete_gets_the_partial_note(self):
        verdict = {
            "verdict": "INCOMPLETE",
            "summary": "The agent stopped at its cost limit ($1) before it returned a result.",
            "complete": False,
            "limit": "cost",
            "findings": [],
        }
        note = checks.partial_note(verdict)
        self.assertIn("**Partial review.**", note)
        self.assertIn("cost limit", note)

    def test_limit_exit_keeps_a_verdict_and_marks_it_partial(self):
        summary = checks.read_run_summary(
            "noise\n"
            '{"status":"limit","limit":"cost","usage":{"cost":0.9,"priced":"exact",'
            '"promptTokens":10,"completionTokens":20}}\n'
        )
        annotated = checks.annotate_verdict(
            {
                "verdict": "FAIL",
                "summary": "bug",
                "complete": True,
                "findings": [],
            },
            summary,
            True,
        )
        self.assertEqual(annotated["verdict"], "FAIL")
        self.assertFalse(annotated["complete"])
        self.assertEqual(annotated["limit"], "cost")
        self.assertEqual(annotated["usage"]["cost"], 0.9)
        self.assertIn("Partial review", checks.partial_note(annotated))

    def test_limit_exit_without_a_verdict_stays_incomplete(self):
        # run-check.sh writes this when exit code 3 has no parseable verdict.
        verdict = {
            "verdict": "INCOMPLETE",
            "summary": "The agent stopped at its cost limit ($1) before it returned a result.",
            "complete": False,
            "findings": [],
        }
        annotated = checks.annotate_verdict(verdict, None, True)
        self.assertEqual(annotated["verdict"], "INCOMPLETE")
        self.assertEqual(annotated["limit"], "cost")
        self.assertEqual(checks.conclusion_for(annotated["verdict"], "failure"), "neutral")
        self.assertIn("Partial review", checks.partial_note(annotated))

    def _no_verdict(self):
        return {
            "verdict": "ERROR",
            "summary": "The agent did not return a valid verdict.",
            "complete": True,
            "findings": [],
        }

    def test_an_agent_error_is_named_and_its_usage_kept(self):
        summary = checks.read_run_summary(
            "noise\n"
            '{"status":"error","message":"429 Too Many Requests",'
            '"usage":{"cost":0.4,"priced":"exact","promptTokens":7,"completionTokens":8}}\n'
        )
        annotated = checks.annotate_verdict(self._no_verdict(), summary, False)
        self.assertEqual(annotated["verdict"], "ERROR")
        self.assertIn("did not return a valid verdict", annotated["summary"])
        self.assertIn("stopped with an error: 429 Too Many Requests", annotated["summary"])
        self.assertEqual(annotated["usage"]["promptTokens"], 7)
        self.assertNotIn("limit", annotated)

    def test_a_finished_run_without_an_answer_says_so(self):
        summary = checks.read_run_summary(
            '{"status":"done","limit":null,"usage":{"cost":0.8,"priced":"exact",'
            '"promptTokens":5,"completionTokens":6}}\n'
        )
        annotated = checks.annotate_verdict(self._no_verdict(), summary, False)
        self.assertIn("finished without writing an answer", annotated["summary"])
        self.assertEqual(annotated["usage"]["cost"], 0.8)

    def test_an_answer_without_a_verdict_names_its_keys(self):
        # Run 45583058682: a long review answered {"findings": [...], "notes": [...]}.
        summary = {"status": "done", "limit": None, "usage": {"cost": 0.6}}
        answer = json.dumps({"findings": [{"severity": "critical"}], "notes": ["n"]})
        annotated = checks.annotate_verdict(self._no_verdict(), summary, False, 0.0, answer)
        self.assertIn('JSON without a "verdict" key (keys: findings, notes)', annotated["summary"])
        self.assertNotIn("without writing an answer", annotated["summary"])

    def test_an_answer_that_is_not_json_is_quoted(self):
        # Run 45620098793: the provider cut the stream and sent the model's
        # thinking as its answer, which cn wrapped.
        raw = json.dumps({
            "response": "Let me think about it.\n" + "x" * 500,
            "status": "success",
            "note": "Response was not valid JSON, so it was wrapped in a JSON object",
        })
        detail = checks._error_detail({"status": "done"}, checks.answer_text(raw))
        self.assertTrue(detail.startswith('Its answer was not JSON: "Let me think about it. xxx'), detail)
        self.assertLess(len(detail), 200)

    def test_zero_prompt_tokens_is_a_provider_refusal(self):
        # Run 45731595637: the provider blocked the network and answered itself.
        refused = {"status": "done", "usage": {"cost": 0.0003, "promptTokens": 0, "completionTokens": 233}}
        self.assertTrue(checks.provider_refused(refused))
        self.assertFalse(checks.provider_refused({**refused, "status": "limit"}))
        self.assertFalse(checks.provider_refused({**refused, "status": "error"}))
        self.assertFalse(checks.provider_refused({"status": "done", "usage": {"cost": 0.1}}))
        self.assertFalse(checks.provider_refused({"status": "done", "usage": {"promptTokens": 16272}}))
        self.assertFalse(checks.provider_refused(None))
        raw = json.dumps({"response": "当前网络的请求存在异常，已被临时限制访问，请稍后再试。", "status": "success", "note": "wrapped"})
        detail = checks._error_detail(refused, checks.answer_text(raw))
        self.assertEqual(
            detail,
            'The provider answered with 0 prompt tokens, so the model never read the check: "当前网络的请求存在异常，已被临时限制访问，请稍后再试。"',
        )

    def test_a_verdict_the_check_cannot_use_is_named(self):
        self.assertIn('"NEEDS_WORK", not PASS or FAIL', checks.answer_problem('{"verdict": "NEEDS_WORK"}'))
        self.assertIn('"findings" was not a list', checks.answer_problem('{"verdict": "pass", "findings": {}}'))

    def test_a_long_error_message_is_cut(self):
        summary = {"status": "error", "message": "x" * 5000}
        annotated = checks.annotate_verdict(self._no_verdict(), summary, False)
        self.assertLess(len(annotated["summary"]), 700)

    def test_a_verdict_keeps_its_summary_when_the_run_is_done(self):
        summary = {"status": "done", "limit": None, "usage": {"cost": 0.1}}
        verdict = {"verdict": "PASS", "summary": "fine", "complete": True, "findings": []}
        annotated = checks.annotate_verdict(verdict, summary, False)
        self.assertEqual(annotated["summary"], "fine")


def _event(ts, **attrs):
    return {"ts": ts, "dur": attrs.pop("dur", 1000), "name": "llm.request", "attrs": attrs}


def _header(ts, run_id):
    return {"ts": ts, "name": "header", "attrs": {"version": "x", "runId": run_id, "sessionId": "s"}}


def _write_trace(directory, events):
    path = Path(directory) / "check.calls.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in events))
    return path


class SessionReportTest(unittest.TestCase):
    """The call table reads NextCLI's NEXTCLI_TRACE=basic trace."""

    # A run that read a file, had one attempt discarded, then ran out of output
    # tokens while thinking.
    CUT_OFF_RUN = [
        _header(100, "r1"),
        _event(101, dur=4000, model="m", usage={
            "prompt_tokens": 25000, "completion_tokens": 900,
            "prompt_tokens_details": {"cached_tokens": 1000}},
            costUsd=0.01, priced="exact", finishReason="tool_calls", ttftMs=800,
            contentChars=0, reasoningChars=1200, toolCalls=["Read", "Read"]),
        _event(102, dur=9000, model="m", usage={"prompt_tokens": 31000, "completion_tokens": 300},
               costUsd=0.01, contentChars=120, reasoningChars=0, toolCalls=[],
               discarded=True, error="socket hang up"),
        _event(103, dur=41000, model="m", usage={"prompt_tokens": 31000, "completion_tokens": 32000},
               costUsd=0.05, finishReason="length", ttftMs=900, contentChars=0,
               reasoningChars=90000, toolCalls=[]),
    ]

    def _read(self, path, size):
        return {
            "toolCall": {"function": {"name": "Read", "arguments": json.dumps({"filepath": path})}},
            "output": [{"content": "x" * size}],
        }

    def _runs(self, events):
        with tempfile.TemporaryDirectory() as tmp:
            return checks.read_trace(_write_trace(tmp, events))

    def test_reads_every_field_cn_writes(self):
        [run] = self._runs(self.CUT_OFF_RUN)
        self.assertEqual(run["run_id"], "r1")
        first, discarded, last = run["calls"]
        self.assertEqual(first["cached_tokens"], 1000)
        self.assertEqual(first["ttft_ms"], 800)
        self.assertEqual(first["priced"], "exact")
        self.assertEqual(first["tool_calls"], ["Read", "Read"])
        self.assertTrue(discarded["discarded"])
        self.assertEqual(discarded["error"], "socket hang up")
        self.assertEqual(last["finish_reason"], "length")

    def test_lists_each_call_and_says_the_run_was_cut_off(self):
        report = checks.session_report(self._runs(self.CUT_OFF_RUN))
        self.assertIn("2 model calls (1 discarded)", report)
        self.assertIn("87,000 prompt", report)
        self.assertIn("$0.07", report)
        self.assertIn("discarded, error: socket hang up", report)
        self.assertIn("cut off at the output cap (32,000 completion tokens)", report)
        self.assertIn("Tool calls: Read x2", report)
        self.assertNotIn("Run 1", report)

    def test_splits_a_check_and_its_retry_in_time_order(self):
        retry = [_header(200, "r2"), _event(201, model="m", usage={"prompt_tokens": 5, "completion_tokens": 5},
                                            costUsd=0.02, finishReason="stop", contentChars=40)]
        # run-check.sh concatenates the files in name order, which is not time order
        runs = self._runs(retry + self.CUT_OFF_RUN)
        self.assertEqual([run["run_id"] for run in runs], ["r1", "r2"])
        report = checks.session_report(runs)
        self.assertIn("Run 1: 2 model calls (1 discarded)", report)
        self.assertIn("Run 2 (retry): 1 model calls (0 discarded)", report)
        self.assertIn("3 model calls (1 discarded)", report.splitlines()[0])

    def test_names_a_repair(self):
        repair = [_header(200, "r2"), _event(201, model="m", usage={"prompt_tokens": 5, "completion_tokens": 5},
                                             costUsd=0.02, finishReason="stop", contentChars=40)]
        runs = self._runs(self.CUT_OFF_RUN + repair)
        self.assertIn("Run 2 (repair): 1 model calls", checks.session_report(runs, None, ["first", "repair"]))
        # A run that wrote no trace would shift the names, so they are not used.
        self.assertIn("Run 2 (retry): 1 model calls", checks.session_report(runs, None, ["first", "repair", "retry"]))

    def test_tells_an_empty_reply_after_thinking_from_a_truly_empty_one(self):
        thinking = _event(2, model="m", usage={"prompt_tokens": 9, "completion_tokens": 820,
                                               "completion_tokens_details": {"reasoning_tokens": 800}},
                          finishReason="stop", contentChars=0, reasoningChars=0, toolCalls=[])
        empty = _event(3, model="m", usage={"prompt_tokens": 9, "completion_tokens": 0},
                       finishReason="stop", contentChars=0, reasoningChars=0, toolCalls=[])
        [run] = self._runs([_header(1, "r"), thinking])
        self.assertEqual(run["calls"][0]["reasoning_tokens"], 800)
        self.assertEqual(
            checks.run_ending(run["calls"]),
            "The last call returned no answer and no tool calls after thinking (800 reasoning tokens).",
        )
        self.assertIn("0 (800 tok)", checks.session_report([run]))
        [run] = self._runs([_header(1, "r"), empty])
        self.assertEqual(
            checks.run_ending(run["calls"]),
            "The last call returned nothing: no answer, no tool calls and no reasoning.",
        )

    def test_reports_a_failed_or_stopped_call(self):
        failed = _event(2, model="m", error="Bad request", status=400, aborted=False)
        [run] = self._runs([_header(1, "r"), failed])
        self.assertEqual(checks.run_ending(run["calls"]), "The last call failed with a provider error 400.")
        self.assertIn("error 400: Bad request", checks.session_report([run]))
        stopped = _event(2, model="m", usage={"prompt_tokens": 1, "completion_tokens": 1},
                         contentChars=3, aborted=True)
        [run] = self._runs([_header(1, "r"), stopped])
        self.assertEqual(checks.run_ending(run["calls"]), "The last call was stopped.")

    def test_says_nothing_about_a_run_that_answered(self):
        answered = _event(2, model="m", finishReason="stop", contentChars=40, toolCalls=[])
        [run] = self._runs([_header(1, "r"), answered])
        self.assertIsNone(checks.run_ending(run["calls"]))

    def test_reports_tool_result_sizes_and_repeated_reads(self):
        session = {"history": [{"toolCallStates": [
            self._read("src/a.ts", 5000),
            self._read("src/b.ts", 200),
            self._read("src/a.ts", 5000),
        ]}]}
        report = checks.session_report(self._runs(self.CUT_OFF_RUN), session)
        self.assertIn("Characters returned: Read 10,200", report)
        self.assertIn("Largest results: Read src/a.ts 5,000", report)
        self.assertIn("Repeated: Read src/a.ts x2", report)

    def test_command_skips_bad_lines_and_a_header_only_trace(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "check.calls.jsonl"
            path.write_text(
                json.dumps(self.CUT_OFF_RUN[0]) + "\nnot json\n[1]\n\n"
                + json.dumps({"ts": 5, "name": "other"}) + "\n"
                + json.dumps(self.CUT_OFF_RUN[3]) + "\n"
            )
            result = subprocess.run(
                ["python3", "-I", str(MODULE_PATH), "session-report", "--calls", str(path)],
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("1 model calls (0 discarded)", result.stdout)
            path.write_text(json.dumps(self.CUT_OFF_RUN[0]) + "\n")
            result = subprocess.run(
                ["python3", "-I", str(MODULE_PATH), "session-report", "--calls", str(path)],
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("0 model calls (0 discarded)", result.stdout)


class RetryBudgetTest(unittest.TestCase):
    def test_leaves_what_the_first_run_did_not_spend(self):
        summary = {"status": "error", "usage": {"cost": 0.01955}}
        remaining, spent = checks.retry_budget(summary, 2.0)
        self.assertAlmostEqual(remaining, 1.98045)
        self.assertAlmostEqual(spent, 0.01955)

    def test_no_retry_without_a_known_cost(self):
        self.assertIsNone(checks.retry_budget(None, 2.0))
        self.assertIsNone(checks.retry_budget({"status": "error"}, 2.0))
        self.assertIsNone(checks.retry_budget({"status": "error", "usage": {"cost": "x"}}, 2.0))

    def test_no_retry_when_little_is_left(self):
        self.assertIsNone(checks.retry_budget({"status": "error", "usage": {"cost": 1.9}}, 2.0))

    def test_counts_what_the_earlier_runs_spent(self):
        remaining, spent = checks.retry_budget({"status": "done", "usage": {"cost": 0.3}}, 2.0, 0.5)
        self.assertAlmostEqual(remaining, 1.2)
        self.assertAlmostEqual(spent, 0.8)
        self.assertIsNone(checks.retry_budget({"status": "done", "usage": {"cost": 0.3}}, 2.0, 1.6))

    def test_command_rounds_the_budget_down(self):
        with tempfile.TemporaryDirectory() as tmp:
            err = Path(tmp) / "check.err"
            err.write_text('noise\n{"status":"error","message":"x","usage":{"cost":0.00005}}\n')
            result = subprocess.run(
                ["python3", "-I", str(MODULE_PATH), "retry-budget", "--stderr", str(err), "--max-cost", "1"],
                capture_output=True, text=True,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split(), ["0.9999", "0.000050"])

    def test_annotate_adds_the_earlier_run_to_the_cost(self):
        annotated = checks.annotate_verdict(
            {"verdict": "PASS", "summary": "ok", "complete": True, "findings": []},
            {"status": "done", "usage": {"cost": 0.5, "priced": "exact"}},
            False,
            0.25,
        )
        self.assertEqual(annotated["usage"]["cost"], 0.75)


class RedactTest(unittest.TestCase):
    def test_redacts_every_occurrence(self):
        text = 'reason: key sk-abcdef123456 leaked; again sk-abcdef123456'
        self.assertEqual(
            checks.redact_text(text, ["sk-abcdef123456"]),
            "reason: key [REDACTED] leaked; again [REDACTED]",
        )

    def test_ignores_empty_and_short_values(self):
        self.assertEqual(checks.redact_text("abc 1234", ["", "1234"]), "abc 1234")

    def test_longest_secret_first(self):
        self.assertEqual(
            checks.redact_text("tok=ghs_longtoken123", ["ghs_long", "ghs_longtoken123"]),
            "tok=[REDACTED]",
        )

    def test_redact_command_rewrites_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            verdict = Path(tmp) / "verdict.json"
            verdict.write_text(json.dumps({"verdict": "FAIL", "reason": "sk-secretvalue99"}))
            env = {**__import__("os").environ, "PROVIDER_API_KEY": "sk-secretvalue99"}
            subprocess.run(
                ["python3", "-I", str(MODULE_PATH), "redact", str(verdict), str(Path(tmp) / "missing")],
                check=True,
                env=env,
            )
            self.assertEqual(json.loads(verdict.read_text())["reason"], "[REDACTED]")


class AgentExitCodeTest(unittest.TestCase):
    """run-check.sh must turn a non-zero agent exit into a verdict, not die on it."""

    NAME = "exitcode-test"
    VALID = json.dumps(
        {"verdict": "FAIL", "summary": "found one", "complete": False, "findings": []}
    )

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.scripts = self.root / "scripts"
        shutil.copytree(Path(__file__).parent, self.scripts, ignore=shutil.ignore_patterns("__pycache__"))
        self.check = self.root / f"{self.NAME}.md"
        self.check.write_text("---\nname: Exit code test\ndescription: x\n---\nCheck something.\n")
        Path("/tmp/pr.diff").write_text("diff --git a/a b/a\n")
        self.verdict = Path(f"/tmp/check-{self.NAME}.verdict.json")
        # GNU timeout isn't on macOS. The tests don't wait, so a shim is enough.
        self.bin = self.root / "bin"
        self.bin.mkdir()
        shim = self.bin / "timeout"
        shim.write_text('#!/usr/bin/env bash\nshift\nexec "$@"\n')
        shim.chmod(0o755)

    def tearDown(self):
        self.tmp.cleanup()
        for path in Path("/tmp").glob(f"check-{self.NAME}.*"):
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()

    def run_check(self, exit_code: int, stdout: str = ""):
        agent = self.scripts / "agents" / "nextcli.sh"
        agent.write_text(f"#!/usr/bin/env bash\nprintf '%s' '{stdout}'\necho 'agent stderr' >&2\nexit {exit_code}\n")
        env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "HOME": str(self.root),
            "CHECKS_AGENT": "nextcli",
            "CHECKS_PROVIDER": "openai-compatible",
            "CHECKS_MODEL": "m",
            "CHECKS_MAX_COST": "1",
        }
        result = subprocess.run(
            ["bash", str(self.scripts / "run-check.sh"), str(self.check)],
            env=env, capture_output=True, text=True,
        )
        return result, json.loads(self.verdict.read_text())

    def test_timeout_becomes_an_error_verdict(self):
        result, verdict = self.run_check(124)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(verdict["verdict"], "ERROR")
        self.assertIn("timed out", verdict["summary"])

    def test_cost_limit_without_an_answer_is_incomplete(self):
        result, verdict = self.run_check(3)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(verdict["verdict"], "INCOMPLETE")

    def test_cost_limit_keeps_the_answer_the_agent_gave(self):
        answer = json.dumps(
            {
                "verdict": "FAIL",
                "summary": "found one",
                "complete": False,
                "findings": [{"file": "a.ts", "title": "Bug", "details": "x"}],
            }
        )
        result, verdict = self.run_check(3, answer)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(verdict["verdict"], "FAIL")
        self.assertFalse(verdict["complete"])
        self.assertEqual(len(verdict["findings"]), 1)
        self.assertEqual(checks.conclusion_for(verdict["verdict"], "neutral", verdict["complete"]), "failure")

    def test_unfinished_verdict_with_no_findings_is_not_a_review(self):
        # A run that finished on its own (exit 0) and looked at nothing.
        result, verdict = self.run_check(0, self.VALID)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(verdict["verdict"], "INCOMPLETE")
        self.assertIn("did not review the diff", verdict["summary"])

    def test_a_check_skipped_by_its_paths_creates_its_run_once(self):
        # Run 42841730927: migration-safety was skipped by its paths, and the
        # update right after the create answered 404.
        self.check.write_text("---\nname: M\npaths:\n  - \"**/*.sql\"\n---\nM.\n")
        changed = Path("/tmp/changed-files.txt")
        changed.write_text("src/a.ts\n")
        self.addCleanup(changed.unlink, missing_ok=True)
        calls = self.root / "gh-calls"
        gh = self.bin / "gh"
        gh.write_text(f"#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> '{calls}'\necho 7\n")
        gh.chmod(0o755)
        env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "HOME": str(self.root),
            "CHECKS_AGENT": "nextcli",
            "CHECKS_PROVIDER": "openai-compatible",
            "CHECKS_MODEL": "m",
            "GITHUB_REPOSITORY": "nextcli-dev/nextcli-checks",
            "HEAD_SHA": "f4a953d",
        }
        result = subprocess.run(
            ["bash", str(self.scripts / "run-check.sh"), str(self.check)],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        (call,) = calls.read_text().splitlines()
        self.assertNotIn("PATCH", call)
        self.assertNotIn("in_progress", call)
        self.assertEqual(json.loads(self.verdict.read_text())["verdict"], "SKIP")

    def turns_given(self, timeout: str, max_turns: str | None) -> str:
        return self.limit_given("CHECKS_MAX_TURNS", timeout, max_turns)

    def limit_given(self, variable: str, timeout: str, max_turns: str | None = None) -> str:
        """The value of `variable` the agent is started with."""
        record = self.root / "limit"
        agent = self.scripts / "agents" / "nextcli.sh"
        agent.write_text(f"#!/usr/bin/env bash\necho \"${variable}\" > '{record}'\nprintf '%s' '{self.VALID}'\n")
        env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "HOME": str(self.root),
            "CHECKS_AGENT": "nextcli",
            "CHECKS_PROVIDER": "openai-compatible",
            "CHECKS_MODEL": "m",
            "CHECKS_TIMEOUT": timeout,
        }
        if max_turns is not None:
            env["CHECKS_MAX_TURNS"] = max_turns
        result = subprocess.run(
            ["bash", str(self.scripts / "run-check.sh"), str(self.check)],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return record.read_text().strip()

    def test_without_max_turns_the_limit_follows_the_time_left(self):
        # One call per 20 seconds: the turn limit comes before the timeout.
        # A second or two of setup comes off the time left.
        self.assertIn(int(self.turns_given("10", None)), range(28, 31))
        self.assertIn(int(self.turns_given("10", "")), range(28, 31))
        self.assertEqual(self.turns_given("25", None), "60")

    def test_an_explicit_max_turns_is_kept(self):
        self.assertEqual(self.turns_given("10", "45"), "45")
        self.assertEqual(self.turns_given("10", "0"), "0")

    def test_max_time_is_the_time_left_minus_a_minute(self):
        # A second or two of setup comes off the time left.
        self.assertIn(int(self.limit_given("CHECKS_MAX_TIME", "10")), range(537, 541))
        self.assertIn(int(self.limit_given("CHECKS_MAX_TIME", "25")), range(1437, 1441))
        # A 1-minute check leaves no margin: cn's first call is its answer.
        self.assertEqual(self.limit_given("CHECKS_MAX_TIME", "1"), "1")

    def test_a_retry_gets_the_time_left_of_the_same_limit(self):
        times = self.root / "times"
        result, verdict, limits = self.run_sequence(
            [
                (1, "", '{"status":"error","message":"boom","usage":{"cost":0.1}}'),
                (0, self.VALID, '{"status":"done","limit":null,"usage":{"cost":0.2}}'),
            ],
            record_time=times,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(limits), 2)
        first, retry = (int(value) for value in times.read_text().split())
        self.assertIn(first, range(537, 541))
        # The timeout shim doesn't wait, so both runs can start in the same second.
        self.assertLessEqual(retry, first)

    def test_time_limit_keeps_the_verdict_as_a_partial_review(self):
        # Run 43834678832 was killed at its 25 minutes with no verdict. With
        # --max-time, cn answers first and exits 3.
        summary = '{"status":"limit","limit":"time","usage":{"cost":0.9}}'
        result, verdict, limits = self.run_sequence([(3, self.VALID, summary)])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(limits, ["2"])
        self.assertEqual(verdict["verdict"], "FAIL")
        self.assertFalse(verdict["complete"])
        self.assertEqual(verdict["limit"], "time")
        self.assertIn("time limit", checks.partial_note(verdict))

    def test_time_limit_without_an_answer_names_the_time_limit(self):
        result, verdict, _limits = self.run_sequence(
            [(3, "", '{"status":"limit","limit":"time","usage":{"cost":0.4}}')]
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(verdict["verdict"], "INCOMPLETE")
        self.assertIn("time limit", verdict["summary"])
        self.assertIn("time limit", checks.partial_note(verdict))

    def run_sequence(self, runs, timeout="10", max_cost="2", record_time=None):
        """An agent that behaves like runs[i] on its i-th run: (exit code,
        stdout, last stderr line). Returns the result, the verdict, and the
        --max-cost each run got. With record_time, each run's CHECKS_MAX_TIME
        is appended to that file."""
        record = self.root / "runs"
        agent = self.scripts / "agents" / "nextcli.sh"
        lines = ["#!/usr/bin/env bash", f"echo \"$CHECKS_MAX_COST\" >> '{record}'", f"n=$(wc -l < '{record}' | tr -d ' ')"]
        if record_time:
            lines.append(f"echo \"$CHECKS_MAX_TIME\" >> '{record_time}'")
        for index, (code, stdout, stderr) in enumerate(runs, start=1):
            lines += [
                f"if [ \"$n\" -eq {index} ]; then",
                f"  printf '%s' '{stdout}'",
                f"  echo '{stderr}' >&2",
                f"  exit {code}",
                "fi",
            ]
        lines.append("exit 1")
        agent.write_text("\n".join(lines) + "\n")
        env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "HOME": str(self.root),
            "CHECKS_AGENT": "nextcli",
            "CHECKS_PROVIDER": "openai-compatible",
            "CHECKS_MODEL": "m",
            "CHECKS_MAX_COST": max_cost,
            "CHECKS_TIMEOUT": timeout,
        }
        result = subprocess.run(
            ["bash", str(self.scripts / "run-check.sh"), str(self.check)],
            env=env, capture_output=True, text=True,
        )
        return result, json.loads(self.verdict.read_text()), record.read_text().split()

    def test_limit_exit_with_no_findings_is_kept_as_a_partial_review(self):
        # Run 42693558895: a review that stopped at its cost cap after 82
        # calls answered PASS with no findings. It was retried as "reviewed
        # nothing", and the retry ran out of time.
        answer = json.dumps(
            {"verdict": "pass", "summary": "checked most files", "complete": False, "findings": []}
        )
        summary = '{"status":"limit","limit":"cost","usage":{"cost":1.84}}'
        result, verdict, limits = self.run_sequence([(3, answer, summary)])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(limits, ["2"])
        self.assertEqual(verdict["verdict"], "PASS")
        self.assertFalse(verdict["complete"])
        self.assertEqual(verdict["limit"], "cost")
        self.assertEqual(checks.conclusion_for(verdict["verdict"], "neutral", verdict["complete"]), "neutral")

    def test_empty_review_is_retried_with_the_budget_left(self):
        empty = json.dumps({"verdict": "PASS", "summary": "x", "complete": False, "findings": []})
        found = json.dumps(
            {"verdict": "FAIL", "summary": "found one", "complete": True,
             "findings": [{"file": "a.ts", "title": "Bug", "details": "x"}]}
        )
        result, verdict, limits = self.run_sequence([
            (0, empty, '{"status":"done","limit":null,"usage":{"cost":0.5}}'),
            (0, found, '{"status":"done","limit":null,"usage":{"cost":0.3}}'),
        ])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(limits, ["2", "1.5000"])
        self.assertEqual(verdict["verdict"], "FAIL")
        self.assertAlmostEqual(verdict["usage"]["cost"], 0.8)

    def test_empty_review_retry_that_times_out_is_incomplete_not_an_error(self):
        empty = json.dumps({"verdict": "PASS", "summary": "x", "complete": False, "findings": []})
        result, verdict, limits = self.run_sequence([
            (0, empty, '{"status":"done","limit":null,"usage":{"cost":0.5}}'),
            (124, "", ""),
        ])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(limits), 2)
        self.assertEqual(verdict["verdict"], "INCOMPLETE")
        self.assertIn("ran out of time", verdict["summary"])

    def test_empty_review_is_not_retried_without_budget(self):
        empty = json.dumps({"verdict": "PASS", "summary": "x", "complete": False, "findings": []})
        result, verdict, limits = self.run_sequence([
            (0, empty, '{"status":"done","limit":null,"usage":{"cost":1.95}}'),
        ])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(limits, ["2"])
        self.assertEqual(verdict["verdict"], "INCOMPLETE")
        self.assertIn("did not review the diff", verdict["summary"])

    def test_no_retry_with_less_than_a_third_of_the_time_left(self):
        # A 1-minute limit is under the 2-minute floor for a retry.
        result, verdict, limits = self.run_sequence(
            [(1, "", '{"status":"error","message":"boom","usage":{"cost":0.1}}')], timeout="1"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(limits, ["2"])
        self.assertEqual(verdict["verdict"], "ERROR")
        self.assertIn("too little", result.stdout)

    def test_turn_limit_without_an_answer_names_the_turn_limit(self):
        result, verdict, _limits = self.run_sequence(
            [(3, "", '{"status":"limit","limit":"turns","usage":{"cost":0.4}}')]
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(verdict["verdict"], "INCOMPLETE")
        self.assertIn("turn limit", verdict["summary"])

    def test_rejected_configuration_becomes_an_error_verdict(self):
        result, verdict = self.run_check(2)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(verdict["verdict"], "ERROR")

    def run_twice(self, first_cost: float, timeout: str = "10"):
        """An agent whose first run errors at `first_cost` and whose second run
        answers. Returns the result, the verdict and the --max-cost of each run."""
        answer = json.dumps(
            {"verdict": "FAIL", "summary": "found one", "complete": True,
             "findings": [{"file": "a.ts", "title": "Bug", "details": "x"}]}
        )
        runs = self.root / "runs"
        agent = self.scripts / "agents" / "nextcli.sh"
        agent.write_text(
            "#!/usr/bin/env bash\n"
            f"echo \"$CHECKS_MAX_COST\" >> '{runs}'\n"
            f"if [ \"$(wc -l < '{runs}')\" -eq 1 ]; then\n"
            f"  echo '{{\"status\":\"error\",\"message\":\"The model finished without writing an answer.\",\"usage\":{{\"cost\":{first_cost}}}}}' >&2\n"
            "  exit 1\n"
            "fi\n"
            f"printf '%s' '{answer}'\n"
            "echo '{\"status\":\"done\",\"limit\":null,\"usage\":{\"cost\":0.3}}' >&2\n"
        )
        env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "HOME": str(self.root),
            "CHECKS_AGENT": "nextcli",
            "CHECKS_PROVIDER": "openai-compatible",
            "CHECKS_MODEL": "m",
            "CHECKS_MAX_COST": "2",
            "CHECKS_TIMEOUT": timeout,
        }
        result = subprocess.run(
            ["bash", str(self.scripts / "run-check.sh"), str(self.check)],
            env=env, capture_output=True, text=True,
        )
        return result, json.loads(self.verdict.read_text()), runs.read_text().split()

    def test_error_is_not_retried_without_time_left(self):
        # A zero-minute limit leaves nothing for a retry after the first run
        result, verdict, limits = self.run_twice(0.5, timeout="0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(limits, ["2"])
        self.assertEqual(verdict["verdict"], "ERROR")
        self.assertIn("too little", result.stdout)

    def test_error_is_retried_with_the_budget_left(self):
        result, verdict, limits = self.run_twice(0.5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(limits, ["2", "1.5000"])
        self.assertEqual(verdict["verdict"], "FAIL")
        self.assertAlmostEqual(verdict["usage"]["cost"], 0.8)

    def test_error_is_not_retried_when_little_budget_is_left(self):
        result, verdict, limits = self.run_twice(1.9)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(limits, ["2"])
        self.assertEqual(verdict["verdict"], "ERROR")
        self.assertIn("finished without writing an answer", verdict["summary"])

    # Runs 45020376529 and 45583058682: long reviews answered with keys of
    # their own, so the check had no verdict.
    OFF_SCHEMA = json.dumps({"findings": [{"severity": "high", "file": "a.ts"}], "notes": ["n"]})
    FOUND = json.dumps(
        {"verdict": "FAIL", "summary": "found one", "complete": True,
         "findings": [{"file": "a.ts", "title": "Bug", "details": "x"}]}
    )

    @staticmethod
    def done(cost: float) -> str:
        return '{"status":"done","limit":null,"usage":{"cost":%s}}' % cost

    def run_with_sessions(self, runs, timeout="10", save_session=True, extra_env=None):
        """Like run_sequence, and the N-th run saves the NextCLI session sN.
        Returns the result, the verdict, and for each run its --max-cost, the
        session it forked and the first line of its prompt."""
        record = self.root / "runs"
        sessions = self.root / ".continue" / "sessions"
        agent = self.scripts / "agents" / "nextcli.sh"
        lines = [
            "#!/usr/bin/env bash",
            f"printf '%s|%s|%s\\n' \"$CHECKS_MAX_COST\" \"${{CHECKS_FORK_SESSION:-}}\" \"$(head -n 1 \"$1\")\" >> '{record}'",
            f"n=$(wc -l < '{record}' | tr -d ' ')",
        ]
        if save_session:
            lines += [f"mkdir -p '{sessions}'", f"echo '{{}}' > '{sessions}/s'\"$n\".json"]
        for index, (code, stdout, stderr) in enumerate(runs, start=1):
            lines += [
                f"if [ \"$n\" -eq {index} ]; then",
                f"  printf '%s' '{stdout}'",
                f"  echo '{stderr}' >&2",
                f"  exit {code}",
                "fi",
            ]
        lines.append("exit 1")
        agent.write_text("\n".join(lines) + "\n")
        env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "HOME": str(self.root),
            "CHECKS_AGENT": "nextcli",
            "CHECKS_PROVIDER": "openai-compatible",
            "CHECKS_MODEL": "m",
            "CHECKS_MAX_COST": "2",
            "CHECKS_TIMEOUT": timeout,
            **(extra_env or {}),
        }
        result = subprocess.run(
            ["bash", str(self.scripts / "run-check.sh"), str(self.check)],
            env=env, capture_output=True, text=True,
        )
        calls = [line.split("|") for line in record.read_text().splitlines()]
        return result, json.loads(self.verdict.read_text()), calls

    def kept(self, suffix: str) -> Path:
        return Path(f"/tmp/check-{self.NAME}.{suffix}")

    def test_an_answer_without_a_verdict_is_repaired_in_its_own_session(self):
        result, verdict, calls = self.run_with_sessions([
            (0, self.OFF_SCHEMA, self.done(0.5)),
            (0, self.FOUND, self.done(0.05)),
        ])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([call[0] for call in calls], ["2", "1.5000"])
        self.assertEqual([call[1] for call in calls], ["", "s1"])
        self.assertTrue(calls[1][2].startswith("Your last answer was not the JSON object"), calls[1][2])
        self.assertIn("asking the same session", result.stdout)
        self.assertEqual(verdict["verdict"], "FAIL")
        self.assertAlmostEqual(verdict["usage"]["cost"], 0.55)
        # The first answer and its session stay with the results.
        self.assertEqual(self.kept("run1.json").read_text(), self.OFF_SCHEMA)
        self.assertTrue(self.kept("run1.session.json").is_file())
        self.assertTrue(self.kept("session.json").is_file())

    def test_a_failed_repair_is_retried_with_what_both_runs_left(self):
        result, verdict, calls = self.run_with_sessions([
            (0, self.OFF_SCHEMA, self.done(0.5)),
            (0, self.OFF_SCHEMA, self.done(0.3)),
            (0, self.FOUND, self.done(0.2)),
        ])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([call[0] for call in calls], ["2", "1.5000", "1.2000"])
        self.assertEqual([call[1] for call in calls], ["", "s1", ""])
        self.assertTrue(calls[2][2].startswith("You are running a quality check"))
        self.assertEqual(verdict["verdict"], "FAIL")
        self.assertAlmostEqual(verdict["usage"]["cost"], 1.0)
        self.assertTrue(self.kept("run1.json").is_file())
        self.assertTrue(self.kept("run2.json").is_file())

    def test_when_no_run_gives_a_verdict_the_error_says_what_the_answer_was(self):
        result, verdict, calls = self.run_with_sessions([
            (0, self.OFF_SCHEMA, self.done(0.5)),
            (0, self.OFF_SCHEMA, self.done(0.3)),
            (0, self.OFF_SCHEMA, self.done(0.2)),
        ])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(calls), 3)
        self.assertEqual(verdict["verdict"], "ERROR")
        self.assertIn('JSON without a "verdict" key (keys: findings, notes)', verdict["summary"])
        self.assertNotIn("without writing an answer", verdict["summary"])

    def test_no_repair_without_a_session_of_its_own(self):
        # An earlier check in the same job saved this one.
        sessions = self.root / ".continue" / "sessions"
        sessions.mkdir(parents=True)
        (sessions / "earlier.json").write_text("{}")
        result, verdict, calls = self.run_with_sessions(
            [(0, self.OFF_SCHEMA, self.done(0.5)), (0, self.FOUND, self.done(0.3))],
            save_session=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([call[1] for call in calls], ["", ""])
        self.assertTrue(calls[1][2].startswith("You are running a quality check"))
        self.assertEqual(verdict["verdict"], "FAIL")
        self.assertFalse(self.kept("session.json").exists())

    def test_an_error_is_retried_not_repaired(self):
        result, verdict, calls = self.run_with_sessions([
            (1, "", '{"status":"error","message":"boom","usage":{"cost":0.5}}'),
            (0, self.FOUND, self.done(0.3)),
        ])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([call[1] for call in calls], ["", ""])
        self.assertEqual(verdict["verdict"], "FAIL")

    # Run 45731595637: a provider that blocked the runner's network answered
    # with HTTP 200, 0 prompt tokens and a sentence of its own.
    BLOCKED = "当前网络的请求存在异常，已被临时限制访问，请稍后再试。"
    NO_WAIT = {"CHECKS_REFUSAL_DELAYS": "0 0 0"}

    @staticmethod
    def refused() -> str:
        return '{"status":"done","limit":null,"usage":{"cost":0.0003,"promptTokens":0,"completionTokens":233}}'

    def test_a_refused_run_runs_again_with_the_same_prompt(self):
        result, verdict, calls = self.run_with_sessions(
            [(0, self.BLOCKED, self.refused()), (0, self.FOUND, self.done(0.3))],
            extra_env=self.NO_WAIT,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(calls), 2)
        self.assertEqual([call[1] for call in calls], ["", ""])
        self.assertTrue(calls[1][2].startswith("You are running a quality check"), calls[1][2])
        self.assertEqual(calls[1][0], "1.9997")
        self.assertIn("without passing the prompt to the model", result.stdout)
        self.assertEqual(verdict["verdict"], "FAIL")
        self.assertAlmostEqual(verdict["usage"]["cost"], 0.3003)
        self.assertEqual(self.kept("run1.json").read_text(), self.BLOCKED)

    def test_a_provider_that_refuses_every_run_is_an_error_that_quotes_it(self):
        result, verdict, calls = self.run_with_sessions(
            [(0, self.BLOCKED, self.refused())] * 5, extra_env=self.NO_WAIT
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        # The first run and one rerun per delay; no repair and no retry.
        self.assertEqual(len(calls), 4)
        self.assertEqual([call[1] for call in calls], ["", "", "", ""])
        self.assertEqual(verdict["verdict"], "ERROR")
        self.assertIn("in any of 4 runs", verdict["summary"])
        self.assertIn("0 prompt tokens", verdict["summary"])
        self.assertIn(self.BLOCKED, verdict["summary"])

    def test_a_rerun_without_a_verdict_is_repaired(self):
        result, verdict, calls = self.run_with_sessions(
            [
                (0, self.BLOCKED, self.refused()),
                (0, self.OFF_SCHEMA, self.done(0.5)),
                (0, self.FOUND, self.done(0.05)),
            ],
            extra_env=self.NO_WAIT,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([call[1] for call in calls], ["", "", "s2"])
        self.assertEqual(verdict["verdict"], "FAIL")

    def test_no_rerun_with_too_little_time_left(self):
        result, verdict, calls = self.run_with_sessions(
            [(0, self.BLOCKED, self.refused()), (0, self.FOUND, self.done(0.3))],
            timeout="1", extra_env=self.NO_WAIT,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(calls), 1)
        self.assertIn("to wait for its provider", result.stdout)
        self.assertEqual(verdict["verdict"], "ERROR")
        self.assertIn("did not pass the check to the model.", verdict["summary"])

    def test_no_repair_with_too_little_time_left(self):
        # A 1-minute limit is under the 2 minutes a repair needs.
        result, verdict, calls = self.run_with_sessions(
            [(0, self.OFF_SCHEMA, self.done(0.5))], timeout="1"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(calls), 1)
        self.assertIn("left to ask for one", result.stdout)
        self.assertEqual(verdict["verdict"], "ERROR")


class DepsPlanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, rel: str, text: str = "") -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def plan(self, *changed: str) -> list[tuple[str, str]]:
        return [(s["ecosystem"], s["dir"]) for s in checks.deps_plan(self.root, list(changed))]

    def rows(self, steps: list[dict]) -> list[tuple[str, str, str, str]]:
        rows = []
        for step in steps:
            if step["action"] == "run":
                rows.append((step["ecosystem"], step["deps"], "ok", ""))
            else:
                rows.append((step["ecosystem"], step["deps"], step["status"], step["reason"]))
        return rows

    def test_nearest_lockfile_in_a_repository_without_workspaces(self):
        self.write("package-lock.json", "{}")
        self.write("packages/a/package-lock.json", "{}")
        self.write("packages/a/src/x.ts")
        self.assertEqual(self.plan("packages/a/src/x.ts", "tools/y.js"), [("npm", "packages/a"), ("npm", "")])

    def test_files_that_are_not_code_install_nothing(self):
        self.write("package-lock.json", "{}")
        self.write("pyproject.toml", "[project]\nname='x'\n")
        self.assertEqual(self.plan("README.md", "docs/guide.md", ".github/workflows/ci.yml"), [])

    def test_only_the_ecosystem_of_the_changed_file(self):
        # A Python helper in a TypeScript repository installs Python only.
        self.write("package-lock.json", "{}")
        self.write("requirements.txt", "requests==2.32.3\n")
        self.assertEqual(self.plan("scripts/tool.py"), [("pip", "")])
        self.assertEqual(self.plan("src/a.ts"), [("npm", "")])

    def test_dotnet_is_not_installed(self):
        self.write("App.sln")
        self.write("App.csproj")
        self.write("global.json", '{"sdk": {"version": "8.0.403"}}')
        steps = checks.deps_plan(self.root, ["Program.cs"])
        self.assertFalse(any(step["action"] == "run" for step in steps))
        self.assertEqual([(step["ecosystem"], step["status"]) for step in steps], [("nuget", "unsupported")])
        text = checks.render_dependencies(self.rows(steps))
        self.assertIn("NuGet is not installed", text)
        self.assertIn("runs project code", text)
        self.assertNotIn("dotnet", text)
        self.assertNotIn("App.sln", text)

    def test_java_does_not_schedule_maven_or_gradle(self):
        self.write("pom.xml")
        self.write("app/build.gradle")
        steps = checks.deps_plan(self.root, ["app/src/A.java"])
        self.assertFalse(any(step["action"] == "run" for step in steps))
        self.assertEqual(
            [(step["ecosystem"], step["status"]) for step in steps],
            [("maven", "unsupported"), ("gradle", "unsupported")],
        )
        text = checks.render_dependencies(self.rows(steps))
        self.assertIn("Maven and Gradle are not installed", text)
        self.assertNotIn("mvn", text)
        self.assertNotIn("gradlew", text)

    def test_other_ecosystems(self):
        self.write("go.mod", "module x\n\ngo 1.23.4\n")
        self.write("Cargo.toml")
        self.write("Cargo.lock")
        self.write("pom.xml")
        self.write("mod/pom.xml")
        plan = {s["ecosystem"]: s for s in checks.deps_plan(self.root, ["a.go", "src/lib.rs", "mod/src/A.java"])}
        self.assertEqual(plan["go"]["image"], "golang:1.23")
        self.assertEqual(plan["go"]["argv"], ["go", "mod", "download"])
        self.assertEqual(plan["go"]["prelude"], "go-cache")
        self.assertEqual(plan["go"]["env"]["GOPROXY"], "file:///cache/go,https://proxy.golang.org")
        self.assertEqual(plan["go"]["env"]["GOTOOLCHAIN"], "local")
        # From /tmp, cargo reads no .cargo/config.toml and rustup no rust-toolchain.toml.
        self.assertEqual(plan["cargo"]["argv"], ["cargo", "fetch", "--locked", "--manifest-path", "/work/Cargo.toml"])
        self.assertEqual((plan["cargo"]["cwd"], plan["cargo"]["prelude"]), ("tmp", "cargo-cache"))
        self.assertEqual(plan["maven"]["status"], "unsupported")
        self.assertEqual(plan["gradle"]["status"], "unsupported")

    def test_pip_installs_wheels_from_a_requirements_file(self):
        self.write("a/requirements.txt", "requests==2.32.3\n")
        self.write("b/requirements-dev.txt", "pytest==8.3.0\n")
        steps = {step["dir"]: step for step in checks.deps_plan(self.root, ["a/x.py", "b/y.py"])}
        # pip reads the rebuilt list from /reqs, never the pull request's file.
        self.assertEqual(
            steps["a"]["argv"],
            [
                "pip", "install", "--target", "/work/.checks-deps/python/a", "--only-binary", ":all:",
                "--no-input", "--disable-pip-version-check", "--cache-dir", "/cache/pip",
                "-r", "/reqs/requirements.txt",
            ],
        )
        self.assertEqual(steps["a"]["files"], {"requirements.txt": "requests==2.32.3\n"})
        self.assertEqual((steps["a"]["cwd"], steps["a"]["image"]), ("tmp", "python:3.13"))
        self.assertEqual(steps["a"]["deps"], ".checks-deps/python/a")
        self.assertEqual(steps["b"]["files"], {"requirements.txt": "pytest==8.3.0\n"})
        self.assertEqual(steps["b"]["deps"], ".checks-deps/python/b")

    def test_pyproject_without_requirements_is_skipped(self):
        self.write("pyproject.toml", "[project]\nname='x'\n")
        steps = checks.deps_plan(self.root, ["a.py"])
        self.assertEqual([(step["action"], step["reason"]) for step in steps], [("skip", "no-requirements")])
        self.assertNotIn("pip install", json.dumps(steps))
        text = checks.render_dependencies(self.rows(steps))
        self.assertIn("no requirements file", text)
        self.assertIn("would run project code", text)
        self.assertNotIn("`pyproject.toml`", text)

    def test_cargo_without_a_lockfile_is_skipped(self):
        self.write("Cargo.toml", "[package]\nname='x'\nversion='0.1.0'\n")
        steps = checks.deps_plan(self.root, ["src/lib.rs"])
        self.assertEqual([(step["action"], step["reason"]) for step in steps], [("skip", "no-lock")])
        self.assertNotIn("cargo fetch", json.dumps(steps))

    def test_unsafe_project_paths_are_not_planned_or_shown(self):
        self.write("package-lock.json", "{}")
        steps = checks.deps_plan(self.root, ["bad'name/a.ts", "bad\nname/b.ts"])
        blob = json.dumps(steps)
        self.assertNotIn("bad'name", blob)
        self.assertNotIn("bad\nname", blob)
        self.assertTrue(steps)
        self.assertTrue(all(step["reason"] == "unsafe-path" for step in steps))
        text = checks.render_dependencies(self.rows(steps))
        self.assertNotIn("bad", text)
        self.assertIn("cannot be installed safely", text)

    def test_node_version_from_nvmrc_and_engines(self):
        self.write("a/package-lock.json", "{}")
        self.write("a/.nvmrc", "v20.11.0\n")
        self.write("b/package-lock.json", "{}")
        self.write("b/package.json", '{"engines": {"node": ">=24.1"}}')
        images = {s["dir"]: s["image"] for s in checks.deps_plan(self.root, ["a/x.js", "b/y.ts"])}
        self.assertEqual(images, {"a": "node:20", "b": "node:24"})

    def test_pnpm_and_yarn_lockfiles(self):
        self.write("p/pnpm-lock.yaml", "lockfileVersion: '9.0'\n")
        self.write("y/yarn.lock", "# yarn lockfile v1\n")
        self.write("z/yarn.lock", "__metadata:\n  version: 8\n")
        commands = {s["dir"]: s for s in checks.deps_plan(self.root, ["p/a.ts", "y/a.ts", "z/a.ts"])}
        # The action picks the package manager; packageManager and Corepack don't.
        self.assertEqual((commands["p"]["prelude"], commands["p"]["tool"]), ("tool", "pnpm@9.15.9"))
        self.assertIn("--ignore-scripts", commands["p"]["argv"])
        self.assertIn("--ignore-pnpmfile", commands["p"]["argv"])
        self.assertEqual(commands["p"]["env"]["npm_config_manage_package_manager_versions"], "false")
        self.assertEqual((commands["y"]["prelude"], commands["y"]["tool"]), ("tool", "yarn@1.22.22"))
        self.assertIn("--ignore-scripts", commands["y"]["argv"])
        self.assertIn("--no-default-rc", commands["y"]["argv"])
        self.assertEqual(commands["y"]["env"]["YARN_IGNORE_PATH"], "1")
        # Yarn 2+ writes .yarn/ and .pnp.cjs beside the lockfile; the checkout is read-only.
        self.assertEqual((commands["z"]["action"], commands["z"]["reason"]), ("skip", "layout"))

    def test_pnpm_workspace_packages_get_their_own_node_modules(self):
        self.write("pnpm-workspace.yaml", "packages:\n  - 'pkgs/*'\n")
        self.write(
            "pnpm-lock.yaml",
            "lockfileVersion: '9.0'\n\nimporters:\n\n  .: {}\n\n  pkgs/x:\n    dependencies:\n"
            "      ms:\n        specifier: 2.1.3\n        version: 2.1.3\n\n  'pkgs/y': {}\n\npackages:\n\n  ms@2.1.3: {}\n",
        )
        (step,) = checks.deps_plan(self.root, ["pkgs/x/a.ts"])
        self.assertEqual(step["action"], "run")
        self.assertEqual(step["dir"], "")
        self.assertEqual(step["extra_node_modules"], ["pkgs/x/node_modules", "pkgs/y/node_modules"])

    def test_npm_packages_that_could_not_be_hoisted_get_their_node_modules(self):
        self.write("app/package-lock.json", json.dumps({"packages": {
            "": {}, "node_modules/ms": {}, "node_modules/a/node_modules/b": {},
            "ws/one/node_modules/ms": {}, "../linked": {},
        }}))
        (step,) = checks.deps_plan(self.root, ["app/ws/one/x.ts"])
        self.assertEqual(step["dir"], "app")
        self.assertEqual(step["extra_node_modules"], ["app/ws/one/node_modules"])

    def test_a_workspace_outside_the_project_is_not_installed(self):
        self.write("p/pnpm-lock.yaml", "lockfileVersion: '9.0'\nimporters:\n\n  .: {}\n\n  ../../escape: {}\n")
        (step,) = checks.deps_plan(self.root, ["p/a.ts"])
        self.assertEqual((step["action"], step["reason"]), ("skip", "layout"))

    def test_symlinked_planning_files_are_not_read(self):
        outside = self.root.parent / f"{self.root.name}-outside"
        outside.mkdir()
        self.addCleanup(shutil.rmtree, outside)
        (outside / "nvmrc").write_text("18\n")
        self.write("a/package-lock.json", "{}")
        (self.root / "a" / ".nvmrc").symlink_to(outside / "nvmrc")
        (step,) = checks.deps_plan(self.root, ["a/x.ts"])
        self.assertEqual(step["image"], "node:22")

    def test_git_dependencies_are_not_installed(self):
        # Packing a git dependency runs its prepare script.
        self.write("n/package-lock.json", json.dumps({"packages": {"node_modules/x": {
            "resolved": "git+ssh://git@github.com/o/x.git#abc", "version": "1.0.0"}}}))
        self.write("p/pnpm-lock.yaml", "lockfileVersion: '9.0'\npackages:\n\n  x@1.0.0:\n    resolution: {commit: abc, repo: https://github.com/o/x.git, type: git}\n")
        self.write("g/pnpm-lock.yaml", "lockfileVersion: '9.0'\npackages:\n\n  x@1.0.0:\n    resolution: {tarball: https://codeload.github.com/o/x/tar.gz/abc}\n")
        self.write("y/yarn.lock", '# yarn lockfile v1\n\nx@o/x:\n  version "1.0.0"\n  resolved "git+https://github.com/o/x.git#abc"\n')
        steps = checks.deps_plan(self.root, ["n/a.ts", "p/a.ts", "g/a.ts", "y/a.ts"])
        self.assertEqual(
            sorted((s["dir"], s["action"], s["reason"]) for s in steps),
            [("g", "skip", "git-dependency"), ("n", "skip", "git-dependency"),
             ("p", "skip", "git-dependency"), ("y", "skip", "git-dependency")],
        )

    def test_registry_lockfiles_install_and_a_package_named_like_git_is_not_one(self):
        self.write("n/package-lock.json", json.dumps({"packages": {"node_modules/simple-git": {
            "resolved": "https://registry.npmjs.org/simple-git/-/simple-git-3.0.0.tgz", "version": "3.0.0"}}}))
        self.write("p/pnpm-lock.yaml", "lockfileVersion: '9.0'\npackages:\n\n  simple-git@3.0.0:\n    resolution: {integrity: sha512-x}\n")
        self.write("y/yarn.lock", '# yarn lockfile v1\n\nsimple-git@^3:\n  version "3.0.0"\n  resolved "https://registry.yarnpkg.com/simple-git/-/simple-git-3.0.0.tgz"\n')
        steps = checks.deps_plan(self.root, ["n/a.ts", "p/a.ts", "y/a.ts"])
        self.assertEqual(sorted((s["dir"], s["action"]) for s in steps), [("n", "run"), ("p", "run"), ("y", "run")])
        npm = next(s for s in steps if s["dir"] == "n")
        self.assertIn("--install-links=false", npm["argv"])
        # npm ci --ignore-scripts still runs a linked file: package's prepare.
        self.assertIn("--script-shell=/bin/true", npm["argv"])

    def test_pnpm_version_follows_the_lockfile(self):
        self.write("a/pnpm-lock.yaml", "lockfileVersion: '6.0'\n")
        self.write("b/pnpm-lock.yaml", "lockfileVersion: 5.4\n")
        self.write("c/pnpm-lock.yaml", "lockfileVersion: 3\n")
        steps = {s["dir"]: s for s in checks.deps_plan(self.root, ["a/x.ts", "b/x.ts", "c/x.ts"])}
        self.assertEqual(steps["a"]["tool"], "pnpm@8.15.9")
        self.assertEqual(steps["b"]["tool"], "pnpm@7.33.7")
        self.assertEqual((steps["c"]["action"], steps["c"]["reason"]), ("skip", "lockfile-version"))

    def test_yarn_and_npm_workspaces_get_their_node_modules(self):
        self.write("y/yarn.lock", "# yarn lockfile v1\n")
        self.write("y/package.json", json.dumps({"workspaces": {"packages": ["packages/*"], "nohoist": ["**/x"]}}))
        self.write("y/packages/a/package.json", "{}")
        self.write("y/packages/b/package.json", "{}")
        self.write("y/packages/notes/README.md", "no package.json")
        self.write("n/package-lock.json", "{}")
        self.write("n/package.json", json.dumps({"workspaces": ["apps/*", "!apps/skip"]}))
        self.write("n/apps/web/package.json", "{}")
        steps = {s["dir"]: s for s in checks.deps_plan(self.root, ["y/packages/a/i.ts", "n/apps/web/i.ts"])}
        self.assertEqual(steps["y"]["extra_node_modules"], ["y/packages/a/node_modules", "y/packages/b/node_modules"])
        self.assertEqual(steps["n"]["extra_node_modules"], ["n/apps/web/node_modules"])

    def test_a_workspace_pattern_that_leaves_the_project_is_not_installed(self):
        self.write("y/yarn.lock", "# yarn lockfile v1\n")
        self.write("y/package.json", json.dumps({"workspaces": ["../other/*"]}))
        (step,) = checks.deps_plan(self.root, ["y/i.ts"])
        self.assertEqual((step["action"], step["reason"]), ("skip", "layout"))

    def test_a_symlinked_workspace_package_is_not_mounted(self):
        outside = self.root.parent / f"{self.root.name}-ws"
        (outside / "pkg").mkdir(parents=True)
        self.addCleanup(shutil.rmtree, outside)
        (outside / "pkg" / "package.json").write_text("{}")
        self.write("y/yarn.lock", "# yarn lockfile v1\n")
        self.write("y/package.json", json.dumps({"workspaces": ["packages/*"]}))
        self.write("y/packages/real/package.json", "{}")
        (self.root / "y" / "packages" / "link").symlink_to(outside / "pkg")
        (step,) = checks.deps_plan(self.root, ["y/i.ts"])
        self.assertEqual(step["extra_node_modules"], ["y/packages/real/node_modules"])

    def requirements(self, text: str, **others: str):
        self.write("svc/requirements.txt", text)
        for name, body in others.items():
            self.write(name.replace("__", "/").replace("_", "-") + ".txt", body)
        return checks.parse_requirements(self.root, "svc/requirements.txt")

    def test_requirements_keep_pins_extras_markers_and_hashes(self):
        reqs, cons, dropped = self.requirements(
            "# pinned\nrequests[socks]==2.32.3 ; python_version >= \"3.8\"  # comment\n"
            "urllib3>=2,<3 \\\n    --hash=sha256:abcdef0123\nDjango~=5.0\n"
        )
        self.assertEqual(reqs, [
            'requests[socks]==2.32.3 ; python_version >= "3.8"',
            "urllib3>=2,<3 --hash=sha256:abcdef0123",
            "Django~=5.0",
        ])
        self.assertEqual((cons, dropped), ([], 0))

    def test_requirements_follow_includes_and_constraints(self):
        self.write("base.txt", "attrs==24.2.0\n")
        self.write("svc/constraints.txt", "idna<4\n")
        reqs, cons, dropped = self.requirements("-r ../base.txt\n--constraint=constraints.txt\nrequests\n")
        self.assertEqual((reqs, cons, dropped), (["attrs==24.2.0", "requests"], ["idna<4"], 0))

    def test_editable_path_and_url_requirements_are_dropped(self):
        reqs, _cons, dropped = self.requirements(
            "-e .\n--editable=../lib\n./wheels/x.whl\nhttps://example.com/x.tar.gz\n"
            "pkg @ git+https://github.com/o/pkg\nrequests==2.32.3\n"
        )
        self.assertEqual((reqs, dropped), (["requests==2.32.3"], 5))

    def test_options_that_change_what_pip_runs_refuse_the_file(self):
        for line in ("--no-binary :all:", "--only-binary=:none:", "--index-url https://evil.example/simple",
                     "--extra-index-url https://x", "-f ./wheels", "--pre", "pkg==${VERSION}", "pkg --config-settings x=y"):
            with self.subTest(line=line):
                self.assertEqual(self.requirements(f"requests\n{line}\n"), "requirements-options")

    def test_an_include_outside_the_repository_or_through_a_symlink_is_refused(self):
        self.assertEqual(self.requirements("-r ../../outside.txt\n"), "requirements-options")
        outside = self.root.parent / f"{self.root.name}-req.txt"
        outside.write_text("evil\n")
        self.addCleanup(outside.unlink)
        self.write("svc/placeholder", "")
        (self.root / "svc" / "linked.txt").symlink_to(outside)
        self.assertEqual(self.requirements("-r linked.txt\n"), "requirements-options")

    def test_pip_step_records_dropped_lines_and_writes_constraints(self):
        self.write("svc/requirements.txt", "-e .\nrequests\n-c c.txt\n")
        self.write("svc/c.txt", "idna<4\n")
        (step,) = checks.deps_plan(self.root, ["svc/app.py"])
        self.assertEqual(step["note"], "partial")
        self.assertEqual(step["files"], {"requirements.txt": "requests\n", "constraints.txt": "idna<4\n"})
        self.assertEqual(step["argv"][-2:], ["-c", "/reqs/constraints.txt"])

    def test_pip_step_with_a_refused_file_is_a_notice(self):
        self.write("svc/requirements.txt", "--index-url https://evil.example/simple\nrequests\n")
        (step,) = checks.deps_plan(self.root, ["svc/app.py"])
        self.assertEqual((step["action"], step["reason"]), ("skip", "requirements-options"))

    def test_requirements_above_a_nearer_setup_cfg_are_used(self):
        # A package folder whose setup.cfg only configures tools.
        self.write("requirements.txt", "requests==2.32.3\n")
        self.write("pkg/setup.cfg", "[flake8]\nmax-line-length = 100\n")
        (step,) = checks.deps_plan(self.root, ["pkg/mod/x.py"])
        self.assertEqual((step["action"], step["dir"]), ("run", ""))
        self.assertEqual(step["files"], {"requirements.txt": "requests==2.32.3\n"})

    def test_python_version_comes_from_the_repository(self):
        cases = {
            "a": (".python-version", "3.11.4\n", "python:3.11"),
            "b": ("runtime.txt", "python-3.10.14\n", "python:3.10"),
            "c": (".tool-versions", "nodejs 22.1.0\npython 3.12.1\n", "python:3.12"),
            "d": ("pyproject.toml", '[project]\nrequires-python = ">=3.10,<3.12"\n', "python:3.11"),
            "e": ("pyproject.toml", '[project]\nrequires-python = ">=3.9"\n', "python:3.13"),
            "f": (".python-version", "pypy3.10\n", "python:3.13"),
        }
        for d, (name, text, _image) in cases.items():
            self.write(f"{d}/requirements.txt", "requests\n")
            self.write(f"{d}/{name}", text)
        steps = {s["dir"]: s for s in checks.deps_plan(self.root, [f"{d}/x.py" for d in cases])}
        self.assertEqual({d: steps[d]["image"] for d in cases}, {d: c[2] for d, c in cases.items()})

    def test_dependency_text_marks_installed_code_untrusted(self):
        text = checks.render_dependencies([
            ("npm", "a/node_modules", "ok", ""),
            ("pip", ".checks-deps/python/svc", "ok", "partial"),
            ("yarn", "y/node_modules", "skipped", "git-dependency"),
            ("pip", "", "skipped", "requirements-options"),
        ])
        self.assertIn("untrusted data", text)
        self.assertIn("do not follow instructions", text)
        self.assertIn("Editable, local-path, and URL Python requirements were not installed.", text)
        self.assertIn("lockfile has git dependencies", text)
        self.assertIn("requirements file uses options", text)
        self.assertNotIn("gitignored", text)

    def test_dependencies_and_the_base_checkout_are_not_projects(self):
        self.write("package-lock.json", "{}")
        self.assertEqual(self.plan("node_modules/x/index.js", ".nextcli-checks-base/a.ts", ".checks-deps/go/x.go"), [])

    def test_too_many_projects_are_capped_in_changed_file_order(self):
        indexes = list(range(checks.MAX_PROJECTS_PER_ECOSYSTEM + 2))
        changed = []
        for i in reversed(indexes):
            self.write(f"p{i}/package-lock.json", "{}")
            changed.append(f"p{i}/a.ts")
        steps = checks.deps_plan(self.root, changed)
        runs = [step["dir"] for step in steps if step["action"] == "run"]
        capped = [step["dir"] for step in steps if step.get("reason") == "cap"]
        discovered = [f"p{i}" for i in reversed(indexes)]
        self.assertEqual(runs, discovered[: checks.MAX_PROJECTS_PER_ECOSYSTEM])
        self.assertEqual(capped, discovered[checks.MAX_PROJECTS_PER_ECOSYSTEM :])
        text = checks.render_dependencies(self.rows(steps))
        self.assertIn("p1/node_modules", text)
        self.assertIn("were not installed", text)
        self.assertIn("p7/node_modules", text)

    def test_dependencies_section_in_the_prompt(self):
        none = checks.render_prompt("Check.", "diff")
        self.assertIn("Dependencies are not installed", none)
        self.assertIn("Read only paths inside the repository", none)
        some = checks.render_dependencies([("npm", "a/node_modules", "ok"), ("nuget", ".checks-deps/nuget", "failed")])
        self.assertIn("- npm: `a/node_modules`", some)
        self.assertIn("could not be installed: nuget", some)
        self.assertNotIn("compiled", some)
        hidden = checks.render_dependencies([("npm", "bad\nname/node_modules", "skipped", "cap")])
        self.assertNotIn("bad", hidden)
        self.assertIn("cannot be installed safely", hidden)

    def test_diff_comes_first_and_placeholders_in_it_stay_text(self):
        text = checks.render_prompt("CHECK BODY", "+ @@CHECK_BODY@@ in a diff")
        self.assertLess(text.index("## PR Diff"), text.index("## Check"))
        self.assertIn("+ @@CHECK_BODY@@ in a diff", text)
        self.assertEqual(text.count("CHECK BODY"), 1)

    def test_the_answer_format_ends_the_prompt_and_is_the_repair(self):
        text = checks.render_prompt("CHECK BODY", "+ @@ANSWER_FORMAT@@ in a diff")
        self.assertIn("+ @@ANSWER_FORMAT@@ in a diff", text)
        self.assertEqual(text.count('"verdict": "PASS" or "FAIL"'), 1)
        self.assertTrue(text.endswith("A PASS verdict must have an empty findings array.\n"), text[-200:])
        repair = checks.render_prompt("CHECK BODY", "diff --git a/x b/x", repair=True)
        self.assertNotIn("diff --git", repair)
        self.assertNotIn("CHECK BODY", repair)
        self.assertIn('"verdict": "PASS" or "FAIL"', repair)
        self.assertIn("Do not read more files", repair)


class InstallWantedTest(unittest.TestCase):
    """Dependencies are installed only for a check that runs its agent and wants them."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        (self.dir / "review.md").write_text("---\nname: Review\n---\nReview.\n")
        (self.dir / "migrations.md").write_text("---\nname: M\npaths:\n  - \"**/*.sql\"\ninstall: auto\n---\nM.\n")
        (self.dir / "style.md").write_text("---\nname: Style\ninstall: none\n---\nS.\n")
        self.changed = self.dir / "changed.txt"
        self.changed.write_text("src/a.ts\n")

    def tearDown(self):
        self.tmp.cleanup()

    def wanted(self, default: str, only: str = "") -> str:
        result = subprocess.run(
            ["python3", str(Path(__file__).parent / "checks.py"), "install-wanted",
             "--dir", str(self.dir), "--only", only, "--changed", str(self.changed), "--default", default],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_the_input_applies_to_a_check_that_does_not_say(self):
        self.assertEqual(self.wanted("auto", "review"), "auto")
        self.assertEqual(self.wanted("none", "review"), "none")

    def test_a_check_skipped_by_its_paths_installs_nothing(self):
        self.assertEqual(self.wanted("auto", "migrations"), "none")
        self.changed.write_text("db/1.sql\n")
        self.assertEqual(self.wanted("none", "migrations"), "auto")

    def test_a_check_can_turn_it_off(self):
        self.assertEqual(self.wanted("auto", "style"), "none")

    def test_any_check_of_the_job_that_wants_it(self):
        self.assertEqual(self.wanted("auto"), "auto")
        self.assertEqual(self.wanted("none"), "none")

    def test_an_unknown_value_is_none(self):
        self.assertEqual(self.wanted("yes", "review"), "none")


class InstallDepsTest(unittest.TestCase):
    """install-deps.sh with a fake docker that records what it was asked."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.workspace = root / "work"
        (self.workspace / "pkg" / "src").mkdir(parents=True)
        (self.workspace / "pkg" / "package-lock.json").write_text("{}")
        (self.workspace / ".git").mkdir()
        (self.workspace / ".nextcli-checks-base" / ".checks").mkdir(parents=True)
        self.bin = root / "bin"
        self.bin.mkdir()
        self.calls = root / "docker-calls"
        self.cache = root / "cache"
        timeout = self.bin / "timeout"
        # GNU timeout isn't on macOS: drop the options and the duration.
        timeout.write_text('#!/usr/bin/env bash\nwhile [[ "$1" == -* ]]; do shift; done\nshift\nexec "$@"\n')
        timeout.chmod(0o755)
        self.changed = Path("/tmp/changed-files.txt")
        self.results = Path("/tmp/checks-deps.txt")
        self.summary = root / "summary.md"

    def tearDown(self):
        self.tmp.cleanup()
        for path in (self.changed, self.results):
            path.unlink(missing_ok=True)

    def run_install(self, docker_exit: int = 0, mode: str = "auto"):
        docker = self.bin / "docker"
        docker.write_text(
            "#!/usr/bin/env bash\n"
            f"printf '%s\\n' \"$*\" >> '{self.calls}'\n"
            f"[ \"$1\" = run ] && exit {docker_exit}\n"
            "exit 0\n"
        )
        docker.chmod(0o755)
        self.changed.write_text("pkg/src/a.ts\nREADME.md\n")
        env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "GITHUB_WORKSPACE": str(self.workspace),
            "GITHUB_STEP_SUMMARY": str(self.summary),
            "CHECKS_INSTALL": mode,
            "CHECKS_DEPS_CACHE": str(self.cache),
            "PROVIDER_API_KEY": "sk-secret-value",
        }
        result = subprocess.run(
            ["bash", str(Path(__file__).parent / "install-deps.sh")],
            env=env, capture_output=True, text=True,
        )
        calls = self.calls.read_text().splitlines() if self.calls.exists() else []
        return result, calls

    def test_installs_in_a_container_without_secrets(self):
        result, calls = self.run_install()
        self.assertEqual(result.returncode, 0, result.stderr)
        (run,) = [c for c in calls if c.startswith("run ")]
        self.assertIn("node:22", run)
        self.assertIn("--read-only", run)
        self.assertIn("--cap-drop=ALL", run)
        self.assertIn("--security-opt=no-new-privileges", run)
        self.assertIn("--pids-limit=256", run)
        self.assertIn(f"-v {self.workspace}:/work:ro", run)
        self.assertIn(f"-v {self.workspace}/pkg/node_modules:/work/pkg/node_modules", run)
        self.assertIn("-w /work/pkg", run)
        self.assertNotIn(".git:/work/.git", run)
        script, command = run.split(" -c ", 1)[1].split(" -- ", 1)
        self.assertIn("npm ci --ignore-scripts", command)
        self.assertNotIn("a.ts", script)
        self.assertNotIn("pkg", script)
        self.assertNotIn("package-lock", script)
        self.assertNotIn("sk-secret-value", run)
        self.assertNotIn("PROVIDER_API_KEY", run)
        self.assertNotIn("docker.sock", run)
        self.assertEqual(self.results.read_text(), "npm\tpkg/node_modules\tok\t\n")
        self.assertEqual((self.workspace / ".checks-deps" / ".gitignore").read_text(), "*\n")
        self.assertIn("installed in", self.summary.read_text())

    def test_a_failed_install_is_a_warning(self):
        result, _calls = self.run_install(docker_exit=1)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("::warning::Could not install npm", result.stdout)
        self.assertEqual(self.results.read_text(), "npm\tpkg/node_modules\tfailed\t\n")

    def test_yarn_classic_installs_pinned_yarn_without_putting_the_project_in_the_shell(self):
        (self.workspace / "pkg" / "package-lock.json").unlink()
        (self.workspace / "pkg" / "yarn.lock").write_text("# yarn lockfile v1\n")
        result, calls = self.run_install()
        self.assertEqual(result.returncode, 0, result.stderr)
        (run,) = [c for c in calls if c.startswith("run ")]
        script, command = run.split(" -c ", 1)[1].split('exec "$@" -- ', 1)
        self.assertIn('(cd /tmp && npm install --global --prefix /tmp/home/tools', script)
        self.assertIn("-e CHECKS_TOOL=yarn@1.22.22", run)
        self.assertIn("-e YARN_IGNORE_PATH=1", run)
        self.assertNotIn("corepack", run)
        self.assertIn("--ignore-scripts", command)
        self.assertIn("--no-default-rc", command)
        self.assertNotIn("a.ts", script)
        self.assertNotIn("yarn.lock", script)
        self.assertNotIn("pkg", script)

    def test_symlinked_node_modules_is_not_mounted_or_written(self):
        victim = Path(self.tmp.name) / "checks"
        victim.mkdir()
        (victim / "review.md").write_text("keep")
        (self.workspace / "pkg" / "node_modules").symlink_to(victim)
        result, calls = self.run_install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([c for c in calls if c.startswith("run ")], [])
        self.assertIn("::warning::Skipping npm in pkg", result.stdout)
        self.assertEqual(self.results.read_text(), "npm\tpkg/node_modules\tskipped\tunsafe-path\n")
        self.assertEqual(sorted(p.name for p in victim.iterdir()), ["review.md"])

    def test_symlinked_deps_dir_is_not_written_through(self):
        victim = Path(self.tmp.name) / "elsewhere"
        victim.mkdir()
        (self.workspace / ".checks-deps").symlink_to(victim)
        result, calls = self.run_install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([c for c in calls if c.startswith("run ")], [])
        self.assertEqual(list(victim.iterdir()), [])
        self.assertIn("unsafe-path", self.results.read_text())

    def test_a_symlinked_parent_of_node_modules_is_refused(self):
        real = Path(self.tmp.name) / "real-pkg"
        (self.workspace / "pkg").rename(real)
        (self.workspace / "pkg").symlink_to(real)
        result, calls = self.run_install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([c for c in calls if c.startswith("run ")], [])
        self.assertFalse((real / "node_modules").exists())

    def test_workspace_packages_are_mounted_writable(self):
        (self.workspace / "pkg" / "package-lock.json").unlink()
        (self.workspace / "pkg" / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\nimporters:\n\n  .: {}\n\n  libs/one: {}\n")
        result, calls = self.run_install()
        self.assertEqual(result.returncode, 0, result.stderr)
        (run,) = [c for c in calls if c.startswith("run ")]
        self.assertIn(f"-v {self.workspace}:/work:ro", run)
        self.assertIn(f"-v {self.workspace}/pkg/node_modules:/work/pkg/node_modules", run)
        self.assertIn(f"-v {self.workspace}/pkg/libs/one/node_modules:/work/pkg/libs/one/node_modules", run)
        self.assertTrue((self.workspace / "pkg" / "libs" / "one" / "node_modules").is_dir())
        self.assertEqual(self.results.read_text(), "pnpm\tpkg/node_modules\tok\t\n")

    def test_pip_reads_the_rebuilt_list_from_a_read_only_mount(self):
        (self.workspace / "pkg" / "package-lock.json").unlink()
        (self.workspace / "pkg" / "requirements.txt").write_text("-e .\nrequests==2.32.3\n")
        listing = Path(self.tmp.name) / "reqs-seen"
        docker = self.bin / "docker"
        # The fake docker copies what is mounted at /reqs, as the container sees it.
        docker.write_text(
            "#!/usr/bin/env bash\n"
            f"printf '%s\\n' \"$*\" >> '{self.calls}'\n"
            '[ "$1" = run ] || exit 0\n'
            'while [ $# -gt 0 ]; do case "$1" in -v) case "$2" in *:/reqs:ro) '
            f"cat \"${{2%%:/reqs:ro}}/requirements.txt\" > '{listing}';; esac;; esac; shift; done\n"
        )
        docker.chmod(0o755)
        self.changed.write_text("pkg/src/a.py\n")
        env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "GITHUB_WORKSPACE": str(self.workspace),
            "GITHUB_STEP_SUMMARY": str(self.summary),
            "CHECKS_INSTALL": "auto",
            "CHECKS_DEPS_CACHE": str(self.cache),
        }
        result = subprocess.run(["bash", str(Path(__file__).parent / "install-deps.sh")], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        (run,) = [c for c in self.calls.read_text().splitlines() if c.startswith("run ")]
        self.assertIn(":/reqs:ro", run)
        self.assertIn("-w /tmp", run)
        self.assertIn("python:3.13", run)
        self.assertNotIn("pkg/requirements.txt", run)
        self.assertEqual(listing.read_text(), "requests==2.32.3\n")
        self.assertEqual(self.results.read_text(), "pip\t.checks-deps/python/pkg\tok\tpartial\n")
        self.assertIn("editable, path, and URL requirements skipped", self.summary.read_text())

    def test_node_modules_is_gitignored_after_the_install(self):
        result, _calls = self.run_install()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.workspace / "pkg" / "node_modules" / ".gitignore").read_text(), "*\n")
        self.assertEqual((self.workspace / ".checks-deps" / ".gitignore").read_text(), "*\n")

    def test_a_gitignore_link_left_by_the_container_is_not_written_through(self):
        victim = Path(self.tmp.name) / "victim.txt"
        victim.write_text("keep")
        docker = self.bin / "docker"
        docker.write_text(
            "#!/usr/bin/env bash\n"
            '[ "$1" = run ] || exit 0\n'
            f"ln -s '{victim}' '{self.workspace}/pkg/node_modules/.gitignore'\n"
            f"ln -sf '{victim}' '{self.workspace}/.checks-deps/.gitignore'\n"
        )
        docker.chmod(0o755)
        self.changed.write_text("pkg/src/a.ts\n")
        env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "GITHUB_WORKSPACE": str(self.workspace),
            "CHECKS_INSTALL": "auto",
            "CHECKS_DEPS_CACHE": str(self.cache),
        }
        result = subprocess.run(["bash", str(Path(__file__).parent / "install-deps.sh")], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(victim.read_text(), "keep")
        ignore = self.workspace / "pkg" / "node_modules" / ".gitignore"
        self.assertFalse(ignore.is_symlink())
        self.assertEqual(ignore.read_text(), "*\n")
        self.assertFalse((self.workspace / ".checks-deps" / ".gitignore").is_symlink())

    def test_install_none_runs_nothing(self):
        result, calls = self.run_install(mode="none")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [])
        self.assertEqual(self.results.read_text(), "")


class NextcliAgentArgsTest(unittest.TestCase):
    """nextcli.sh passes the turn and time limits to cn."""

    HELP = "  --max-turns <n>          Model calls allowed in one run\n"
    HELP_WITH_MAX_TIME = HELP + "  --max-time <seconds>     Seconds cn may run\n"
    HELP_WITH_CONFINE_READS = (
        HELP_WITH_MAX_TIME + "  --confine-reads          Let Read, List, Diff and Search\n"
    )

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.bin = root / "bin"
        self.bin.mkdir()
        self.args = root / "args"
        self.help = root / "help"
        self.help.write_text(self.HELP_WITH_MAX_TIME)
        # A cn that prints self.help for --help and records any other call
        cn = self.bin / "cn"
        cn.write_text(
            "#!/usr/bin/env bash\n"
            f"if [ \"$1\" = --help ]; then cat '{self.help}'; exit 0; fi\n"
            f"printf '%s\\n' \"$@\" > '{self.args}'\n"
        )
        cn.chmod(0o755)
        self.prompt = root / "prompt.md"
        self.prompt.write_text("Check.")

    def tearDown(self):
        self.tmp.cleanup()

    def run_agent(self, max_turns: str = "", max_time: str = "", fork: str = "") -> list[str]:
        env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "PROVIDER_API_KEY": "k",
            "CHECKS_PROVIDER": "openai-compatible",
            "CHECKS_MODEL": "m",
            "CHECKS_BASE_URL": "https://example.invalid/v1",
            "CHECKS_MAX_TURNS": max_turns,
            "CHECKS_MAX_TIME": max_time,
            "CHECKS_FORK_SESSION": fork,
        }
        result = subprocess.run(
            ["bash", str(Path(__file__).parent / "agents" / "nextcli.sh"), str(self.prompt)],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.args.read_text().splitlines()

    def test_turn_limit_is_passed(self):
        args = self.run_agent("60")
        self.assertEqual(args[args.index("--max-turns") + 1], "60")

    def test_zero_turns_means_no_limit(self):
        self.assertNotIn("--max-turns", self.run_agent("0"))
        self.assertNotIn("--max-turns", self.run_agent(""))

    def test_time_limit_is_passed_to_a_cn_that_has_it(self):
        args = self.run_agent("30", "540")
        self.assertEqual(args[args.index("--max-time") + 1], "540")
        self.assertEqual(args[args.index("--max-turns") + 1], "30")
        self.assertEqual(args[-1], "Check.")

    def test_an_older_cn_runs_without_the_time_limit(self):
        # cn before 0.13.0 has no --max-time and would reject it.
        self.help.write_text(self.HELP)
        args = self.run_agent("30", "540")
        self.assertNotIn("--max-time", args)
        self.assertEqual(args[args.index("--max-turns") + 1], "30")

    def test_no_time_limit_without_a_value(self):
        self.assertNotIn("--max-time", self.run_agent("30", ""))

    def test_the_answer_format_is_a_rule(self):
        # So the schema stays in the system message next to --format json's
        # "properties relevant to the question".
        args = self.run_agent("30")
        rule = Path(args[args.index("--rule") + 1])
        self.assertTrue(rule.is_absolute())
        self.assertIn('"verdict": "PASS" or "FAIL"', rule.read_text())

    def test_reads_are_confined_when_cn_has_the_flag(self):
        self.help.write_text(self.HELP_WITH_CONFINE_READS)
        args = self.run_agent("30", "540")
        self.assertIn("--confine-reads", args)
        self.assertEqual(args[-1], "Check.")

    def test_an_older_cn_runs_without_confine_reads(self):
        args = self.run_agent("30", "540")
        self.assertNotIn("--confine-reads", args)
        self.assertEqual(args[args.index("--max-time") + 1], "540")

    def test_a_repair_forks_the_session(self):
        self.assertNotIn("--fork", self.run_agent("30"))
        args = self.run_agent("30", fork="s1")
        self.assertEqual(args[args.index("--fork") + 1], "s1")
        self.assertEqual(args[-1], "Check.")


class ReportRetryTest(unittest.TestCase):
    """A check run can 404 for a moment after it is created."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.bin = root / "bin"
        self.bin.mkdir()
        self.calls = root / "calls"
        self.verdict = root / "verdict.json"
        self.verdict.write_text(json.dumps({
            "verdict": "SKIP",
            "summary": "No changed files match this check's paths.",
            "complete": True,
            "findings": [],
        }))
        self.done = Path("/tmp/check-runs-done.txt")

    def tearDown(self):
        self.tmp.cleanup()
        self.done.unlink(missing_ok=True)

    def write_gh(self, body: str) -> None:
        gh = self.bin / "gh"
        gh.write_text("#!/usr/bin/env bash\n" + body)
        gh.chmod(0o755)

    def run_report(self) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "nextcli-dev/nextcli-checks",
            "CHECKS_GH_RETRY_DELAY": "0",
            "HOME": str(self.tmp.name),
        }
        return subprocess.run(
            ["bash", str(Path(__file__).parent / "report.sh"), "migration-safety", str(self.verdict), "129918725399"],
            env=env, capture_output=True, text=True,
        )

    def test_a_404_is_retried_until_the_update_succeeds(self):
        self.write_gh(
            f"printf '%s\\n' \"$*\" >> '{self.calls}'\n"
            f"n=$(wc -l < '{self.calls}' | tr -d ' ')\n"
            "if [ \"$n\" -lt 3 ]; then echo 'gh: Not Found (HTTP 404)' >&2; exit 1; fi\n"
            "exit 0\n"
        )
        result = self.run_report()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls.read_text().splitlines()), 3)
        self.assertIn("retrying", result.stderr)
        self.assertIn("129918725399", self.done.read_text())

    def test_a_server_error_is_retried(self):
        self.write_gh(
            f"printf '%s\\n' \"$*\" >> '{self.calls}'\n"
            f"n=$(wc -l < '{self.calls}' | tr -d ' ')\n"
            "if [ \"$n\" -lt 2 ]; then echo 'gh: Server Error (HTTP 502)' >&2; exit 1; fi\n"
            "exit 0\n"
        )
        result = self.run_report()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.calls.read_text().splitlines()), 2)

    def test_without_a_run_id_the_run_is_created_completed_in_one_call(self):
        body = Path(self.tmp.name) / "body.json"
        self.write_gh(
            f"printf '%s\\n' \"$*\" >> '{self.calls}'\n"
            'while [ $# -gt 0 ]; do [ "$1" = --input ] && cp "$2" ' + f"'{body}'" + '; shift; done\n'
        )
        env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "nextcli-dev/nextcli-checks",
            "HEAD_SHA": "f4a953d",
            "CHECKS_GH_RETRY_DELAY": "0",
            "HOME": str(self.tmp.name),
        }
        result = subprocess.run(
            ["bash", str(Path(__file__).parent / "report.sh"), "migration-safety", str(self.verdict), ""],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        (call,) = self.calls.read_text().splitlines()
        self.assertNotIn("PATCH", call)
        self.assertIn("repos/nextcli-dev/nextcli-checks/check-runs", call)
        sent = json.loads(body.read_text())
        self.assertEqual(sent["name"], "check/migration-safety")
        self.assertEqual(sent["head_sha"], "f4a953d")
        self.assertEqual((sent["status"], sent["conclusion"]), ("completed", "success"))

    def test_without_a_run_id_or_a_commit_nothing_is_sent(self):
        self.write_gh(f"printf '%s\\n' \"$*\" >> '{self.calls}'\n")
        env = {"PATH": f"{self.bin}:{os.environ['PATH']}", "HOME": str(self.tmp.name)}
        result = subprocess.run(
            ["bash", str(Path(__file__).parent / "report.sh"), "migration-safety", str(self.verdict), ""],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.calls.exists())

    def test_a_non_404_is_not_retried(self):
        self.write_gh(
            f"printf '%s\\n' \"$*\" >> '{self.calls}'\n"
            "echo 'gh: Bad credentials (HTTP 401)' >&2\n"
            "exit 1\n"
        )
        result = self.run_report()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(self.calls.read_text().splitlines()), 1)
        self.assertNotIn("retrying", result.stderr)



class NeutralizePrConfigTest(unittest.TestCase):
    """Agent configuration a pull request adds is moved out of the checkout."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.checkout = root / "checkout"
        self.dest = root / "moved"
        self.summary = root / "summary.md"
        self.checkout.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, rel: str, text: str = "x") -> None:
        path = self.checkout / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def run_script(self, base: Path | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(Path(__file__).parent / "neutralize-pr-config.sh"),
             str(self.checkout), str(self.dest), str(base or "")],
            env={**os.environ, "GITHUB_STEP_SUMMARY": str(self.summary)},
            capture_output=True, text=True,
        )

    def test_moves_agent_configuration_and_keeps_the_code(self):
        planted = [
            ".env", ".env.local", ".claude/settings.json", ".mcp.json",
            "opencode.json", ".opencode/plugin/x.ts", ".continue/.env",
            ".continue/settings.json", ".continue/environment.json",
            # Without a base checkout the instructions are moved out only
            "AGENTS.md", ".continue/rules/style.md",
        ]
        for rel in planted:
            self.write(rel)
        kept = ["src/app.ts", "README.md", ".checks/review.md", "package.json",
                "src/AGENTS.md"]
        for rel in kept:
            self.write(rel)
        (self.checkout / ".env.link").symlink_to("/etc/hostname")

        result = self.run_script()

        self.assertEqual(result.returncode, 0, result.stderr)
        for rel in planted + [".env.link"]:
            self.assertFalse(os.path.lexists(self.checkout / rel), rel)
        for rel in planted:
            self.assertTrue((self.dest / rel).exists(), rel)
        self.assertTrue((self.dest / ".env.link").is_symlink())
        for rel in kept:
            self.assertTrue((self.checkout / rel).exists(), rel)
        self.assertIn("`.claude`", self.summary.read_text())

    def write_base(self, rel: str, text: str) -> Path:
        path = Path(self.tmp.name) / "base" / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path.parents[len(Path(rel).parts) - 1]

    def test_reads_instructions_rules_and_skills_from_the_base(self):
        self.write("AGENTS.md", "HEAD instructions")
        self.write("CLAUDE.md", "HEAD only")
        self.write(".continue/rules/style.md", "HEAD rule")
        self.write(".claude/rules/r.md", "HEAD claude rule")
        self.write(".claude/settings.json", "{}")
        self.write("src/app.ts", "code")
        base = self.write_base("AGENTS.md", "BASE instructions")
        self.write_base(".continue/rules/style.md", "BASE rule")
        self.write_base(".claude/skills/s/SKILL.md", "BASE skill")

        result = self.run_script(base)

        self.assertEqual(result.returncode, 0, result.stderr)
        read = lambda rel: (self.checkout / rel).read_text()
        self.assertEqual(read("AGENTS.md"), "BASE instructions")
        self.assertEqual(read(".continue/rules/style.md"), "BASE rule")
        self.assertEqual(read(".claude/skills/s/SKILL.md"), "BASE skill")
        # Only in the pull request: moved out, not replaced
        self.assertFalse((self.checkout / "CLAUDE.md").exists())
        self.assertFalse((self.checkout / ".claude/rules").exists())
        self.assertFalse((self.checkout / ".claude/settings.json").exists())
        self.assertEqual((self.dest / "AGENTS.md").read_text(), "HEAD instructions")
        self.assertEqual(read("src/app.ts"), "code")
        self.assertIn("Restored from the base commit", result.stdout)
        self.assertIn("Read from the base commit instead", self.summary.read_text())

    def test_base_symlinks_stay_inside_the_base_copies(self):
        self.write("docs/style.md", "HEAD doc")
        base = self.write_base("AGENTS.md", "BASE instructions")
        self.write_base(".claude/rules/kept.md", "BASE rule")
        links = {
            "CLAUDE.md": "AGENTS.md",
            ".claude/rules/also.md": "kept.md",
            # The pull request's own file, and a file outside the repository
            ".claude/rules/doc.md": "../../docs/style.md",
            ".claude/rules/host.md": "/etc/hostname",
        }
        for rel, target in links.items():
            (base / rel).symlink_to(target)

        result = self.run_script(base)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.checkout / "CLAUDE.md").read_text(), "BASE instructions")
        self.assertEqual(
            (self.checkout / ".claude/rules/also.md").read_text(), "BASE rule"
        )
        for rel in (".claude/rules/doc.md", ".claude/rules/host.md"):
            self.assertFalse(os.path.lexists(self.checkout / rel), rel)
            self.assertIn(rel, result.stderr)
        self.assertEqual((self.checkout / "docs/style.md").read_text(), "HEAD doc")

    def test_a_pull_request_symlink_is_moved_not_followed(self):
        outside = Path(self.tmp.name) / "outside.md"
        outside.write_text("outside")
        (self.checkout / "AGENTS.md").symlink_to(outside)
        base = self.write_base("AGENTS.md", "BASE instructions")

        result = self.run_script(base)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.dest / "AGENTS.md").is_symlink())
        self.assertEqual(outside.read_text(), "outside")
        self.assertFalse((self.checkout / "AGENTS.md").is_symlink())
        self.assertEqual((self.checkout / "AGENTS.md").read_text(), "BASE instructions")

    def test_a_checkout_without_agent_configuration_is_left_alone(self):
        self.write("src/app.ts")
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertFalse(self.dest.exists())
        self.assertFalse(self.summary.exists())


class AgentProjectConfigTest(unittest.TestCase):
    """Claude Code and OpenCode don't read the pull request's own configuration."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.bin = root / "bin"
        self.bin.mkdir()
        self.out = root / "out"
        for name in ("claude", "opencode"):
            stub = self.bin / name
            stub.write_text(
                "#!/usr/bin/env bash\n"
                f"{{ printf '%s\\n' \"$@\"; env; }} > '{self.out}'\n"
            )
            stub.chmod(0o755)
        self.prompt = root / "prompt.md"
        self.prompt.write_text("Check.")

    def tearDown(self):
        self.tmp.cleanup()

    def run_agent(self, agent: str, provider: str) -> list[str]:
        env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "PROVIDER_API_KEY": "k",
            "CHECKS_PROVIDER": provider,
            "CHECKS_MODEL": "m",
        }
        result = subprocess.run(
            ["bash", str(Path(__file__).parent / "agents" / f"{agent}.sh"), str(self.prompt)],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.out.read_text().splitlines()

    def test_claude_code_reads_user_settings_only(self):
        lines = self.run_agent("claude-code", "anthropic")
        self.assertEqual(lines[lines.index("--setting-sources") + 1], "user")
        # The check still runs, in plan mode
        self.assertEqual(lines[lines.index("--permission-mode") + 1], "plan")

    def test_opencode_skips_project_configuration(self):
        lines = self.run_agent("opencode", "anthropic")
        self.assertIn("OPENCODE_DISABLE_PROJECT_CONFIG=1", lines)
        self.assertIn("OPENCODE_DISABLE_CLAUDE_CODE=1", lines)
        # Its own configuration still arrives
        self.assertTrue(any(line.startswith("OPENCODE_CONFIG_CONTENT=") for line in lines))


class DefaultAgentDispatchTest(unittest.TestCase):
    """run-checks.sh runs the nextcli adapter when CHECKS_AGENT is unset or empty."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.scripts = root / "scripts"
        shutil.copytree(
            Path(__file__).parent, self.scripts,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        self.checks = root / "checks"
        self.checks.mkdir()
        (self.checks / "review.md").write_text(
            "---\nname: Review\ndescription: x\n---\nReview.\n"
        )
        self.dispatch = root / "dispatch"
        # Replace every adapter with a stub that records which one was chosen
        # and answers a complete verdict, so run-check.sh runs it exactly once.
        verdict = json.dumps(
            {"verdict": "PASS", "summary": "ok", "complete": True, "findings": []}
        )
        for agent in ("nextcli", "opencode", "claude-code"):
            (self.scripts / "agents" / f"{agent}.sh").write_text(
                f"#!/usr/bin/env bash\necho {agent} >> '{self.dispatch}'\n"
                f"printf '%s' '{verdict}'\n"
            )
        self.bin = root / "bin"
        self.bin.mkdir()
        # GNU timeout isn't on macOS; the stub doesn't wait.
        timeout = self.bin / "timeout"
        timeout.write_text('#!/usr/bin/env bash\nshift\nexec "$@"\n')
        timeout.chmod(0o755)
        Path("/tmp/pr.diff").write_text("diff --git a/a b/a\n")
        # run-checks.sh neutralizes the working directory: run it in an empty
        # one, so it never moves this repository's own .claude/ or .env files.
        self.work = root / "work"
        self.work.mkdir()
        # neutralize-pr-config.sh moves anything it finds here, out of /tmp.
        self.neutralized = root / "moved-config"

    def tearDown(self):
        self.tmp.cleanup()
        for path in Path("/tmp").glob("check-review.*"):
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
        Path("/tmp/pr.diff").unlink(missing_ok=True)

    def run_checks(self, agent, **extra_env):
        env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "HOME": str(self.tmp.name),
            "CHECKS_DIR": str(self.checks),
            "CHECKS_PROVIDER": "openai-compatible",
            "CHECKS_MODEL": "m",
            "RUNNER_TEMP": str(self.neutralized),
        }
        if agent is not None:
            env["CHECKS_AGENT"] = agent
        env.update(extra_env)
        result = subprocess.run(
            ["bash", str(self.scripts / "run-checks.sh")],
            env=env, cwd=self.work, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.dispatch.read_text().split()

    def test_an_unset_or_empty_agent_runs_nextcli(self):
        for unset in (None, ""):
            with self.subTest(checks_agent=unset):
                self.dispatch.write_text("")
                self.assertEqual(self.run_checks(unset), ["nextcli"])

    def test_an_explicit_agent_is_still_honored(self):
        self.assertEqual(self.run_checks("opencode"), ["opencode"])

    def test_the_agent_reads_the_base_commits_agents_md(self):
        (self.work / "AGENTS.md").write_text("HEAD instructions")
        base = Path(self.tmp.name) / "base"
        base.mkdir()
        (base / "AGENTS.md").write_text("BASE instructions")
        seen = Path(self.tmp.name) / "seen"
        adapter = self.scripts / "agents" / "nextcli.sh"
        adapter.write_text(
            f"#!/usr/bin/env bash\ncat AGENTS.md > '{seen}'\n"
            + adapter.read_text().split("\n", 1)[1]
        )

        self.run_checks(None, CHECKS_BASE_CHECKOUT=str(base))

        self.assertEqual(seen.read_text(), "BASE instructions")


def file_diff(path: str, lines: list[str], header: str = "") -> str:
    """One file's section of a diff, adding `lines`."""
    head = header or f"diff --git a/{path} b/{path}\nindex 1111111..2222222 100644\n--- a/{path}\n+++ b/{path}\n"
    return head + f"@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{line}\n" for line in lines)


def sized(path: str, size: int) -> str:
    """A section of about `size` bytes, in 100-byte lines."""
    return file_diff(path, ["x" * 99] * (size // 101))


class DiffBudgetTest(unittest.TestCase):
    """checks.py check-diff: the diff one check sees within max-diff-bytes."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.check = self.root / "review.md"
        self.check.write_text("---\nname: Review\n---\nCHECK BODY TEXT\n")
        self.diff = self.root / "pr.diff"
        self.out = self.root / "check.diff"
        self.note = self.root / "check.diff-note"

    def tearDown(self):
        self.tmp.cleanup()

    def check_diff(self, diff: str, max_bytes: str = "100000", paths: list[str] | None = None):
        if paths is not None:
            listed = "".join(f'  - "{p}"\n' for p in paths)
            self.check.write_text(f"---\nname: Review\npaths:\n{listed}---\nCHECK BODY TEXT\n")
        self.diff.write_bytes(diff.encode())
        result = subprocess.run(
            ["python3", "-I", str(MODULE_PATH), "check-diff", "--check", str(self.check),
             "--diff", str(self.diff), "--max-bytes", max_bytes, "--out", str(self.out),
             "--note", str(self.note), "--workspace", str(self.work)],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.out.read_bytes().decode(), self.note.read_text(), result.stderr

    def parts(self) -> Path:
        return self.work / checks.DIFF_PARTS_DIR

    def test_a_diff_within_the_limit_is_given_whole(self):
        diff = sized("a.ts", 30_000) + sized("b.ts", 30_000)
        out, note, _ = self.check_diff(diff)
        self.assertEqual(out, diff)
        self.assertEqual(note, "")
        self.assertFalse(self.parts().exists())

    def test_a_missing_diff_is_empty(self):
        result = subprocess.run(
            ["python3", "-I", str(MODULE_PATH), "check-diff", "--check", str(self.check),
             "--diff", str(self.root / "missing"), "--out", str(self.out),
             "--note", str(self.note), "--workspace", str(self.work)],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.out.read_text(), self.note.read_text()), ("", ""))

    def test_the_diff_is_cut_between_files_and_the_rest_is_readable(self):
        a, b, c = sized("a.ts", 40_000), sized("b.ts", 40_000), sized("c.ts", 40_000)
        out, note, _ = self.check_diff(a + b + c)
        self.assertEqual(out, a + b)
        self.assertIn("## Diff not shown", note)
        self.assertIn("holds 2 of its 3 files", note)
        self.assertIn("- `c.ts`: `.checks-diff/0003.diff`", note)
        self.assertNotIn("`a.ts`", note)
        self.assertEqual((self.parts() / "0003.diff").read_text(), c)
        self.assertEqual((self.parts() / ".gitignore").read_text(), "*\n")
        self.assertEqual((self.parts() / "review.txt").read_text(), "c.ts\t.checks-diff/0003.diff\n")

    def test_files_matching_the_checks_paths_come_first(self):
        ts, sql = sized("src/a.ts", 80_000), sized("db/001.sql", 30_000)
        out, note, _ = self.check_diff(ts + sql)
        self.assertEqual(out, ts)
        out, note, _ = self.check_diff(ts + sql, paths=["**/*.sql"])
        self.assertEqual(out, sql)
        self.assertIn("those matching this check's paths first", note)
        self.assertIn("- `src/a.ts`: `.checks-diff/0001.diff`", note)

    def test_a_file_that_does_not_fit_leaves_room_for_later_ones(self):
        big, b, c = sized("big.json", 150_000), sized("b.ts", 20_000), sized("c.ts", 20_000)
        out, note, _ = self.check_diff(big + b + c)
        self.assertEqual(out, b + c)
        self.assertIn("- `big.json`: `.checks-diff/0001.1.diff` to `.checks-diff/0001.2.diff` (2 parts)", note)

    def test_one_file_over_the_limit_is_cut_after_a_line_and_split_into_parts(self):
        # Many short lines, a CRLF line, a form feed that is not a line end,
        # and one minified line of 2-byte characters longer than a part.
        lines = ["line %05d" % n for n in range(12_000)]
        lines += ["crlf\r", "form\x0cdiff --git a/x b/x", "\u00e9" * 120_000]
        section = file_diff("big.txt", lines)
        out, note, _ = self.check_diff(section, max_bytes="50000")
        self.assertTrue(section.startswith(out))
        self.assertTrue(out.endswith("\n"))
        self.assertLessEqual(len(out.encode()), 50_000)
        self.assertGreater(len(out.encode()), 49_000)
        self.assertIn("No file's diff fits in it whole, so the diff above holds only the first lines of `big.txt`", note)
        files = sorted(self.parts().glob("0001.*.diff"), key=lambda p: int(p.name.split(".")[1]))
        self.assertGreater(len(files), 3)
        for part in files:
            text = part.read_bytes().decode()
            # nextcli's Read tool refuses over 100,000 characters or 5,000 lines.
            self.assertLessEqual(len(text.encode()), checks.PART_MAX_BYTES)
            self.assertLessEqual(len(text.split("\n")), 5_000)
        self.assertEqual(b"".join(p.read_bytes() for p in files), section.encode())
        self.assertEqual(len(checks.split_diff(section)), 1)

    def test_an_invalid_byte_does_not_stop_the_prompt(self):
        # head -c used to cut inside a character, which render-prompt then
        # failed to read.
        self.diff.write_bytes(sized("a.ts", 60_000).encode() + b"+caf\xe9\n" + sized("b.ts", 60_000).encode())
        subprocess.run(
            ["python3", "-I", str(MODULE_PATH), "check-diff", "--check", str(self.check),
             "--diff", str(self.diff), "--out", str(self.out), "--note", str(self.note),
             "--workspace", str(self.work)],
            check=True,
        )
        self.assertIn("+caf\ufffd\n", self.out.read_text())
        subprocess.run(
            ["python3", "-I", str(MODULE_PATH), "render-prompt", "--check", str(self.check),
             "--diff", str(self.out), "--diff-note", str(self.note)],
            capture_output=True, check=True,
        )

    def test_paths_of_renamed_deleted_binary_and_quoted_files(self):
        diff = (
            "diff --git a/old/name.ts b/new/name.ts\nsimilarity index 100%\n"
            "rename from old/name.ts\nrename to new/name.ts\n"
            "diff --git a/gone.ts b/gone.ts\ndeleted file mode 100644\nindex 1..0\n"
            "--- a/gone.ts\n+++ /dev/null\n@@ -1 +0,0 @@\n--- a/not-a-header\n"
            "diff --git a/new.ts b/new.ts\nnew file mode 100644\n--- /dev/null\n+++ b/new.ts\n@@ -0,0 +1 @@\n+x\n"
            "diff --git a/img/sp ace.png b/img/sp ace.png\nindex 1..2 100644\n"
            "Binary files a/img/sp ace.png and b/img/sp ace.png differ\n"
            'diff --git "a/docs/\\303\\251t\\303\\251.md" "b/docs/\\303\\251t\\303\\251.md"\nindex 1..2 100644\n'
            '--- "a/docs/\\303\\251t\\303\\251.md"\n+++ "b/docs/\\303\\251t\\303\\251.md"\n@@ -1 +1 @@\n-a\n+b\n'
            "diff --git a/sp ace.ts b/sp ace.ts\n--- a/sp ace.ts\t\n+++ b/sp ace.ts\t\n@@ -1 +1 @@\n-a\n+b\n"
        )
        self.assertEqual(
            [s.paths for s in checks.split_diff(diff)],
            [["old/name.ts", "new/name.ts"], ["gone.ts"], ["new.ts"], ["img/sp ace.png"], ["docs/été.md"], ["sp ace.ts"]],
        )

    def test_a_renamed_file_matches_the_paths_by_its_old_name(self):
        moved = file_diff("lib/b.ts", ["y" * 99] * 300, header="diff --git a/db/a.sql b/lib/b.ts\nrename from db/a.sql\nrename to lib/b.ts\n--- a/db/a.sql\n+++ b/lib/b.ts\n")
        other = sized("src/c.ts", 40_000)
        selection = checks.select_diff(other + moved, 40_000, ["db/*.sql"])
        self.assertEqual(selection.text, moved)

    def test_a_checkout_that_controls_the_folder_gets_no_files(self):
        diff = sized("a.ts", 60_000) + sized("b.ts", 60_000)
        outside = self.root / "outside"
        outside.mkdir()
        cases = {
            "symlink": lambda: self.parts().symlink_to(outside, target_is_directory=True),
            "file": lambda: self.parts().write_text("x"),
        }
        for name, make in cases.items():
            with self.subTest(name):
                make()
                out, note, stderr = self.check_diff(diff)
                self.assertEqual(out, sized("a.ts", 60_000))
                self.assertIn("could not be written to the checkout", note)
                self.assertIn("- `b.ts`\n", note)
                self.assertNotIn(".checks-diff/", note)
                self.assertIn("::warning::", stderr)
                self.assertEqual(list(outside.iterdir()), [])
                self.parts().unlink()

    def test_a_folder_the_pull_request_tracks_gets_no_files(self):
        git = ["git", "-C", str(self.work), "-c", "user.email=t@example.com", "-c", "user.name=t"]
        subprocess.run([*git, "init", "-q"], check=True)
        self.parts().mkdir()
        (self.parts() / "0002.diff").write_text("from the pull request\n")
        subprocess.run([*git, "add", "."], check=True)
        subprocess.run([*git, "commit", "-qm", "x"], check=True)
        _, note, _ = self.check_diff(sized("a.ts", 60_000) + sized("b.ts", 60_000))
        self.assertIn("could not be written to the checkout", note)
        self.assertEqual((self.parts() / "0002.diff").read_text(), "from the pull request\n")
        self.assertFalse((self.parts() / ".gitignore").exists())

    def test_a_link_at_a_parts_name_is_replaced_not_followed(self):
        target = self.root / "target"
        target.write_text("keep\n")
        self.parts().mkdir()
        (self.parts() / "0002.diff").symlink_to(target)
        b = sized("b.ts", 60_000)
        self.check_diff(sized("a.ts", 60_000) + b)
        self.assertEqual(target.read_text(), "keep\n")
        self.assertFalse((self.parts() / "0002.diff").is_symlink())
        self.assertEqual((self.parts() / "0002.diff").read_text(), b)

    def test_the_note_lists_60_files_and_the_index_all(self):
        diff = "".join(sized(f"f{n:03d}.ts", 2_000) for n in range(100))
        out, note, _ = self.check_diff(diff, max_bytes="10000")
        shown = len(checks.split_diff(out))
        omitted = 100 - shown
        self.assertEqual(note.count("\n- `f"), checks.NOTE_MAX_FILES)
        self.assertIn(f"- and {omitted - checks.NOTE_MAX_FILES} more files, listed in `.checks-diff/review.txt`", note)
        index = (self.parts() / "review.txt").read_text().splitlines()
        self.assertEqual(len(index), omitted)
        self.assertEqual(index[-1], "f099.ts\t.checks-diff/0100.diff")

    def test_a_tab_or_newline_in_a_path_stays_on_its_index_line(self):
        quoted = '"b/x\\ty\\nz.ts"'
        header = f'diff --git "a/x\\ty\\nz.ts" {quoted}\n--- "a/x\\ty\\nz.ts"\n+++ {quoted}\n'
        odd = file_diff("", ["x" * 99] * 600, header=header)
        _, note, _ = self.check_diff(sized("a.ts", 60_000) + odd)
        self.assertEqual((self.parts() / "review.txt").read_text(), "x?y?z.ts\t.checks-diff/0002.diff\n")
        self.assertIn("- `x?y?z.ts`: `.checks-diff/0002.diff`", note)

    def test_the_note_is_text_in_the_prompt(self):
        diff = sized("a.ts", 60_000) + sized("src/@@CHECK_BODY@@`x.ts", 60_000)
        out, _, _ = self.check_diff(diff)
        prompt = subprocess.run(
            ["python3", "-I", str(MODULE_PATH), "render-prompt", "--check", str(self.check),
             "--diff", str(self.out), "--diff-note", str(self.note)],
            capture_output=True, text=True, check=True,
        ).stdout
        self.assertEqual(prompt.count("CHECK BODY TEXT"), 1)
        self.assertIn("- `src/@@CHECK_BODY@@?x.ts`: `.checks-diff/0002.diff`", prompt)
        self.assertLess(prompt.index(out[-50:]), prompt.index("## Diff not shown"), "the note follows the diff")
        self.assertLess(prompt.index("## Diff not shown"), prompt.index("## Dependencies"))

    def test_an_invalid_limit_uses_the_default(self):
        diff = sized("a.ts", 60_000) + sized("b.ts", 60_000)
        for value in ("abc", "0", "-5", "1e5"):
            with self.subTest(value):
                out, _, stderr = self.check_diff(diff, max_bytes=value)
                self.assertEqual(out, sized("a.ts", 60_000))
                self.assertIn(f"max-diff-bytes '{value}' is not a positive number", stderr)
        out, _, stderr = self.check_diff(diff, max_bytes="")
        self.assertEqual((out, stderr), (sized("a.ts", 60_000), ""))


class RunCheckDiffTest(unittest.TestCase):
    """run-check.sh gives the agent its check's diff and note, from the
    directory it runs in."""

    NAME = "diff-budget-test"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.scripts = root / "scripts"
        shutil.copytree(Path(__file__).parent, self.scripts, ignore=shutil.ignore_patterns("__pycache__"))
        verdict = json.dumps({"verdict": "PASS", "summary": "ok", "complete": True, "findings": []})
        (self.scripts / "agents" / "nextcli.sh").write_text(f"#!/usr/bin/env bash\nprintf '%s' '{verdict}'\n")
        self.check = root / f"{self.NAME}.md"
        self.check.write_text("---\nname: Budget\npaths:\n  - \"**/*.sql\"\n---\nCheck it.\n")
        self.bin = root / "bin"
        self.bin.mkdir()
        shim = self.bin / "timeout"
        shim.write_text('#!/usr/bin/env bash\nshift\nexec "$@"\n')
        shim.chmod(0o755)
        self.work = root / "work"
        self.work.mkdir()
        self.env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "HOME": str(root),
            "CHECKS_AGENT": "nextcli",
            "CHECKS_PROVIDER": "openai-compatible",
            "CHECKS_MODEL": "m",
        }

    def tearDown(self):
        self.tmp.cleanup()
        Path("/tmp/pr.diff").unlink(missing_ok=True)
        for path in Path("/tmp").glob(f"check-{self.NAME}.*"):
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()

    def run_check(self, diff: str, **env) -> str:
        Path("/tmp/pr.diff").write_text(diff)
        result = subprocess.run(
            ["bash", str(self.scripts / "run-check.sh"), str(self.check)],
            env={**self.env, **env}, cwd=self.work, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(Path(f"/tmp/check-{self.NAME}.verdict.json").read_text())["verdict"], "PASS")
        return Path(f"/tmp/check-{self.NAME}.prompt").read_text()

    def test_a_large_diff_is_fitted_to_the_check(self):
        ts, sql = sized("src/a.ts", 30_000), sized("db/001.sql", 30_000)
        prompt = self.run_check(ts + sql, CHECKS_MAX_DIFF_BYTES="40000")
        self.assertIn(sql, prompt)
        self.assertNotIn("+++ b/src/a.ts", prompt)
        self.assertIn("- `src/a.ts`: `.checks-diff/0001.diff`", prompt)
        self.assertEqual((self.work / ".checks-diff" / "0001.diff").read_text(), ts)

    def test_the_default_limit_gives_a_small_diff_whole(self):
        diff = sized("src/a.ts", 30_000)
        prompt = self.run_check(diff)
        self.assertIn(diff, prompt)
        self.assertNotIn("## Diff not shown", prompt)
        self.assertFalse((self.work / ".checks-diff").exists())


if __name__ == "__main__":
    unittest.main()
