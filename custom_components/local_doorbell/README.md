# Local Doorbell Home Assistant integration

This directory is the source of the local-push M500 integration. The current
release is `0.8.23`; installation and verified archive hashes are documented in
`../../INSTALL.md`.

## Runtime contract

Home Assistant owns the normal local path:

- HTTPS registration/configuration on port `9443` by default;
- XR806 WOW reports, acknowledgements and wake on TCP `9307`;
- TLS login, status and bounded commands on TCP `8891`;
- awake-only native status and snapshots on device port `8080`;
- native RTSP audio/video and talkback on device port `8554`.

The integration learns the device address from the live command or WOW peer.
It does not require a fixed doorbell DHCP address. The camera path is:

`device native RTSP → HA-managed go2rtc → browser WebRTC`

The legacy PC control API remains an explicit migration/diagnostic fallback for
upgraded installations. It is not the target runtime architecture.

## User surface

The integration provides camera and video-fallback entities, recent ring and
motion binary sensors, battery/network/PIR/wake telemetry, and controls for
bounded stream, wake, talk, motion, PIR limits and maintenance sessions.
`services.yaml` is the authoritative field schema.

High-risk services such as endpoint migration, relay enablement, maintenance
SSH and OTA are diagnostic/recovery controls. Do not use them during normal
operation, do not use an RTSP probe for readiness, and never push an unreviewed
or hash-unpinned OTA. Maintenance SSH must stay on a trusted LAN, use the
device's owner key, and remain bounded to 180 seconds or less.

## Dashboard cards

The integration registers its frontend assets under `/local_doorbell/`.
The integration registers its versioned call-card module automatically. Remove
any old manually configured `/local_doorbell/local-doorbell-call-card.js`
dashboard resource after upgrading to 0.8.23; duplicate loading is tolerated
during migration. It also adds an administrator-only **Doorbell pairing** panel
to the HA sidebar. Pairing is administrator-approved, short-lived and
single-use; disarm unused claims.

## Development

Run the integration suite from the repository root:

```powershell
python -m pytest -q home_assistant/tests
```

The deterministic release archive must be rebuilt and hash-checked whenever the
component source or frontend changes. Update the manifest version, installation
guide, release checksums and canonical handover together.
