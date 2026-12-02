# Modbus read strategy

Installation and options flow must use read_mode with burst as the default and unit as the explicit compatibility option. The development config flow remains blocked until runtime is ready. Runtime must pass the selected mode to Poller explicitly; its low-level constructor retains unit for existing callers.

Burst polling reads 11 holding registers per present zone, every fast interval. Presence and system mode remain independent single-register reads. Writes, readbacks and recovery transactions remain single-register. A failed burst invalidates all polled values for that zone and is retried only at its next scheduled interval, without fallback. Statistics distinguish read_burst from read. The same manager lock, suspension rules and transport pacing apply. No extra connection is created.
