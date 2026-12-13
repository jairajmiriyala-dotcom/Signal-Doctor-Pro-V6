from datetime import datetime, timezone
from sqlalchemy import String, Float, DateTime, Boolean, Text, JSON, Integer
from sqlalchemy.orm import Mapped, mapped_column
from app.db.database import Base

def utcnow(): return datetime.now(timezone.utc)
class Signal(Base):
    __tablename__ = "signals"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_uid: Mapped[str] = mapped_column(String(128), default="local-development", index=True)
    symbol: Mapped[str] = mapped_column(String(40), index=True)
    direction: Mapped[str] = mapped_column(String(8))
    entry: Mapped[float] = mapped_column(Float)
    stop_loss: Mapped[float] = mapped_column(Float)
    target1: Mapped[float] = mapped_column(Float)
    target2: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(24), default="RECEIVED")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    raw_text: Mapped[str | None] = mapped_column(Text, nullable=True)
class Prediction(Base):
    __tablename__ = "predictions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    signal_id: Mapped[str] = mapped_column(String(64), index=True)
    t1_probability: Mapped[float | None] = mapped_column(Float, nullable=True)
    t2_probability: Mapped[float | None] = mapped_column(Float, nullable=True)
    sl_probability: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(24), default="MODEL_NOT_TRAINED")
    model_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
class JournalTrade(Base):
    __tablename__ = "journal_trades"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_uid: Mapped[str] = mapped_column(String(128), default="local-development", index=True)
    signal_id: Mapped[str] = mapped_column(String(64), index=True)
    outcome: Mapped[str] = mapped_column(String(32), default="OPEN")
    entry_price: Mapped[float] = mapped_column(Float)
    exit_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    realized_r: Mapped[float | None] = mapped_column(Float, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

# Paper-trading tables are additive; they do not modify the canonical Signal lifecycle.
from sqlalchemy import UniqueConstraint, Index

class PaperWallet(Base):
    __tablename__ = "paper_wallets"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_uid: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    initial_balance: Mapped[float] = mapped_column(Float, default=100000.0)
    cash_balance: Mapped[float] = mapped_column(Float, default=100000.0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

class PaperOrder(Base):
    __tablename__ = "paper_orders"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_uid: Mapped[str] = mapped_column(String(128), index=True)
    client_order_id: Mapped[str | None] = mapped_column(String(96), nullable=True)
    symbol: Mapped[str] = mapped_column(String(40), index=True)
    direction: Mapped[str] = mapped_column(String(8))
    quantity: Mapped[int] = mapped_column(Integer)
    order_type: Mapped[str] = mapped_column(String(16), default="MARKET")
    reference_price: Mapped[float] = mapped_column(Float)
    fill_price: Mapped[float] = mapped_column(Float)
    notional: Mapped[float] = mapped_column(Float)
    fee: Mapped[float] = mapped_column(Float, default=0.0)
    status: Mapped[str] = mapped_column(String(20), default="FILLED")
    price_source: Mapped[str] = mapped_column(String(32), default="MANUAL_REFERENCE")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (UniqueConstraint("owner_uid", "client_order_id", name="uq_paper_order_client_id"),)

class PaperPosition(Base):
    __tablename__ = "paper_positions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_uid: Mapped[str] = mapped_column(String(128), index=True)
    symbol: Mapped[str] = mapped_column(String(40), index=True)
    direction: Mapped[str] = mapped_column(String(8))
    quantity: Mapped[int] = mapped_column(Integer)
    average_entry: Mapped[float] = mapped_column(Float)
    last_price: Mapped[float] = mapped_column(Float)
    used_margin: Mapped[float] = mapped_column(Float)
    realized_pnl: Mapped[float] = mapped_column(Float, default=0.0)
    status: Mapped[str] = mapped_column(String(16), default="OPEN")
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

class PaperLedgerEntry(Base):
    __tablename__ = "paper_ledger"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_uid: Mapped[str] = mapped_column(String(128), index=True)
    wallet_id: Mapped[str] = mapped_column(String(64), index=True)
    order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    position_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    entry_type: Mapped[str] = mapped_column(String(24))
    amount: Mapped[float] = mapped_column(Float)
    balance_after: Mapped[float] = mapped_column(Float)
    description: Mapped[str] = mapped_column(String(240))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

class SignalEvent(Base):
    __tablename__ = "signal_events"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    signal_id: Mapped[str] = mapped_column(String(64), index=True)
    owner_uid: Mapped[str] = mapped_column(String(128), index=True)
    from_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    to_status: Mapped[str] = mapped_column(String(24))
    event_type: Mapped[str] = mapped_column(String(24), default="LIFECYCLE_TRANSITION")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# Immutable feature snapshot captured when a signal is created.
class SignalFeatureSnapshot(Base):
    __tablename__ = "signal_feature_snapshots"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    signal_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    owner_uid: Mapped[str] = mapped_column(String(128), index=True)
    features: Mapped[dict] = mapped_column(JSON)
    feature_hash: Mapped[str] = mapped_column(String(64))
    feature_schema_version: Mapped[str] = mapped_column(String(32), default="1.0")
    source: Mapped[str] = mapped_column(String(32), default="SIGNAL_SUBMISSION")
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# Evidence derived from ordered lifecycle events.
class SignalOutcomeEvidence(Base):
    __tablename__ = "signal_outcome_evidence"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    signal_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    owner_uid: Mapped[str] = mapped_column(String(128), index=True)
    t1_outcome: Mapped[str] = mapped_column(String(24), default="PENDING")
    t2_outcome: Mapped[str] = mapped_column(String(24), default="PENDING")
    resolution_status: Mapped[str] = mapped_column(String(24), default="UNRESOLVED")
    evidence_event_ids: Mapped[list] = mapped_column(JSON, default=list)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
# Immutable-by-application candle evidence for ML validation.
class SignalCandleEvidence(Base):
    __tablename__ = "signal_candle_evidence"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    signal_id: Mapped[str] = mapped_column(String(64), index=True)
    owner_uid: Mapped[str] = mapped_column(String(128), index=True)

    instrument_key: Mapped[str] = mapped_column(String(128))
    provider: Mapped[str] = mapped_column(String(32), default="UPSTOX")
    candle_interval: Mapped[str] = mapped_column(String(16))

    coverage_start: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    coverage_end: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    candle_count: Mapped[int] = mapped_column(Integer, default=0)
    candles: Mapped[list] = mapped_column(JSON)
    candle_hash: Mapped[str] = mapped_column(String(64))

    validation_status: Mapped[str] = mapped_column(String(24))
    validation_issues: Mapped[list] = mapped_column(JSON, default=list)

    t1_outcome: Mapped[str] = mapped_column(String(24), default="UNRESOLVED")
    t2_outcome: Mapped[str] = mapped_column(String(24), default="UNRESOLVED")
    resolution_status: Mapped[str] = mapped_column(String(24), default="PENDING")

    resolver_version: Mapped[str] = mapped_column(String(32))
    resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
