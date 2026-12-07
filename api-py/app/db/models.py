"""
SQLAlchemy 2.0 models mapped onto the tables Prisma created.

Conventions
-----------
- Python attributes are snake_case; the DB column names are Prisma's camelCase
  (`merchant_id` -> "merchantId"). The serializer emits column names, so API JSON
  keys match what Prisma/Express return.
- Prisma generates `@default(uuid())` and `@updatedAt` in the CLIENT, not the DB,
  so we must do the same here or inserts from Python will fail / go stale.
- Timestamps are `TIMESTAMP(3)` WITHOUT time zone holding UTC. We store naive UTC
  truncated to milliseconds (see `utcnow_ms`), matching JS Date precision.
- tests/integration/test_schema_drift.py checks these models against the live,
  Prisma-migrated schema. If Prisma adds a column, that test fails first.
"""
import uuid
from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy import BigInteger, Boolean, Date, Double, ForeignKey, Index, Integer, MetaData, Text, text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, TIMESTAMP
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from app.db.enums import (
    DiscrepancyStatus, DiscrepancyType, Gateway, LedgerAccount, LedgerEntryType,
    AgentAuditOutcome, FraudFlagStatus, PaymentMethod, PaymentStatus, ReconJobStatus, ReconRunStatus, ReconStatus,
    RefundApprovalStatus, RefundStatus, Role, RoutingPolicyStatus, SettlementStatus, TransactionStatus, WebhookStatus, pg_enum,
)


def new_id() -> str:
    return str(uuid.uuid4())


def utcnow_ms() -> datetime:
    """Naive UTC, millisecond precision — what Prisma writes to TIMESTAMP(3)."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    return now.replace(microsecond=(now.microsecond // 1000) * 1000)


TS = TIMESTAMP(precision=3, timezone=False)


# Prisma's naming scheme, so constraint/index names in the models equal the ones in the
# database and `alembic revision --autogenerate` produces an EMPTY diff (Step 7 test).
NAMING_CONVENTION = {
    "pk": "%(table_name)s_pkey",
    "fk": "%(table_name)s_%(column_0_name)s_fkey",
    "ix": "%(table_name)s_%(column_0_N_name)s_idx",
    "uq": "%(table_name)s_%(column_0_N_name)s_key",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


def fk(target: str, ondelete: str = "RESTRICT") -> ForeignKey:
    """Prisma's default referential actions: ON DELETE RESTRICT ON UPDATE CASCADE."""
    return ForeignKey(target, ondelete=ondelete, onupdate="CASCADE")


def pk() -> Mapped[str]:
    return mapped_column("id", Text, primary_key=True, default=new_id)


def created_at() -> Mapped[datetime]:
    return mapped_column("createdAt", TS, nullable=False, default=utcnow_ms)


class Merchant(Base):
    __tablename__ = "merchants"
    __table_args__ = (
        Index("merchants_email_key", "email", unique=True),
        Index("merchants_apiKey_key", "apiKey", unique=True),
    )

    id: Mapped[str] = pk()
    name: Mapped[str] = mapped_column("name", Text)
    email: Mapped[str] = mapped_column("email", Text)
    password: Mapped[str] = mapped_column("password", Text)
    role: Mapped[Role] = mapped_column("role", pg_enum(Role), default=Role.MERCHANT)
    api_key: Mapped[str] = mapped_column("apiKey", Text, default=new_id)
    webhook_url: Mapped[str | None] = mapped_column("webhookUrl", Text)
    is_active: Mapped[bool] = mapped_column("isActive", Boolean, default=True)
    created_at: Mapped[datetime] = created_at()

    payment_intents: Mapped[list["PaymentIntent"]] = relationship(back_populates="merchant")


class PaymentIntent(Base):
    __tablename__ = "payment_intents"
    # Alembic 0002: idempotency keys are unique PER MERCHANT (was global under Prisma: D14).
    __table_args__ = (
        Index("payment_intents_merchantId_idempotencyKey_key", "merchantId", "idempotencyKey", unique=True),
    )

    id: Mapped[str] = pk()
    merchant_id: Mapped[str] = mapped_column("merchantId", Text, fk("merchants.id"))
    amount: Mapped[int] = mapped_column("amount", Integer)
    currency: Mapped[str] = mapped_column("currency", Text, default="INR")
    method: Mapped[PaymentMethod] = mapped_column("method", pg_enum(PaymentMethod))
    status: Mapped[PaymentStatus] = mapped_column(
        "status", pg_enum(PaymentStatus), default=PaymentStatus.CREATED
    )
    idempotency_key: Mapped[str] = mapped_column("idempotencyKey", Text)
    metadata_: Mapped[Any | None] = mapped_column("metadata", JSONB)  # `metadata` is reserved
    created_at: Mapped[datetime] = created_at()
    updated_at: Mapped[datetime] = mapped_column(
        "updatedAt", TS, nullable=False, default=utcnow_ms, onupdate=utcnow_ms
    )

    merchant: Mapped[Merchant] = relationship(back_populates="payment_intents")
    transactions: Mapped[list["Transaction"]] = relationship(back_populates="intent")


class Transaction(Base):
    __tablename__ = "transactions"

    id: Mapped[str] = pk()
    intent_id: Mapped[str] = mapped_column("intentId", Text, fk("payment_intents.id"))
    gateway: Mapped[Gateway] = mapped_column("gateway", pg_enum(Gateway))
    amount: Mapped[int] = mapped_column("amount", Integer)
    status: Mapped[TransactionStatus] = mapped_column(
        "status", pg_enum(TransactionStatus), default=TransactionStatus.PENDING
    )
    gateway_txn_id: Mapped[str | None] = mapped_column("gatewayTxnId", Text)
    latency_ms: Mapped[int | None] = mapped_column("latencyMs", Integer)
    fee_amount: Mapped[int | None] = mapped_column("feeAmount", Integer)
    failure_reason: Mapped[str | None] = mapped_column("failureReason", Text)
    created_at: Mapped[datetime] = created_at()
    refunded_amount: Mapped[int] = mapped_column("refundedAmount", Integer, default=0)

    intent: Mapped[PaymentIntent] = relationship(back_populates="transactions")
    ledger_entries: Mapped[list["LedgerEntry"]] = relationship(back_populates="transaction")
    refunds: Mapped[list["Refund"]] = relationship(back_populates="transaction")


class GatewayStat(Base):
    __tablename__ = "gateway_stats"
    __table_args__ = (Index("gateway_stats_gateway_method_key", "gateway", "method", unique=True),)

    id: Mapped[str] = pk()
    gateway: Mapped[Gateway] = mapped_column("gateway", pg_enum(Gateway))
    method: Mapped[PaymentMethod] = mapped_column("method", pg_enum(PaymentMethod))
    success_count: Mapped[int] = mapped_column("successCount", Integer, default=0)
    failure_count: Mapped[int] = mapped_column("failureCount", Integer, default=0)
    avg_latency_ms: Mapped[int] = mapped_column("avgLatencyMs", Integer, default=0)
    last_updated: Mapped[datetime] = mapped_column("lastUpdated", TS, nullable=False, default=utcnow_ms)


class LedgerEntry(Base):
    __tablename__ = "ledger_entries"

    id: Mapped[str] = pk()
    txn_id: Mapped[str] = mapped_column("txnId", Text, fk("transactions.id"))
    entry_type: Mapped[LedgerEntryType] = mapped_column("entryType", pg_enum(LedgerEntryType))
    account: Mapped[LedgerAccount] = mapped_column("account", pg_enum(LedgerAccount))
    amount: Mapped[int] = mapped_column("amount", Integer)
    created_at: Mapped[datetime] = created_at()
    refund_id: Mapped[str | None] = mapped_column(
        "refundId", Text, fk("refunds.id", ondelete="SET NULL")
    )

    transaction: Mapped[Transaction] = relationship(back_populates="ledger_entries")
    refund: Mapped["Refund | None"] = relationship(back_populates="ledger_entries")


class Settlement(Base):
    __tablename__ = "settlements"

    id: Mapped[str] = pk()
    merchant_id: Mapped[str] = mapped_column("merchantId", Text, fk("merchants.id"))
    amount: Mapped[int] = mapped_column("amount", Integer)
    status: Mapped[SettlementStatus] = mapped_column(
        "status", pg_enum(SettlementStatus), default=SettlementStatus.PENDING
    )
    gateway: Mapped[Gateway] = mapped_column("gateway", pg_enum(Gateway))
    settlement_date: Mapped[datetime] = mapped_column("settlementDate", TS)
    created_at: Mapped[datetime] = created_at()


class ReconciliationReport(Base):
    __tablename__ = "reconciliation_reports"

    id: Mapped[str] = pk()
    merchant_id: Mapped[str] = mapped_column("merchantId", Text, fk("merchants.id"))
    run_date: Mapped[datetime] = mapped_column("runDate", TS)
    total_txns: Mapped[int] = mapped_column("totalTxns", Integer)
    matched: Mapped[int] = mapped_column("matched", Integer)
    mismatched: Mapped[int] = mapped_column("mismatched", Integer)
    missing: Mapped[int] = mapped_column("missing", Integer)
    discrepancies: Mapped[Any | None] = mapped_column("discrepancies", JSONB)
    status: Mapped[ReconStatus] = mapped_column("status", pg_enum(ReconStatus), default=ReconStatus.CLEAN)
    created_at: Mapped[datetime] = created_at()


class WebhookLog(Base):
    __tablename__ = "webhook_logs"

    id: Mapped[str] = pk()
    merchant_id: Mapped[str] = mapped_column("merchantId", Text, fk("merchants.id"))
    event: Mapped[str] = mapped_column("event", Text)
    payload: Mapped[Any] = mapped_column("payload", JSONB)
    attempts: Mapped[int] = mapped_column("attempts", Integer, default=0)
    last_attempted_at: Mapped[datetime | None] = mapped_column("lastAttemptedAt", TS)
    delivered_at: Mapped[datetime | None] = mapped_column("deliveredAt", TS)
    status: Mapped[WebhookStatus] = mapped_column(
        "status", pg_enum(WebhookStatus), default=WebhookStatus.PENDING
    )
    created_at: Mapped[datetime] = created_at()

    merchant: Mapped["Merchant"] = relationship()


class ReconciliationRun(Base):
    __tablename__ = "reconciliation_runs"
    __table_args__ = (Index("reconciliation_runs_runDate_key", "runDate", unique=True),)

    id: Mapped[str] = pk()
    run_date: Mapped[date] = mapped_column("runDate", Date)
    status: Mapped[ReconRunStatus] = mapped_column(
        "status", pg_enum(ReconRunStatus), default=ReconRunStatus.PENDING
    )
    started_at: Mapped[datetime] = mapped_column("startedAt", TS, nullable=False, default=utcnow_ms)
    completed_at: Mapped[datetime | None] = mapped_column("completedAt", TS)

    gateway_jobs: Mapped[list["ReconciliationGatewayJob"]] = relationship(back_populates="run")


class ReconciliationGatewayJob(Base):
    __tablename__ = "reconciliation_gateway_jobs"
    __table_args__ = (
        Index("reconciliation_gateway_jobs_runId_gateway_key", "runId", "gateway", unique=True),
    )

    id: Mapped[str] = pk()
    run_id: Mapped[str] = mapped_column("runId", Text, fk("reconciliation_runs.id"))
    gateway: Mapped[Gateway] = mapped_column("gateway", pg_enum(Gateway))
    status: Mapped[ReconJobStatus] = mapped_column(
        "status", pg_enum(ReconJobStatus), default=ReconJobStatus.QUEUED
    )
    attempts: Mapped[int] = mapped_column("attempts", Integer, default=0)
    total_in_db: Mapped[int] = mapped_column("totalInDb", Integer, default=0)
    total_in_file: Mapped[int] = mapped_column("totalInFile", Integer, default=0)
    matched_count: Mapped[int] = mapped_column("matchedCount", Integer, default=0)
    discrepancy_count: Mapped[int] = mapped_column("discrepancyCount", Integer, default=0)
    expected_amount: Mapped[int] = mapped_column("expectedAmount", BigInteger, default=0)
    reported_amount: Mapped[int] = mapped_column("reportedAmount", BigInteger, default=0)
    error_message: Mapped[str | None] = mapped_column("errorMessage", Text)
    started_at: Mapped[datetime | None] = mapped_column("startedAt", TS)
    completed_at: Mapped[datetime | None] = mapped_column("completedAt", TS)

    run: Mapped[ReconciliationRun] = relationship(back_populates="gateway_jobs")
    discrepancies: Mapped[list["ReconciliationDiscrepancy"]] = relationship(back_populates="gateway_job")


class ReconciliationDiscrepancy(Base):
    __tablename__ = "reconciliation_discrepancies"

    id: Mapped[str] = pk()
    gateway_job_id: Mapped[str] = mapped_column(
        "gatewayJobId", Text, fk("reconciliation_gateway_jobs.id")
    )
    type: Mapped[DiscrepancyType] = mapped_column("type", pg_enum(DiscrepancyType), index=True)
    status: Mapped[DiscrepancyStatus] = mapped_column(
        "status", pg_enum(DiscrepancyStatus), default=DiscrepancyStatus.OPEN, index=True
    )
    payment_id: Mapped[str | None] = mapped_column("paymentId", Text)
    gateway_txn_ref: Mapped[str | None] = mapped_column("gatewayTxnRef", Text)
    our_amount: Mapped[int | None] = mapped_column("ourAmount", BigInteger)
    gateway_amount: Mapped[int | None] = mapped_column("gatewayAmount", BigInteger)
    our_status: Mapped[str | None] = mapped_column("ourStatus", Text)
    gateway_status: Mapped[str | None] = mapped_column("gatewayStatus", Text)
    resolution_note: Mapped[str | None] = mapped_column("resolutionNote", Text)
    resolved_at: Mapped[datetime | None] = mapped_column("resolvedAt", TS)
    created_at: Mapped[datetime] = created_at()

    gateway_job: Mapped[ReconciliationGatewayJob] = relationship(back_populates="discrepancies")


class Refund(Base):
    __tablename__ = "refunds"
    # Alembic 0002: per-merchant idempotency keys (was global: D20).
    __table_args__ = (
        Index("refunds_merchantId_idempotencyKey_key", "merchantId", "idempotencyKey", unique=True),
        Index("refunds_merchantId_createdAt_idx", "merchantId", "createdAt"),
    )

    id: Mapped[str] = pk()
    transaction_id: Mapped[str] = mapped_column(
        "transactionId", Text, fk("transactions.id"), index=True
    )
    merchant_id: Mapped[str] = mapped_column("merchantId", Text)  # denormalised, no FK (as in Prisma)
    amount: Mapped[int] = mapped_column("amount", Integer)
    status: Mapped[RefundStatus] = mapped_column("status", pg_enum(RefundStatus), default=RefundStatus.PENDING)
    reason: Mapped[str | None] = mapped_column("reason", Text)
    gateway_refund_ref: Mapped[str | None] = mapped_column("gatewayRefundRef", Text)
    failure_reason: Mapped[str | None] = mapped_column("failureReason", Text)
    attempts: Mapped[int] = mapped_column("attempts", Integer, default=0)
    idempotency_key: Mapped[str] = mapped_column("idempotencyKey", Text)
    created_at: Mapped[datetime] = created_at()
    processed_at: Mapped[datetime | None] = mapped_column("processedAt", TS)

    transaction: Mapped[Transaction] = relationship(back_populates="refunds")
    ledger_entries: Mapped[list[LedgerEntry]] = relationship(back_populates="refund")


# ============================================================== agents / MCP (Alembic 0003)
class AgentKey(Base):
    """
    A scoped credential for one AI agent acting for one merchant. Only a SHA-256 of the
    secret is stored; the plaintext is shown once at creation. `keyPrefix` is the public
    half of the key (`npk_<prefix>_<secret>`), used to find the row without a table scan.
    Keys are revoked, never deleted, so the audit log can always name the key it refers to.
    """
    __tablename__ = "agent_keys"
    __table_args__ = (
        Index("agent_keys_keyPrefix_key", "keyPrefix", unique=True),
        Index("agent_keys_merchantId_idx", "merchantId"),
    )

    id: Mapped[str] = pk()
    merchant_id: Mapped[str] = mapped_column("merchantId", Text, fk("merchants.id"))
    name: Mapped[str] = mapped_column("name", Text)
    key_prefix: Mapped[str] = mapped_column("keyPrefix", Text)
    key_hash: Mapped[str] = mapped_column("keyHash", Text)
    scopes: Mapped[list[str]] = mapped_column("scopes", ARRAY(Text))
    created_at: Mapped[datetime] = created_at()
    last_used_at: Mapped[datetime | None] = mapped_column("lastUsedAt", TS)
    revoked_at: Mapped[datetime | None] = mapped_column("revokedAt", TS)


class RefundApproval(Base):
    """
    A refund an agent REQUESTED. Nothing reaches the gateway until a human approves it;
    approval creates the real Refund (same over-refund check, same Celery task) in the
    same database transaction that flips this row to APPROVED.
    """
    __tablename__ = "refund_approvals"
    __table_args__ = (
        Index("refund_approvals_merchantId_idempotencyKey_key", "merchantId", "idempotencyKey", unique=True),
        Index("refund_approvals_refundId_key", "refundId", unique=True),
        Index("refund_approvals_merchantId_status_idx", "merchantId", "status"),
    )

    id: Mapped[str] = pk()
    merchant_id: Mapped[str] = mapped_column("merchantId", Text, fk("merchants.id"))
    agent_key_id: Mapped[str] = mapped_column("agentKeyId", Text, fk("agent_keys.id"))
    transaction_id: Mapped[str] = mapped_column("transactionId", Text, fk("transactions.id"))
    amount: Mapped[int] = mapped_column("amount", Integer)
    reason: Mapped[str | None] = mapped_column("reason", Text)
    idempotency_key: Mapped[str] = mapped_column("idempotencyKey", Text)
    status: Mapped[RefundApprovalStatus] = mapped_column(
        "status", pg_enum(RefundApprovalStatus), default=RefundApprovalStatus.PENDING
    )
    refund_id: Mapped[str | None] = mapped_column("refundId", Text, fk("refunds.id"))
    decided_by: Mapped[str | None] = mapped_column("decidedBy", Text)
    decision_note: Mapped[str | None] = mapped_column("decisionNote", Text)
    decided_at: Mapped[datetime | None] = mapped_column("decidedAt", TS)
    created_at: Mapped[datetime] = created_at()


class AgentAuditLog(Base):
    """
    One row per agent API call: allowed, denied or failed. Append-only (a trigger in
    0003 rejects UPDATE and DELETE). No foreign keys on purpose: a denied call with an
    unknown key has no merchant or key to point at, and the log must outlive anything
    it mentions.
    """
    __tablename__ = "agent_audit_log"
    __table_args__ = (
        Index("agent_audit_log_merchantId_createdAt_idx", "merchantId", "createdAt"),
        Index("agent_audit_log_agentKeyId_idx", "agentKeyId"),
    )

    id: Mapped[str] = pk()
    merchant_id: Mapped[str | None] = mapped_column("merchantId", Text)
    agent_key_id: Mapped[str | None] = mapped_column("agentKeyId", Text)
    key_prefix: Mapped[str | None] = mapped_column("keyPrefix", Text)
    tool: Mapped[str] = mapped_column("tool", Text)
    scope: Mapped[str | None] = mapped_column("scope", Text)
    args: Mapped[Any | None] = mapped_column("args", JSONB)
    outcome: Mapped[AgentAuditOutcome] = mapped_column("outcome", pg_enum(AgentAuditOutcome))
    http_status: Mapped[int] = mapped_column("httpStatus", Integer)
    error: Mapped[str | None] = mapped_column("error", Text)
    idempotency_key: Mapped[str | None] = mapped_column("idempotencyKey", Text)
    duration_ms: Mapped[int] = mapped_column("durationMs", Integer)
    request_id: Mapped[str | None] = mapped_column("requestId", Text)
    created_at: Mapped[datetime] = created_at()


# ============================================================== routing policy (Alembic 0004)
class RoutingPolicy(Base):
    """
    One version of the gateway weights route_payment uses. Weights used to be constants in
    services/routing.py; as data they can be proposed (by an admin or an AI agent), reviewed,
    approved, and restored, and every change has an author, a reason and a timestamp.

    `weights` is {method: [{"gateway": ..., "weight": ...}, ...]}: a LIST per method, not an
    object, because JSONB sorts object keys and the order decides who wins a roll that lands
    exactly on a boundary (the Express port depends on it).

    `version` is assigned when a row becomes ACTIVE (1, 2, 3, ...), so versions are the
    history of what actually routed traffic. Proposals carry `basedOnVersion`: approving a
    proposal written against an older version is refused, so a stale suggestion can never
    silently overwrite a newer decision. A partial unique index allows one ACTIVE row.
    """
    __tablename__ = "routing_policies"
    __table_args__ = (
        Index("routing_policies_version_key", "version", unique=True),
        Index("routing_policies_one_active_key", "status", unique=True,
              postgresql_where=text("status = 'ACTIVE'::\"RoutingPolicyStatus\"")),
        Index("routing_policies_proposedBy_idempotencyKey_key", "proposedBy", "idempotencyKey", unique=True),
        Index("routing_policies_status_createdAt_idx", "status", "createdAt"),
    )

    id: Mapped[str] = pk()
    version: Mapped[int | None] = mapped_column("version", Integer)
    status: Mapped[RoutingPolicyStatus] = mapped_column(
        "status", pg_enum(RoutingPolicyStatus), default=RoutingPolicyStatus.PROPOSED
    )
    weights: Mapped[Any] = mapped_column("weights", JSONB)
    rationale: Mapped[str] = mapped_column("rationale", Text)
    based_on_version: Mapped[int | None] = mapped_column("basedOnVersion", Integer)
    proposed_by: Mapped[str | None] = mapped_column("proposedBy", Text, fk("merchants.id"))
    agent_key_id: Mapped[str | None] = mapped_column("agentKeyId", Text, fk("agent_keys.id"))
    idempotency_key: Mapped[str | None] = mapped_column("idempotencyKey", Text)
    restored_from: Mapped[str | None] = mapped_column("restoredFrom", Text)
    decided_by: Mapped[str | None] = mapped_column("decidedBy", Text)
    decision_note: Mapped[str | None] = mapped_column("decisionNote", Text)
    decided_at: Mapped[datetime | None] = mapped_column("decidedAt", TS)
    activated_at: Mapped[datetime | None] = mapped_column("activatedAt", TS)
    created_at: Mapped[datetime] = created_at()


class OutboxEvent(Base):
    """
    Transactional outbox (Alembic 0005). A row is written in the SAME database transaction
    as the state change it describes (see services/outbox.py), so an event exists if and
    only if the change committed: no dual write to Postgres and Kafka that can half-fail.
    The relay (worker/outbox_tasks.py) publishes unpublished rows and stamps publishedAt.

    `id` is the event id consumers dedupe on: delivery is at-least-once.
    `key` is the Kafka message key (the merchant id), so one merchant's events stay in order.
    """
    __tablename__ = "outbox_events"
    __table_args__ = (
        Index("outbox_events_unpublished_idx", "createdAt",
              postgresql_where=text('"publishedAt" IS NULL')),
        Index("outbox_events_publishedAt_idx", "publishedAt"),
    )

    id: Mapped[str] = pk()
    topic: Mapped[str] = mapped_column("topic", Text)
    key: Mapped[str] = mapped_column("key", Text)
    event_type: Mapped[str] = mapped_column("type", Text)
    payload: Mapped[Any] = mapped_column("payload", JSONB)
    attempts: Mapped[int] = mapped_column("attempts", Integer, default=0)
    last_error: Mapped[str | None] = mapped_column("lastError", Text)
    published_at: Mapped[datetime | None] = mapped_column("publishedAt", TS)
    created_at: Mapped[datetime] = created_at()


class FraudFlag(Base):
    """
    An anomaly flag from an out-of-band detector (FraudRadar's Isolation Forest). Flags are
    advisory and arrive AFTER the charge: nothing in the charge path reads this table. A
    human reviews each one (CONFIRMED / DISMISSED); what to do next (refund, block the
    customer) stays a separate, deliberate action.

    One flag per (transaction, source): a detector that re-scores the same transaction, or
    retries a POST, gets its first flag back instead of a duplicate in the queue.
    """
    __tablename__ = "fraud_flags"
    __table_args__ = (
        Index("fraud_flags_transactionId_source_key", "transactionId", "source", unique=True),
        Index("fraud_flags_status_createdAt_idx", "status", "createdAt"),
        Index("fraud_flags_merchantId_createdAt_idx", "merchantId", "createdAt"),
    )

    id: Mapped[str] = pk()
    transaction_id: Mapped[str] = mapped_column("transactionId", Text, fk("transactions.id"))
    merchant_id: Mapped[str] = mapped_column("merchantId", Text, fk("merchants.id"))
    event_id: Mapped[str | None] = mapped_column("eventId", Text)
    source: Mapped[str] = mapped_column("source", Text)
    score: Mapped[float] = mapped_column("score", Double)
    reasons: Mapped[Any] = mapped_column("reasons", JSONB)
    status: Mapped[FraudFlagStatus] = mapped_column(
        "status", pg_enum(FraudFlagStatus), default=FraudFlagStatus.OPEN
    )
    agent_key_id: Mapped[str | None] = mapped_column("agentKeyId", Text, fk("agent_keys.id"))
    reviewed_by: Mapped[str | None] = mapped_column("reviewedBy", Text, fk("merchants.id"))
    review_note: Mapped[str | None] = mapped_column("reviewNote", Text)
    reviewed_at: Mapped[datetime | None] = mapped_column("reviewedAt", TS)
    created_at: Mapped[datetime] = created_at()
