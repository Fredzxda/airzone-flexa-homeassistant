# Durable settings repair

The internal DurableSettingsRepair adapter requires exclusive repair ownership and the active invalid_settings incident. For an explicit correction it archives original evidence, saves the complete approved replacement and reloads it before invoking SettingsRepair. Retry without replacement uses only the saved approval and requires the same operating mode. Failure leaves the incident and approval intact. No power cycle or temporary calibration stages are invoked.

The caller must supply the approved mode from trusted recovery context, serialize incident mutations, validate power and controller identity through SettingsRepair, and reconcile outstanding power/checkpoint/legacy journals before verified incident closure. The adapter deliberately does not clear journals or resume ordinary operation. Startup/UI wiring remains pending.
