# Modbus read strategy

Installation and options flow must use read_mode with burst as the default and unit as the explicit compatibility option. The development config flow remains blocked until runtime is ready. Runtime must pass the selected mode to Poller explicitly; its low-level constructor retains unit for existing callers.

Burst polling reads 11 holding registers per present zone, every fast interval. Presence and system mode remain independent single-register reads. Writes, readbacks and recovery transactions remain single-register. A failed burst invalidates all polled values for that zone and is retried only at its next scheduled interval, without fallback. Statistics distinguish read_burst from read. The same manager lock, suspension rules and transport pacing apply. No extra connection is created.

## Native system registers (migration batch)

Native runtime replaces the old system-mode single read with FC03 0–8 (9
words), and adds FC03 10–20 (11 words) every 30 s plus 21–24 (4 words)
every 900 s. Register 9 retains its independent 15 s health probe. All system
words are available as raw diagnostic sensors; no guessed decoding, including
register 20. A refused block invalidates only its samples and is retried at
its normal interval, with no unit fallback. Burst lengths must still be
verified on actual Flexa hardware. The daily clock correction is an explicitly
bounded single-register read/modify/write/verify operation, not a second client.
