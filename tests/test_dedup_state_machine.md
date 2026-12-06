# Ręczna checklista / przyszłe testy integracyjne D1

Scenariusze do odpalenia po `wrangler d1 execute … --file=schema.sql` i deployu Workera:

1. Dwa claimy tego samego sha256 → tylko jeden `ok`
2. Ten sam `operation_id` + inny payload → `idempotency_conflict`
3. Ten sam `operation_id` + ten sam payload → idempotent retry
4. Perceptual skip → `released` + exact remember, bez perceptual rows
5. `finalize uncertain` → keys nadal claimnięte; expire pending ich nie rusza
6. Stary `lease_version` przy publish → `stale_lease`
7. `migrate-posted` dwa razy → bez duplikatów UNIQUE
