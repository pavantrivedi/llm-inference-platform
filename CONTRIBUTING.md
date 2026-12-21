# Contributing to llm-inference-platform

Thanks for taking the time to look. This repository is self-hosted LLM inference on Kubernetes behind an OpenAI-compatible gateway. Issues and pull
requests are welcome, from a typo to a design change.

## Before you start

- For anything bigger than a small fix, open an issue first so we can agree on the approach.
- Keep each pull request to one change. Small pull requests get reviewed faster.
- Never commit secrets, real account IDs, keys or customer data. Use placeholders.

## Run the checks locally

You need Python 3.12, Docker, Helm, kind, and promtool for the alert rules. CI runs the same checks on every push and pull request, so running
them first saves a round trip:

```bash
(cd gateway && pip install -r requirements-dev.txt && ruff check . && ruff format --check . && pytest)   # pytest fails under 90% coverage
helm lint --strict deploy/helm/llm-platform
(cd monitoring && promtool check rules gateway.rules.yml && promtool test rules gateway.test.yml)
```

## Pull requests

1. Fork the repository and create a branch from `main`.
2. Make the change, with tests or checks that prove it where that makes sense.
3. Update the README or `docs/` if behaviour or usage changes, and add a line under
   **Unreleased** in [CHANGELOG.md](CHANGELOG.md).
4. Open the pull request using the template. CI must be green before it is merged.

Commit messages follow the style already in the history: a short scope, a colon and what
changed, for example `CI: pin TFLint` or `README: explain the trade-offs`.

## Reporting security problems

Please do not open a public issue for a vulnerability. See [SECURITY.md](SECURITY.md).

## Code of conduct

This project follows the [Code of Conduct](CODE_OF_CONDUCT.md).
