# Changelog

All notable changes to this project are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/).

## [Unreleased]

- Release publishes the image that passed the Trivy scan and the end-to-end tests, instead of rebuilding it after them.
- Every GitHub Action is pinned to a commit SHA with its version in a comment; Dependabot keeps the SHAs current.
- Gateway supports OpenAI-compatible streaming and records time to first token.
- README quick start uses the published v1.0.0 gateway image.
- CI raises the per-client rate limit for the load test, so the test measures model latency rather than the limiter (the limiter is covered by unit tests).
- Header image, this changelog and Dependabot configuration.

## [1.0.0] - 2026-12-16

First tagged release. See the [release notes](https://github.com/pavantrivedi/llm-inference-platform/releases/tag/v1.0.0).

[Unreleased]: https://github.com/pavantrivedi/llm-inference-platform/compare/v1.0.0...HEAD
[1.0.0]: https://github.com/pavantrivedi/llm-inference-platform/releases/tag/v1.0.0
