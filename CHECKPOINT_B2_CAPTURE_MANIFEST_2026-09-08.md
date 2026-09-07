# Checkpoint B2 Capture Manifest

The following local folders supplied the physical-validation evidence for unified B2. They remain under the ignored `captures/` runtime directory and are **not included** in Git or the checkpoint ZIP.

| Local evidence folder | Active configuration | Result samples | EE clamp ticks | Joint clamp ticks | Co-firing ticks | Role |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| `captures/quest_motion_20260907_211201` | Joint Off / EE High / 30 Hz | 2683 | 0 | 0 | 0 | Known-good baseline A |
| `captures/quest_motion_20260907_212115` | Joint Off / EE Medium / 30 Hz | 1101 | 0 | 0 | 0 | Medium configuration run; threshold not deliberately forced |
| `captures/quest_motion_20260907_212354` | Joint Medium / EE High / 30 Hz | 1913 | 0 | 109 | 0 | Joint-clamp activation proof |
| `captures/quest_motion_20260907_220115` | Joint Medium / EE Custom 0.5 cm / 30 Hz | 2874 | 449 | 214 | 161 | Combined/co-firing diagnostic |
| `captures/quest_motion_20260907_222221` | Joint Off / EE Custom 0.5 cm / 30 Hz | 2014 | 429 | 0 | 0 | Final independence and exact 5 mm EE-limit proof |

Counts are derived from `kind=result` records in each folder's `samples.jsonl`. Configuration values come from each folder's `metadata.json`.

Older pre-unified-observability captures also remain locally:

- `captures/quest_motion_20260906_131554`
- `captures/quest_motion_20260906_131945`
- `captures/quest_motion_20260906_145930`

Their legacy metadata does not contain the unified B2 safety fields, so they are not primary B2 evidence.
