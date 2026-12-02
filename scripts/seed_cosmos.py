"""Load (or reset) the sample orders in Cosmos DB from data/orders.json.

    pip install azure-cosmos azure-identity
    COSMOS_ENDPOINT=https://<account>.documents.azure.com:443/ python scripts/seed_cosmos.py

Uses your az login (Entra ID); managed identity is skipped because Cloud Shell's identity cannot get Cosmos tokens. No keys: the account has local auth turned off.
Upserting resets each order to its starting state, which is handy after a demo.
"""

import json
import os
from pathlib import Path

from azure.cosmos import CosmosClient
from azure.identity import DefaultAzureCredential

DATA = Path(__file__).resolve().parent.parent / "data" / "orders.json"

client = CosmosClient(os.environ["COSMOS_ENDPOINT"], credential=DefaultAzureCredential(exclude_managed_identity_credential=True))
orders = client.get_database_client(os.environ.get("COSMOS_DATABASE", "orderops")).get_container_client("orders")

for order in json.loads(DATA.read_text()):
    orders.upsert_item(order)
    print("upserted", order["id"], order["status"])
