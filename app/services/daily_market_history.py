"""Daily snapshots; one immutable strict-v2 decision per Peru-local date."""
import json
from pathlib import Path
from typing import Any

_HISTORY_FILE = Path("data/daily_market_history.json")
SELECTION_VERSION = "strict-v2"


def _load() -> dict[str, Any]:
    if not _HISTORY_FILE.exists():
        return {"snapshots": [], "next_id": 1}
    try:
        data = json.loads(_HISTORY_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("snapshots"), list):
            raise ValueError("Invalid daily market history format")
        data.setdefault("next_id", 1)
        return data
    except (json.JSONDecodeError, OSError) as exc:
        raise RuntimeError("Could not read daily market history; refusing to overwrite it") from exc


def _persist(data: dict[str, Any]) -> None:
    _HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
    temp_path = _HISTORY_FILE.with_suffix(".json.tmp")
    temp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temp_path.replace(_HISTORY_FILE)


def get_snapshot_for_date(selection_date: str) -> dict[str, Any] | None:
    data = _load()
    for snapshot in reversed(data["snapshots"]):
        if snapshot.get("selection_date") == selection_date and snapshot.get("selection_version") == SELECTION_VERSION:
            return snapshot
    return None


def save_snapshot(selections: Any) -> dict[str, Any]:
    """Idempotently save exactly one strict-v2 decision per selection date."""
    data = _load()
    for snapshot in reversed(data["snapshots"]):
        if snapshot.get("selection_date") == selections.selection_date and snapshot.get("selection_version") == SELECTION_VERSION:
            return snapshot
    snapshot = {
        "id": data["next_id"],
        "selection_version": SELECTION_VERSION,
        "generated_at": selections.generated_at.isoformat(),
        "selection_date": selections.selection_date,
        "candidate_count": selections.candidate_count,
        "btts_yes": [pick.model_dump(mode="json") for pick in selections.btts_yes],
        "over_25": [pick.model_dump(mode="json") for pick in selections.over_25],
        "note": selections.note,
    }
    data["snapshots"].append(snapshot)
    data["next_id"] += 1
    _persist(data)
    return snapshot


def get_snapshots() -> list[dict[str, Any]]:
    return list(reversed(_load()["snapshots"]))
