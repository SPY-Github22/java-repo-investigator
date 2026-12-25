import os
import re
import selectors
import signal
import subprocess
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .repository import InvestigationError, Repository, checked

IMAGES = {"maven": "maven:3.9-eclipse-temurin-21", "gradle": "gradle:8.14-jdk21"}
BUILD_TAIL = 64_000
REPORT_SIZE = 4_000_000
REPORT_TOTAL = 48_000_000


def detect_build(repo: Repository, requested: str, build_root: Path = Path(".")) -> str:
    root_files = {path.name for path in repo.tracked if path.parent == build_root}
    detected = []
    if "pom.xml" in root_files:
        detected.append("maven")
    if root_files & {"build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts"}:
        detected.append("gradle")
    if requested in detected:
        return requested
    if requested != "auto" or len(detected) != 1:
        raise InvestigationError(
            f"Expected a Maven or Gradle build in {build_root}. Use --build to choose if both are present."
        )
    return detected[0]


@dataclass(frozen=True)
class TestCase:
    module: str
    class_name: str
    method: str
    status: str
    detail: str = ""
    assertion: bool = False

    @property
    def identity(self) -> tuple[str, str, str]:
        return self.module, self.class_name, self.method


@dataclass
class BuildResult:
    exit_code: int
    timed_out: bool
    cases: list[TestCase]
    tail: str
    log_name: str
    report_errors: list[str]

    @property
    def failed(self) -> list[TestCase]:
        return [case for case in self.cases if case.status in {"failure", "error"}]

    @property
    def passed(self) -> Counter:
        return Counter(case.identity for case in self.cases if case.status == "passed")

    @property
    def clean(self) -> bool:
        return not (self.exit_code or self.timed_out or self.report_errors or self.failed)

    def summary(self) -> dict:
        return {
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "counts": dict(Counter(case.status for case in self.cases)),
            "failures": [
                {
                    "module": case.module, "class": case.class_name, "method": case.method,
                    "status": case.status, "assertion": case.assertion, "detail": case.detail,
                }
                for case in self.failed[:12]
            ],
            "log": self.log_name,
            "report_errors": self.report_errors,
        }

    def feedback(self) -> dict:
        return {"result": self.summary(), "build_tail": self.tail[-9500:]}


@dataclass
class BuildRunner:
    build: str
    timeout: int
    host: bool
    image: str | None
    network: bool
    output: Path
    build_root: Path = Path(".")

    def check(self) -> None:
        if self.host:
            return
        image = self.image or IMAGES[self.build]
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./:@-]*", image):
            raise InvestigationError("Invalid Docker image reference.")
        checked(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=15)

    def command(self, work: Path) -> list[str]:
        if self.build == "maven":
            executable = ["sh", "./mvnw"] if (work / "mvnw").is_file() else ["mvn"]
            return [*executable, "--batch-mode", "--no-transfer-progress", "--fail-at-end", "test"]
        executable = ["sh", "./gradlew"] if (work / "gradlew").is_file() else ["gradle"]
        return [
            *executable, "--no-daemon", "--no-build-cache",
            "--rerun-tasks", "--max-workers=2", "--continue", "--console=plain", "test",
        ]

    def run(self, repo: Repository, label: str, changes: dict[Path, str]) -> BuildResult:
        with tempfile.TemporaryDirectory(prefix="investigator-build-") as temp:
            temp_path = Path(temp)
            work = temp_path / "workspace"
            repo.snapshot(work)
            for report, _ in report_paths(work, self.build_root):
                report.unlink()
            for path, contents in changes.items():
                target = work / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(contents.encode("utf-8"))
            project = work / self.build_root
            args = self.command(project)
            if self.host:
                home = temp_path / "home"
                home.mkdir()
                env = {key: os.environ[key] for key in ("PATH", "JAVA_HOME", "LANG") if key in os.environ}
                env.update(
                    HOME=str(home),
                    GRADLE_USER_HOME=str(home / ".gradle"),
                    JAVA_TOOL_OPTIONS=f"-Duser.home={home}",
                )
                code, timed_out, tail = capture(args, project, self.timeout, env=env)
            else:
                code, timed_out, tail = self.run_container(args, work)
            cases, errors = collect_reports(work, self.build_root)
        log = f"{label}.log"
        (self.output / log).write_text(tail, encoding="utf-8")
        return BuildResult(code, timed_out, cases, tail, log, errors)

    def run_container(self, build_args: list[str], work: Path) -> tuple[int, bool, str]:
        name = f"java-investigator-{uuid.uuid4().hex}"
        home = "/tmp/investigator-home"
        args = [
            "docker", "run", "--rm", "--init", "--name", name,
            "--user", f"{os.getuid()}:{os.getgid()}",
            "--network", "bridge" if self.network else "none",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--pids-limit", "256", "--memory", "3g", "--cpus", "2",
            "--read-only", "--tmpfs", "/tmp:rw,nosuid,nodev,exec,size=1536m,mode=1777",
            "--mount", f"type=bind,source={work},target=/workspace",
            "--workdir", str(Path("/workspace") / self.build_root),
            "--env", f"HOME={home}",
            "--env", f"GRADLE_USER_HOME={home}/.gradle",
            "--env", f"JAVA_TOOL_OPTIONS=-Duser.home={home}",
            "--entrypoint", "/bin/sh", self.image or IMAGES[self.build],
            "-c", 'mkdir -p "$HOME" && exec "$@"', "sh", *build_args,
        ]
        try:
            return capture(args, work, self.timeout)
        finally:
            try:
                subprocess.run(
                    ["docker", "rm", "-f", name], capture_output=True,
                    stdin=subprocess.DEVNULL, check=False, timeout=15,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass


def capture(args, cwd, timeout, *, env=None) -> tuple[int, bool, str]:
    try:
        process = subprocess.Popen(
            args, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, start_new_session=True,
        )
    except OSError as error:
        return 127, False, f"Could not start {args[0]}: {error}\n"
    deadline = time.monotonic() + timeout
    tail = bytearray()
    timed_out = False
    try:
        with process.stdout, selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            while selector.get_map():
                ready = selector.select(max(0, deadline - time.monotonic()))
                if not ready or time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(args, timeout)
                data = os.read(process.stdout.fileno(), 8192)
                if not data:
                    selector.unregister(process.stdout)
                tail.extend(data)
                del tail[:-BUILD_TAIL]
            process.wait(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        if process.returncode is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
    return process.returncode, timed_out, tail.decode("utf-8", errors="replace")


def report_paths(root: Path, build_root: Path = Path(".")):
    project = root / build_root
    if any((root / directory).is_symlink() for directory in (build_root, *build_root.parents)):
        return
    for folder, dirs, files in os.walk(project, followlinks=False):
        dirs[:] = sorted(name for name in dirs if not name.startswith("."))
        directory = Path(folder)
        parts = directory.relative_to(root).parts
        if parts[-2:] == ("target", "surefire-reports"):
            module = Path(*parts[:-2])
        elif parts[-3:] == ("build", "test-results", "test"):
            module = Path(*parts[:-3])
        else:
            continue
        for name in sorted(files):
            if name.startswith("TEST-") and name.endswith(".xml"):
                report = directory / name
                if not report.is_symlink() and report.is_file():
                    yield report, str(module)


def collect_reports(root: Path, build_root: Path = Path(".")) -> tuple[list[TestCase], list[str]]:
    cases = []
    errors = []
    total = 0
    for report, module in report_paths(root, build_root):
        try:
            with report.open("rb") as stream:
                raw = stream.read(REPORT_SIZE + 1)
            total += len(raw)
            if total > REPORT_TOTAL or len(errors) >= 20:
                errors.append("JUnit report limits exceeded.")
                break
            if len(raw) > REPORT_SIZE or b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:
                raise ValueError("JUnit report exceeds limits or contains a document type.")
            doc = ET.fromstring(raw.decode("utf-8"))
            if doc.tag not in {"testsuite", "testsuites"}:
                raise ValueError("Expected a JUnit testsuite.")
            for case in doc.iter("testcase"):
                cases.append(parse_case(case, module))
        except (OSError, ValueError, ET.ParseError) as error:
            errors.append(f"{report.relative_to(root)}: {error}")
    return cases, errors


def parse_case(case: ET.Element, module: str) -> TestCase:
    name = case.get("classname", "")
    method = case.get("name", "")
    if not name or not method:
        raise ValueError("JUnit testcase lacks class or method identity.")
    for status in ("error", "failure", "flakyError", "flakyFailure", "rerunFailure", "rerunError", "skipped"):
        node = case.find(status)
        if node is None:
            continue
        if status not in {"error", "failure", "skipped"}:
            return TestCase(module, name, method, "error", f"JUnit reported {status}.")
        error_type = node.get("type", "")
        detail = "\n".join(filter(None, (error_type, node.get("message"), node.text)))[:1800]
        assertion = status == "failure" and error_type.rsplit(".", 1)[-1] in {
            "AssertionError", "AssertionFailedError", "ComparisonFailure", "MultipleFailuresError",
        }
        return TestCase(module, name, method, status, detail, assertion)
    return TestCase(module, name, method, "passed")
