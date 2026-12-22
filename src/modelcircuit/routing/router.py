"""Maps the public model name a client sends to a provider and upstream model."""

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import yaml

from modelcircuit.errors import GatewayError

KNOWN_PROVIDERS = frozenset({"openai", "gemini"})


@dataclass(frozen=True)
class Route:
    public_model: str
    provider: str
    upstream_model: str
    # Prices in micro-USD per 1M tokens (integers; money is never a float).
    input_price_per_mtok: int
    output_price_per_mtok: int
    max_output_tokens: int


def _micros(usd: object) -> int:
    return int(Decimal(str(usd)) * 1_000_000)


class ModelRouter:
    def __init__(self, routes: dict[str, Route]) -> None:
        self._routes = routes

    @classmethod
    def from_yaml(cls, path: Path) -> "ModelRouter":
        data = yaml.safe_load(path.read_text()) or {}
        routes: dict[str, Route] = {}
        for name, spec in (data.get("models") or {}).items():
            provider = spec.get("provider")
            if provider not in KNOWN_PROVIDERS:
                raise ValueError(f"model {name!r}: unknown provider {provider!r}")
            routes[name] = Route(
                public_model=name,
                provider=provider,
                upstream_model=spec.get("upstream_model", name),
                input_price_per_mtok=_micros(spec["input_usd_per_mtok"]),
                output_price_per_mtok=_micros(spec["output_usd_per_mtok"]),
                max_output_tokens=int(spec["max_output_tokens"]),
            )
        return cls(routes)

    def resolve(self, model: str) -> Route:
        route = self._routes.get(model)
        if route is None:
            raise GatewayError(
                404,
                f"The model '{model}' does not exist or you do not have access to it.",
                "invalid_request_error",
                "model_not_found",
            )
        return route

    def all(self) -> list[Route]:
        return list(self._routes.values())
