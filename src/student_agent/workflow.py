"""Multi-agent investigation of one customer complaint.

Roles (each one only touches its own MCP tools; see ARCHITECTURE.md):

* coordinator   - reads the complaint, assigns work, decides ``primary_issue``, assembles output;
* order-agent   - ``get_order``, ``get_order_items``;
* payment-agent - ``get_payments``;
* refund-agent  - ``get_refunds``;
* shipment-agent- ``get_shipment``;
* policy-agent  - ``get_policy(topic)``: amounts and responsibility come from policy text;
* verifier      - no tools; checks invariants and downgrades the draft when one fails.

The customer's words only route the investigation (which specialists to ask, which claim to
test). Every conclusion is taken from evidence returned by the MCP gateway. Tool failures that
survive the gateway's retries raise ``GatewayError``; the CLI then records an
``insufficient_evidence`` fallback instead of a guess.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .resilience import ResilientGateway
from .trace import TraceWriter

MONEY_TOLERANCE = 0.01
MAX_REFS = 30

# --------------------------------------------------------------------------------------------
# Claim intake (rule based). The claim never decides the answer, it only selects what to test.
# --------------------------------------------------------------------------------------------
CLAIM_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("REFUND_STATUS", ("haven't received my refund", "where is the refund", "refund for canceled")),
    ("CANCELED_CHARGED", ("canceled", "cancelled")),
    ("UNAVAILABLE_CHARGED", ("out of stock", "unavailable")),
    ("MULTIPLE_CHARGES", ("twice", "double charge", "same charge", "more than one charge",
                          "several payments")),
    ("OVERCHARGE", ("charged more", "more than the price", "does not match")),
    ("NOT_RECEIVED", ("never received", "not received", "didn't receive")),
    ("LATE_DELIVERY", ("late", "after the promised", "delay")),
    ("PAYMENT_GENERIC", ("payment", "paid", "charge")),
]
PAYMENT_CLAIMS = {"MULTIPLE_CHARGES", "OVERCHARGE", "PAYMENT_GENERIC"}
DELIVERY_CLAIMS = {"LATE_DELIVERY", "NOT_RECEIVED"}


def classify_claim(message: str) -> str:
    text = message.lower()
    for code, needles in CLAIM_RULES:
        if any(needle in text for needle in needles):
            return code
    return "UNKNOWN"


# Policy provision each issue relies on: (topic, key that must be present in the policy data).
POLICY_FOR_ISSUE: dict[str, tuple[str, str]] = {
    "canceled_order_paid": ("refund", "canceled_or_unavailable_after_payment"),
    "unavailable_order_paid": ("refund", "canceled_or_unavailable_after_payment"),
    "refund_failed": ("refund_sla", "failed_refund"),
    "refund_pending": ("refund_sla", "pending_within_sla"),
    "duplicate_charge": ("payments", "duplicate_capture"),
    "payment_mismatch": ("payments", "overcharge"),
    "valid_split_payment": ("payments", "split_payment"),
    "late_delivery_seller": ("late_delivery", "responsibility"),
    "late_delivery_logistics": ("late_delivery", "responsibility"),
}

# Which evidence each conclusion is built on (the output cites exactly these).
CITED_TOOLS: dict[str, tuple[str, ...]] = {
    "canceled_order_paid": ("get_order", "get_order_items", "get_payments", "get_refunds"),
    "unavailable_order_paid": ("get_order", "get_order_items", "get_payments", "get_refunds"),
    "refund_failed": ("get_order", "get_payments", "get_refunds"),
    "refund_pending": ("get_order", "get_payments", "get_refunds"),
    "duplicate_charge": ("get_order", "get_order_items", "get_payments"),
    "payment_mismatch": ("get_order", "get_order_items", "get_payments"),
    "valid_split_payment": ("get_order", "get_order_items", "get_payments"),
    "late_delivery_seller": ("get_order", "get_order_items", "get_shipment"),
    "late_delivery_logistics": ("get_order", "get_order_items", "get_shipment"),
}


# --------------------------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------------------------
def _ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=None)


def _money(value: Any) -> float:
    try:
        return round(float(value or 0), 2)
    except (TypeError, ValueError):
        return 0.0


def _same_money(a: float, b: float) -> bool:
    return abs(a - b) <= MONEY_TOLERANCE


@dataclass
class Draft:
    """The coordinator's working conclusion, before verification."""

    issue: str = "insufficient_evidence"
    status: str = "needs_investigation"
    confidence: float = 0.25
    cause: str = "EVIDENCE_NOT_CONCLUSIVE"
    parties: list[dict[str, Any]] = field(default_factory=list)
    refund_lines: list[dict[str, Any]] = field(default_factory=list)
    actions: list[str] = field(default_factory=lambda: ["ESCALATE_TO_MANUAL_REVIEW"])
    verdict: str = "insufficient_evidence"
    cited: tuple[str, ...] = ("get_order",)
    policy_keys: list[str] = field(default_factory=list)


class CaseWorkspace:
    """Per-case evidence store: everything here came from the gateway for this case only."""

    def __init__(self, case_id: str, gateway: ResilientGateway, trace: TraceWriter) -> None:
        self.case_id = case_id
        self.gateway = gateway
        self.trace = trace
        self.data: dict[str, dict[str, Any]] = {}
        self.refs: dict[str, str] = {}
        self.consumed: set[str] = set()

    # ---- trace helpers ---------------------------------------------------------------------
    def assign(self, agent: str, code: str, **attrs: Any) -> None:
        self.trace.emit(case_id=self.case_id, event_type="task_assigned", actor="coordinator",
                        target=agent, decision_code=code, attributes=attrs or None)

    def handoff(self, agent: str, code: str, refs: list[str] | None = None) -> None:
        self.trace.emit(case_id=self.case_id, event_type="handoff", actor=agent,
                        target="coordinator", decision_code=code, evidence_refs=refs or None)

    # ---- the only way an agent reads data --------------------------------------------------
    async def fetch(self, agent: str, tool: str, key: str | None = None,
                    **args: str) -> dict[str, Any]:
        """Call one MCP tool (retry/idempotency in ResilientGateway) and record its use."""
        evidence = await self.gateway.call(tool, case_id=self.case_id, **args)
        slot = key or tool
        ref = evidence["evidence_ref"]
        self.data[slot] = evidence.get("data") or {}
        self.refs[slot] = ref
        self.consumed.add(ref)
        self.trace.emit(case_id=self.case_id, event_type="tool_result_consumed", actor=agent,
                        tool_name=tool, evidence_refs=[ref])
        return self.data[slot]

    def ref_list(self, slots: tuple[str, ...] | list[str]) -> list[str]:
        return list(dict.fromkeys(self.refs[s] for s in slots if s in self.refs))[:MAX_REFS]


# --------------------------------------------------------------------------------------------
# Specialist agents
# --------------------------------------------------------------------------------------------
async def order_agent(ws: CaseWorkspace, order_id: str, claim: str) -> dict[str, Any] | None:
    ws.assign("order-agent", "LOOKUP_ORDER", claim=claim)
    order = await ws.fetch("order-agent", "get_order", order_id=order_id)
    if order.get("found") is False:
        ws.handoff("order-agent", "ORDER_NOT_FOUND", [ws.refs["get_order"]])
        return None
    items = await ws.fetch("order-agent", "get_order_items", order_id=order_id)
    ws.handoff("order-agent", "ORDER_FOUND" if items.get("found", True) else "ITEMS_NOT_FOUND",
               ws.ref_list(["get_order", "get_order_items"]))
    return order


async def payment_agent(ws: CaseWorkspace, order_id: str) -> dict[str, Any]:
    """Facts about captures: total, duplicates (same authorization + amount)."""
    ws.assign("payment-agent", "CHECK_PAYMENTS")
    data = await ws.fetch("payment-agent", "get_payments", order_id=order_id)
    rows = data.get("payments") or []
    captured = [p for p in rows if str(p.get("status", "captured")).lower() == "captured"]
    groups: dict[tuple[str, float], list[dict[str, Any]]] = {}
    for p in captured:
        groups.setdefault((str(p.get("authorization_id")), _money(p.get("payment_value"))),
                          []).append(p)
    duplicates = [p for group in groups.values() for p in group[1:]]  # every extra capture
    facts = {
        "captures": captured,
        "total_captured": _money(sum(_money(p.get("payment_value")) for p in captured)),
        "duplicates": duplicates,
    }
    code = ("DUPLICATE_CAPTURE_FOUND" if duplicates
            else "MULTIPLE_CAPTURES" if len(captured) > 1
            else "SINGLE_CAPTURE" if captured else "NO_CAPTURE")
    ws.handoff("payment-agent", code, ws.ref_list(["get_payments"]))
    return facts


async def refund_agent(ws: CaseWorkspace, order_id: str, received_at: datetime | None
                       ) -> dict[str, Any]:
    ws.assign("refund-agent", "CHECK_REFUNDS")
    data = await ws.fetch("refund-agent", "get_refunds", order_id=order_id)
    rows = data.get("refunds") or []
    failed = [r for r in rows if str(r.get("status", "")).lower() == "failed"]
    pending = [r for r in rows if str(r.get("status", "")).lower() in {"pending", "processing"}]
    overdue = [r for r in pending
               if received_at and _ts(r.get("expected_by")) and received_at > _ts(r["expected_by"])]
    code = ("REFUND_FAILED" if failed else "REFUND_OVERDUE" if overdue
            else "REFUND_PENDING" if pending else "NO_REFUND")
    ws.handoff("refund-agent", code, ws.ref_list(["get_refunds"]))
    return {"rows": rows, "failed": failed, "pending": pending, "overdue": overdue}


async def shipment_agent(ws: CaseWorkspace, order_id: str) -> dict[str, Any]:
    ws.assign("shipment-agent", "CHECK_SHIPMENT")
    data = await ws.fetch("shipment-agent", "get_shipment", order_id=order_id)
    found = data.get("found", True) is not False and bool(data.get("shipment_id"))
    ws.handoff("shipment-agent", "SHIPMENT_FOUND" if found else "SHIPMENT_NOT_FOUND",
               ws.ref_list(["get_shipment"]))
    return data if found else {}


async def policy_agent(ws: CaseWorkspace, topic: str) -> dict[str, Any]:
    slot = f"get_policy:{topic}"
    if slot in ws.data:
        return ws.data[slot]
    ws.assign("policy-agent", f"LOOKUP_POLICY_{topic.upper()}", topic=topic)
    policy = await ws.fetch("policy-agent", "get_policy", key=slot, topic=topic)
    ws.handoff("policy-agent", f"POLICY_{topic.upper()}_READ", [ws.refs[slot]])
    return policy


# --------------------------------------------------------------------------------------------
# Coordinator reasoning on the collected evidence
# --------------------------------------------------------------------------------------------
def _delivery_facts(order: dict[str, Any], shipment: dict[str, Any],
                    items: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare order record with carrier tracking; carrier wins (policy data_sources)."""
    pairs = [
        ("delivered_at", "order_delivered_customer_date", "delivered_at"),
        ("handed_to_carrier_at", "order_delivered_carrier_date", "handed_to_carrier_at"),
        ("estimated_delivery_date", "order_estimated_delivery_date", "estimated_delivery_date"),
    ]
    conflicts = []
    for name, order_key, ship_key in pairs:
        a, b = _ts(order.get(order_key)), _ts(shipment.get(ship_key))
        if a and b and a != b:
            conflicts.append(name)
    delivered = _ts(shipment.get("delivered_at")) or _ts(order.get("order_delivered_customer_date"))
    estimate = (_ts(shipment.get("estimated_delivery_date"))
                or _ts(order.get("order_estimated_delivery_date")))
    handed = (_ts(shipment.get("handed_to_carrier_at"))
              or _ts(order.get("order_delivered_carrier_date")))
    limits = [d for d in (_ts(i.get("shipping_limit_date")) for i in items) if d]
    return {
        "conflicts": conflicts,
        "delivered": delivered,
        "estimate": estimate,
        "handed": handed,
        "latest_limit": max(limits) if limits else None,
        # Lateness to the customer is decided on calendar days only.
        "late": bool(delivered and estimate and delivered.date() > estimate.date()),
    }


def _refund_line(reason: str, amount: float, entity: str | None) -> dict[str, Any]:
    return {"reason_code": reason, "amount_brl": round(amount, 2), "entity_id": entity}


def decide(claim: str, order_id: str, order: dict[str, Any], items: list[dict[str, Any]],
           pay: dict[str, Any], refunds: dict[str, Any] | None,
           delivery: dict[str, Any] | None) -> Draft:
    status_text = str(order.get("order_status", "")).lower()
    total_paid = pay["total_captured"]
    order_total = _money(sum(_money(i.get("price")) + _money(i.get("freight_value"))
                             for i in items))
    seller_ids = sorted({str(i["seller_id"]) for i in items if i.get("seller_id")})

    # 1. A refund already exists: its state is the issue.
    if refunds and refunds["failed"]:
        lines = [_refund_line("REISSUE_FAILED_REFUND", _money(r.get("amount")),
                              r.get("refund_id")) for r in refunds["failed"]]
        return Draft("refund_failed", "action_required", 0.93, "REFUND_FAILED_AT_PAYMENT_PROVIDER",
                     [{"party_type": "payment_provider", "party_id": None}], lines,
                     ["REISSUE_REFUND"], "supported", CITED_TOOLS["refund_failed"])
    if refunds and refunds["pending"]:
        if refunds["overdue"]:  # past the SLA: not "in time" any more, a human must look
            return Draft("refund_pending", "needs_investigation", 0.6, "REFUND_PAST_SLA",
                         [{"party_type": "payment_provider", "party_id": None}], [],
                         ["ESCALATE_OVERDUE_REFUND"], "supported", CITED_TOOLS["refund_pending"])
        return Draft("refund_pending", "no_action", 0.9, "REFUND_WITHIN_SLA", [], [],
                     ["INFORM_CUSTOMER_EXPECTED_REFUND_DATE"], "partially_supported",
                     CITED_TOOLS["refund_pending"])

    # 2. Paid for an order that can never be delivered.
    if status_text in {"canceled", "cancelled"} and total_paid > 0:
        return Draft("canceled_order_paid", "action_required", 0.95, "CANCELED_ORDER_CAPTURED",
                     [{"party_type": "platform", "party_id": None}],
                     [_refund_line("CANCELED_ORDER_FULL_REFUND", total_paid, order_id)],
                     ["REFUND_FULL_CAPTURED_AMOUNT"], "supported",
                     CITED_TOOLS["canceled_order_paid"])
    if status_text == "unavailable" and total_paid > 0:
        return Draft("unavailable_order_paid", "action_required", 0.95,
                     "UNAVAILABLE_ORDER_CAPTURED",
                     [{"party_type": "seller", "party_id": seller_ids[0] if seller_ids else None}],
                     [_refund_line("UNAVAILABLE_ORDER_FULL_REFUND", total_paid, order_id)],
                     ["REFUND_FULL_CAPTURED_AMOUNT"], "supported",
                     CITED_TOOLS["unavailable_order_paid"])

    # 3. Payment complaints: compare captures with items price + freight.
    if claim in PAYMENT_CLAIMS or claim == "UNKNOWN":
        captures = pay["captures"]
        if pay["duplicates"]:
            lines = [_refund_line("DUPLICATE_CAPTURE", _money(p.get("payment_value")),
                                  p.get("payment_reference")) for p in pay["duplicates"]]
            return Draft("duplicate_charge", "action_required", 0.95, "DUPLICATE_CAPTURE",
                         [{"party_type": "payment_provider", "party_id": None}], lines,
                         ["REFUND_DUPLICATE_CAPTURE"], "supported",
                         CITED_TOOLS["duplicate_charge"])
        if items and total_paid > order_total + MONEY_TOLERANCE:
            entity = captures[0].get("payment_reference") if len(captures) == 1 else order_id
            return Draft("payment_mismatch", "action_required", 0.93,
                         "CAPTURE_EXCEEDS_ORDER_TOTAL",
                         [{"party_type": "payment_provider", "party_id": None}],
                         [_refund_line("OVERCHARGE_DIFFERENCE", total_paid - order_total, entity)],
                         ["REFUND_OVERCHARGE_DIFFERENCE"], "supported",
                         CITED_TOOLS["payment_mismatch"])
        if items and len(captures) > 1 and _same_money(total_paid, order_total):
            return Draft("valid_split_payment", "no_action", 0.92, "VALID_SPLIT_PAYMENT", [], [],
                         ["EXPLAIN_SPLIT_PAYMENT"], "unsupported",
                         CITED_TOOLS["valid_split_payment"])
        if claim in PAYMENT_CLAIMS and items and captures and _same_money(total_paid, order_total):
            return Draft("unsupported_claim", "no_action", 0.85, "PAYMENT_MATCHES_ORDER_TOTAL",
                         [], [], ["CLOSE_WITH_EXPLANATION"], "unsupported",
                         ("get_order", "get_order_items", "get_payments"))

    # 4. Delivery complaints: carrier tracking decides.
    if delivery is not None and claim in DELIVERY_CLAIMS | {"UNKNOWN"}:
        cited = ("get_order", "get_order_items", "get_shipment")
        if delivery["late"] and claim != "NOT_RECEIVED":
            freight = _money(sum(_money(i.get("freight_value")) for i in items))
            seller_late = bool(delivery["handed"] and delivery["latest_limit"]
                               and delivery["handed"] > delivery["latest_limit"])
            if seller_late:
                issue, cause = "late_delivery_seller", "SELLER_LATE_HANDOFF_TO_CARRIER"
                party = {"party_type": "seller", "party_id": seller_ids[0] if seller_ids else None}
            else:
                issue, cause = "late_delivery_logistics", "CARRIER_DELIVERED_AFTER_ESTIMATE"
                party = {"party_type": "logistics_provider",
                         "party_id": delivery.get("carrier_id")}
            confidence = 0.85 if delivery["conflicts"] else 0.93
            return Draft(issue, "action_required", confidence, cause, [party],
                         [_refund_line("LATE_DELIVERY_FREIGHT_REFUND", freight, order_id)]
                         if freight > 0 else [],
                         ["REFUND_FREIGHT"], "supported", CITED_TOOLS[issue])
        if delivery["delivered"]:
            cause = ("DELIVERY_CONFIRMED_BY_CARRIER" if claim == "NOT_RECEIVED"
                     else "DELIVERED_WITHIN_ESTIMATE")
            confidence = 0.85 if delivery["conflicts"] else 0.92
            return Draft("unsupported_claim", "no_action", confidence, cause, [], [],
                         ["CLOSE_WITH_EXPLANATION"], "unsupported", cited)

    # 5. Nothing in the evidence settles the complaint.
    return Draft(cited=("get_order", "get_order_items", "get_payments", "get_refunds",
                        "get_shipment"),
                 parties=[{"party_type": "unknown", "party_id": None}])


def _policy_supports(draft: Draft, policy: dict[str, Any]) -> bool:
    need = POLICY_FOR_ISSUE.get(draft.issue)
    return need is None or bool(policy.get(need[1]))


# --------------------------------------------------------------------------------------------
# Verifier: invariants checked before the output leaves the system
# --------------------------------------------------------------------------------------------
def verify_output(output: dict[str, Any], ws: CaseWorkspace) -> list[str]:
    problems: list[str] = []
    a = output["assessment"]
    fin = output["financial_resolution"]
    total = round(sum(line["amount_brl"] for line in fin["refund_lines"]), 2)
    if not _same_money(total, fin["recommended_refund_brl"]):
        problems.append("REFUND_LINES_DO_NOT_SUM")
    if a["case_status"] == "no_action" and fin["recommended_refund_brl"] > 0:
        problems.append("NO_ACTION_WITH_REFUND")
    if a["case_status"] == "action_required" and not output["resolution_actions"]:
        problems.append("ACTION_REQUIRED_WITHOUT_ACTION")
    if a["primary_issue"] == "insufficient_evidence" and (
        a["confidence"] > 0.4 or fin["recommended_refund_brl"] > 0
    ):
        problems.append("INSUFFICIENT_EVIDENCE_TOO_CONFIDENT")
    if not 0 <= a["confidence"] <= 1:
        problems.append("CONFIDENCE_OUT_OF_RANGE")
    if not output["evidence_refs"]:
        problems.append("NO_EVIDENCE_CITED")
    if any(ref not in ws.consumed for ref in output["evidence_refs"]):
        problems.append("REF_NOT_RECEIVED_IN_CASE")
    # Entities must come from evidence of this case.
    seen: set[str] = set()
    for value in ws.data.values():
        _collect_strings(value, seen)
    ents = output["affected_entities"]
    for key in ("order_ids", "item_ids", "seller_ids", "payment_references", "shipment_ids"):
        if any(entity not in seen for entity in ents[key]):
            problems.append(f"UNKNOWN_ENTITY_{key.upper()}")
    for line in fin["refund_lines"]:
        if line["entity_id"] is not None and line["entity_id"] not in seen:
            problems.append("REFUND_ENTITY_NOT_IN_EVIDENCE")
    return problems


def _collect_strings(value: Any, into: set[str]) -> None:
    if isinstance(value, dict):
        for v in value.values():
            _collect_strings(v, into)
    elif isinstance(value, list):
        for v in value:
            _collect_strings(v, into)
    elif isinstance(value, str):
        into.add(value)


def _downgrade(output: dict[str, Any], reason: str) -> None:
    output["assessment"] = {"primary_issue": "insufficient_evidence",
                            "case_status": "needs_investigation", "confidence": 0.2}
    output["root_cause_analysis"] = {
        "ranked_causes": [{"cause_code": reason, "rank": 1}],
        "responsible_parties": [{"party_type": "unknown", "party_id": None}],
    }
    output["financial_resolution"]["recommended_refund_brl"] = 0.0
    output["financial_resolution"]["refund_lines"] = []
    output["resolution_actions"] = ["ESCALATE_TO_MANUAL_REVIEW"]
    for claim in output.get("claim_assessments", []):
        claim["verdict"], claim["confidence"] = "insufficient_evidence", 0.2


# --------------------------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------------------------
async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    """Coordinate scoped specialist lookups and verify an evidence-backed disposition."""
    cid = case["case_id"]
    ws = CaseWorkspace(cid, gateway, trace)
    claim = classify_claim(case.get("customer_message", ""))
    order_ids = [o for o in case.get("referenced_order_ids") or [] if isinstance(o, str) and o]
    order_id = order_ids[0] if order_ids else None
    received_at = _ts(case.get("received_at"))

    draft = Draft(parties=[{"party_type": "unknown", "party_id": None}])
    order: dict[str, Any] | None = None
    items: list[dict[str, Any]] = []
    delivery: dict[str, Any] | None = None
    shipment: dict[str, Any] = {}

    if order_id is None:
        draft.cause, draft.cited = "NO_ORDER_REFERENCED", ()
    else:
        order = await order_agent(ws, order_id, claim)
        if order is None:
            draft.cause, draft.cited = "ORDER_NOT_FOUND", ("get_order",)
        else:
            items = ws.data.get("get_order_items", {}).get("items") or []
            pay = await payment_agent(ws, order_id)
            status_text = str(order.get("order_status", "")).lower()
            refunds = None
            if claim in {"REFUND_STATUS", "CANCELED_CHARGED", "UNAVAILABLE_CHARGED"} or (
                status_text in {"canceled", "cancelled", "unavailable"}
            ):
                refunds = await refund_agent(ws, order_id, received_at)
            if claim in DELIVERY_CLAIMS or claim == "UNKNOWN":
                shipment = await shipment_agent(ws, order_id)
                if shipment:
                    delivery = _delivery_facts(order, shipment, items)
                    delivery["carrier_id"] = shipment.get("carrier_id")
            draft = decide(claim, order_id, order, items, pay, refunds, delivery)

    # Policy agent: the decided issue must be backed by a written provision.
    policy_slots: list[str] = []
    topic = POLICY_FOR_ISSUE.get(draft.issue, (None, None))[0]
    if topic is None and draft.issue == "unsupported_claim":
        topic = "late_delivery" if draft.cited and "get_shipment" in draft.cited else "payments"
    if topic:
        policy = await policy_agent(ws, topic)
        policy_slots.append(f"get_policy:{topic}")
        if not _policy_supports(draft, policy):
            draft = Draft(cause="POLICY_PROVISION_MISSING",
                          parties=[{"party_type": "unknown", "party_id": None}],
                          cited=draft.cited)
        else:
            trace.emit(case_id=cid, event_type="policy_decided", actor="policy-agent",
                       decision_code=draft.cause, evidence_refs=[ws.refs[policy_slots[-1]]])

    conflicts: list[dict[str, Any]] = []
    if delivery and delivery["conflicts"] and "get_shipment" in draft.cited:
        sources = await policy_agent(ws, "data_sources")
        policy_slots.append("get_policy:data_sources")
        selected = "shipment" if sources.get("delivery_date") else None
        for name in delivery["conflicts"]:
            conflicts.append({
                "field": name,
                "sources": ["order", "shipment"],
                "selected_source": selected,
                "resolution_code": ("CARRIER_TRACKING_AUTHORITATIVE" if selected
                                    else "UNRESOLVED_SOURCE_CONFLICT"),
            })
        trace.emit(case_id=cid, event_type="policy_decided", actor="policy-agent",
                   decision_code="DATA_SOURCE_SHIPMENT_SELECTED" if selected else "NO_SOURCE_RULE",
                   evidence_refs=[ws.refs["get_policy:data_sources"]])

    # Assemble the output from cited evidence only.
    cited_slots = [s for s in draft.cited if s in ws.refs] + policy_slots
    refs = ws.ref_list(cited_slots)
    if not refs:  # cite at least the evidence we really have (e.g. the found=false record)
        refs = ws.ref_list(list(ws.refs))
    uses = set(draft.cited)
    payments = ws.data.get("get_payments", {}).get("payments") or []
    refund_rows = ws.data.get("get_refunds", {}).get("refunds") or []
    if draft.issue in {"refund_failed", "refund_pending"}:
        pay_refs = sorted({str(r["payment_reference"]) for r in refund_rows
                           if r.get("payment_reference")})
    else:
        pay_refs = sorted({str(p["payment_reference"]) for p in payments
                           if p.get("payment_reference")}) if "get_payments" in uses else []
    found_order = order is not None
    output: dict[str, Any] = {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": cid,
        "assessment": {"primary_issue": draft.issue, "case_status": draft.status,
                       "confidence": draft.confidence},
        "affected_entities": {
            "order_ids": [order_id] if found_order and order_id else [],
            "item_ids": sorted({str(i["item_id"]) for i in items if i.get("item_id")})
            if "get_order_items" in uses else [],
            "seller_ids": sorted({str(i["seller_id"]) for i in items if i.get("seller_id")})
            if "get_order_items" in uses else [],
            "payment_references": pay_refs,
            "shipment_ids": [str(shipment["shipment_id"])]
            if shipment.get("shipment_id") and "get_shipment" in uses else [],
        },
        "claim_assessments": [{
            "claim_id": f"CLAIM_{claim}",
            "verdict": draft.verdict,
            "confidence": draft.confidence,
            "evidence_refs": refs,
        }],
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": draft.cause, "rank": 1}],
            "responsible_parties": draft.parties,
        },
        "evidence_refs": refs,
        "data_conflicts": conflicts[:5],
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": round(sum(x["amount_brl"] for x in draft.refund_lines), 2),
            "refund_lines": draft.refund_lines,
        },
        "resolution_actions": draft.actions,
    }

    # Verifier: no tools, only checks. A failed invariant downgrades instead of "fixing".
    trace.emit(case_id=cid, event_type="task_assigned", actor="coordinator", target="verifier",
               decision_code="VERIFY_DRAFT", attributes={"issue": draft.issue})
    problems = verify_output(output, ws)
    if problems:
        _downgrade(output, re.sub(r"[^A-Z0-9_]", "_", "VERIFIER_" + problems[0])[:80])
    trace.emit(case_id=cid, event_type="verification_completed", actor="verifier",
               decision_code="PASS" if not problems else f"DOWNGRADED_{problems[0]}"[:80],
               evidence_refs=output["evidence_refs"] or None,
               attributes={"issue": output["assessment"]["primary_issue"],
                           "checks_failed": len(problems)})
    return output
