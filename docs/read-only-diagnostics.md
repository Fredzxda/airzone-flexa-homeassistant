# Read-only diagnostics during intervention

Default deny. Trusted runtime may explicitly enable diagnostic reads after confirming power, controller identity and absence of an active power or register maintenance operation. Only intervention or unresolved maintenance suspensions (optionally health) qualify. Startup, manual and unknown reasons deny access. New non-health suspension revokes permission; runtime must revoke immediately on loss of power confirmation. Ordinary writes remain blocked; diagnostic requests reject writes and maintenance owners. Diagnostic polling uses existing intervals and does not advance HealthGuard or update confirmed settings cache while suspended. No automatic recovery trigger is added.

Runtime must verify power/identity, revoke on changes, publish read-only status and wire Repairs. Diagnostic permission is in memory only. Explicit maintenance owner recovery authorization is a separate pending task. Tests not run locally.
