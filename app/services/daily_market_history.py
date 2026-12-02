"""Persistent snapshots and result evaluation for daily BTTS/Over 2.5 selections."""
import json
from pathlib import Path
from typing import Any

_HISTORY_FILE = Path("data/daily_market_history.json")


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


def save_snapshot(selections: Any) -> dict[str, Any]:
    """Save the exact returned picks and source/model fields as an immutable snapshot."""
    data = _load()
    snapshot = {
        "id": data["next_id"],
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
