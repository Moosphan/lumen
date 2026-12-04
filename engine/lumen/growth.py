"""Bounded local workspace totals and same-scope growth comparisons."""
import hashlib
import json
import time
from collections import defaultdict


DAY = 86_400
HISTORY_DAYS = 31
SHARED_PROJECT = "共享工作区"
SHARED_AGENT = "共享 Agent"
DIMENSIONS = ("projects", "agents", "kinds")


def totals(files):
    identities = {}
    for row in files:
        projects, agents, _, _ = identities.setdefault(
            (row["dev"], row["ino"]),
            (set(), set(), row.get("kind", "other"), row.get("allocated_bytes", row["size"])))
        projects.update(row.get("projects", ()))
        agents.update(row.get("agents", ()))

    usage = {key: defaultdict(int) for key in DIMENSIONS}
    for projects, agents, kind, size in identities.values():
        if not projects and not agents:
            continue
        if projects:
            project = next(iter(projects)) if len(projects) == 1 else SHARED_PROJECT
            usage["projects"][project] += size
        if agents:
            agent = next(iter(agents)) if len(agents) == 1 else SHARED_AGENT
            usage["agents"][agent] += size
        usage["kinds"][kind] += size
    return {key: dict(value) for key, value in usage.items()}


def record(config, report, usage, *, quick):
    scope = {
        key: config.get(key) for key in ("root_ids", "local_enabled", "exclude", "local_exclude", "projects")
    }
    scope["quick"] = quick or not config["deep"]
    scope["locations"] = sorted((row["path"], row.get("identity")) for row in report.get("local_locations", ()))
    scope["unavailable"] = sorted(report.get("issues", ()))
    signature = hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()
    history = config.get("usage_history", {})
    same_scope = history.get("scope") == signature
    now = int(time.time())
    day = now // DAY
    previous = history.get("entries", []) if same_scope else []
    previous = [point for point in previous if day - HISTORY_DAYS < point["at"] // DAY < day]
    target = day - 7
    baseline = next((point for point in reversed(previous) if point["at"] // DAY <= target),
                    previous[0] if previous else None)
    config["usage_history"] = {"scope": signature, "entries": [
        *previous, {"at": now, "totals": usage},
    ]}
    result = {"at": now, "since": baseline["at"] if baseline else 0,
              "status": "ready" if baseline else "scope_changed" if history and not same_scope else "first_sample"}
    for key, current in usage.items():
        old = baseline["totals"][key] if baseline else {}
        items = [{"id": name, "bytes": current.get(name, 0),
                  "delta": current.get(name, 0) - old.get(name, 0) if baseline else None}
                 for name in current.keys() | old.keys()]
        items.sort(key=lambda row: (-abs(row["delta"] or 0), -row["bytes"], row["id"]))
        result[key] = items
    return result
