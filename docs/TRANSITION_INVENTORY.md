# Playback Transition Writer Inventory

This document is the machine-checked containment contract for playback
transition state (see `ARCHITECTURE.md`). It answers one question: outside
`state.py`, which modules write the playback transition globals?

`state.py` owns the globals, their setters, and their persistence, and is
excluded from the scan by definition. Writers are contained behind
`playback_service` commands, and `tests/test_transition_inventory.py` pins
the writer module sets — the generated table and the pinned sets must both
change in the same commit as any migration.

Write forms counted per global:

- direct assignment through any state alias (`state.X = ...`), excluding
  comparisons;
- calls to the `state.py` setters (`set_now_playing`, `set_session_state`,
  `set_session_position`) and composite `update_session` mutations;
- `QUEUE` mutations (`clear`/`append`/`insert`/`pop`/`remove`/`extend`,
  index/slice assignment, rebinding);
- for `_TEMP_PLAYBACK_STACK`, any reference at all — the stack is private
  transition state and the end state is that no routes module touches it.

Regenerate the table after intentional changes with:

    PYTHONPATH=app python3 tests/test_transition_inventory.py --write

## Ownership

`state.py` owns the globals and persistence. `playback_service.py` owns
playback commands and reconciles status reads with the current session.
`routes/status.py` passes player observations to
`playback_service.reconcile_status_session`.

The scan also counts writes and stack references outside the service.

- `player.py` updates session bookkeeping during playback, monitoring,
  and mpv handoff.
- `routes/queue.py` edits queue contents and `upload_store.py` removes
  entries when pruning uploads.
- `integrations/jellyfin_service.py` updates queued URLs after language
  changes and adds playlist entries from Jellyfin commands.
- `routes/__init__.py` and `routes/playback.py` expose the temporary
  playback stack through an alias and a wrapper. The scan counts these
  references even when they only read the stack.

## Regression coverage

- `tests/test_playback_routes.py` covers play-now interruption, rollback
  on failure, and Close with a preserved queue.
- `tests/test_playback_ownership_races.py` exercises concurrent status
  reads, temporary playback, queue edits, and superseding commands.
- `tests/test_player_lifecycle_and_status.py` checks that a closed
  session retains its queue and leaves mpv idle.
- `tests/test_tv_browser_surfaces.py` covers dashboard setting changes.
- `tests/test_playback_transitions.py` verifies that a closed session
  stays resumable across an application restart.

## Writer Inventory

<!-- BEGIN GENERATED TRANSITION TABLE (tests/test_transition_inventory.py) -->
| Transition global | Writers outside `state.py` (write sites) |
| --- | --- |
| `AUTO_NEXT_SUPPRESS_UNTIL` | `playback_service.py` (2) |
| `NOW_PLAYING` | `playback_service.py` (14)<br>`player.py` (13) |
| `QUEUE` | `integrations/jellyfin_service.py` (4)<br>`playback_service.py` (12)<br>`player.py` (5)<br>`routes/queue.py` (7)<br>`upload_store.py` (1) |
| `SESSION_POSITION` | `playback_service.py` (13)<br>`player.py` (11) |
| `SESSION_STATE` | `playback_service.py` (13)<br>`player.py` (13) |
| `_TEMP_PLAYBACK_STACK` | `playback_service.py` (35)<br>`routes/__init__.py` (2)<br>`routes/playback.py` (2) |
<!-- END GENERATED TRANSITION TABLE -->
