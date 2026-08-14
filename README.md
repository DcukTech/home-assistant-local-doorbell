# M500 Doorbell for Home Assistant

Local Home Assistant control for the compatible M500 battery doorbell. The
integration provides local enrollment, ring/PIR events, battery and network
telemetry, native video/audio, talkback and bounded recovery controls.

## Install with HACS

1. In HACS, open **Integrations**, then **Custom repositories**.
2. Add `https://github.com/DcukTech/home-assistant-local-doorbell` as an **Integration** repository.
3. Install **M500 Doorbell**, restart Home Assistant, then open
   **Settings > Devices & services > Add integration > Local Doorbell**.
4. Open the administrator-only **Doorbell pairing** sidebar panel, enter Wi-Fi
   details, generate the short-lived QR, and scan it from the doorbell's pairing
   mode.
5. Open the integration-provided **Doorbell** sidebar panel and perform one
   ring/PIR and call test. Keep QR enrollment in the separate administrator-only
   **Doorbell pairing** panel.

The integration registers its versioned frontend module and separate call and
pairing panels automatically. The notification opens the built-in **Doorbell**
panel instead of depending on a hand-built Lovelace dashboard. It also creates
or updates one integration-owned Lovelace module resource so the reusable cards
remain available; older and redundant entries for that same module path are
normalized automatically. No manual resource entry is required.

After the restart, fully reload each open HA frontend once: force-close and
reopen the mobile app, or hard-refresh a browser tab.

For a lock-screen phone alert, adapt
`examples/local_doorbell_actionable_notifications.yaml`. The first test alert
creates or uses Home Assistant's `alarm_stream` notification category, which
routes the alert through Android's alarm audio stream. Set the required
ringtone, lock-screen display, pop-ups and Do Not Disturb override on that exact
category, then send a second test alert. Android will not let later YAML change
sound settings already stored for a category.

The example posts the audible notification before waking the display. Android
does not let Home Assistant bypass the device lock; tap **View camera** and
authenticate to open the integration-provided Doorbell panel as a normal
foreground deep link. Keep the `/local-doorbell` link free of query parameters.
Do not background cold-start it with `command_webview`, which can suppress sound
and race frontend loading.

Before the audible push, the example sends `command_volume_level` for
`alarm_stream` at 50%. Android applies that setting to the phone's global alarm
volume. Answer or Hang Up clears the tag-scoped `doorbell` notification on all
registered Companion App targets when no explicit phone is configured.

The Wi-Fi password is used only to render the in-memory QR and is not stored.
Normal runtime is local and does not require a development PC or cloud service.

## Important firmware boundary

This repository contains only the Home Assistant integration. Do not copy or
share a full SPI image between doorbells: identity and calibration data are
device-specific. Each compatible device needs a conversion image built from
its own verified 16 MiB dump before enrollment in Home Assistant.

## Support

Report integration issues at <https://github.com/DcukTech/home-assistant-local-doorbell/issues>. Include
the Home Assistant version, integration version, device firmware identifier and
sanitized logs. Never attach a full SPI dump, Wi-Fi credential, SSH private key
or pairing QR.
