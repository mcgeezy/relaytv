# SPDX-License-Identifier: GPL-3.0-only
from relaytv_app import player, state


def test_history_progress_tracking_is_bounded_and_cleared(monkeypatch) -> None:
    limit = 5
    hist: list[dict] = []
    monkeypatch.setattr(state, "HISTORY", hist, raising=False)
    monkeypatch.setattr(state, "HISTORY_LIMIT", limit, raising=False)
    monkeypatch.setattr(player, "_HISTORY_PROGRESS_LAST_PERSIST", {})

    def _update(hid, updates):
        return any(e["history_id"] == hid for e in hist)

    monkeypatch.setattr(state, "history_update", _update)

    for n in range(limit * 4):
        hid = f"h{n}"
        hist.insert(0, {"history_id": hid})
        del hist[limit:]  # state._history_add eviction
        player.update_history_progress({"history_id": hid}, position_sec=1.0, force=True)
        assert len(player._HISTORY_PROGRESS_LAST_PERSIST) <= limit

    assert set(player._HISTORY_PROGRESS_LAST_PERSIST) <= {e["history_id"] for e in hist}

    hist.clear()
    player.prune_history_progress_tracking()
    assert player._HISTORY_PROGRESS_LAST_PERSIST == {}


def test_history_clear_route_prunes_progress_tracking(monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from relaytv_app.main import create_app

    hist = [{"history_id": "h1"}]
    monkeypatch.setattr(state, "HISTORY", hist, raising=False)
    monkeypatch.setattr(state, "persist_history", lambda: None)
    monkeypatch.setattr(player, "_HISTORY_PROGRESS_LAST_PERSIST", {"h1": 1.0})

    assert TestClient(create_app(testing=True)).post("/history/clear").status_code == 200
    assert player._HISTORY_PROGRESS_LAST_PERSIST == {}


def test_inflight_progress_does_not_repopulate_tracking_after_clear(monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from relaytv_app.routes.queue import history_clear

    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(state, "HISTORY", [{"history_id": "gone"}])
    monkeypatch.setattr(state, "persist_history", lambda: None)
    monkeypatch.setattr(player, "_HISTORY_PROGRESS_LAST_PERSIST", {})

    def persist():
        entered.set()
        assert release.wait(4)

    monkeypatch.setattr(state, "_persist_history", persist)
    with ThreadPoolExecutor(1) as executor:
        future = executor.submit(
            player.update_history_progress, {"history_id": "gone"}, position_sec=1.0, force=True
        )
        try:
            assert entered.wait(3)
            history_clear()
        finally:
            release.set()
        future.result()
    assert not player._HISTORY_PROGRESS_LAST_PERSIST
