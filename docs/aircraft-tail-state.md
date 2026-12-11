# Aircraft identification

The live aircraft type belongs to `SortDateTailState`, keyed by Gateway, Sort date, Sort name, and tail. Initialize it through the normal Sort mutation when a tail first arrives. An assignment change uses the replacement tail's state. Manual classification takes precedence over API evidence, and an API model can classify only the exact tail it describes. Master Schedule aircraft type is a planning value for a mission without a real tail.

The UPS resolver recognizes exact N1xxUP, N3xxUP, N4xxUP, N5xxUP, N6xxUP and N9xxUP registrations. Parking and crew use the family. Scorpion preserves 747-400 and 747-8 as distinct tank layouts and uses the aircraft model recorded for existing physical visits when available. An unresolved aircraft or ambiguous 747 variant offers no inferred tank configuration.

A normal mutation in an unlocked, unarchived Sort can repair stale derived classification. Read-only views and historical records require no backfill. NeoReptile should consume the same scoped tail state and family or subtype adapters when its aircraft targets are implemented.
