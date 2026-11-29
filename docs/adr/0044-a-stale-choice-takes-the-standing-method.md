---
status: proposed
date: 2026-11-28
deciders: repository owner (human), drafted by Claude Code
amends: 0008
---

# 0044: A stale choice of lots takes the standing method, with a warning

_This ADR adds one exception to decision 4 of [ADR 0008](0008-per-account-basis-and-identification.md): the app uses the user's selection. The rest of ADR 0008 stays in force._

## Context and Problem Statement

- **What a stored choice is:** a choice of lots for a sale, spend, gift given or movement (ADR 0008 §2), stored with the event (`storage/events.py`) and given to the lot engine as that event's picks (`services/ledger.py`).
- **What ADR 0008 §4 says:** a late choice is warned about, and the app still uses it.
- **What it doesn't cover:** a choice the engine *can't* apply. Storage checks a choice when it is made, but an edit to another event can change the lots that exist when the choice's event is reached. Then the choice may:
  - name a lot the run no longer makes;
  - name more sats than that lot still holds;
  - name lots in an account the run leaves without any (a withdrawal's choice).

  Until a choice is checked against its account when it is made (#313), it can also name another account's lot.
- **What happens without a rule:** the engine refuses such a choice (`EngineError`), and every report stops until the user chooses again.
- **The owner's decision (2026-11-28,** on PR #315's stale-choice question; recorded in PR #315's and #321's hand-offs): take the standing method for that event, and warn.

## Considered Options

1. **Stop.** The run refuses, naming the event, until the user chooses again. Nothing is figured from a choice the user didn't make, but one edit elsewhere can stop every report.
2. **Take the standing method, with a warning.** The run uses the account's standing method (FIFO if there is none) for that event, lists it as stale, and every report shows the warning.

## Decision Outcome

Chosen option: 2, the owner's decision of 2026-11-28.

- **A stale choice** is one the engine refuses for one of the reasons above: a lot the run doesn't make, more sats than that lot holds, or an account the run leaves without lots. The ledger recognises it by the engine's refusal for that event (`_STALE` in `services/ledger.py`). It drops that event's choice and runs again.
- **Only stored choices are dropped.** A refusal that is not of these kinds, or that names an event without a stored choice, still stops the run with a fixed message naming the event (T-403).
- **Still a refusal:** a movement's choice that leaves too few other sats for its fee. Its lots are still held, and taking the standing method for the whole movement would move lots other than the user's (ADR 0043). The run stops, naming the event.
- **It is listed apart:** the run keeps stale choices apart from automatic mode's unused ones (ADR 0021 §1), as `GET /api/ledger`'s `stale`.
- **Every report and export shows each stale event's warning,** as for a late choice: that the user's identification wasn't used, and which method was. This is checked when the report routes are wired (#323).
- **This is a stated tax position** (like ADR 0008's). The figures for that event are the standing method's, not the user's identification. The user can choose again, or remove the choice.

### Consequences

- **Good:** one edit elsewhere doesn't stop every report. The warning says which events need a new choice.
- **Bad:** until the user chooses again, the figures for a stale event aren't the ones the user identified. The warning is what keeps this visible, so a report without it would be wrong (#323).
- **Bad:** stale detection reads the engine's refusal text. A changed message fails safe, since the run then stops, and tests pin the patterns. A typed engine error would be sturdier.

## References

- ADR 0008 §4; ADR 0021 §1; ADR 0043
- THREAT_MODEL T-508
- #313, #323, #353; PR #315, PR #321
