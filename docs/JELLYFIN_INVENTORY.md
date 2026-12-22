# Jellyfin Route-Surface Inventory

This document is the machine-checked containment contract for the Jellyfin
route surface (see `ARCHITECTURE.md`). It answers one question: which
Jellyfin functions are defined in the routes package?

`integrations/jellyfin_receiver.py` owns transport/session/catalog and is not
part of this scan. Everything listed below is HTTP surface (endpoint
handlers, request guards, UI-event glue); product behavior belongs in
`integrations/jellyfin_service.py`. `tests/test_jellyfin_inventory.py` pins
the allowed function set per routes module — the generated listing and the
pinned sets must both change in the same commit as any migration.

The scan includes functions defined in `app/relaytv_app/routes/` whose
names contain `jellyfin`, ignoring case. It excludes assignment aliases
and helpers with generic names.

Regenerate the listing after intentional changes with:

    PYTHONPATH=app python3 tests/test_jellyfin_inventory.py --write

## Ownership

`integrations/jellyfin_service.py` handles commands, playback URL
selection, track preferences and switching, metadata enrichment, and
progress and stopped payloads. It delegates playback transitions to
`playback_service.py`.

The routes package connects the service to HTTP and UI clients.

- `routes/jellyfin.py` handles requests, validates catalog access, and
  forwards commands from HTTP and the control socket.
- `routes/__init__.py` exposes command dispatch and UI event adapters.
- `routes/assets.py` serves Jellyfin icons.
- `routes/playback.py` forwards stopped hints.

## Regression coverage

- `tests/test_jellyfin_routes.py` covers connection lifecycle, catalog
  browsing, command dispatch, track selection, and playback reporting.
- `tests/test_jellyfin_service.py` exercises command handling, stream
  selection, and progress reporting with fake receiver and player adapters.
- `tests/test_jellyfin_ui_smoke.py` checks the browser against seeded
  catalogs, including multiple servers and missing continue-watching rows.

## Jellyfin Function Listing

<!-- BEGIN GENERATED JELLYFIN ROUTE LISTING (tests/test_jellyfin_inventory.py) -->
### `routes/__init__.py` (2)

- `_jellyfin_integration_command_impl`
- `_ui_event_push_jellyfin`

### `routes/assets.py` (2)

- `_jellyfin_svg`
- `pwa_jellyfin_svg`

### `routes/jellyfin.py` (41)

- `_extract_jellyfin_audio_stream_index_from_url`
- `_extract_jellyfin_item_id_from_url_raw`
- `_extract_jellyfin_subtitle_stream_index_from_url`
- `_jellyfin_command_req`
- `_jellyfin_integration_command`
- `_jellyfin_integration_command_impl`
- `_jellyfin_progress_snapshot`
- `_jellyfin_runtime_selected_audio_stream`
- `_jellyfin_runtime_selected_subtitle_stream`
- `_jellyfin_should_suppress_duplicate_ui_action`
- `_jellyfin_socket_command`
- `_jellyfin_stopped_snapshot`
- `_require_jellyfin_catalog_ready`
- `_require_jellyfin_catalog_ready_for_playback`
- `_reset_jellyfin_command_state`
- `_ui_event_push_jellyfin`
- `jellyfin_audio_options`
- `jellyfin_audio_select`
- `jellyfin_catalog_cache_clear`
- `jellyfin_home`
- `jellyfin_integration_command`
- `jellyfin_integration_connect`
- `jellyfin_integration_disconnect`
- `jellyfin_integration_heartbeat`
- `jellyfin_integration_progress_snapshot`
- `jellyfin_integration_push`
- `jellyfin_integration_register`
- `jellyfin_integration_status`
- `jellyfin_integration_stopped`
- `jellyfin_integration_stopped_snapshot`
- `jellyfin_item_action`
- `jellyfin_item_adjacent`
- `jellyfin_item_detail`
- `jellyfin_movies`
- `jellyfin_search`
- `jellyfin_subtitle_options`
- `jellyfin_subtitle_select`
- `jellyfin_tv_series`
- `jellyfin_tv_series_episodes`
- `jellyfin_tv_series_play_all`
- `jellyfin_tv_series_seasons`

### `routes/playback.py` (1)

- `_jellyfin_emit_stopped_hint`
<!-- END GENERATED JELLYFIN ROUTE LISTING -->
