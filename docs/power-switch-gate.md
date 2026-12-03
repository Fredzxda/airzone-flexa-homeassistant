# Power controller supervision gate

PowerController accepts an optional SwitchHealth instance. When supplied, it checks authorization before entering manual suspension and again after draining and preparing presence history, before persisting a pending marker. It also checks the actual switch state before the cut. Emergency restoration bypasses the new-cut gate. A failed journal clear or ambiguous pending-marker save retains manual suspension.

The gate is optional for existing callers; runtime must supply it. Full recovery currently creates a checkpoint and enters maintenance before calling restart; Poller invalidation and obligation changes can therefore reject an otherwise authorized cut. A separate preflight/reservation protocol is required before wiring full recovery, without bypassing a new switch fault. Expected maintenance switch events, fresh obligation checks, and fallback to verified Modbus when switch confirmation fails remain pending. No new periodic Modbus traffic.

Tests combine real CommandManager, PowerController and SwitchHealth, with simulated physical switch and journal. Actual HA storage and switch service tests remain pending.