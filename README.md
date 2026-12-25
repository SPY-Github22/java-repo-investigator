# Java Repo Investigator

Investigate a GitHub repository for functional bugs and produce one test-verified Java fix per run. The CLI clones a specific commit, indexes production classes with the JDK parser, and uses the OpenAI Responses API to review the source, write a regression test, and propose a patch.

## Run

Use Python 3.10 or newer, Git, and a JDK with `java` and `javac` on your PATH. The host JDK should support the Java language version used by the repository. Use Docker for builds and GitHub CLI for private GitHub clones and draft PRs. Run these commands from the project directory.

```sh
python3 -m repo_investigator owner/repository --index-only

# With OPENAI_API_KEY set in your environment
python3 -m repo_investigator owner/repository --analyze-only
python3 -m repo_investigator owner/repository --allow-build-network
python3 -m repo_investigator owner/repository --build-root services/catalog --allow-build-network

# With GitHub CLI authenticated and write access to the repository
gh auth login
python3 -m repo_investigator owner/repository --allow-build-network --publish
```

Pass a GitHub HTTPS URL or a local Git directory in place of `owner/repository`. Local runs clone the committed branch and leave the original worktree intact. `--base main` selects a branch explicitly. `--build-root` scopes indexing, build execution, and test report collection to a Maven or Gradle project directory within the repository. Any resulting patch uses paths relative to the repository root. A full run without `--publish` saves a verified patch locally when it finds one. `--model` or `INVESTIGATOR_MODEL` selects a Responses API model that supports Structured Outputs. [OpenAI API setup](https://developers.openai.com/api/docs/quickstart)

The container has network access disabled by default. `--allow-build-network` gives the build network access to resolve dependencies and wrapper distributions. Use `--build-image` to select a trusted image that matches the repository's JDK and build tools. The default images have JDK 21. The runner starts a fresh test workspace for each build and mounts that workspace alone. For trusted local repositories, `--runner trusted-host` uses the host Maven or Gradle installation or the repository's wrapper, with the host user's filesystem permissions. [Docker runtime options](https://docs.docker.com/engine/containers/run/)

## What qualifies a fix

1. Run the existing Maven or Gradle unit suite and record its passing tests.
2. Add one new unit test in the affected module. Confirm that the test runs and reports an assertion failure on the original production source.
3. Apply edits to existing production Java files and run the full unit suite in another clean workspace. Require the same regression case and every previously passing case to pass.
4. Save the Git patch. With `--publish`, push a new branch and create a draft PR in the target repository. [GitHub CLI pull requests](https://cli.github.com/manual/gh_pr_create)

Full investigations run the baseline before asking the model to review production source. A blocked baseline produces a diagnosis grounded in build output, JUnit failures, and matching test or production excerpts when available. The report lists the files consulted under `baseline_source_paths`. Unconfirmed findings remain in the report. A failed PR creation leaves the verified patch and, if the push succeeded, the new branch name in the report.

## Outputs

By default, each run writes to its own directory under `investigations/`. Use `--output PATH` to choose a new directory.

| File | Contents |
| --- | --- |
| `report.json` | Base commit, findings, attempts, JUnit evidence, final status, and PR URL when published |
| `java-index.json` | Packages, declared classes and methods, imports, likely local dependencies, and omitted file counts |
| `*.log` | Bounded output from each executed build |
| `proposal.patch` | Verified change and regression test, ready for `git apply` |
| `pull-request.md` | Draft PR body when publication was attempted |

The CLI returns 0 for a completed investigation, including runs with no verified fix. It returns 2 for a blocked baseline and 1 for a setup, model, or publication error. Check the report status for the outcome.

## Coverage

The supported layout is a Maven or Gradle build at the repository root or a directory selected with `--build-root`. Java modules use `src/main/java` and `src/test/java` and produce standard Surefire or Gradle JUnit XML output. The index resolves likely links from syntax and imports. Java's compiler remains responsible for type resolution during the build. The scan defaults to 200 UTF-8 source files and records omitted or unparseable files. `--max-files`, `--candidates`, `--revisions`, and `--timeout` control investigation scope. Git submodules, Git LFS hydration, and symlinked build inputs are outside this layout.

Model requests include selected source and build excerpts and bounded test logs. Use AI investigation on repositories you can share with the API provider. The index-only mode runs locally after cloning.

## Development tests

Run `python3 -m unittest discover -s tests -v`. Set `INVESTIGATOR_TEST_JAVA_LIBS` to a Gradle distribution's `lib` directory to include the end-to-end test, which compiles and runs a local JUnit fixture with Ant and uses scripted model responses.
