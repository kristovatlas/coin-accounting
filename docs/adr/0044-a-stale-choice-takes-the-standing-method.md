---
status: proposed
date: 2026-11-28
deciders: repository owner (human), drafted by Claude Code
amends: 0008, 0021, 0040
---

# 0044: A stored choice of lots the engine can't apply takes FIFO or the standing order, with a warning

_This ADR adds one exception to the rule that the app uses the user's selection: [ADR 0008](0008-per-account-basis-and-identification.md) decisions 3 and 4, as amended by [ADR 0021](0021-standing-method-automatic.md) and [ADR 0040](0040-late-choices-judged-against-a-full-replay.md). The exception holds whether or not the selection was late. The rest of those ADRs stays in force._

## Context and Problem Statement

- **What a stored choice is:** the user's choice of lots for a sale, spend, gift given or movement, with when it was made (ADR 0008 decision 3). It is stored with the event (`storage/events.py`) and given to the lot engine as that event's picks (`services/ledger.py`).
- **What ADR 0008 and ADR 0040 say:** a late choice is warned about, judged against a replay without the late choices, and the app still uses it.
- **What they don't cover:** a choice the engine *can't* apply. It can be one that:
  - names a lot the run hasn't made by that event, or made in another account;
  - names more sats than that lot holds;
  - names lots in an account without lots (a withdrawal's choice). In the engine, an **account without lots** is one whose buys were never entered: it never received recorded lots, and holds none.
- **How a choice gets there:**
  - **An edit elsewhere,** which changes the lots that exist when the choice's event is reached.
  - **From the moment it is saved,** because storage doesn't check a choice against the lots the run holds. Besides form and dating rules, storage checks a choice against its event for these, among others:
    - only a disposal or a movement chooses lots;
    - a withdrawal with a stored basis for unrecorded sats chooses none;
    - the chosen sats cover the event's sats, or a movement's sats less its fee;
    - each lot is named once;
    - the stored event each lot starts from exists;
    - an event with a choice keeps its account and moment, and a movement whose lots another choice names can't be changed or cleared.

    So a choice that never named a real lot, or that names another account's lot, is accepted when written, and can't be applied from the start. Checking a choice against what its account holds when it is made is #313.
  - **Outside the app:** a stored choice changed by something other than the app so that it is well formed but can't be applied, for one of the reasons above, is treated the same way. It is listed as stale, not refused as damaged (T-408 refuses only a malformed row). A choice changed outside the app that can still be applied is simply used, and nothing shows it. One that leaves a movement too few other sats for its fee still stops the run (see "Still refusals").
  - **An earlier stale choice:** the FIFO taken for a dropped choice can use lots that a later choice names, so that choice goes stale too, and is listed the same way. One bad choice can so replace several of the user's identifications.
- **What happens without a rule:** the engine refuses such a choice (`EngineError`), and every report stops until the user chooses again.
- **The owner's decision:** the question was raised in PR #315's and #321's hand-offs and on #323. The owner decided on 2026-11-28 to take the standing method for that event, with a warning, rather than block reports. That is recorded on #323, the one written record. The same day, the owner had PR #321 merged as is, and asked for this ADR.

## Considered Options

1. **Stop.** The run refuses, naming the event, until the user chooses again. Nothing is figured from a choice the user didn't make, but one bad choice stops every report.
2. **Take the method the account would use with no choice, with a warning.** The run lists the event as stale, and every report shows the warning.

## Decision Outcome

Chosen option: 2, the owner's decision of 2026-11-28.

- **A stale choice** is one the engine refuses for one of the reasons above. The ledger recognises it by the engine's refusal for that event (`_STALE` in `services/ledger.py`), drops that event's choice, and runs again. This covers both a choice an edit made stale and one that was never valid (until #313).
- **The method used instead:**
  - **The account's standing order, if it is FIFO.**
  - **FIFO otherwise,** including an account whose standing order is specific identification: the ledger passes only a FIFO standing order to the engine, and FIFO is the statutory fallback (Treas. Reg. §1.1012-1(j)). Today, every stale choice that has lots to take is therefore figured by FIFO.
  - **Where FIFO can't cover the event's sats,** for example in an account whose lots are used up, the shortfall blocks reports as missing lots (T-509), as for any event without a choice. This holds for a sale, spend, gift or movement.
  - **A withdrawal's stale choice in an account without lots** has no lots to take. Its sats become a lot for unrecorded sats (ADR 0009). The withdrawal has no stored basis for them (storage refuses a choice on one that has), so the lot's basis is unknown, and it **blocks reports** until the user gives it (T-509).
  - **Reports and exports must name the method used** in the warning (#323). `GET /api/ledger`'s `stale` lists only the events today.
- **The late-choice rules don't apply to it.** A dropped choice is gone from both the real run and ADR 0040's replay. So a stale choice is never also warned about as late, and its stale warning is the only one.
- **Only stored choices are dropped, and each one once.** These still stop the run, with a fixed message that names at most the event (T-403):
  - a refusal that is not of these kinds;
  - a refusal that names an event without a stored choice;
  - a second refusal for an event whose choice was already dropped.
- **Still refusals, on purpose:**
  - **A movement's choice that leaves too few other sats for its fee.** Its lots are still held, and FIFO for the whole movement would move lots other than the user's (ADR 0043).
  - **A withdrawal's stored basis for unrecorded sats, in an account that isn't one without lots** (it has had recorded lots, or still holds some). That basis is the event's own data, not a choice.
- **It is listed apart:** the run keeps stale choices apart from automatic mode's unused ones (ADR 0021 §1), as `GET /api/ledger`'s `stale`.
- **Every report and export shows each stale event's warning:** that the user's identification wasn't used, and which method was. This is checked when the report routes are wired (#323).
- **This is a stated tax position** (like ADR 0008's). The figures for that event aren't the user's identification. The user can choose again, or remove the choice.

### Consequences

- **Good:** a bad or stale choice no longer stops the run. The event is figured without it, though the run's other blocking conditions still apply. A shortfall FIFO can't cover blocks as missing lots. A withdrawal's, in an account without lots, leaves a lot of unknown basis, which blocks until the user gives it. The warning says which events need a new choice.
- **Bad:** until the user chooses again, the figures for a stale event aren't the ones the user identified. A choice that was never valid is saved without complaint, and one changed outside the app so that it can't be applied isn't refused as damaged: both only show up as stale. A dropped choice's FIFO can make later choices stale too, and the list doesn't say which choice was the cause. The warning is what keeps this visible, so a report without it would be wrong (#323). #313 would refuse a bad choice when it is made. The app's own edits to choices are in the change log, but an edit made outside the app writes no log row and goes undetected. The planned tamper evidence for the log (T-408) wouldn't catch it either, since it checks only the log's own rows.
- **Bad:** stale detection reads the engine's refusal text. A changed message fails safe, because the run then stops, and tests pin the patterns. A typed engine error would be sturdier.

## References

- ADR 0008 decisions 3 and 4; ADR 0009; ADR 0021 §1, §2; ADR 0040; ADR 0043
- THREAT_MODEL T-408, T-508, T-509
- Treas. Reg. §1.1012-1(j)
- #313, #322, #323 (the owner's decision), #353; PR #315, PR #321
