import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path


class InvestigationError(Exception):
    """A failure the CLI can report without a traceback."""


@dataclass(frozen=True)
class Target:
    url: str
    slug: str | None

    @classmethod
    def parse(cls, value: str) -> "Target":
        if Path(value).is_dir():
            return cls(Path(value).resolve().as_uri(), None)
        match = re.fullmatch(
            r"(?:https://github\.com/)?([A-Za-z0-9][A-Za-z0-9-]*)/"
            r"([A-Za-z0-9_.-]+)/?", value
        )
        if not match:
            raise InvestigationError("Enter a GitHub owner/repository, HTTPS URL, or local Git directory.")
        owner, name = match.groups()
        name = name.removesuffix(".git")
        if name in ("", ".", ".."):
            raise InvestigationError("Invalid GitHub repository name.")
        return cls(f"https://github.com/{owner}/{name}.git", f"{owner}/{name}")


def git_environment() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("GIT_", "GH_")) or key in {"GH_TOKEN", "GH_CONFIG_DIR"}}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_NO_REPLACE_OBJECTS="1",
        GIT_LFS_SKIP_SMUDGE="1",
        GH_PROMPT_DISABLED="1",
        GH_NO_UPDATE_NOTIFIER="1",
    )
    return env


@dataclass
class Repository:
    root: Path
    target: Target
    base: str
    commit: str
    tracked: tuple[Path, ...]

    @classmethod
    def clone(cls, target: Target, root: Path, branch: str | None) -> "Repository":
        args = ["clone", "--depth", "1", "--no-tags", "--no-recurse-submodules"]
        if branch:
            git(["check-ref-format", f"refs/heads/{branch}"])
            if branch.startswith("-"):
                raise InvestigationError("Invalid base branch.")
            args += ["--branch", branch]
        git([*args, "--", target.url, str(root)], github=bool(target.slug), timeout=300)
        base = git(["symbolic-ref", "--short", "HEAD"], root).decode().strip()
        commit = git(["rev-parse", "HEAD"], root).decode().strip()
        entries = git(["ls-files", "--stage", "-z"], root).split(b"\0")
        tracked = []
        for entry in filter(None, entries):
            metadata, name = entry.split(b"\t", 1)
            if metadata.split()[0] in (b"100644", b"100755"):
                tracked.append(Path(os.fsdecode(name)))
        return cls(root, target, base, commit, tuple(tracked))

    def snapshot(self, destination: Path) -> None:
        destination.mkdir()
        for path in self.tracked:
            source = self.root / path
            target = destination / path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)

    def stage_patch(self, changes: dict[Path, str]) -> bytes:
        for path, contents in changes.items():
            target = self.root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(contents.encode("utf-8"))
        specs = [path.as_posix() for path in changes]
        git(["--literal-pathspecs", "add", "--", *specs], self.root)
        staged = git(["diff", "--cached", "--name-only", "-z"], self.root)
        actual = {os.fsdecode(path) for path in staged.split(b"\0") if path}
        if actual != set(specs):
            raise InvestigationError("Staged files differ from the verified change set.")
        return git(
            ["diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv", "--no-color"],
            self.root,
        )

    def push(self, branch: str, title: str) -> None:
        git(
            ["-c", "user.name=Java Repo Investigator",
             "-c", "user.email=java-repo-investigator@users.noreply.github.com",
             "-c", "commit.gpgsign=false", "commit", "-m", title],
            self.root,
        )
        git(
            ["push", "origin", f"HEAD:refs/heads/{branch}"],
            self.root, github=True, timeout=180,
        )

    def create_pull_request(self, branch: str, title: str, body: Path) -> str:
        slug = self.target.slug
        result = checked(
            ["gh", "pr", "create", "--repo", slug, "--base", self.base,
             "--head", branch, "--draft", "--title", title, "--body-file", str(body)],
            cwd=self.root, env=git_environment(), timeout=120,
        ).decode().strip()
        expected = rf"https://github\.com/{re.escape(slug)}/pull/[0-9]+"
        for line in result.splitlines():
            if re.fullmatch(expected, line, re.IGNORECASE):
                return line
        raise InvestigationError("GitHub CLI did not return a pull request URL.")


def checked(args, *, cwd=None, env=None, timeout=60) -> bytes:
    try:
        result = subprocess.run(
            args, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
            capture_output=True, check=False, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise InvestigationError(f"Could not complete {args[0]}: {error}") from error
    if result.returncode:
        detail = result.stderr[-3000:].decode("utf-8", errors="replace").strip()
        raise InvestigationError(f"{args[0]} exited with {result.returncode}: {detail}")
    return result.stdout


def git(args, cwd=None, *, github=False, timeout=60) -> bytes:
    options = [
        "-c", f"core.hooksPath={os.devnull}",
        "-c", "core.autocrlf=false",
        "-c", "core.fsmonitor=false",
        "-c", "protocol.ext.allow=never",
    ]
    if github and shutil.which("gh"):
        options += ["-c", "credential.https://github.com.helper=!gh auth git-credential"]
    return checked(["git", *options, *args], cwd=cwd, env=git_environment(), timeout=timeout)
