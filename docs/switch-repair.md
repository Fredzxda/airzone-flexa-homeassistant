# Switch mismatch repair

An active switch_changed incident must contain the exact original power_marker in its evidence. Explicit confirmation and exclusive repair ownership are required. Archive before any switch command. A newly approved switch may only be turned on, never off. Manual restoration issues no switch command. A trusted controller verification callback must confirm communication and identity before compare-and-swap retirement. Ordinary marker writes cannot overwrite a mismatched pending marker.

The incident remains open. Checkpoint identity reconciliation, retry after marker retirement, and transition to settings repair or final closure are not yet implemented. Switch state confirmation currently uses immediate readback after the blocking service; delayed state updates may require retry. The callback and cross-store serialization must be wired by runtime. No periodic traffic is added.

## Test strategy

Retain isolated unit tests for fault injection. As components become available, add integration tests using real manager, repair adapters, stores and runtime orchestration together. Mock only external boundaries (physical Modbus, switch service and storage failures) where necessary. Test persistence across recreated instances, interruptions between durable writes, switch mismatch and optional-switch configurations. Validate actual HA storage and service adapters in a Home Assistant test environment before release. Hardware tests remain separate.