"""Runtime configuration, read once from the environment."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _split(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


@dataclass(frozen=True)
class Settings:
    upstream_url: str = "http://ollama:11434"
    default_model: str = "qwen2.5:0.5b"
    allowed_models: tuple[str, ...] = ("qwen2.5:0.5b",)
    api_keys: tuple[str, ...] = field(default=(), repr=False)
    auth_disabled: bool = False
    rate_limit_rpm: int = 60
    max_tokens_limit: int = 512
    upstream_timeout_seconds: float = 120.0

    def __post_init__(self) -> None:
        if not self.auth_disabled and not self.api_keys:
            raise ValueError(
                "No API keys configured. Set API_KEYS or API_KEYS_FILE, "
                "or set AUTH_DISABLED=true for local development only."
            )
        if self.default_model not in self.allowed_models:
            raise ValueError(f"DEFAULT_MODEL {self.default_model!r} is not in ALLOWED_MODELS")
        if self.rate_limit_rpm < 1:
            raise ValueError("RATE_LIMIT_RPM must be at least 1")

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Settings:
        env = dict(os.environ) if env is None else env

        keys = _split(env.get("API_KEYS", ""))
        keys_file = env.get("API_KEYS_FILE")
        if keys_file:
            # One key per line or comma-separated; mounted from a Kubernetes Secret.
            text = Path(keys_file).read_text(encoding="utf-8")
            keys += _split(text.replace("\n", ","))

        default_model = env.get("DEFAULT_MODEL", cls.default_model)
        allowed = _split(env.get("ALLOWED_MODELS", "")) or [default_model]

        return cls(
            upstream_url=env.get("UPSTREAM_URL", cls.upstream_url).rstrip("/"),
            default_model=default_model,
            allowed_models=tuple(allowed),
            api_keys=tuple(keys),
            auth_disabled=env.get("AUTH_DISABLED", "false").lower() == "true",
            rate_limit_rpm=int(env.get("RATE_LIMIT_RPM", cls.rate_limit_rpm)),
            max_tokens_limit=int(env.get("MAX_TOKENS_LIMIT", cls.max_tokens_limit)),
            upstream_timeout_seconds=float(
                env.get("UPSTREAM_TIMEOUT_SECONDS", cls.upstream_timeout_seconds)
            ),
        )
