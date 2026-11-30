# Presence persistence policy

Optional shared PresenceLifecycle connects the poller and power controller. Load before polling, flush confirmed presence transitions and maintenance marker changes after each step, flush ordinary timestamps every 300 seconds when steps run, and flush on close after producers stop. Before a new power cut, persist the maintenance marker; a failed save prevents the cut. Emergency restoration of already interrupted power is deliberately not gated by presence storage. No automatic power trigger is added: partial zone absence remains diagnostic only.

Runtime must instantiate one shared tracker/store/lifecycle, call start and close, handle storage errors, and schedule polling. This is not yet wired to HA setup/unload. A failed save can leave an in-memory maintenance marker even when no cut occurred; conservative attribution may suppress a subsequent loss. No full event log or durable maintenance epoch yet. Tests use fake storage; not executed locally.
