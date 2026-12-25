# HDMI-CEC playback and verification

RelayTV can act on playback requests and react to TV events. The two paths
have separate settings. Turning off TV takeover leaves input monitoring and
standby handling available. See [installation](INSTALL.md#cec) and the
[API](API.md) for configuration.

## Outbound commands

1. The playback service or player identifies an interactive action. Internal
   reloads, startup restore and automatic advancement suppress takeover.
2. The policy checks the chosen action against independent monotonic ages.
   On a TV that retains its selected input during standby, a matching input
   alone cannot suppress a wake. The player rechecks the playback intent
   before dispatch. It releases playback locks before controller I/O.
3. The registered client owns raw transmissions. For TV address 0 it can
   send Image View On even after libCEC cached an earlier Feature Abort.
   Switch-only sends Active Source with a registered address and HDMI path.
   If these are unavailable, the controller records a skipped command.
   A short-lived fallback for wake requests uses high-level libCEC commands.

## Inbound events

The monitor updates TV observations even while the player is busy. It hands
standby, departure and return events to one worker with at most one pending
event per kind. A newer departure cancels a pending return. Disconnect and
shutdown retire the connection and discard queued work.

The playback service checks the captured intent and control revision, session
state and a fresh player sample. Only a confirmed pause grants permission
to resume. This permission lives in memory and includes the connection and
pause revision. A manual pause, replacement, reconnect or restart invalidates
it. Progress updates preserve it. A command already sent to mpv cannot be
recalled, so the service checks ownership again before publishing a result.
Timeline notifications run outside the playback lock.

## Acceptance checks

Run the CEC tests with `PYTHONPATH=app pytest -q tests/test_cec*.py` and the
settings checks with `node --test tests/js/settings_operability.test.js`.
For hardware checks use an isolated test session on a display you can interrupt.
Record the initial input, power and playback state. Keep one controller on
the adapter and restore the original deployment and TV state afterward.

| Exercise | Evidence to collect |
| --- | --- |
| Cold Share from standby twice | Advancing playback, TV power, selected input and two wake attempts on the same controller PID |
| Fresh On plus matching input | A new Play records `already_satisfied` without another wake |
| Wake only, then switch only | Check the transmitted opcodes and record the TV's reaction separately |
| Pause manually, leave input and return | Playback stays paused even with automatic resume enabled |
| Leave while playing and return | Playback resumes only if CEC paused it and automatic resume is enabled |
| Stop or replace playback during a delayed response | The old result cannot update the new session |
| Disconnect while paused | Power and input become unknown and reconnect cannot resume the old pause |
| Seek a paused Plex transcode | No wake or input selection during the stream restart |

Compare `GET /tv/status` with bus traffic and a physical power or input
observation. An old power report can outlive a real TV state change. Status
ages explain whether the policy used it to suppress a command.
