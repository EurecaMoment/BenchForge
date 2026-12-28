"""Deterministic delivery status for a requested item quantity."""

QUANTITY_CONTRACTS = {"exact", "minimum", "best_effort"}


# Verify that the quantity contract is one of the three supported modes: exact, at least, or best effort.
def validate_quantity_contract(value):
    if not isinstance(value, str) or value not in QUANTITY_CONTRACTS:
        raise ValueError(
            "quantity_contract must be exact, minimum or best_effort"
        )
    return value


# Report separately whether actual delivery results and quantity contracts are met.
def evaluate_quantity(accepted, target, contract="best_effort", *, floor=None, cap=None):
    """Report execution output separately from whether its quantity was met."""
    validate_quantity_contract(contract)
    if type(accepted) is not int or accepted < 0:
        raise ValueError("accepted item count must be a non-negative integer")
    if type(target) is not int or target < 1:
        raise ValueError("target_items must be a positive integer")

    if floor is None:
        floor = 1 if contract == "best_effort" else target
    if type(floor) is not int or not 0 <= floor <= target or contract != "best_effort" and floor != target:
        raise ValueError("Only best_effort can have a floor below its target")
    if cap is not None and (type(cap) is not int or cap < target or contract == "exact" and cap != target):
        raise ValueError("Invalid quantity cap for the declared target")
    if contract == "exact":
        cap = target
    target_reached = accepted >= target
    satisfied = accepted >= floor and (cap is None or accepted <= cap)

    status = (
        "complete"
        if satisfied and target_reached
        else "partial"
        if accepted
        else "unsatisfied"
    )
    return {
        "quantity_contract": contract,
        "target_items": target,
        "accepted": accepted,
        "shortfall": max(0, target - accepted),
        "target_reached": target_reached,
        "delivery_satisfied": satisfied,
        "delivery_status": status,
        "floor": floor,
        "cap": cap,
        "missing_required": max(0, floor - accepted),
        "excess": max(0, accepted - cap) if cap is not None else 0,
        "quantity_status": ("partial_by_agreement" if satisfied and not target_reached
                            else "satisfied" if satisfied else "unsatisfied"),
    }


def delivery_status(accepted, target, contract="best_effort"):
    result = evaluate_quantity(accepted, target, contract)
    return {key: result[key] for key in ("quantity_contract", "target_items", "accepted", "shortfall",
                                        "target_reached", "delivery_satisfied", "delivery_status")}


def scoped_quantity_rules(rules, requested, batch):
    """Apply a bound where its full allocation is available."""
    options = dict(rules)
    if requested == batch:
        return options
    options.pop("bounds", None)
    if "per_template" in options:
        options["per_template"] = {
            key: rule if requested[key] == batch.get(key) else {
                name: value for name, value in rule.items() if name == "mode" or name == "floor" and value == 0
            }
            for key, rule in options["per_template"].items() if key in requested
        }
    return options


def evaluate_allocation(actual, requested, mode="exact", *, bounds=None, per_template=None):
    """Use the same interval semantics at collection, authoring and publication."""
    total = evaluate_quantity(sum(actual.values()), sum(requested.values()), mode, **(bounds or {}))
    if set(actual) - set(requested):
        raise ValueError("Unallocated template in the delivered items")
    details = {}
    for tid, target in requested.items():
        rule = (per_template or {}).get(tid, {})
        layer = rule.get("mode", mode)
        options = {key: rule[key] for key in ("floor", "cap") if key in rule}
        details[tid] = evaluate_quantity(actual.get(tid, 0), target, layer, **options)
    satisfied = total["delivery_satisfied"] and all(row["delivery_satisfied"] for row in details.values())
    status = total["quantity_status"] if satisfied else "unsatisfied"
    return {**total, "templates": details, "delivery_satisfied": satisfied, "quantity_status": status}
