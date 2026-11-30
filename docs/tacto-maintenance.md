# Maintenance boundaries

CommandManager increments an in-memory maintenance epoch on each new manual or maintenance suspension. Poller compares the epoch before and after reads, invalidates cached samples and resets consecutive health evidence. This catches maintenance completed entirely between polling steps and discards results crossing a maintenance boundary. Existing recorded losses remain intact. First confirmed post-maintenance absence is visible but not counted as a new abnormal loss; this is conservative attribution, not proof of cause.

The epoch is not durable and the poller consumes it only on a step. Runtime must still persist a maintenance marker before power side effects, publish maintenance state promptly, and flush transitions. Unresolved maintenance remains suspended. No additional Modbus reads beyond forcing a fresh presence probe after maintenance. Tests added, not run locally.
