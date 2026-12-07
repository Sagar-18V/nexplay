"""Agent access for the MCP server: scoped keys, refund approvals, append-only audit log.

Revision ID: 0003_agent_access
Revises: 0002_per_merchant_idempotency
Create Date: 2026-12-01

Three new tables, nothing existing is touched, so this is safe on a live database:
  * agent_keys        one scoped credential per AI agent (SHA-256 of the secret only)
  * refund_approvals  refunds an agent asked for, waiting on a human
  * agent_audit_log   every agent call, allowed or not; a trigger makes it append-only

The trigger is the point of the audit log: an "audit log" the application can rewrite
is just another table. UPDATE and DELETE raise; TRUNCATE (test resets, deliberate
operator action) is still possible and is a separate, privileged statement.
"""
from alembic import op

revision = "0003_agent_access"
down_revision = "0002_per_merchant_idempotency"
branch_labels = None
depends_on = None

UPGRADE = r"""
CREATE TYPE "RefundApprovalStatus" AS ENUM ('PENDING', 'APPROVED', 'REJECTED');
CREATE TYPE "AgentAuditOutcome" AS ENUM ('SUCCESS', 'DENIED', 'ERROR');

CREATE TABLE "agent_keys" (
    "id" TEXT NOT NULL,
    "merchantId" TEXT NOT NULL,
    "name" TEXT NOT NULL,
    "keyPrefix" TEXT NOT NULL,
    "keyHash" TEXT NOT NULL,
    "scopes" TEXT[] NOT NULL,
    "createdAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "lastUsedAt" TIMESTAMP(3),
    "revokedAt" TIMESTAMP(3),
    CONSTRAINT "agent_keys_pkey" PRIMARY KEY ("id")
);
CREATE UNIQUE INDEX "agent_keys_keyPrefix_key" ON "agent_keys"("keyPrefix");
CREATE INDEX "agent_keys_merchantId_idx" ON "agent_keys"("merchantId");
ALTER TABLE "agent_keys" ADD CONSTRAINT "agent_keys_merchantId_fkey" FOREIGN KEY ("merchantId")
    REFERENCES "merchants"("id") ON DELETE RESTRICT ON UPDATE CASCADE;

CREATE TABLE "refund_approvals" (
    "id" TEXT NOT NULL,
    "merchantId" TEXT NOT NULL,
    "agentKeyId" TEXT NOT NULL,
    "transactionId" TEXT NOT NULL,
    "amount" INTEGER NOT NULL,
    "reason" TEXT,
    "idempotencyKey" TEXT NOT NULL,
    "status" "RefundApprovalStatus" NOT NULL DEFAULT 'PENDING',
    "refundId" TEXT,
    "decidedBy" TEXT,
    "decisionNote" TEXT,
    "decidedAt" TIMESTAMP(3),
    "createdAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT "refund_approvals_pkey" PRIMARY KEY ("id")
);
CREATE UNIQUE INDEX "refund_approvals_merchantId_idempotencyKey_key"
    ON "refund_approvals"("merchantId", "idempotencyKey");
CREATE UNIQUE INDEX "refund_approvals_refundId_key" ON "refund_approvals"("refundId");
CREATE INDEX "refund_approvals_merchantId_status_idx" ON "refund_approvals"("merchantId", "status");
ALTER TABLE "refund_approvals" ADD CONSTRAINT "refund_approvals_merchantId_fkey" FOREIGN KEY ("merchantId")
    REFERENCES "merchants"("id") ON DELETE RESTRICT ON UPDATE CASCADE;
ALTER TABLE "refund_approvals" ADD CONSTRAINT "refund_approvals_agentKeyId_fkey" FOREIGN KEY ("agentKeyId")
    REFERENCES "agent_keys"("id") ON DELETE RESTRICT ON UPDATE CASCADE;
ALTER TABLE "refund_approvals" ADD CONSTRAINT "refund_approvals_transactionId_fkey" FOREIGN KEY ("transactionId")
    REFERENCES "transactions"("id") ON DELETE RESTRICT ON UPDATE CASCADE;
ALTER TABLE "refund_approvals" ADD CONSTRAINT "refund_approvals_refundId_fkey" FOREIGN KEY ("refundId")
    REFERENCES "refunds"("id") ON DELETE RESTRICT ON UPDATE CASCADE;

CREATE TABLE "agent_audit_log" (
    "id" TEXT NOT NULL,
    "merchantId" TEXT,
    "agentKeyId" TEXT,
    "keyPrefix" TEXT,
    "tool" TEXT NOT NULL,
    "scope" TEXT,
    "args" JSONB,
    "outcome" "AgentAuditOutcome" NOT NULL,
    "httpStatus" INTEGER NOT NULL,
    "error" TEXT,
    "idempotencyKey" TEXT,
    "durationMs" INTEGER NOT NULL,
    "requestId" TEXT,
    "createdAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT "agent_audit_log_pkey" PRIMARY KEY ("id")
);
CREATE INDEX "agent_audit_log_merchantId_createdAt_idx" ON "agent_audit_log"("merchantId", "createdAt");
CREATE INDEX "agent_audit_log_agentKeyId_idx" ON "agent_audit_log"("agentKeyId");

CREATE FUNCTION agent_audit_log_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'agent_audit_log is append-only (% rejected)', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END;
$$;
CREATE TRIGGER agent_audit_log_no_update_delete
    BEFORE UPDATE OR DELETE ON "agent_audit_log"
    FOR EACH ROW EXECUTE FUNCTION agent_audit_log_append_only();
"""

DOWNGRADE = r"""
DROP TABLE "agent_audit_log";
DROP FUNCTION agent_audit_log_append_only();
DROP TABLE "refund_approvals";
DROP TABLE "agent_keys";
DROP TYPE "AgentAuditOutcome";
DROP TYPE "RefundApprovalStatus";
"""


def upgrade() -> None:
    op.execute(UPGRADE)


def downgrade() -> None:
    op.execute(DOWNGRADE)
