# Changelog

## 0.6.1

- Add configurable Ambient propagation, color selection and local black detection, with per-light overrides and independent Phosphor controls. Existing presets keep their original defaults.
- Add Perceptual, Balanced and Peak brightness models independently of black detection, plus draft color diagnostics and bounded live-light tests.
- Expose active-preset brightness, gamma, intensity, saturation and preset selection as Home Assistant entities for cards and automations.
- Preserve unsaved panel edits when switching TVs, reconcile externally saved presets, and discard stale color-test responses after stopping or leaving Debug.
- Include PR #8's Home Assistant menu button for mobile and narrow layouts, including the loading and error screens.
- Bound light service calls and restore attempts. Keep a slow or unavailable lamp from delaying the other lamps and report failed restoration.
- Increase the retry delay gradually during longer TV outages and resume normal polling after recovery.
- Preserve the original state of lights that become available after Sync starts. Prevent two active TVs from controlling or restoring the same light.
- Apply changes to the external-control policy without losing explicit light exclusions.
- Reuse decoded colors, Spatial weights and per-light settings. Avoid sending the TV frame twice to the sidebar and measure frame-to-Home Assistant latency.
- Fix backup import on current Home Assistant and accept more than 64 presets within the existing backup size limit. Existing profiles, layouts and TV pairing data are retained.
- Support both Philips TV library versions used by Home Assistant 2026.10–2026.12 and add automated compatibility and regression checks.

## 0.6.0

- Add Lab with pause response, unchanged-color blending and Color Echo.
- Adjust light command rates continuously with Scene Dynamics 2.0. Shorten hardware transitions on brightness jumps with Auto response.
- Add brightness gamma and RGB balance, with shared settings and per-light overrides.
- Import configurable JSON or ZIP effects and behaviors. Auto response honors short transitions set manually, on scene cuts, or by an imported effect.
- Choose how Sync responds to external light changes.

Lab features are optional and stored per preset. Existing presets, light assignments and room coordinates carry over.

## 0.5.2

- Add opt-in inactivity handling: keep normal behavior, reduce polling, or stop Sync after continuous black frames.
- Add independent restoration on inactivity stop and a native 0–5 s Restore transition (default 1.5 s).
- Recover connection and changed TV IP through bounded SSDP discovery with device identity verification; preserve saved pairing data.
- Support read-only HTTP on compatible TVs while retaining HTTPS pairing.
- Show connection/last-response diagnostics and skip processing of completed black frames safely.

Existing presets and room positions are preserved. Do nothing remains the default. Restart Home Assistant after updating.

Physical network/device verification is still needed; discovery depends on a saved stable identifier and SSDP reachability.


## 0.5.1

- Recover the Philips client after repeated empty responses or connection failures.
- Treat missing frames as errors, while accepting valid black frames.
- Run bounded diagnostics independently of color polling and require confirmed TV power before warning.
- Retry unconfirmed diagnostics without flooding and close diagnostic clients on cancellation.

## 0.5.0

### Added

- Optional Ambient engine inside the existing integration, with X/Y/Z room positioning, TV orientation and four light characters: Natural, Matte, Reflective and Atmospheric. Classic remains the default.
- Shared physical room geometry across presets, with saved alternatives when migrating conflicting layouts.
- Continuous accent identification of a selected room light. Clicking empty space clears the selection and restores synchronization or the previous light state.
- Temporary per-light participation controls, independent of presets.
- JSON configuration export/import with validation and a change preview; TV credentials are excluded.
- Room Undo/Redo and capability-aware copying of light settings.

### Improved

- Preset handoffs retain common light workers and avoid an intermediate full stop.
- Responsive layout, card spacing, menus, dialogs and touch controls in both themes.
- Shared Chromatic-style Discard / Apply changes surface.
- TV screen diagonal in inches, with the existing aspect ratio preserved.
- Automatic room preview updates and bundled Google Material Symbols for Undo/Redo.

### Fixed

- Dismissed error messages stay hidden until the error changes or clears and occurs again.
- Virtual TV glow turns off with synchronization, including when an old preview response arrives later.
- Room selection can be cleared without changing coordinates or saving a draft.
- Selected-light identification ends on deselection, navigation, connection loss or lease expiry.

### Distribution and compatibility

- Standard `custom_components/ambilight_sync/` repository layout for HACS.
- Integration metadata, local brand icons and HACS/hassfest validation workflow.
- Existing pairings, presets, manual zone weights and per-light overrides are retained. Ambient is opt-in.
- No new mandatory runtime dependency. The existing polling and command transport remain in use.

Validation covers the interface and selected-light command/cleanup contracts. Physical TV and light behavior varies by device; no new end-to-end hardware certification is claimed.

## 0.4.1

- Refreshed sidebar UI and TV color previews.
