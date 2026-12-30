# Arena snapshot contract 2.0

This versioned sports contract defines the producer/consumer interface.
Snapshots are immutable directories activated only after validation. No consumer
needs the producer package installed.

## Manifest

`manifest.json`: `schema_version` (`2.0`), `dataset_version` (16 hexadecimal
characters), `producer_version`, `generated_at`, `as_of`, `data_kind`
(`synthetic` or `api`), `providers`, and `files` (relative POSIX path to SHA-256).
The producer version contributes to the package fingerprint. It must contain
non-whitespace text and cannot contain ASCII control characters or DEL.
Provider names must be unique. The loader accepts schema version 2.0. Every
regular file except the manifest must be listed and hashed. Missing listed files and unlisted files both fail
validation, even if every required file is present. Symlinks and paths that escape the snapshot are rejected.
The local loader permits up to 2,000,000 bytes for the manifest and 512,000,000
bytes for the combined listed files. Checksums detect modification and do not
authenticate the publisher.

### Dataset version and package fingerprint

`dataset_version` is the producer's data identifier. Copilot's
[package fingerprint](src/arena_copilot/snapshot.py) hashes a canonical JSON
object with `schema_version`, `producer_version` and the file checksum map.
The manifest clocks are outside this fingerprint. Two exports with the same
data identifier can have different fingerprints if their file bytes differ,
for example if Parquet writers encode the same rows differently. Use the
fingerprint to identify the validated payload and compare decoded schemas
and rows separately when checking writer compatibility.

## Required files

- `catalog.json`, `metrics.json`, `lineage.json`, `quality.json`, `incidents.json`
- `predictions.json`, `model_report.json`
- At least one listed Markdown document under `docs/`
- `gold/matches.parquet`, `gold/team_stats.parquet`

The `metrics.json` array lists uniquely named metrics. Each definition needs a
nonblank `name`, `description`, `unit`, `table` and `formula`. The table must
appear in `catalog.json`. The validator treats formulas as documentation and
does not execute them. Use `[]` when the snapshot defines no metrics.

Each edge in `lineage.json` describes a transformation from `source` to
`target`. Both endpoints must name a catalog table or one of
`provider_api_or_replay`, `bronze_events` and `predictions`. Give each pair
one nonblank `transformation` and keep the graph acyclic. Use `[]` when no
lineage is declared. These checks cover the declared dependencies only.

In `quality.json`, each check represents a distinct failure group identified
by rule, table and severity. Its `passed` count repeats `summary.valid_events`.
Sum only the positive `failed` counts to recover `summary.quarantined`.
An empty list of checks therefore means zero quarantined observations.

Optional producer evidence includes `gold/match_history.parquet` and canonical
`bronze/events.jsonl`, also covered by checksums.

## Match meaning

Provider-scoped IDs prevent identity collisions. A match has a sport, a nonempty
competition name, source revision, two distinct teams, scheduled start, observation time, optional
completion time, status, optional scores and best-of. The producer writes UTC timestamps.
Source revision is independent of arrival order. Every canonical observation
must have a timezone and occur at or before the snapshot's `as_of` cutoff.
The manifest's `generated_at` instant must be at or after that cutoff.
Every revision in `gold/match_history.parquet` requires a timezone-aware kickoff,
even for an unfinished match.
Canonical kickoff and forecast timestamps must be strings that represent
timezone-aware instants within the UTC datetime range. Snapshot timestamp
strings parsed by `utc_time` must be exactly representable in microseconds.
Additional fractional digits are allowed only when they are zero.
UTC offsets must use whole seconds. A fractional offset such as
`-00:00:00.000001` can otherwise put a later result exactly on the cutoff.
Scheduled kickoff may be later than the cutoff. A finished match must complete
after its scheduled start and at or before its observation time. Timestamps
are compared as UTC instants. Other match statuses have no completion time.
In matches and match history, each reported score must be an integer from
0 through 50. Finished matches require both scores. Football
scores are goals. VALORANT scores are maps won, distinct from rounds, kills
and player performance. A completed VALORANT series has an odd `best_of` from 1 to 9 and exactly one
team reaches the number of maps needed to win.

Team statistics count current completed matches. Draws count in the football
win-rate denominator but not the numerator. They never occur in a completed
VALORANT series. Cancelling/correcting a match removes/replaces its contribution.
The `score_for` and `score_against` columns hold nonnegative integer totals in
each sport's scoring unit. The consumer checks those totals and the win, draw
and loss counts against finished matches grouped by sport and team ID. Every
team with a finished match must appear in the table, and the checked counts
must sum to the reported completed-match count. Each team name comes from
its latest canonical observation, including scheduled or cancelled matches.
Equal observation instants are ordered by canonical match ID.
Each team's `last_match_at` must equal its latest finished canonical match's
completion time as a UTC instant. Equivalent timezone offsets are accepted.

## Predictions

An evaluated model card reports a positive integer `train_samples` and both
validation and test results. Each split compares the model with the frequency
baseline on the same number of samples. Arena stores unweighted accuracy
without rounding. For three samples, two correct predictions give `2 / 3`,
while an accuracy of `0.5` is impossible. Any data kind declared by the
report or a sport card must match the manifest. A status-only report
remains valid when training is disabled.

Predictions identify match, sport, model, data kind, observation cutoff and feature
evidence. The evidence's `feature_cutoff` must identify the same UTC instant
as the forecast cutoff. Its `latest_result_used` is null when no result was
used, or an observation at or before that cutoff. Football classes: `a`, `b`, `draw`; VALORANT classes: `a`, `b`.
Probabilities must be a JSON object keyed by those class labels. Values must
be finite, within [0,1] and sum to one. Synthetic and real data
cannot share a training workspace. No result may be a probability fabricated by
the chatbot. Insufficient point-in-time history means unavailable.

## Publication and privacy

Publication follows a successful ingest only, builds a staging directory, then
renames it atomically before changing `LATEST`. Old snapshots stay intact.
No API token or private player identifier enters an export. API-derived runtime
files are ignored by Git. MIT covers original code and fictional fixtures, not
provider databases, logos or downloaded model weights.
