"""Transaction event stream: a transactional outbox, and fraud flags posted back to us.

Revision ID: 0005_outbox_and_fraud_flags
Revises: 0004_routing_policies
Create Date: 2026-12-07

Two new tables and one enum; nothing existing changes.

  outbox_events   events written in the same transaction as the change they describe, then
                  relayed to Kafka by a Celery beat task. The partial index keeps the
                  relay's "what is left to publish" scan small however large the table gets.
  fraud_flags     anomaly flags from FraudRadar (a separate service). Advisory only: read
                  by humans in a review queue, never by the charge path.
"""
from alembic import op

revision = "0005_outbox_and_fraud_flags"
down_revision = "0004_routing_policies"
branch_labels = None
depends_on = None

UPGRADE = r"""
CREATE TABLE "outbox_events" (
    "id" TEXT NOT NULL,
    "topic" TEXT NOT NULL,
    "key" TEXT NOT NULL,
    "type" TEXT NOT NULL,
    "payload" JSONB NOT NULL,
    "attempts" INTEGER NOT NULL DEFAULT 0,
    "lastError" TEXT,
    "publishedAt" TIMESTAMP(3),
    "createdAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT "outbox_events_pkey" PRIMARY KEY ("id")
);
CREATE INDEX "outbox_events_unpublished_idx" ON "outbox_events"("createdAt") WHERE "publishedAt" IS NULL;
CREATE INDEX "outbox_events_publishedAt_idx" ON "outbox_events"("publishedAt");

CREATE TYPE "FraudFlagStatus" AS ENUM ('OPEN', 'CONFIRMED', 'DISMISSED');

CREATE TABLE "fraud_flags" (
    "id" TEXT NOT NULL,
    "transactionId" TEXT NOT NULL,
    "merchantId" TEXT NOT NULL,
    "eventId" TEXT,
    "source" TEXT NOT NULL,
    "score" DOUBLE PRECISION NOT NULL,
    "reasons" JSONB NOT NULL,
    "status" "FraudFlagStatus" NOT NULL DEFAULT 'OPEN',
    "agentKeyId" TEXT,
    "reviewedBy" TEXT,
    "reviewNote" TEXT,
    "reviewedAt" TIMESTAMP(3),
    "createdAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT "fraud_flags_pkey" PRIMARY KEY ("id")
);
CREATE UNIQUE INDEX "fraud_flags_transactionId_source_key" ON "fraud_flags"("transactionId", "source");
CREATE INDEX "fraud_flags_status_createdAt_idx" ON "fraud_flags"("status", "createdAt");
CREATE INDEX "fraud_flags_merchantId_createdAt_idx" ON "fraud_flags"("merchantId", "createdAt");
ALTER TABLE "fraud_flags" ADD CONSTRAINT "fraud_flags_transactionId_fkey" FOREIGN KEY ("transactionId")
    REFERENCES "transactions"("id") ON DELETE RESTRICT ON UPDATE CASCADE;
ALTER TABLE "fraud_flags" ADD CONSTRAINT "fraud_flags_merchantId_fkey" FOREIGN KEY ("merchantId")
    REFERENCES "merchants"("id") ON DELETE RESTRICT ON UPDATE CASCADE;
ALTER TABLE "fraud_flags" ADD CONSTRAINT "fraud_flags_agentKeyId_fkey" FOREIGN KEY ("agentKeyId")
    REFERENCES "agent_keys"("id") ON DELETE RESTRICT ON UPDATE CASCADE;
ALTER TABLE "fraud_flags" ADD CONSTRAINT "fraud_flags_reviewedBy_fkey" FOREIGN KEY ("reviewedBy")
    REFERENCES "merchants"("id") ON DELETE RESTRICT ON UPDATE CASCADE;
"""

DOWNGRADE = r"""
DROP TABLE "fraud_flags";
DROP TYPE "FraudFlagStatus";
DROP TABLE "outbox_events";
"""


def upgrade() -> None:
    op.execute(UPGRADE)


def downgrade() -> None:
    op.execute(DOWNGRADE)
