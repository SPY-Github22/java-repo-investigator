# Java Repo Investigator

CLI that clones a Java repository at a pinned commit, indexes production classes with the JDK parser, and produces a test-verified bug fix patch (or draft PR via `--publish`).

## Where things live

| Path | What it holds |
|---|---|
| `repo_investigator/` | Python 3.10+ package (`cli.py`, `repository.py`, `java_index.py`, `JavaIndex.java`, `builds.py`, `investigation.py`, `model.py`) |
| `tests/` | Unit tests (`test_investigation.py`) plus optional end-to-end fixture gated on `INVESTIGATOR_TEST_JAVA_LIBS` |
| `pyproject.toml` | Package metadata, CLI entrypoint (`java-repo-investigator`), and `JavaIndex.java` package data |
| [CONTEXT.md](CONTEXT.md) | Inputs, architecture invariants, and verification checks |
| [README.md](README.md) | Usage modes, Docker/host runner options, outputs, and test instructions |

## Route by task

| If | Go to | Then stop at |
|---|---|---|
| Editing CLI flags or orchestration | `repo_investigator/cli.py`, `investigation.py` | `python3 -m unittest discover -s tests -v` |
| Editing JDK source indexing | `repo_investigator/java_index.py`, `JavaIndex.java` | `python3 -m unittest discover -s tests -v` |
| Editing Maven/Gradle Docker build runner | `repo_investigator/builds.py` | `python3 -m unittest discover -s tests -v` |
| Editing Git clone, patch, or PR publishing | `repo_investigator/repository.py` | `python3 -m unittest discover -s tests -v` |
| Editing OpenAI Responses API schemas | `repo_investigator/model.py` | `python3 -m unittest discover -s tests -v` |
| Checking invariants or rules | [CONTEXT.md](CONTEXT.md) | all checks pass |

## The one rule

Never weaken verification gating: a fix qualifies only after the new regression test fails with an assertion on the original source and passes alongside every previously passing test in a clean workspace.
