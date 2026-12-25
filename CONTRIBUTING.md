# Contributing to java-repo-investigator

Thanks for your interest in contributing!

## Getting Started
1. Fork the repository and create a feature branch from `main`.
2. Enable the repository's pre-push verification hook:
   ```bash
   git config core.hooksPath .githooks
   ```
3. Make your changes with clear, focused commits.

## Running Checks
The same checks run automatically before `git push`:
```bash
python3 -m py_compile $(find repo_investigator tests -name '*.py') && python3 -m unittest discover -s tests -v
```

## Pull Requests
- Keep pull requests small and focused on one change.
- Ensure all checks pass before opening or updating a PR.
- Use the PR template to summarize changes and verification.
