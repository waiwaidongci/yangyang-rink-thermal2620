"""Handoff criterion for 冰场养护热负荷排程."""


RULE = {"metric": 'holdout_mape', "operator": '<=', "threshold": 0.16,
        "success_action": 'reserve_resurface_window', "fallback_action": 'check_load_meter_slots'}


def handoff(result):
    value = result["metrics"][RULE["metric"]]
    eligible = value <= RULE["threshold"]
    return {
        **RULE, "observed": value, "eligible": eligible,
        "action": RULE["success_action"] if eligible else RULE["fallback_action"],
        "review_ids": [row["id"] for row in result["records"] if row["review"]],
    }
