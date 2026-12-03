"""Data access for orders and pending actions.

Cosmos DB layout (database "orderops"):
- container "orders"  partition key /id       -> get_order is a point read (about 1 RU)
- container "actions" partition key /orderId  -> actions for one order live together
- container "sessions" partition key /id      -> conversation memory, expires after a day (TTL)
- container "decisions" partition key /orderId -> audit trail and screening results for one order together
- container "leases"                           -> bookkeeping for the change feed trigger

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


def now_iso(precise: bool = False) -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds" if precise else "seconds")


class OrderRepository(Protocol):
    def get_order(self, order_id: str) -> dict | None: ...
    def save_order(self, order: dict) -> dict: ...
    def create_action(self, action: dict) -> dict: ...
    def get_action(self, action_id: str, order_id: str) -> dict | None: ...
    def save_action(self, action: dict) -> dict: ...
    def list_pending_actions(self, limit: int = 20) -> list[dict]: ...
    def get_session(self, session_id: str) -> dict | None: ...
    def save_session(self, session: dict) -> dict: ...
    def create_order(self, order: dict) -> dict: ...
    def add_decision(self, doc: dict) -> dict: ...
    def list_decisions(self, order_id: str, limit: int = 50) -> list[dict]: ...
    def recent_decisions(self, kind: str, limit: int = 20) -> list[dict]: ...


class CosmosOrderRepository:
    def __init__(self, endpoint: str, credential, database: str = "orderops"):
        from azure.cosmos import CosmosClient

        client = CosmosClient(endpoint, credential=credential)
        db = client.get_database_client(database)
        self.orders = db.get_container_client("orders")
        self.actions = db.get_container_client("actions")
        self.sessions = db.get_container_client("sessions")
        self.decisions = db.get_container_client("decisions")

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

    def list_pending_actions(self, limit=20):
        # Cross-partition query. Fine at this size; at scale, keep a "pending" view via the change feed.
        query = ("SELECT TOP @n c.id, c.orderId, c.type, c.requestedAt, c.expiresAt, c.ruleCheck, c.priority "
                 "FROM c WHERE c.status = 'pending_approval' ORDER BY c.requestedAt DESC")
        return list(self.actions.query_items(query, parameters=[{"name": "@n", "value": limit}],
                                             enable_cross_partition_query=True))

    def get_session(self, session_id):
        from azure.cosmos.exceptions import CosmosResourceNotFoundError

        try:
            return self.sessions.read_item(item=session_id, partition_key=session_id)
        except CosmosResourceNotFoundError:
            return None

    def save_session(self, session):
        return self.sessions.upsert_item(body=session)  # last write wins: one user per session

    def create_order(self, order):
        return self.orders.create_item(body=order)

    def add_decision(self, doc):
        return self.decisions.upsert_item(body=doc)  # upsert: a retried trigger rewrites, never duplicates

    def list_decisions(self, order_id, limit=50):
        query = "SELECT TOP @n * FROM c WHERE c.orderId = @o ORDER BY c.at DESC"
        return list(self.decisions.query_items(query, partition_key=order_id,
                                               parameters=[{"name": "@n", "value": limit},
                                                           {"name": "@o", "value": order_id}]))

    def recent_decisions(self, kind, limit=20):
        query = "SELECT TOP @n * FROM c WHERE c.kind = @k ORDER BY c.at DESC"
        return list(self.decisions.query_items(query, enable_cross_partition_query=True,
                                               parameters=[{"name": "@n", "value": limit},
                                                           {"name": "@k", "value": kind}]))


class InMemoryOrderRepository:
    """Same behavior as Cosmos (including ETag conflicts), used by tests and local runs."""

    def __init__(self, orders: list[dict] | None = None):
        self._orders = {}
        self._actions = {}
        self._sessions = {}
        self._decisions = {}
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

    def list_pending_actions(self, limit=20):
        rows = [a for a in self._actions.values() if a["status"] == "pending_approval"]
        rows.sort(key=lambda a: a["requestedAt"], reverse=True)
        return copy.deepcopy(rows[:limit])

    def get_session(self, session_id):
        doc = self._sessions.get(session_id)
        return copy.deepcopy(doc) if doc else None

    def save_session(self, session):
        self._sessions[session["id"]] = copy.deepcopy(session)
        return copy.deepcopy(session)

    def create_order(self, order):
        if order["id"] in self._orders:
            raise ConflictError(order["id"])
        doc = copy.deepcopy(order)
        doc["_etag"] = uuid.uuid4().hex
        self._orders[doc["id"]] = doc
        return copy.deepcopy(doc)

    def add_decision(self, doc):
        self._decisions[doc["id"]] = copy.deepcopy(doc)
        return copy.deepcopy(doc)

    def list_decisions(self, order_id, limit=50):
        rows = [d for d in self._decisions.values() if d["orderId"] == order_id]
        return copy.deepcopy(sorted(rows, key=lambda d: d["at"], reverse=True)[:limit])

    def recent_decisions(self, kind, limit=20):
        rows = [d for d in self._decisions.values() if d["kind"] == kind]
        return copy.deepcopy(sorted(rows, key=lambda d: d["at"], reverse=True)[:limit])
