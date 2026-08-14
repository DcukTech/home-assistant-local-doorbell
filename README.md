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
5. Create or rename the camera dashboard **Doorbell**, add only the **Local
   Doorbell Call** card from the card picker, then perform one ring/PIR and call
   test. Keep QR enrollment in the separate pairing panel.

The integration registers its versioned dashboard module and dedicated pairing
panel automatically. It creates or updates one integration-owned Lovelace
module resource so desktop browsers and the Companion App load both surfaces
consistently; older and redundant entries for that same module path are
normalized automatically. No manual resource entry is required.

After the restart, fully reload each open HA frontend once: force-close and
reopen the mobile app, or hard-refresh a browser tab.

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
