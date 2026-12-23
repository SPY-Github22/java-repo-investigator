# Java Repo Investigator — Context & Checks

One job: investigate a Java repository at a fixed commit and emit one test-verified regression test + patch (optionally as a draft GitHub PR).

## Inputs
- Project rules: [AGENTS.md](AGENTS.md)
- Public usage: [README.md](README.md)
- Packaging config: [pyproject.toml](pyproject.toml)

Do NOT load: `investigations/`, `__pycache__/`, unrelated repos, or parent project directories.

## Architecture Invariants
- Build containers disable network access by default unless `--allow-build-network` is explicitly passed.
- Each build runs in a fresh isolated workspace; `--runner trusted-host` is opt-in only for trusted local repos.
- Every proposed fix must demonstrate a baseline pass, a regression-test assertion failure on original code, and a full green suite after patching.
- Exit status: `0` completed investigation, `1` setup/model/publication error, `2` blocked baseline.

## Verification Checks
```bash
python3 -m unittest discover -s tests -v
```
All unit tests must pass before committing changes. Set `INVESTIGATOR_TEST_JAVA_LIBS` to also run the Ant/JUnit end-to-end test.
