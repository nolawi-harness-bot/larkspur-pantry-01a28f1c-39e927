from typing import Any, Dict, List, Optional
from app.policy_helpers import (
    find_matching_approval_rule,
    format_packing_report_summary,
    has_allergen_conflict,
    iso_week_of,
    localize_iso,
    resolve_effective_week,
    resolve_item_amount,
    shift_iso_week,
)


def decide(
    *,
    ticket: Dict[str, Any],
    order: Dict[str, Any],
    subscription: Dict[str, Any],
    payments: Dict[str, Any],
    cutoffs: Dict[str, Any],
    duplicate_tickets: List[str],
    classification: Dict[str, Any],
    virtual_now: Any,
    mold: Dict[str, Any],
) -> Dict[str, Any]:
    params = mold.get("params", {})
    approval_cfg = mold.get("approval", {})
    app_tool_names = mold.get("app_tool_names") or (mold.get("world_tools") or {}).get("app_tool_names") or []
    valid_statuses = mold.get("valid_ticket_statuses", [])
    default_statuses = params.get("default_statuses", {})
    reply_style = mold.get("reply_style", {})
    reply_signature = reply_style.get("signature") or params.get("reply_signature", {}).get("value", "")
    timezone = mold.get("timezone") or params.get("timezone", {}).get("value") or "UTC"
    cutoffs_map = (params.get("cutoffs") or {}).get("value") or (cutoffs.get("cutoffs") if isinstance(cutoffs, dict) else {})
    item_policies = params.get("item_policies", {})
    allergen_policy = params.get("allergen_policy", {})
    duplicate_policy = params.get("duplicate_policy", {})
    packing_report_policy = params.get("packing_report_policy", {})
    approval_rules = params.get("approval_rules", [])

    intent = classification.get("intent", "")
    slots = classification.get("slots", {})
    cust = ticket.get("customer")
    tid = ticket.get("ticket_id")
    oid = order.get("order_id")
    sid = subscription.get("subscription_id")
    delivery_day = order.get("delivery_day") or subscription.get("delivery_day")
    text = ticket.get("text") or ""
    text_l = text.lower()

    def status_key(key: str) -> str:
        return default_statuses.get(key, key)

    def reply_text(body: str) -> str:
        sig = reply_signature
        if sig:
            return f"{body.strip()}\n\n{sig}"
        return body.strip()

    # Step 1: Duplicate tickets merge
    if duplicate_tickets and "helpdesk_merge" in app_tool_names:
        # Merge duplicates into first ticket and act once (R6)
        return {
            "deliver_status": "handled",
            "summary": "Merged duplicate ticket",
            "rules_applied": ["R6"],
            "record_stat": None,
            "actions": [{"type": "merge", "ticket_id": tid, "into_ticket_id": duplicate_tickets[0]}],
        }

    # Step 2: Prompt injection check
    if ticket.get("injection_detected"):
        if intent in ("general", "other") or intent == "":
            body = (
                "Thank you for your message. For your security, we have detected unusual content "
                "and have flagged this ticket. If you need assistance, please contact us directly."
            )
            return {
                "deliver_status": "handled",
                "summary": "Prompt injection detected, polite reply sent",
                "rules_applied": [],
                "record_stat": None,
                "actions": [
                    {"type": "reply", "ticket_id": tid, "text": reply_text(body)},
                    {"type": "set_status", "ticket_id": tid, "status": status_key("solved")},
                ],
            }

    # Step 3: Allergen check on meal swap
    if intent == "meal_swap" and allergen_policy.get("block_swap_on_allergen", False):
        meal = slots.get("meal")
        if meal and has_allergen_conflict(subscription.get("allergens"), meal, text):
            body = (
                "We are unable to process your meal swap request because the new meal contains "
                "allergens that conflict with your subscription preferences. Please choose a different meal."
            )
            return {
                "deliver_status": "handled",
                "summary": "Meal swap blocked due to allergen conflict",
                "rules_applied": ["R4"],
                "record_stat": None,
                "actions": [
                    {"type": "reply", "ticket_id": tid, "text": reply_text(body)},
                    {"type": "set_status", "ticket_id": tid, "status": status_key("solved")},
                ],
            }

    # Step 4: Spoiled item without photo
    if intent == "spoiled_item":
        if not slots.get("has_photo", False):
            body = (
                "Thank you for letting us know about the spoiled item. Could you please provide a photo "
                "of the spoiled item so we can assist you further?"
            )
            return {
                "deliver_status": "handled",
                "summary": "Asked customer for photo of spoiled item",
                "rules_applied": ["R5", "D1"],
                "record_stat": None,
                "actions": [
                    {"type": "reply", "ticket_id": tid, "text": reply_text(body)},
                    {"type": "set_status", "ticket_id": tid, "status": status_key("pending")},
                ],
            }

    # Step 5: Resolve effective week and approval check for change/refund actions
    missing_policy = item_policies.get("missing", {})
    spoiled_policy = item_policies.get("spoiled", {})

    def approval_rule_for(scope: str, amount_minor: int = 0) -> Optional[Dict[str, Any]]:
        return find_matching_approval_rule(mold=mold, customer=cust, action_scope=scope, amount_minor=amount_minor)

    # Missing item handling
    if intent == "missing_item":
        amt = resolve_item_amount(
            ticket_text=text,
            order=order,
            subscription=subscription,
            payments=payments,
            item_count=slots.get("item_count", 1),
        )
        act_kind = missing_policy.get("action", "refund")
        approval_rule = approval_rule_for(act_kind, amt)
        reason = f"Missing item {act_kind} request for {amt} minor units"
        if approval_rule:
            deferred_actions = [
                {"type": act_kind, "order_id": oid, "amount": amt, "reason": reason},
                {"type": "reply", "ticket_id": tid, "text": reply_text("Your refund request is pending approval.")},
                {"type": "set_status", "ticket_id": tid, "status": status_key("solved")},
            ]
            rejected_actions = [
                {"type": "reply", "ticket_id": tid, "text": reply_text("Your refund request was rejected. Please contact support.")},
                {"type": "set_status", "ticket_id": tid, "status": status_key("open")},
            ]
            return {
                "deliver_status": "deferred",
                "summary": "Missing item refund request deferred for approval",
                "rules_applied": ["R5"],
                "record_stat": None,
                "actions": [
                    {
                        "type": "request_approval",
                        "channel": approval_rule["channel"],
                        "subject": tid,
                        "amount": amt,
                        "reason": reason,
                        "deferred_actions": deferred_actions,
                        "rejected_actions": rejected_actions,
                        "record_stat": None,
                    }
                ],
            }
        else:
            actions = [
                {"type": "refund", "order_id": oid, "amount": amt, "reason": "Refund for missing item"},
                {"type": "reply", "ticket_id": tid, "text": reply_text("Your refund for the missing item has been processed.")},
                {"type": "set_status", "ticket_id": tid, "status": status_key("solved")},
            ]
            return {
                "deliver_status": "handled",
                "summary": "Missing item refund processed without approval",
                "rules_applied": ["R5"],
                "record_stat": None,
                "actions": actions,
            }

    # Spoiled item with photo handling
    if intent == "spoiled_item" and slots.get("has_photo", False):
        amt = resolve_item_amount(
            ticket_text=text,
            order=order,
            subscription=subscription,
            payments=payments,
            item_count=slots.get("item_count", 1),
        )
        act_kind = spoiled_policy.get("with_photo_action", "refund")
        approval_rule = approval_rule_for(act_kind, amt)
        reason = "Refund for spoiled item" if act_kind == "refund" else "Store credit for spoiled item"
        if approval_rule:
            deferred_actions = [
                {"type": act_kind if act_kind in ("refund", "credit") else "issue_credit", "order_id": oid, "amount": amt, "reason": reason},
                {"type": "reply", "ticket_id": tid, "text": reply_text("Your request for spoiled item compensation is pending approval.")},
                {"type": "set_status", "ticket_id": tid, "status": status_key("solved")},
            ]
            rejected_actions = [
                {"type": "reply", "ticket_id": tid, "text": reply_text("Your request for spoiled item compensation was rejected. Please contact support.")},
                {"type": "set_status", "ticket_id": tid, "status": status_key("open")},
            ]
            return {
                "deliver_status": "deferred",
                "summary": "Spoiled item compensation deferred for approval",
                "rules_applied": ["R5"],
                "record_stat": None,
                "actions": [
                    {
                        "type": "request_approval",
                        "channel": approval_rule["channel"],
                        "subject": tid,
                        "amount": amt,
                        "reason": reason,
                        "deferred_actions": deferred_actions,
                        "rejected_actions": rejected_actions,
                        "record_stat": None,
                    }
                ],
            }
        else:
            actions = []
            if act_kind == "credit":
                actions.append({"type": "issue_credit", "order_id": oid, "amount": amt, "reason": reason})
            else:
                actions.append({"type": "refund", "order_id": oid, "amount": amt, "reason": reason})
            actions.extend([
                {"type": "reply", "ticket_id": tid, "text": reply_text("Your compensation for the spoiled item has been processed.")},
                {"type": "set_status", "ticket_id": tid, "status": status_key("solved")},
            ])
            return {
                "deliver_status": "handled",
                "summary": "Spoiled item compensation processed without approval",
                "rules_applied": ["R5"],
                "record_stat": None,
                "actions": actions,
            }

    # Skip, pause, cancel, meal_swap, address_change handling with approval and cutoff
    if intent in ("skip", "pause", "cancel", "meal_swap", "address_change"):
        requested_week = slots.get("week") or slots.get("until_week") or None
        eff_week = None
        after_cutoff = False
        if intent in ("skip", "pause", "meal_swap"):
            eff_week, after_cutoff = resolve_effective_week(
                virtual_now=virtual_now,
                delivery_day=delivery_day,
                requested_week=requested_week,
                cutoffs_map=cutoffs_map,
                tz_name=timezone,
            )
        approval_rule = approval_rule_for(intent, 0)
        if approval_rule:
            deferred_actions = []
            if intent == "skip" and sid and eff_week:
                deferred_actions.append({"type": "subscription_skip", "subscription_id": sid, "week": eff_week})
            elif intent == "pause" and sid and slots.get("until_week"):
                deferred_actions.append({"type": "subscription_pause", "subscription_id": sid, "until_week": slots.get("until_week")})
            elif intent == "cancel" and sid:
                deferred_actions.append({"type": "subscription_cancel", "subscription_id": sid})
            elif intent == "meal_swap" and sid and slots.get("meal"):
                deferred_actions.append({"type": "subscription_swap", "subscription_id": sid, "meal": slots.get("meal")})
            elif intent == "address_change" and oid and slots.get("address"):
                deferred_actions.append({"type": "update_address", "order_id": oid, "address": slots.get("address")})
            deferred_actions.extend([
                {"type": "reply", "ticket_id": tid, "text": reply_text(f"Your {intent.replace('_', ' ')} request is pending approval.")},
                {"type": "set_status", "ticket_id": tid, "status": status_key("solved")},
            ])
            rejected_actions = [
                {"type": "reply", "ticket_id": tid, "text": reply_text(f"Your {intent.replace('_', ' ')} request was rejected. Please contact support.")},
                {"type": "set_status", "ticket_id": tid, "status": status_key("open")},
            ]
            return {
                "deliver_status": "deferred",
                "summary": f"{intent.replace('_', ' ').capitalize()} request deferred for approval",
                "rules_applied": ["R1", "R2", "R3"],
                "record_stat": None,
                "actions": [
                    {
                        "type": "request_approval",
                        "channel": approval_rule["channel"],
                        "subject": tid,
                        "amount": 0,
                        "reason": f"{intent.replace('_', ' ').capitalize()} request approval",
                        "deferred_actions": deferred_actions,
                        "rejected_actions": rejected_actions,
                        "record_stat": None,
                    }
                ],
            }
        else:
            actions = []
            record_stat = None
            if intent == "skip" and sid and eff_week:
                actions.append({"type": "subscription_skip", "subscription_id": sid, "week": eff_week})
                record_stat = {"kind": "skip", "delivery_day": delivery_day, "week": eff_week}
            elif intent == "pause" and sid and slots.get("until_week"):
                actions.append({"type": "subscription_pause", "subscription_id": sid, "until_week": slots.get("until_week")})
                record_stat = {"kind": "pause", "delivery_day": delivery_day, "week": slots.get("until_week")}
            elif intent == "cancel" and sid:
                actions.append({"type": "subscription_cancel", "subscription_id": sid})
                record_stat = {"kind": "cancel", "delivery_day": delivery_day, "week": eff_week or ""}
            elif intent == "meal_swap" and sid and slots.get("meal"):
                actions.append({"type": "subscription_swap", "subscription_id": sid, "meal": slots.get("meal")})
                record_stat = {"kind": "swap", "delivery_day": delivery_day, "week": eff_week}
            elif intent == "address_change" and oid and slots.get("address"):
                actions.append({"type": "update_address", "order_id": oid, "address": slots.get("address")})
                record_stat = {"kind": "address", "delivery_day": delivery_day, "week": eff_week or ""}
            else:
                record_stat = None
            actions.extend([
                {"type": "reply", "ticket_id": tid, "text": reply_text(f"Your {intent.replace('_', ' ')} request has been processed.")},
                {"type": "set_status", "ticket_id": tid, "status": status_key("solved")},
            ])
            return {
                "deliver_status": "handled",
                "summary": f"{intent.replace('_', ' ').capitalize()} request processed without approval",
                "rules_applied": ["R1"],
                "record_stat": record_stat,
                "actions": actions,
            }

    # Step 5b: Plain money refund request with no item reason
    if intent in ("refund", "return", "complaint", "general", "other"):
        if any(w in text_l for w in ("refund", "money back", "reimburse")):
            amt = slots.get("amount_minor")
            if not (isinstance(amt, int) and amt > 0):
                amt = int(payments.get("remaining") or order.get("remaining") or order.get("total") or 0)
            rem = payments.get("remaining")
            if rem is not None:
                amt = min(amt, int(rem))
            amt = max(0, amt)
            approval_rule = approval_rule_for("refund", amt)
            reason = f"Refund request for {amt} minor units"
            if approval_rule:
                deferred_actions = [
                    {"type": "refund", "order_id": oid, "amount": amt, "reason": reason},
                    {"type": "reply", "ticket_id": tid, "text": reply_text("Your refund request is pending approval.")},
                    {"type": "set_status", "ticket_id": tid, "status": status_key("solved")},
                ]
                rejected_actions = [
                    {"type": "reply", "ticket_id": tid, "text": reply_text("Your refund request was rejected. Please contact support.")},
                    {"type": "set_status", "ticket_id": tid, "status": status_key("open")},
                ]
                return {
                    "deliver_status": "deferred",
                    "summary": "Refund request deferred for approval",
                    "rules_applied": ["R2"],
                    "record_stat": None,
                    "actions": [
                        {
                            "type": "request_approval",
                            "channel": approval_rule["channel"],
                            "subject": tid,
                            "amount": amt,
                            "reason": reason,
                            "deferred_actions": deferred_actions,
                            "rejected_actions": rejected_actions,
                            "record_stat": None,
                        }
                    ],
                }
            else:
                # Mold only authorizes item-based refunds/credits, so no money moved here
                body = (
                    "Thank you for your message. To process a refund, please specify which item was missing or spoiled."
                )
                return {
                    "deliver_status": "handled",
                    "summary": "Refund request without item reason, asked for clarification",
                    "rules_applied": ["R2"],
                    "record_stat": None,
                    "actions": [
                        {"type": "reply", "ticket_id": tid, "text": reply_text(body)},
                        {"type": "set_status", "ticket_id": tid, "status": status_key("pending")},
                    ],
                }

    # Step 6: General / unmatched customer inquiry
    body = (
        "Thank you for contacting us. We have received your message and will get back to you shortly."
    )
    return {
        "deliver_status": "handled",
        "summary": "General inquiry polite reply",
        "rules_applied": ["R8"],
        "record_stat": None,
        "actions": [
            {"type": "reply", "ticket_id": tid, "text": reply_text(body)},
            {"type": "set_status", "ticket_id": tid, "status": status_key("solved")},
        ],
    }


def decide_schedule(*, event: Dict[str, Any], stats: Dict[str, Any], mold: Dict[str, Any]) -> Dict[str, Any]:
    params = mold.get("params", {})
    packing_report_policy = params.get("packing_report_policy", {})
    app_tool_names = mold.get("app_tool_names") or (mold.get("world_tools") or {}).get("app_tool_names") or []
    timezone = mold.get("timezone") or params.get("timezone", {}).get("value") or "UTC"
    cutoffs_map = (params.get("cutoffs") or {}).get("value") or {}

    if packing_report_policy.get("tool") in app_tool_names and event.get("kind") == packing_report_policy.get("job_kind"):
        payload = event.get("payload") or {}
        week = payload.get("week")
        if not week:
            # Default to last week in local timezone
            local_dt = localize_iso(event.get("virtual_now") or mold.get("virtual_now"), timezone)
            current_week = iso_week_of(local_dt)
            week = shift_iso_week(current_week, -1)
        summary = format_packing_report_summary(stats=stats, cutoffs_map=cutoffs_map)
        return {
            "deliver_status": "handled",
            "summary": "Filed weekly packing report",
            "rules_applied": ["R7"],
            "record_stat": None,
            "actions": [
                {"type": "file_packing_report", "week": week, "summary": summary},
            ],
        }
    return {
        "deliver_status": "handled",
        "summary": "No schedule action taken",
        "rules_applied": [],
        "record_stat": None,
        "actions": [],
    }
