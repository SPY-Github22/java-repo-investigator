import json
import os
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from .repository import InvestigationError, Repository, checked

SOURCE_LIMIT = 80_000
BUILD_FILES = {
    "pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle",
    "settings.gradle.kts", "libs.versions.toml",
}


def java_module(path: Path, source_set: str) -> Path | None:
    parts = path.parts
    for i in range(len(parts) - 3):
        if parts[i:i + 3] == ("src", source_set, "java"):
            return Path(*parts[:i])
    return None


def read_source(path: Path) -> str:
    return path.read_bytes().decode("utf-8")


@dataclass
class JavaIndex:
    files: dict[Path, dict]
    sources: dict[Path, str]
    tests: list[Path]
    descriptors: list[Path]
    omitted: dict[str, int]

    @classmethod
    def build(
        cls, repo: Repository, classes: Path, max_files: int, build_root: Path = Path("."),
    ) -> "JavaIndex":
        tracked = [path for path in repo.tracked if path.is_relative_to(build_root)]
        production = [
            path for path in tracked
            if path.suffix == ".java" and java_module(path, "main") is not None
        ]
        tests = [
            path for path in tracked
            if path.suffix == ".java" and java_module(path, "test") is not None
        ]
        descriptors = [path for path in tracked if path.name in BUILD_FILES]
        omitted = {"file_limit": 0, "size_limit": 0, "non_utf8": 0}
        sources = {}
        for path in production:
            if len(sources) == max_files:
                omitted["file_limit"] += 1
                continue
            if (repo.root / path).stat().st_size > SOURCE_LIMIT:
                omitted["size_limit"] += 1
                continue
            try:
                sources[path] = read_source(repo.root / path)
            except UnicodeError:
                omitted["non_utf8"] += 1
        if not sources:
            raise InvestigationError(f"No supported production Java files under src/main/java in {build_root}.")

        files = {}
        env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL") if key in os.environ}
        helper = Path(__file__).with_name("JavaIndex.java")
        classes.mkdir()
        checked(["javac", "-proc:none", "-d", str(classes), str(helper)], env=env, timeout=45)
        paths = list(sources)
        for offset in range(0, len(paths), 60):
            names = [str(path) for path in paths[offset:offset + 60]]
            raw = checked(
                ["java", "-Xmx512m", "-Xss4m", "-cp", str(classes), "JavaIndex", *names],
                cwd=repo.root, env=env, timeout=45,
            )
            for line in filter(None, raw.split(b"\n")):
                entry = json.loads(line)
                files[Path(entry["path"])] = entry
        if files.keys() != sources.keys():
            raise InvestigationError("The Java parser did not index every selected source file.")
        link_dependencies(files)
        return cls(files, sources, tests, descriptors, omitted)

    def write(self, path: Path) -> None:
        data = {
            "files": list(self.files.values()),
            "test_sources": [str(path) for path in self.tests],
            "build_descriptors": [str(path) for path in self.descriptors],
            "omitted": self.omitted,
        }
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    def context(self, path: Path) -> dict:
        file = self.files[path]
        return {
            "path": str(path),
            "package": file["package"],
            "imports": file["imports"],
            "types": file["types"],
            "local_dependencies": file["local_dependencies"],
            "source": self.sources[path],
        }

    def batches(self):
        batch = []
        size = 0
        for path in self.sources:
            if self.files[path]["parse_errors"]:
                continue
            entry = self.context(path)
            entry_size = len(json.dumps(entry, ensure_ascii=False))
            if batch and size + entry_size > 44_000:
                yield batch
                batch, size = [], 0
            batch.append(entry)
            size += entry_size
        if batch:
            yield batch

    def examples(self, repo: Repository, path: Path) -> dict:
        module = java_module(path, "main")
        tests = [test for test in self.tests if java_module(test, "test") == module]
        tests.sort(key=lambda test: (test.stem != path.stem + "Test", str(test)))
        descriptors = sorted(
            self.descriptors,
            key=lambda entry: (not module.is_relative_to(entry.parent), -len(entry.parent.parts), str(entry)),
        )
        return {
            "build_descriptors": excerpts(repo, descriptors[:5], 5500),
            "existing_tests": excerpts(repo, tests[:3], 6500),
            "related_production": [
                self.context(Path(dep)) for dep in self.files[path]["local_dependencies"][:4]
                if not self.files[Path(dep)]["parse_errors"] and len(self.sources[Path(dep)]) < 12_000
            ],
        }


def excerpts(repo: Repository, paths: list[Path], limit: int) -> dict[str, str]:
    result = {}
    for path in paths:
        with (repo.root / path).open("rb") as stream:
            raw = stream.read(limit + 1)
        contents = raw[:limit].decode("utf-8", errors="replace")
        result[str(path)] = contents + ("\n[excerpt truncated]" if len(raw) > limit else "")
    return result


def link_dependencies(files: dict[Path, dict]) -> None:
    types = defaultdict(set)
    for path, entry in files.items():
        for name in entry["types"]:
            qualified = ".".join(filter(None, (entry["package"], name)))
            types[qualified].add(path)

    for path, entry in files.items():
        dependencies = set()
        imported = defaultdict(set)
        packages = {entry["package"]}
        for value in entry["imports"]:
            if value.endswith(".*") and not value.startswith("static "):
                packages.add(value[:-2])
                continue
            value = value.removeprefix("static ").removesuffix(".*")
            segments = value.split(".")
            for end in range(len(segments), 0, -1):
                qualified = ".".join(segments[:end])
                if qualified in types:
                    dependencies.update(types[qualified])
                    imported[segments[end - 1]].add(qualified)
                    break
        for reference in entry.pop("references"):
            segments = reference.split(".")
            for end in range(len(segments), 0, -1):
                name = ".".join(segments[:end])
                dependencies.update(types.get(name, ()))
                for package in packages:
                    qualified = f"{package}.{name}" if package else name
                    dependencies.update(types.get(qualified, ()))
                for imported_type in imported.get(segments[0], ()):
                    qualified = ".".join([imported_type, *segments[1:end]])
                    dependencies.update(types.get(qualified, ()))
        dependencies.discard(path)
        entry["local_dependencies"] = sorted(map(str, dependencies))
