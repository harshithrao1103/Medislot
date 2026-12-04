# Medislot 93 — Remove waitlist patient-slot dedup mapping

Base: Medislot (14).zip.
Changes: remove mapping creation/deletion in join, leave, blackout, claim finalization and expiry; recover committed claims via strongly consistent entry lookup and conditional finalization. Preserve slot revision guard, patient counter, notification notices and infrastructure.
Existing legacy WAITLIST_DEDUP items are ignored by new code. Optional cleanup only after all old Lambda versions/executions are retired; delete only verified WAITLIST_DEDUP items. No database reset required.
Validation: 21 targeted local tests passed (mock/contract/rules); no live AWS concurrency or deployment tests performed.
