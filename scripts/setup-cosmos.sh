#!/usr/bin/env bash
# Creates the Cosmos DB pieces for the multi-agent orchestrator and wires the
# Function's managed identity to it. Run in Azure Cloud Shell (Bash) after
# setting FUNC_APP below. Safe to re-run: each step skips what already exists.
set -euo pipefail

RG="rg-orderagent-dev-eus2"
LOCATION="eastus"
ACCOUNT="cosmos-orderagent-dev-ar"
DB="orderops"
FUNC_APP="${FUNC_APP:?Set FUNC_APP to your Function App name}"

echo "== 1. Cosmos DB account (free tier: first 1000 RU/s and 25 GB free, one per subscription) =="
if ! az cosmosdb show -n "$ACCOUNT" -g "$RG" -o none 2>/dev/null; then
  az cosmosdb create -n "$ACCOUNT" -g "$RG" \
    --locations regionName="$LOCATION" failoverPriority=0 isZoneRedundant=False \
    --enable-free-tier true \
    --default-consistency-level Session \
    -o none
fi
# Keys off: only Entra ID identities with a data role can read or write.
az resource update --ids "$(az cosmosdb show -n "$ACCOUNT" -g "$RG" --query id -o tsv)" \
  --set properties.disableLocalAuth=true --latest-include-preview -o none

echo "== 2. Database with shared throughput (400 RU/s, inside the free 1000 RU/s) =="
az cosmosdb sql database show -a "$ACCOUNT" -g "$RG" -n "$DB" -o none 2>/dev/null || \
  az cosmosdb sql database create -a "$ACCOUNT" -g "$RG" -n "$DB" --throughput 400 -o none

echo "== 3. Containers =="
az cosmosdb sql container show -a "$ACCOUNT" -g "$RG" -d "$DB" -n orders -o none 2>/dev/null || \
  az cosmosdb sql container create -a "$ACCOUNT" -g "$RG" -d "$DB" -n orders -p /id -o none
az cosmosdb sql container show -a "$ACCOUNT" -g "$RG" -d "$DB" -n actions -o none 2>/dev/null || \
  az cosmosdb sql container create -a "$ACCOUNT" -g "$RG" -d "$DB" -n actions -p /orderId -o none
# Conversation memory: items expire 24 hours after their last write (TTL), so nothing piles up.
az cosmosdb sql container show -a "$ACCOUNT" -g "$RG" -d "$DB" -n sessions -o none 2>/dev/null || \
  az cosmosdb sql container create -a "$ACCOUNT" -g "$RG" -d "$DB" -n sessions -p /id --ttl 86400 -o none

# Audit trail and screening results, one partition per order.
az cosmosdb sql container show -a "$ACCOUNT" -g "$RG" -d "$DB" -n decisions -o none 2>/dev/null || \
  az cosmosdb sql container create -a "$ACCOUNT" -g "$RG" -d "$DB" -n decisions -p /orderId -o none
# Change feed trigger bookkeeping (the Function identity has data access only, so it can't create this itself).
az cosmosdb sql container show -a "$ACCOUNT" -g "$RG" -d "$DB" -n leases -o none 2>/dev/null || \
  az cosmosdb sql container create -a "$ACCOUNT" -g "$RG" -d "$DB" -n leases -p /id -o none
# Per-item TTL on orders: simulated orders carry ttl=86400 and clean themselves up; seeded orders never expire.
az cosmosdb sql container update -a "$ACCOUNT" -g "$RG" -d "$DB" -n orders --ttl -1 -o none

echo "== 4. Data-plane role for the Function identity (Built-in Data Contributor) =="
# Cosmos DB data roles are not regular Azure RBAC roles, so the portal cannot assign them.
FUNC_PRINCIPAL=$(az functionapp identity show -n "$FUNC_APP" -g "$RG" --query principalId -o tsv)
ACCOUNT_ID=$(az cosmosdb show -n "$ACCOUNT" -g "$RG" --query id -o tsv)
ROLE_ID="$ACCOUNT_ID/sqlRoleDefinitions/00000000-0000-0000-0000-000000000002"
az cosmosdb sql role assignment create -a "$ACCOUNT" -g "$RG" \
  --role-definition-id "$ROLE_ID" --principal-id "$FUNC_PRINCIPAL" --scope "$ACCOUNT_ID/dbs/$DB" -o none || true

echo "== 5. Same role for you, so the seed script can write the sample orders =="
ME=$(az ad signed-in-user show --query id -o tsv)
az cosmosdb sql role assignment create -a "$ACCOUNT" -g "$RG" \
  --role-definition-id "$ROLE_ID" --principal-id "$ME" --scope "$ACCOUNT_ID/dbs/$DB" -o none || true

echo "== 6. App settings on the Function =="
ENDPOINT=$(az cosmosdb show -n "$ACCOUNT" -g "$RG" --query documentEndpoint -o tsv)
az functionapp config appsettings set -n "$FUNC_APP" -g "$RG" \
  --settings COSMOS_ENDPOINT="$ENDPOINT" COSMOS_DATABASE="$DB" PYTHON_ENABLE_INIT_INDEXING=1 \
             CosmosDB__accountEndpoint="$ENDPOINT" -o none   # identity-based connection for the change feed trigger

echo "Done. Endpoint: $ENDPOINT"
echo "Next: COSMOS_ENDPOINT=$ENDPOINT python3 scripts/seed_cosmos.py"
