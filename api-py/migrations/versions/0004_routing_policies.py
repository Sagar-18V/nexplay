"""Routing policy: gateway weights become versioned data instead of code constants.

Revision ID: 0004_routing_policies
Revises: 0003_agent_access
Create Date: 2026-12-07

One new table and one new enum; nothing existing changes. The upgrade seeds version 1 with
exactly the weights that were hard-coded in services/routing.py, so routing behaves the
same the moment this lands. Proposals (from an admin or an AI agent) wait as PROPOSED until
a human approves them; approval makes them ACTIVE with the next version number.

  * routing_policies_one_active_key   partial unique index: at most one ACTIVE row, enforced
                                      by Postgres, not by application code
  * routing_policies_version_key      versions are unique (NULL for proposals)
"""
import json

from alembic import op

revision = "0004_routing_policies"
down_revision = "0003_agent_access"
branch_labels = None
depends_on = None

# A copy, not an import: a migration must keep meaning what it meant when it was written.
V1_WEIGHTS = {
    "CARD": [["RAZORX", 40], ["STRIPEIN", 35], ["PAYFLOW", 15], ["SWIFTPAY", 10]],
    "UPI": [["RAZORX", 60], ["PAYFLOW", 30], ["STRIPEIN", 5], ["SWIFTPAY", 5]],
    "NET_BANKING": [["RAZORX", 45], ["PAYFLOW", 35], ["STRIPEIN", 10], ["SWIFTPAY", 10]],
    "WALLET": [["SWIFTPAY", 40], ["RAZORX", 30], ["PAYFLOW", 20], ["STRIPEIN", 10]],
}

UPGRADE = r"""
CREATE TYPE "RoutingPolicyStatus" AS ENUM ('PROPOSED', 'ACTIVE', 'SUPERSEDED', 'REJECTED');

CREATE TABLE "routing_policies" (
    "id" TEXT NOT NULL,
    "version" INTEGER,
    "status" "RoutingPolicyStatus" NOT NULL DEFAULT 'PROPOSED',
    "weights" JSONB NOT NULL,
    "rationale" TEXT NOT NULL,
    "basedOnVersion" INTEGER,
    "proposedBy" TEXT,
    "agentKeyId" TEXT,
    "idempotencyKey" TEXT,
    "restoredFrom" TEXT,
    "decidedBy" TEXT,
    "decisionNote" TEXT,
    "decidedAt" TIMESTAMP(3),
    "activatedAt" TIMESTAMP(3),
    "createdAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT "routing_policies_pkey" PRIMARY KEY ("id")
);
CREATE UNIQUE INDEX "routing_policies_version_key" ON "routing_policies"("version");
CREATE UNIQUE INDEX "routing_policies_one_active_key" ON "routing_policies"("status")
    WHERE status = 'ACTIVE'::"RoutingPolicyStatus";
CREATE UNIQUE INDEX "routing_policies_proposedBy_idempotencyKey_key"
    ON "routing_policies"("proposedBy", "idempotencyKey");
CREATE INDEX "routing_policies_status_createdAt_idx" ON "routing_policies"("status", "createdAt");
ALTER TABLE "routing_policies" ADD CONSTRAINT "routing_policies_proposedBy_fkey" FOREIGN KEY ("proposedBy")
    REFERENCES "merchants"("id") ON DELETE RESTRICT ON UPDATE CASCADE;
ALTER TABLE "routing_policies" ADD CONSTRAINT "routing_policies_agentKeyId_fkey" FOREIGN KEY ("agentKeyId")
    REFERENCES "agent_keys"("id") ON DELETE RESTRICT ON UPDATE CASCADE;
"""

DOWNGRADE = r"""
DROP TABLE "routing_policies";
DROP TYPE "RoutingPolicyStatus";
"""


def v1_weights_json() -> str:
    return json.dumps({m: [{"gateway": g, "weight": w} for g, w in rows] for m, rows in V1_WEIGHTS.items()})


def upgrade() -> None:
    op.execute(UPGRADE)
    op.execute(
        "INSERT INTO routing_policies (id, version, status, weights, rationale, \"activatedAt\") VALUES "
        f"('routing-policy-v1', 1, 'ACTIVE', '{v1_weights_json()}'::jsonb, "
        "'Initial weights, carried over from the constants in services/routing.py.', CURRENT_TIMESTAMP)"
    )


def downgrade() -> None:
    op.execute(DOWNGRADE)
