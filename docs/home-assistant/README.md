# RelayTV HDMI-CEC package for Home Assistant

This optional YAML package adds TV power and active HDMI input sensors, plus
buttons for power on, standby, and HDMI 1–4. It can run alongside the RelayTV
Home Assistant integration. It needs a RelayTV server with `GET /tv/status`
freshness fields and `POST /tv/command`.

## Install

1. Enable HDMI-CEC on the TV and CEC monitoring in RelayTV. Verify that RelayTV
   sees a registered CEC adapter. Set RelayTV's `tv_poll_interval_sec` to
   `10` in TV settings before enabling the package. The setting defaults to
   off (`0`).
2. Copy [relaytv_cec.yaml](relaytv_cec.yaml) into your Home Assistant
   configuration directory as `packages/relaytv_cec.yaml`. With packages
   already loaded through `!include_dir_named packages`, the file is picked up
   automatically. Otherwise add it under your existing `homeassistant:` block
   in `configuration.yaml`.

   ```yaml
   homeassistant:
     packages:
       relaytv_cec: !include packages/relaytv_cec.yaml
   ```
3. Add the following entries to Home Assistant's `secrets.yaml` and replace
   the example host and port. The authorization secret is the entire header
   value, including the `Bearer ` prefix.

   ```yaml
   relaytv_cec_status_url: "http://relaytv.example:8787/tv/status"
   relaytv_cec_command_url: "http://relaytv.example:8787/tv/command"
   relaytv_cec_authorization: "Bearer REPLACE_WITH_RELAYTV_API_TOKEN"
   ```

   With `RELAYTV_API_TOKEN` unset, omit the authorization secret and delete the
   two-line `headers:` block under `rest_command.relaytv_cec_command` in your
   package copy. Status reads are public in either setup. Keep the package
   and commands on your trusted network. Home Assistant's REST command debug
   logging includes request headers, so leave it disabled when using a token.
4. Run Home Assistant's configuration check and restart Home Assistant. Find
   the entities by name in Settings → Devices & services → Entities.

## Use

| Default entity ID | Behavior |
| --- | --- |
| `sensor.relaytv_tv_power` | Reports `on`, `standby`, or a reported power transition. |
| `sensor.relaytv_tv_active_input` | Reports the top-level HDMI port from the CEC physical address. For example, a receiver path of `2300` displays as **HDMI 2**. |
| `button.relaytv_tv_power_on` | Sends `wake`. |
| `button.relaytv_tv_standby` | Sends `standby`. |
| `button.relaytv_tv_select_hdmi_1` through `button.relaytv_tv_select_hdmi_4` | Sends `select_input` with `1000`, `2000`, `3000`, or `4000`. Adjust the button addresses for your HDMI topology if needed. |

Home Assistant reads status once every 10 seconds. The reads are passive and
leave CEC bus polling to RelayTV. Each sensor uses its own freshness flag and
shows **Unknown** when RelayTV lacks a usable current report. An unreachable
endpoint can make the sensors **Unavailable**. Use the sensor states for
automations that depend on current power or input.

Buttons submit commands even when the corresponding report is unknown.
HTTP success acknowledges submission to the CEC client. The sensors update
only from later status reads. For a rejected command, open the **RelayTV CEC
Send Command** script trace and inspect the response variable for the HTTP
status and RelayTV reason. HTTP 401 calls for checking the bearer token. HTTP
409 or 503 calls for checking the CEC monitor, adapter registration, and
RelayTV's TV diagnostics.

HDMI-CEC support varies by display, adapter, receiver, and HDMI route. Some
TVs do not answer power queries in standby and some inputs or devices do not
announce an active source. A TV's tuner and internal apps may have no
reportable HDMI input. TVs and switches can ignore input selection sent by a
non-TV device. A wake command can also change the input on some hardware.
Check RelayTV's TV diagnostics and observe the display when verifying
commands.

[Home Assistant package setup](https://www.home-assistant.io/docs/configuration/packages/) ·
[REST sensors](https://www.home-assistant.io/integrations/rest/) ·
[REST commands](https://www.home-assistant.io/integrations/rest_command/) ·
[Template buttons](https://www.home-assistant.io/integrations/template/#button)
