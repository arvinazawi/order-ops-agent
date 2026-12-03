#!/usr/bin/env bash
# Adds the console's API operations to API Management and allows GET in CORS.
# Run in Azure Cloud Shell (Bash). Safe to re-run.
set -euo pipefail
RG="rg-orderagent-dev-eus2"; APIM="apim-orderagent-dev-ar"; API="order-ops-agent"; BACKEND="func-orderagent-dev-ar"
SUB=$(az account show --query id -o tsv)
B="https://management.azure.com/subscriptions/$SUB/resourceGroups/$RG/providers/Microsoft.ApiManagement/service/$APIM/apis/$API"
V="api-version=2022-08-01"

op() {  # op <id> <method> <url> <buffer: true|false> [template parameter name]
  local params=()
  [ -n "${5:-}" ] && params=(--template-parameters name="$5" type=string required=true)
  az apim api operation show -g "$RG" --service-name "$APIM" --api-id "$API" --operation-id "$1" -o none 2>/dev/null || \
    az apim api operation create -g "$RG" --service-name "$APIM" --api-id "$API" \
      --operation-id "$1" --display-name "$1" --method "$2" --url-template "$3" "${params[@]}" -o none
  local fwd=""
  # Streaming: tell API Management not to buffer, so each agent step reaches the browser as it happens.
  [ "$4" = "false" ] && fwd='<forward-request buffer-response=\"false\" />' || fwd='<base />'
  az rest -m put -u "$B/operations/$1/policies/policy?$V" -o none --body \
    "{\"properties\":{\"format\":\"rawxml\",\"value\":\"<policies><inbound><base /><set-backend-service id=\\\"apim-generated-policy\\\" backend-id=\\\"$BACKEND\\\" /></inbound><backend>$fwd</backend><outbound><base /></outbound><on-error><base /></on-error></policies>\"}}"
  echo "OK $2 $3"
}
op post-approve POST /approve true
op post-chat-stream POST /chat/stream false
op get-actions-pending GET /actions/pending true
op post-simulate POST /simulate true
op get-screening-recent GET /screening/recent true
op get-audit GET "/audit/{order_id}" true order_id

# CORS: add GET next to POST at the API level (the approvals queue uses GET).
az rest -u "$B/policies/policy?$V&format=rawxml" --query properties.value -o tsv > /tmp/api-policy.xml
if ! grep -q "<method>GET</method>" /tmp/api-policy.xml; then
  sed -i 's#<method>POST</method>#<method>POST</method><method>GET</method>#' /tmp/api-policy.xml
  python3 - <<'PY'
import json
xml = open('/tmp/api-policy.xml').read()
json.dump({"properties": {"format": "rawxml", "value": xml}}, open('/tmp/api-policy.json', 'w'))
PY
  az rest -m put -u "$B/policies/policy?$V" --body @/tmp/api-policy.json -o none
fi
echo "CORS methods: $(grep -o '<method>[A-Z]*</method>' /tmp/api-policy.xml | tr -d '\n')"
