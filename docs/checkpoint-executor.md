# Checkpoint register executor

The new executor uses the existing bounded batch implementation and restoration plan. It requires exclusive ownership and a caller-provided live validation callback before every stage and final verification. It persists stage entry before writes, repeats the entire settling delay on resume, never repeats earlier temporary stages, and never controls power. Failure or interruption retains the checkpoint. Final verification reads all owned bits and targets before clearing. If verification fails at verify, explicit repair is needed; do not silently rewind to temporary stages.

This is a separate register-phase executor, not yet connected to RecoveryCoordinator or StartupRecovery. The live validation callback, power reconciliation, legacy journal migration, cancellation policy and actual HA storage tests are outstanding. Tests use an in-memory store and simulated bus. No production path is changed.
