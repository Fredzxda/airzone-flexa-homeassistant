# Six-zone addressing validation

On 2026-11-28 the installation owner confirmed that the proposed register addresses for zones 5 and 6 are correct.

| Zone | State | Target temperature | Current temperature |
|---|---:|---:|---:|
| 5 | 1280 | 1283 | 1290 |
| 6 | 1536 | 1539 | 1546 |

This confirms the zone base addressing rule (zone number × 256) for all six supported zones. The presence bitmap and other offsets follow the existing protocol mapping; full six-zone runtime behavior, simultaneous operations and recovery remain to be tested. No raw capture or independent hardware test was supplied with this confirmation.
