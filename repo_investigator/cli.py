import argparse
import os
import shutil
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .builds import BuildRunner, detect_build
from .investigation import Report, check_baseline, find_bugs, run_investigation
from .java_index import JavaIndex
from .model import ResponsesModel
from .repository import InvestigationError, Repository, Target


def positive_int(maximum: int):
    def parse(value: str) -> int:
        integer = int(value)
        if not 1 <= integer <= maximum:
            raise argparse.ArgumentTypeError(f"enter an integer between 1 and {maximum}")
        return integer

    return parse


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(
        prog="java-repo-investigator",
        description="Investigate a Java repository, verify a functional fix, and optionally open a draft PR.",
    )
    cli.add_argument("repository", help="GitHub owner/repo, HTTPS URL, or a local Git directory")
    cli.add_argument("--base", help="base branch (defaults to the repository's default)")
    cli.add_argument("--output", type=Path, help="new output directory (default: ./investigations/<run-id>)")
    mode = cli.add_mutually_exclusive_group()
    mode.add_argument("--index-only", action="store_true", help="index Java without a model or build")
    mode.add_argument("--analyze-only", action="store_true", help="generate findings without build execution")
    mode.add_argument("--publish", action="store_true", help="push a verified change and open a GitHub draft PR")
    cli.add_argument("--model", default=os.environ.get("INVESTIGATOR_MODEL", "gpt-6.3-astra"))
    cli.add_argument("--build", choices=["auto", "maven", "gradle"], default="auto")
    cli.add_argument("--build-root", type=Path, default=Path("."), help="project directory relative to the repository root")
    cli.add_argument("--runner", choices=["docker", "trusted-host"], default="docker")
    cli.add_argument("--build-image", help="override the trusted Docker build image")
    cli.add_argument("--allow-build-network", action="store_true", help="enable container network access")
    cli.add_argument("--timeout", type=positive_int(3600), default=600, help="seconds per test run (default: 600)")
    cli.add_argument("--max-files", type=positive_int(2000), default=200, help="Java source files to index (default: 200)")
    cli.add_argument("--candidates", type=positive_int(10), default=3, help="highest-ranked findings to try (default: 3)")
    cli.add_argument("--revisions", type=positive_int(5), default=2, help="attempts per test or fix (default: 2)")
    return cli


def progress(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def main(argv: list[str] | None = None) -> int:
    cli = parser()
    args = cli.parse_args(argv)
    run_id = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:10]
    output = (args.output or Path("investigations") / run_id).resolve()
    report = None
    try:
        target = Target.parse(args.repository)
        if args.build_root.is_absolute() or ".." in args.build_root.parts:
            raise InvestigationError("--build-root must be a relative directory inside the repository.")
        if args.publish and (not target.slug or not shutil.which("gh")):
            raise InvestigationError("--publish requires a GitHub repository and the gh CLI.")
        if args.runner == "trusted-host" and target.slug:
            raise InvestigationError("Use Docker for GitHub targets. The trusted-host runner accepts local Git directories.")
        if args.runner == "trusted-host" and (args.build_image or args.allow_build_network):
            raise InvestigationError("Docker image and networking options require the Docker runner.")
        output.mkdir(mode=0o700, parents=True, exist_ok=False)
        report = Report(output)
        report.save(repository=target.slug or target.url)
        model = None if args.index_only else ResponsesModel(args.model)

        with tempfile.TemporaryDirectory(prefix="java-investigator-") as temporary:
            temp = Path(temporary)
            progress(f"Cloning {target.slug or target.url}")
            repo = Repository.clone(target, temp / "repository", args.base)
            report.save(base=repo.base, commit=repo.commit, build_root=str(args.build_root))
            progress("Indexing Java source")
            index = JavaIndex.build(repo, temp / "java-index", args.max_files, args.build_root)
            index.write(output / "java-index.json")
            report.save(indexed_files=len(index.files), omitted=index.omitted)
            if args.index_only:
                report.save(status="indexed")
            else:
                runner = None
                baseline = None
                if not args.analyze_only:
                    build = detect_build(repo, args.build, args.build_root)
                    runner = BuildRunner(
                        build, args.timeout, args.runner == "trusted-host", args.build_image,
                        args.allow_build_network, output, args.build_root,
                    )
                    runner.check()
                    report.save(build=build, runner=args.runner)
                    progress(f"Running {build} baseline in {args.build_root}")
                    baseline = check_baseline(repo, index, model, runner, report)
                if args.analyze_only or baseline is not None:
                    progress(f"Reviewing {len(index.files)} indexed files with {args.model}")
                    findings = find_bugs(repo, index, model, report)
                    report.save(findings=findings)
                if baseline is not None:
                    progress(f"Checking up to {min(len(findings), args.candidates)} findings")
                    run_investigation(
                        repo, index, model, runner, report, baseline, findings, args.candidates,
                        args.revisions, args.publish, f"investigator/{run_id}",
                    )
                elif args.analyze_only:
                    report.save(status="analyzed")
        print(f"{report.data['status']} · {output / 'report.json'}")
        if "pull_request" in report.data:
            print(report.data["pull_request"])
        return 2 if report.data["status"] == "baseline_failed" else 0
    except (InvestigationError, OSError, UnicodeError, ValueError, KeyError) as error:
        if report:
            status = report.data["status"]
            if status != "baseline_failed":
                status = "publish_failed" if status == "publishing" else "error"
            report.save(status=status, error=str(error))
            progress(f"Report: {output / 'report.json'}")
        progress(str(error))
        return 1
    except KeyboardInterrupt:
        if report:
            report.save(status="interrupted")
        return 130
