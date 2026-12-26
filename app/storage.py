from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import DateTime, ForeignKey, Integer, Numeric, String, create_engine, func, select, text
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column
from sqlalchemy.pool import StaticPool


def utc_now():
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class APIKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(60))
    prefix: Mapped[str] = mapped_column(String(16))
    digest: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RequestLog(Base):
    __tablename__ = "request_logs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    key_id: Mapped[str | None] = mapped_column(ForeignKey("api_keys.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, default=utc_now)
    mode: Mapped[str] = mapped_column(String(8), index=True)
    requested_model: Mapped[str] = mapped_column(String(100))
    served_model: Mapped[str | None] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(40))
    latency_ms: Mapped[int] = mapped_column(Integer)
    prompt_tokens: Mapped[int | None] = mapped_column(Integer)
    completion_tokens: Mapped[int | None] = mapped_column(Integer)
    total_tokens: Mapped[int | None] = mapped_column(Integer)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(20, 12))
    fallback: Mapped[bool]
    cached: Mapped[bool]


def database(url: str):
    options = {"pool_pre_ping": True}
    if url in {"sqlite://", "sqlite:///:memory:"}:
        options["connect_args"] = {"check_same_thread": False}
        options["poolclass"] = StaticPool
    return create_engine(url, **options)


def ping(engine):
    with engine.connect() as connection:
        connection.execute(text("SELECT 1"))


def timestamp(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def key_details(key: APIKey) -> dict:
    return {
        "id": key.id, "name": key.name, "prefix": key.prefix,
        "created_at": timestamp(key.created_at), "revoked_at": timestamp(key.revoked_at),
    }


def write_log(engine, fields: dict):
    with Session(engine) as session:
        session.add(RequestLog(**fields))
        session.commit()


def report(engine, scope: list, since: datetime, limit: int) -> dict:
    filtered = [*scope, RequestLog.created_at >= since]
    successful = RequestLog.status == "success"
    provider_call = successful & RequestLog.cached.is_(False)
    with Session(engine) as session:
        count, average, success_count, fallback_count, cache_count, tokens, cost, priced, served = session.execute(
            select(
                func.count(), func.avg(RequestLog.latency_ms),
                func.count().filter(successful),
                func.count().filter(RequestLog.fallback.is_(True)),
                func.count().filter(RequestLog.cached.is_(True)),
                func.sum(RequestLog.total_tokens).filter(provider_call),
                func.sum(RequestLog.cost_usd).filter(provider_call),
                func.count(RequestLog.cost_usd).filter(provider_call),
                func.count().filter(provider_call),
            ).where(*filtered)
        ).one()
        breakdown = session.execute(
            select(RequestLog.served_model, func.count())
            .where(*filtered, successful)
            .group_by(RequestLog.served_model)
            .order_by(RequestLog.served_model)
        ).all()
        rows = session.scalars(
            select(RequestLog).where(*filtered).order_by(RequestLog.created_at.desc(), RequestLog.id).limit(limit)
        ).all()
        return {
            "requests": count,
            "successful": success_count,
            "fallbacks": fallback_count,
            "cache_hits": cache_count,
            "average_latency_ms": round(float(average or 0)),
            "provider_tokens": tokens or 0,
            "estimated_cost_usd": str(cost) if cost is not None else None,
            "unpriced_requests": served - priced,
            "models": [{"model": model, "requests": requests} for model, requests in breakdown],
            "recent": [
                {
                    "id": row.id, "created_at": timestamp(row.created_at),
                    "requested_model": row.requested_model, "served_model": row.served_model,
                    "status": row.status, "latency_ms": row.latency_ms,
                    "prompt_tokens": row.prompt_tokens, "completion_tokens": row.completion_tokens,
                    "total_tokens": row.total_tokens,
                    "cost_usd": str(row.cost_usd) if row.cost_usd is not None else None,
                    "fallback": row.fallback, "cached": row.cached,
                }
                for row in rows
            ],
        }
