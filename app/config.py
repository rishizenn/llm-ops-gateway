import os
import re
from dataclasses import dataclass
from decimal import Decimal

from dotenv import load_dotenv


DEMO_KEY = "llmg_local_demo_public_mock_only"


def boolean(name: str, default: str) -> bool:
    value = os.getenv(name, default).lower()
    if value not in {"true", "false", "1", "0"}:
        raise ValueError(f"{name} must be true or false")
    return value in {"true", "1"}


def number(name: str, default: str, minimum: int, maximum: int) -> int:
    value = int(os.getenv(name, default))
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


@dataclass(frozen=True)
class Model:
    alias: str
    provider: str
    name: str
    input_price: Decimal | None
    output_price: Decimal | None


@dataclass(frozen=True)
class Settings:
    mode: str
    demo: bool
    admin_token: str
    database_url: str
    redis_url: str
    rate_limit: int
    timeout: int
    cache_ttl: int
    models: dict[str, Model]
    provider_keys: dict[str, str]


def price(name: str) -> Decimal | None:
    value = os.getenv(name, "").strip()
    if not value:
        return None
    amount = Decimal(value)
    if not amount.is_finite() or not 0 <= amount <= 100_000:
        raise ValueError(f"{name} must be a finite amount between 0 and 100000")
    return amount


def load_settings() -> Settings:
    load_dotenv()
    mode = os.getenv("GATEWAY_MODE", "mock")
    if mode not in {"mock", "live"}:
        raise ValueError("GATEWAY_MODE must be mock or live")
    demo = boolean("GATEWAY_DEMO", "true" if mode == "mock" else "false")
    if demo and mode != "mock":
        raise ValueError("GATEWAY_DEMO requires mock mode")
    admin_token = os.getenv("GATEWAY_ADMIN_TOKEN", "").strip()
    if (admin_token or mode == "live") and (
        len(admin_token) < 32 or admin_token == DEMO_KEY or not admin_token.isascii()
        or any(character.isspace() for character in admin_token)
    ):
        raise ValueError("Set GATEWAY_ADMIN_TOKEN to a private token of at least 32 characters")

    keys = {}
    models = {}
    for provider, default_model, mock_prices in [
        ("openai", "gpt-4.1-mini", ("0.40", "1.60")),
        ("gemini", "gemini-2.5-flash", ("0.30", "2.50")),
    ]:
        prefix = provider.upper()
        keys[provider] = os.getenv(f"{prefix}_API_KEY", "").strip()
        if mode == "live" and not keys[provider]:
            continue
        name = os.getenv(f"{prefix}_MODEL", default_model)
        if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", name):
            raise ValueError(f"Invalid {prefix}_MODEL")
        if mode == "mock":
            name = f"mock-{provider}"
            input_price, output_price = map(Decimal, mock_prices)
        else:
            input_price = price(f"{prefix}_INPUT_USD_PER_MILLION")
            output_price = price(f"{prefix}_OUTPUT_USD_PER_MILLION")
            if (input_price is None) != (output_price is None):
                raise ValueError(f"Configure both {prefix} prices together")
        alias = f"{provider}/default"
        models[alias] = Model(alias, provider, name, input_price, output_price)
    if not models:
        raise ValueError("Live mode requires at least one provider API key")
    return Settings(
        mode=mode,
        demo=demo,
        admin_token=admin_token,
        database_url=os.getenv("DATABASE_URL", "sqlite:///./gateway.db"),
        redis_url=os.getenv("REDIS_URL", ""),
        rate_limit=number("RATE_LIMIT_PER_MINUTE", "30", 1, 10000),
        timeout=number("REQUEST_TIMEOUT_SECONDS", "12", 1, 120),
        cache_ttl=number("CACHE_TTL_SECONDS", "300", 0, 86400),
        models=models,
        provider_keys=keys,
    )
