"""Data access for orders and pending actions.

Cosmos DB layout (database "orderops"):
- container "orders"  partition key /id       -> get_order is a point read (about 1 RU)
- container "actions" partition key /orderId  -> actions for one order live together

Writes use the document's ETag (optimistic concurrency): if two people approve the
same action at the same moment, only the first write wins and the second gets a
ConflictError instead of running the action twice.
"""

import copy
import uuid
from datetime import datetime, timezone
from typing import Protocol


class ConflictError(Exception):
    """The document changed since it was read."""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class OrderRepository(Protocol):
    def get_order(self, order_id: str) -> dict | None: ...
    def save_order(self, order: dict) -> dict: ...
    def create_action(self, action: dict) -> dict: ...
    def get_action(self, action_id: str, order_id: str) -> dict | None: ...
    def save_action(self, action: dict) -> dict: ...


class CosmosOrderRepository:
    def __init__(self, endpoint: str, credential, database: str = "orderops"):
        from azure.cosmos import CosmosClient

        client = CosmosClient(endpoint, credential=credential)
        db = client.get_database_client(database)
        self.orders = db.get_container_client("orders")
        self.actions = db.get_container_client("actions")

    def get_order(self, order_id):
        from azure.cosmos.exceptions import CosmosResourceNotFoundError

        try:
            return self.orders.read_item(item=order_id, partition_key=order_id)
        except CosmosResourceNotFoundError:
            return None

    def _replace(self, container, doc):
        from azure.core import MatchConditions
        from azure.cosmos.exceptions import CosmosAccessConditionFailedError

        try:
            return container.replace_item(
                item=doc["id"],
                body=doc,
                etag=doc.get("_etag"),
                match_condition=MatchConditions.IfNotModified,
            )
        except CosmosAccessConditionFailedError as exc:
            raise ConflictError(doc["id"]) from exc

    def save_order(self, order):
        return self._replace(self.orders, order)

    def create_action(self, action):
        return self.actions.create_item(body=action)

    def get_action(self, action_id, order_id):
        from azure.cosmos.exceptions import CosmosResourceNotFoundError

        try:
            return self.actions.read_item(item=action_id, partition_key=order_id)
        except CosmosResourceNotFoundError:
            return None

    def save_action(self, action):
        return self._replace(self.actions, action)


class InMemoryOrderRepository:
    """Same behavior as Cosmos (including ETag conflicts), used by tests and local runs."""

    def __init__(self, orders: list[dict] | None = None):
        self._orders = {}
        self._actions = {}
        for o in orders or []:
            doc = copy.deepcopy(o)
            doc["_etag"] = uuid.uuid4().hex
            self._orders[doc["id"]] = doc

    def get_order(self, order_id):
        doc = self._orders.get(order_id)
        return copy.deepcopy(doc) if doc else None

    def _replace(self, store, doc):
        current = store.get(doc["id"])
        if current is None or current["_etag"] != doc.get("_etag"):
            raise ConflictError(doc["id"])
        saved = copy.deepcopy(doc)
        saved["_etag"] = uuid.uuid4().hex
        store[doc["id"]] = saved
        return copy.deepcopy(saved)

    def save_order(self, order):
        return self._replace(self._orders, order)

    def create_action(self, action):
        doc = copy.deepcopy(action)
        doc["_etag"] = uuid.uuid4().hex
        self._actions[doc["id"]] = doc
        return copy.deepcopy(doc)

    def get_action(self, action_id, order_id):
        doc = self._actions.get(action_id)
        if not doc or doc["orderId"] != order_id:
            return None
        return copy.deepcopy(doc)

    def save_action(self, action):
        return self._replace(self._actions, action)
