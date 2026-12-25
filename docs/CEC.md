# HDMI-CEC playback and verification

RelayTV can act on playback requests and react to TV events. The two paths
have separate settings. Turning off TV takeover leaves input monitoring and
standby handling available. See [installation](INSTALL.md#cec) and the
[API](API.md) for configuration.

## TV controls

Open **Settings → TV & Idle → TV Control** and enable HDMI-CEC. The
registered controller handles immediate commands. The existing playback
takeover setting controls only automatic actions on Play, Share and Resume.
Polling, idle standby and remote buttons are independent and all start off.

### Control the TV from the main remote

With CEC enabled and a usable adapter, tap **TV remote** below player
volume. The controls open in a bottom sheet on phones and a compact panel
on larger screens. Change TV volume without affecting the player slider,
select HDMI 1–4, or use **Switch to RelayTV** for RelayTV's HDMI input.
Use **Refresh status** to ask for new reports. **TV settings** opens the
configuration panel where you can enter other HDMI addresses.

The main remote keeps **Close** while an item is starting, playing, paused
or stalled. It closes playback and preserves the queue and any available
resume position.
When idle or closed, with nothing queued or starting, that space can
offer a power shortcut.

| Current report | Shortcut |
| --- | --- |
| Standby | **TV on** |
| On and RelayTV's input selected | **TV off**, with confirmation |
| Different input, unknown power or missing confirmation | No power shortcut. Open **TV remote** for manual controls. |

The server rechecks the shortcut when sending. If another viewer starts
playback or changes inputs, a stale shortcut may be rejected. The panel
also asks before sending standby and warns when the selected input is
different or unknown. On phones, swipe down from the panel heading to
dismiss it. Back, Escape and the close button also dismiss the panel.
If a power command prompts for an API token, check the TV status and
choose the command again after entering the token.

The browser periodically reads cached reports while visible. These reads
send no HDMI commands. TV remote button mapping below is a separate,
optional feature for using the TV's physical remote to control playback.

### Controls and diagnostics

| Goal | What to do | What to expect |
| --- | --- | --- |
| Wake the TV or put it in standby | Use the power buttons and confirm standby | Commands target the TV at logical address 0. A standby request can affect other devices through the TV. |
| Change TV volume | Use volume up, volume down or mute | One remote press and release per tap. These do not change mpv volume. TVs using a receiver may ignore them. |
| Switch HDMI input | Choose HDMI 1–4 or enter a physical path | RelayTV announces itself only for its own input. Other paths request routing. Some TVs only accept requests from their own remote. |
| Check state | Refresh once or set a polling interval and save | Each query asks the TV for power and broadcasts a request for the active source. Some devices never answer. |
| Inspect the bus | Expand **HDMI-CEC diagnostics → Live CEC traffic** | The viewer reads recent frames every two seconds while visible. Opening it sends no CEC request. |
| Expose TV entities | Install the [optional Home Assistant package](home-assistant/README.md) | Enable polling for fresh power and input readings. |

Check the actual TV after a command. A successful submission confirms that
the registered client accepted the write. It cannot guarantee an input
change, a particular volume or a reply. The viewer retains up to 100
filtered frames in memory for the current registration.

### Recommended setup order

1. **Check the adapter.** Open diagnostics and look for a registered logical
   address and HDMI path. Refresh status once. Leave the optional settings
   off while you check power, volume and input selection on the display.
2. **Try the TV remote.** Play a short clip and open the traffic viewer.
   Confirm the TV forwards playback buttons, then enable the remote. Map
   Stop to **Do nothing** if an accidental press would interrupt playback.
3. **Check reporting.** Set polling to 10 seconds and switch inputs. Check
   which reports the TV actually sends before installing the optional
   Home Assistant entities or building automations around them.
4. **Enable standby last.** Try a one-minute timer with nothing playing or
   queued. Confirm that pausing playback and switching away both prevent
   standby. Choose a longer interval for normal use or leave it off.

### Remote buttons

Enable **Use the TV remote**, choose button actions and save. These are
playback controls for the current item. They never start a new item or
trigger automatic TV takeover. The TV must forward the key to RelayTV's
registered logical address. Use the traffic viewer to check for incoming
User Control Pressed (`44`) and Released (`45`) messages.

| TV button | Default action |
| --- | --- |
| Play | Resume the current paused item |
| Pause | Pause, including taking ownership of a CEC pause |
| Play/Pause | Toggle playback |
| Stop | Close playback and retain a resume position where supported |
| Rewind / Fast forward | Seek back / forward 10 seconds |

Map a button to a different action or disable it individually. The worker
suppresses held-key repeats and drops stale commands. Seeking requires
in-place support, including a usable seek window for live DVR. A TV key
cannot restart a Plex conversion or start a different stream.

### Idle standby

Set the idle interval only on a display that RelayTV may put in standby.
The countdown needs recent reports of TV power On and RelayTV's own HDMI
path. An open or paused item, queued content, pending transition, different
input or missing evidence prevents standby. A closed item saved for later
resume can remain in the session. Manual TV controls restart the countdown.

While waiting for standby, an idle RelayTV asks for status every 20 seconds
or at the configured polling interval if shorter. A query cannot establish
that the TV replied. Both observations must be under 30 seconds old.
Routing changes invalidate the previous input. Re-registration clears
both readings. The worker checks playback again before sending and issues
at most one standby request per idle period. Set the interval to Off to
disable it.

An inbound Active Source or TV Routing Information report can confirm
the input. A Set Stream Path request can signal a return for playback,
but it cannot confirm the selection. RelayTV’s outgoing announcements
also cannot confirm it. If the source stops reporting while power and
playback stay unchanged, RelayTV hides the countdown and waits for a fresh
report for up to 30 seconds beyond the original deadline. After that it
starts a new timer when both reports are fresh. TVs that never confirm
the selected input will skip automatic standby.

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
settings checks with `node --test tests/js/cec_controls.test.js tests/js/settings_operability.test.js`.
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
| Press and hold a mapped remote key | One action until release or the repeat timeout, no takeover |
| Tap Close during playback, then tap the same spot again | Playback closes. The second tap cannot put the TV in standby. |
| Confirm idle TV off after starting playback on another remote | No standby command. The shortcut expires or the server rejects it. |
| Open TV remote, change TV volume and use Back | The player volume stays unchanged and the panel closes. |
| Observe TV status and then disconnect | Missing or stale reports become unknown in Home Assistant |
| Change TV volume and route to a spare input | Inspect transmitted frames and verify actual response independently |
| Start playback or leave the input as idle standby expires | No standby after ownership changes |
| Leave the player idle on its input for a full timer interval | One directed standby when fresh reports allow it |

Compare `GET /tv/status` with bus traffic and a physical power or input
observation. An old power report can outlive a real TV state change. Status
ages explain whether the policy used it to suppress a command.
