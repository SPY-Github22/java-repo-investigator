import json
import os
import shlex
import tempfile
import unittest
from html import escape
from pathlib import Path
from unittest.mock import patch

from repo_investigator.builds import BuildResult, TestCase, collect_reports
from repo_investigator.cli import main
from repo_investigator.investigation import Report, publish_fix, render_edits, verify_fix
from repo_investigator.java_index import JavaIndex
from repo_investigator.repository import InvestigationError, Repository, Target, checked, git


PRODUCTION = Path("src/main/java/example/Calculator.java")
REGRESSION = Path("src/test/java/example/InvestigatorCalculatorRegression1Test.java")
REGRESSION_CLASS = "example.InvestigatorCalculatorRegression1Test"
OLD_EXPRESSION = "maximum - 1"
NEW_EXPRESSION = "maximum"


class ScriptedModel:
    def ask(self, stage, schema, instruction, data):
        if stage == "findings":
            return {"findings": [{
                "path": str(PRODUCTION), "line": 7,
                "title": "Clamp excludes its maximum",
                "evidence": "The upper bound is decremented before clamping.",
                "expected": "The documented inclusive maximum can be returned.",
                "confidence": 98,
            }]}
        if stage == "regression":
            name = data["test_class"].split(".")[-1]
            return {
                "source": f"""package example;
import junit.framework.TestCase;
public class {name} extends TestCase {{
    public void testIncludesUpperBound() {{
        assertEquals(10, Calculator.clamp(10, 10));
    }}
}}
""",
                "rationale": "Exercise the documented inclusive boundary.",
            }
        if stage == "fix":
            return {
                "edits": [{"path": str(PRODUCTION), "before": OLD_EXPRESSION, "after": NEW_EXPRESSION}],
                "rationale": "Clamp against the inclusive upper bound.",
            }
        if stage == "diagnosis":
            return {"summary": data["verification_blocker"], "evidence": [data["build_tail"]]}
        raise AssertionError(f"Unexpected model request: {stage}")


class VerificationTests(unittest.TestCase):
    def test_git_target_rejects_external_hosts(self):
        self.assertEqual(Target.parse("https://github.com/octocat/example.git").slug, "octocat/example")
        with self.assertRaises(InvestigationError):
            Target.parse("https://other.example/octocat/example")

    def test_edits_require_unique_anchor_and_approved_paths(self):
        index = JavaIndex({}, {PRODUCTION: "one\r\ntwo\r\n"}, [], [], {})
        result = render_edits(index, {PRODUCTION}, [
            {"path": str(PRODUCTION), "before": "one\ntwo", "after": "three\nfour"},
        ])
        self.assertEqual(result[PRODUCTION], "three\r\nfour\r\n")
        for path, anchor in [("../Calculator.java", "one"), (str(PRODUCTION), "absent")]:
            with self.assertRaises(InvestigationError):
                render_edits(index, {PRODUCTION}, [{"path": path, "before": anchor, "after": ""}])

    def test_test_reports_classify_assertions_skips_and_flakes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            reports = root / "app/target/surefire-reports"
            reports.mkdir(parents=True)
            (reports / "TEST-example.CalculatorTest.xml").write_text(
                """<testsuite>
                    <testcase classname="example.CalculatorTest" name="boundary">
                        <failure type="java.lang.AssertionError" message="expected 10 but got 9"/>
                    </testcase>
                    <testcase classname="example.CalculatorTest" name="skip"><skipped/></testcase>
                    <testcase classname="example.CalculatorTest" name="flaky"><flakyFailure/></testcase>
                </testsuite>""",
                encoding="utf-8",
            )
            cases, errors = collect_reports(root)
        self.assertEqual(errors, [])
        self.assertEqual([(case.module, case.status, case.assertion) for case in cases], [
            ("app", "failure", True), ("app", "skipped", False), ("app", "error", False),
        ])

    def test_fix_is_rejected_when_a_passing_test_disappears(self):
        with tempfile.TemporaryDirectory() as temp:
            report = Report(Path(temp))
            context = {"production": {"path": str(PRODUCTION)}, "related_production": []}
            index = JavaIndex({}, {PRODUCTION: OLD_EXPRESSION}, [], [], {})
            control = TestCase(".", "example.CalculatorTest", "middle", "passed")
            failed = TestCase(".", REGRESSION_CLASS, "includesUpperBound", "failure", assertion=True)
            passed = TestCase(".", REGRESSION_CLASS, "includesUpperBound", "passed")

            class Runner:
                def run(self, repo, label, changes):
                    return BuildResult(0, False, [passed], "", label, [])

            verified = verify_fix(
                None, index, Runner(), ScriptedModel(), report, context,
                ("test source", BuildResult(1, False, [control, failed], "", "red", [])),
                REGRESSION, REGRESSION_CLASS, ".",
                BuildResult(0, False, [control], "", "baseline", []), 1, 1,
            )
            self.assertIsNone(verified)
            self.assertEqual(report.data["attempts"][0]["missing_baseline"], 1)

    def test_publication_pushes_new_branch_and_requests_a_draft(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            remote = root / "remote"
            remote.mkdir()
            git(["init", "--initial-branch=main"], remote)
            git(["-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                 "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "Base"], remote)
            repo = Repository.clone(Target.parse(str(remote)), root / "checkout", None)
            repo.target = Target.parse("example/java-project")
            repo.stage_patch({PRODUCTION: "package example; class Calculator {}\n"})
            branch = "investigator/test-run"
            report = Report(root)

            def transport(args, **kwargs):
                if args[0] == "gh":
                    self.assertEqual(args[:10], [
                        "gh", "pr", "create", "--repo", "example/java-project", "--base", "main",
                        "--head", branch, "--draft",
                    ])
                    self.assertIn("--body-file", args)
                    return b"https://github.com/example/java-project/pull/1\n"
                return checked(args, **kwargs)

            with patch("repo_investigator.repository.checked", side_effect=transport):
                publish_fix(repo, report, branch, PRODUCTION, REGRESSION_CLASS,
                            BuildResult(0, False, [], "", "final", []))
            self.assertEqual(report.data["status"], "published")
            self.assertTrue(report.data["branch_pushed"])
            self.assertEqual(git(["rev-parse", "main"], remote).decode().strip(), repo.commit)
            self.assertTrue(git(["show", f"{branch}:{PRODUCTION}"], remote).startswith(b"package example;"))


@unittest.skipUnless(os.environ.get("INVESTIGATOR_TEST_JAVA_LIBS"), "set INVESTIGATOR_TEST_JAVA_LIBS")
class JavaWorkflowTest(unittest.TestCase):
    def test_cli_verifies_real_junit_tests_and_exports_patch(self):
        library_dir = Path(os.environ["INVESTIGATOR_TEST_JAVA_LIBS"]).resolve()
        junit = next(library_dir.glob("junit-4*.jar"))
        hamcrest = next(library_dir.glob("hamcrest-core-*.jar"))
        with tempfile.TemporaryDirectory() as temp:
            temp_path = Path(temp)
            source = temp_path / "fixture"
            source.mkdir()
            git(["init", "--initial-branch=main"], source)
            files = {
                "settings.gradle": "rootProject.name = 'fixture'\n",
                "build.gradle": (
                    "plugins { id 'java' }\n"
                    f"dependencies {{ testImplementation files('{junit}', '{hamcrest}') }}\n"
                ),
                "gradlew": (
                    "#!/bin/sh\nexec java -cp " + shlex.quote(str(library_dir / "*"))
                    + " org.apache.tools.ant.Main -f fixture.xml test\n"
                ),
                "fixture.xml": f"""<project name="fixture">
  <target name="test">
    <mkdir dir="build/classes"/>
    <mkdir dir="build/test-results/test"/>
    <path id="test.classpath">
      <pathelement location="build/classes"/>
      <pathelement location="{escape(str(junit))}"/>
      <pathelement location="{escape(str(hamcrest))}"/>
    </path>
    <javac destdir="build/classes" includeantruntime="false" classpathref="test.classpath">
      <src path="src/main/java"/>
      <src path="src/test/java"/>
    </javac>
    <junit haltonfailure="true" printsummary="true" fork="false">
      <classpath refid="test.classpath"/>
      <formatter type="xml"/>
      <batchtest todir="build/test-results/test">
        <fileset dir="src/test/java" includes="**/*Test.java"/>
      </batchtest>
    </junit>
  </target>
</project>
""",
                str(PRODUCTION): """package example;

public class Calculator {
    // Clamp a positive number to an inclusive maximum.
    public static int clamp(int value, int maximum) {
        return Limits.minimum(
            value, maximum - 1);
    }
}
""",
                "src/main/java/example/Limits.java": """package example;
class Limits {
    static int minimum(int a, int b) { return Math.min(a, b); }
}
""",
                "src/test/java/example/CalculatorTest.java": """package example;
import junit.framework.TestCase;
public class CalculatorTest extends TestCase {
    public void testMiddle() { assertEquals(4, Calculator.clamp(4, 10)); }
}
""",
            }
            for name, contents in files.items():
                path = source / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(contents, encoding="utf-8")
            git(["add", "."], source)
            git(["-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                 "-c", "commit.gpgsign=false", "commit", "-m", "Fixture"], source)

            output = temp_path / "output"
            with patch("repo_investigator.cli.ResponsesModel", return_value=ScriptedModel()):
                status = main([
                    str(source), "--runner", "trusted-host", "--output", str(output),
                    "--candidates", "1", "--revisions", "1", "--timeout", "120",
                ])
            report = json.loads((output / "report.json").read_bytes())
            self.assertEqual(status, 0, report)
            self.assertEqual(report["status"], "verified", report)
            self.assertEqual([run["exit_code"] for run in report["runs"]], [0, 1, 0])
            self.assertEqual(report["regression_cases"], ["testIncludesUpperBound"])
            self.assertEqual(report["runs"][-1]["counts"], {"passed": 2})
            index = json.loads((output / "java-index.json").read_bytes())
            indexed = {entry["path"]: entry for entry in index["files"]}
            self.assertIn("Calculator#clamp", indexed[str(PRODUCTION)]["methods"])
            self.assertEqual(indexed[str(PRODUCTION)]["local_dependencies"], [
                "src/main/java/example/Limits.java",
            ])
            git(["apply", "--check", "--", str(output / "proposal.patch")], source)
            self.assertEqual(git(["status", "--porcelain"], source), b"")
