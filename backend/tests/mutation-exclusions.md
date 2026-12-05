# Mutation exclusions

Equivalent mutants from `make mutation` (mutmut 3.7.0 on `coinacct/tax/` and `coinacct/doxx/`; ENGINEERING §3.4): changes no input the code accepts can tell apart from the original, with the reason for each. Every other mutant is killed by a test. The last section is a record of M4's earlier manual sample, not `mutmut` output.

- **Runs:** three full runs on 2026-12-01 (#499).
  - **The first:** 5,490 mutants: 5,128 killed, 9 timed out, 353 survived. 264 of the survivors are now killed by new tests (`tests/unit/tax/test_engine_kills_*.py`, `test_tax_kills_*.py`, `tests/unit/doxx/test_doxx_kills_*.py`), and 89 are listed below as equivalent (91 before review: see "Review").
  - **The second,** with those tests: 5,372 killed, 9 timed out, 109 survived. 86 of the survivors are the equivalents below; 23 the first run had counted killed. 15 of those are now killed by new tests, and 8 are equivalent ("Found by the second run").
  - **The third,** with a temporary directory per test run: 5,372 killed, 9 timed out, 109 survived: the 99 equivalents listed by then, and 10 more that both earlier runs had counted killed. 7 are now killed by new tests, and 3 were listed as equivalent ("Found by the third run").
- **2026-12-03, after #605 and #623:** 6,050 mutants on `tax/` and `doxx/` (`--max-children 1`, `tax/` only checked: the 810 in `doxx/` were not): of the 5,240 checked, 5,122 killed, 4 timed out, 114 survived. 80 survivors matched the equivalents listed by then, by diff; the other 38 are in "Found by the 2026-12-03 run": 15 now killed, 3 timeouts a test catches on its own, 19 equivalent (one after the engine began refusing a reused txid), and 1 timeout on every input that tells it apart.
- **2026-12-04, at 1a302cb, after #634 (M6's and M7's close):** 6,061 mutants on `tax/` and `doxx/` (`tax/` only checked: `doxx/` hasn't changed since the 2026-12-01 runs): of the 5,251 checked, 5,149 killed, 3 timed out, 99 survived. Every survivor and timeout matched one listed here, by its diff; four have new numbers after #634's change to `_receive` and `_apply_traced`. No new exclusions. The run was on the suite before PR #641's test audit (4cc584e), which deleted or merged three tests and dropped one parametrized case; each one's assertions are kept in another test (`tests/unit/tax/test_engine_kills_a_inputs.py` `test_a_blocked_self_transfer_that_names_lots_blocks_once_with_its_reason`; `tests/unit/tax/test_engine_transfers.py` `test_an_exchange_withdrawal_fee_carries_its_basis_to_the_withdrawn_coins_adr0043` and `test_any_mix_of_transfers_conserves_sats_and_basis`; `tests/unit/tax/test_engine_opening.py` `test_allocating_fewer_sats_than_held_leaves_a_placeholder_t509`; `tests/unit/tax/test_engine_wallets.py` `test_adr0041_second_example_a_transfer_carries_the_fee_basis_to_the_destination`).
- **Review (PR #529):** `_fee_onto_coins__mutmut_10`, `_11` and `_13`, listed as equivalent for the outpoints the ledger builds, aren't equivalent for every outpoint the engine accepts (any with a colon). `test_a_fragment_is_named_by_the_vout_after_its_outpoints_last_colon` kills all three, which leaves 99 equivalents.
- **Spurious kills, and their fix:** each run counted some mutants killed that no test catches when its tests are run on their own: 33 in the first run, and 15 in the second (5 of them equivalents listed here). mutmut counts any failing test run as a kill, so a test that fails intermittently during the run hides a survivor. **The cause:** mutmut's children ran pytest at once in the user's shared numbered temp root, where each run deletes the oldest directories, so one run could delete another's mid-test (reproduced with ten parallel runs: `FileNotFoundError`s and a failing test). `tests/mutation_basetemp.py`, which `mutation-pytest.ini` loads, now gives each run a directory of its own.
- **Names:** mutmut's mutant names (`<function>__mutmut_<n>`). They change when the code changes, so the next run's survivors are compared again by their diffs, not their numbers.

## `tax/engine.py`, part 1 (`_acquire` to `_mixed`)

- `_acquire__mutmut_4` (`loss_from = ""` initially): `o.lot.loss_from` is read only where the lot has a loss basis (`_left`, `_move`, `_allocation` all gate on it), and a lot without one never gains one (`_carry`, `_consolidated`, `_fifo_consolidation` only add to an existing loss basis), so the "" is never seen.
- `_acquire__mutmut_66` / `_67` / `_69` (`Lot(...)` with sats / basis / loss_basis None): the stored `o.lot`'s sats, basis and loss_basis are never read. Holdings and replaced lots come from `_left` (the `_Open`'s fields), `_split_off` overrides all three with `replace`, and `_allocation`/`_gift`/`_move`/`_alternative` read only id, account, acquired, always_long, loss_from and unknown_basis (checked by grepping every `.lot.` access).
- `_allocation__mutmut_10` (`loss is not None and` -> `or` `lot.loss_from is not None`): loss is None only when the lot's loss basis is None, and every Lot carries a loss_from exactly when its loss basis is set (acquisition, opening, `_move`, `_split_off`, placeholders and created lots). A loss basis never becomes None while sats remain (the opening sets sats to 0 at the same time), so `loss is None` implies `loss_from is None`.
- `_alternative__mutmut_80` (`sum(..., ZERO)` -> `sum(...)`): it runs only when `orphans` is non-empty, and `0 + Decimal("x.yz")` is the same Decimal as `ZERO + Decimal("x.yz")`, which then goes through `add`.
- `_arrivals__mutmut_16` / `_18` (`named.get(p.lot, 0)` -> default None): the result's only user, `_transfer`, tests `arrive` for truth (`if arrive and ...`, `elif arrive`), and None and 0 are both falsy and fall to the all-fee branch.
- `_carry__mutmut_26` (range stop -1 -> -2): the search always finds `moved.into` before index 0 is passed, since every Moved passed to `_carry` was appended to `self._moves` by `_move`; the extra index -1 is never reached.
- `_choose__mutmut_22` / `_32` (the replay's on-time choice returns missing 1 instead of 0): this branch runs only in the replay (`self._replay`). There `missing` only appends a MissingLots to the replay's own `_blocking`, which is never put in a Result. Picks, sats held and lots are unchanged, so `_follow`'s checks and every judged choice are the same.
- `_consolidated__mutmut_5` (`pending.get(k.lot, 0)` -> `pending.get(None, 0)`): tracing merges the spent fragments per lot before it takes the fee (`tracing._merged`), so each lot appears in at most one FeeCarry and `pending.get(k.lot, 0)` is always 0 there.
- `_consolidated__mutmut_24` (`continue` -> `break` after an own unsplit fragment): only the last fee part can share its lot with the change, since the stream takes lots oldest first and every earlier fee part is used up. So the carry that reaches `continue` is always the last one, and `break` skips nothing.
- `_consolidated__mutmut_68` (`same and loss is not None` -> `same and loss is None`): with `same` and a loss basis, `_lower(basis, loss)` is `min(basis, loss)` = loss, because a loss share never exceeds the gain share (`share` is monotonic and `_take`/`_split` cap the remaining loss basis at the gain basis). With `same` and no loss, entry.loss_basis is None (the entry is the same lot or its split-off), so the branch isn't reached.
- `_dispose__mutmut_18` (`apply=False` -> `apply=None`): `_split` only tests `if apply:`, and None is falsy like False.
- `_fee_onto_coins__mutmut_45` (`held.get(op, {})` -> `held.get(op, None)`): `order` is the transfer's linked outpoints, and `_link` returned True only after `held.setdefault(c.outpoint, {})` for every one, so `op` is always in `held`.
- `_fifo_consolidation__mutmut_10` (`continue` -> `break`): FIFO picks take each lot whole except the last (`take = min(o.sats, left)`), so only the last pick can leave sats in its lot, and nothing follows it.
- `_fifo_consolidation__mutmut_23` (`self._open.get(account, [])` -> `.get(account)`): the loop runs only for picks `_standing` found in `self._open[account]`, so the account is always a key.
- `_fifo_disposal__mutmut_7` (`missing > fee` -> `>=`): differs only when missing == fee. With 0 == 0, or with equal positive values, the standing picks cover exactly `d.sats` with no fee lots. `_dispose(d, untraced=True)` then takes the same FIFO picks with no missing sats and no late check (a wallet's leaving event chooses no lots), and gives the same allocations or gift records as `_traced_disposal` with empty `fees`.
- `_fifo_disposal__mutmut_23` / `_32` (`leave.get(pick.lot, 0)` / `fees.get(pick.lot, 0)` -> `.get(None, 0)`): `_standing` yields each lot at most once, so both gets always return 0.
- `_in_fifo_order__mutmut_4` / `_6` (`.get(account, [])` -> `.get(account, None)` / `.get(account)`): every caller passes non-empty picks naming lots the account holds (traced disposals and transfers, checked picks, the replay's standing picks for an account `_follow` keeps equal in sats), so the account is always a key.
- `_insert__mutmut_2` (the message of "lot exists already" -> None): unreachable through `run`. Engine-built ids are unique by construction: event ids are unique and can't contain "@" or "#", `lot@event`, `lot@tx#vout`, `event@i`, `event@@unrecorded` and `event@@placeholder` all embed a unique event id, and `fragment()` checks `new not in self._lots` first. It still raises an EngineError either way; only the unreachable message differs.
- `_insert__mutmut_31` / `_35` (`self._first.get(account, 0)` -> `.get(None, 0)` / `.get(account, 1)`): `_first` is only where `_standing` starts scanning, and `_standing` skips used-up lots itself. Mutant 31 always gives 0, which scans from the start with the same result. Mutant 35 changes only a new account's default, where `at` is 0 anyway, so `min(1, 0) == min(0, 0)`.
- `_link__mutmut_4` (`if not coins: return False` -> True): `_acquire` ignores the result, and `_transfer` calls `_link` only when `t.coins` is non-empty (`if t.coins and self._link(...)`).
- `_link__mutmut_84` (`on.get(lot, 0)` -> `on.get(None, 0)`): within one call each lot id appears once in `lots` (one acquisition lot, or distinct moved `into` ids), and a coin can't already hold this event's lot from an earlier event, since an outpoint is linked once per event. So the get always returns 0.

## `tax/engine.py`, part 2 (`_move` to `_traced_transfer`)

The `Lot` record inside an `_Open` (`o.lot`) is never read for its `sats`, `basis` or `loss_basis`:
- `_left` takes those from the `_Open` itself.
- `_allocation`, `_gift` and `_move` read only id, account, acquired, always_long, loss_from and unknown_basis.
- `_split_off` replaces all three.
- Only the lots in `_allocated`, `_replaced`, `_placeholders` and `_created` are exposed or summed, and none of them is a moved or split-off record.

This covers the first eight rows below.

| Mutant | Change | Why no behaviour changes |
|---|---|---|
| _move_15 | moved Lot record `sats` → None | the record's sats are never read (above) |
| _move_16 | moved Lot record `basis` → None | same |
| _move_18 | moved Lot record `loss_basis` → None | same (allocation uses `loss_from` and the `_Open`'s loss basis) |
| _split_off_10, 15 | split-off record `sats` None / the original's | same |
| _split_off_11, 16 | split-off record `basis` None / the original's | same |
| _split_off_12, 17 | split-off record `loss_basis` None / the original's | same |
| _oldest_key_4 | `split("@")` without maxsplit | `[0]` is the same whatever maxsplit is |
| _oldest_key_7 | maxsplit=2 | same |
| _opening_31 | `.get(account, None)` | unreachable: an account with no `_open` entry holds 0, so `e.sats > held` returns first (sats ≥ 1) |
| _opening_33 | `.get(account)` | same as 31 |
| _opening_47, 50, 51 | zip `strict` None / omitted / False | `_checked_opening` builds `bases` with exactly one entry per lot, so the lengths always match |
| _opening_56 | `_usd(lot.loss_basis, None)` | only changes an error message, but `_checked_opening` already ran `_usd(lot.loss_basis, e.id)` on every loss basis, so it can't raise here |
| _opening_129, 140 | opening placeholder `gift` None / True | `gift` is read only by `_allocation` (unknown_basis is checked first, and always_long is False, so `inherited` is False) and by `_replaced_places`. The latter needs a later opening allocation, which can't follow: the placeholder is made on 2025-01-01, and any later event that moves it is a 2025 event, so no opening can come after it. |
| _opening_groups_7, 11 | zip `strict` None / False | `_allocated`/`_allocated_places` and `_replaced`/`_replaced_places` are always appended together |
| _split_34 | `or` → `and` in `loss_rest` | `loss` is None exactly when `loss_left` is None, so both conditions agree |
| _standing_7 | `_first.get(None, 0)` | the scan starts at 0. Lots before `_first` all hold 0 sats (sats only ever decrease, and `_insert` lowers `_first`), so the while loop and `take > 0` skip them. Only speed changes. |
| _standing_11 | default 1 | `_first` lacks an account only while it has no lots, so the range is empty. `_insert` then sets `min(1, 0) = 0`. |
| _standing_24 | `range(len(lots))` | same as 7: earlier lots hold 0 sats and are skipped |
| _take_23 | `or` → `and` | `loss` is None exactly when `o.loss_basis` is None |
| _traced_transfer_15 | `Pick(lot, None)` | `_in_fifo_order` sorts by lot only, and the loop reads only `pick.lot` |
| _traced_transfer_27, 32 | `arrive=None` / omitted | `_move` treats None as `arrive = sats = n`, the same as `arrive=n` |

Count: 3 + 6 + 2 + 2 + 3 + 1 + 2 + 2 + 1 + 3 + 1 + 3 = 29.

## `tax/engine.py`, part 3 (`_transfer` onwards)

Those marked (*) were also run against the new tests, which they survive, as expected.

- **xǁ_Engineǁ_transfer__mutmut_59** (*): `_move(t, lot, arrive, arrive=arrive)` becomes `arrive=None`. `sats` is already `arrive`, and `_move` treats `arrive=None` as `sats`. So the sats that arrive and `sats - arriving` are the same either way.
- **xǁ_Engineǁ_transfer__mutmut_63** (*): the `arrive=` argument is dropped. This is the same as `arrive=None`, so the reason above applies.
- **xǁ_Engineǁ_untrace__mutmut_60** (*): `out - fee > 0` becomes `out + fee > 0`. `fee` is `max(0, min(x, out))` or 0, so `out - fee >= 0` whenever `out >= 0`. When `out < 0`, `fee` is 0 and both forms are false. The two forms differ only when `out - fee == 0`, and then `_standing(c.account, 0)` returns no picks, so nothing is taken. Its only side effect is moving the `_first` scan index past lots that are used up, and that is an optimisation only.
- **xǁ_Engineǁ_untrace__mutmut_61** (*): `> 0` becomes `>= 0`. This adds only the case `out - fee == 0`, which calls `_standing(..., 0)`. That returns no picks, so nothing changes.
- **xǁ_Engineǁ_with_fee__mutmut_5** (`.get(t.account, None)`) and **_7** (`.get(t.account)`): `_with_fee` is reached only from `_checked_picks`, after at least one pick has been checked as a lot held in `t.account` (chosen sats are `d.sats - fee > 0`). So `self._open[t.account]` always exists and the default is never used.
- **x__merged__mutmut_3** (`get(...) - p.sats`), **_4** (`get(None, 0)`) and **_8** (default 1): `_merged` is only compared, as `_merged(picks) != _merged(standing)`. Both lists have each lot at most once: `_checked_picks` and `_with_fee` build them from a dict, and `_standing` takes each lot once. So `get` always returns the default. Negating the value, ignoring the key, or adding 1 maps both sides the same one-to-one way, so their equality never changes.
- **x__orphans_fee__mutmut_10**: the `ZERO` start is dropped from `sum`. Every caller passes a non-empty list: `if orphans:` in `_transfer` (twice), and the dict values in `_traced_transfer` are built by `append`. So the sum starts `0 + Decimal`, which gives the same value as `ZERO + Decimal`. All amounts are cents, so the exponent ends at -2 either way, and it runs inside `localcontext(CONTEXT)`, so the addition is exact.
- **x__checked_place__mutmut_36**: `rank = -1` becomes `-2` for a WalletTx. The rank is only compared inside `(height, position, rank)` keys, against a Received's rank (`>= 0`) or another WalletTx's (the same constant). Both -1 and -2 sort below every valid rank and equal each other, so no comparison changes. The key is not used anywhere else.
- **x__checked_wallet_tx__mutmut_10, _11 and _15** (*) (`or` to `and` mixes in the tuple/inputs check, and the message becomes `None`): this line can't be reached. `run` calls `_check_shape(event)`, which has exactly the same condition and message, on every WalletTx before `_apply`, and `_checked_wallet_tx` is reached only from `_wallet_tx` through `_apply`. The replay applies only events the real run accepted.

## `doxx/engine.py` and `doxx/cospend.py`

- **engine.x__fixpoint__mutmut_23**: `state.changed = False` becomes `None`. Only `while state.changed` reads it, and None and False are both falsy.
- **engine.x__reuse__mutmut_17**: `[:2]` becomes `[:3]` (the best holders kept per entity). Only `next(h for h in best if h[3] != c)` reads the list. A coin appears once per address list, so the first or second entry always answers, and a third is never reached.
- **engine.x__cluster__mutmut_3, _5**: `by_address.get(a, ())` becomes `.get(a, None)` or `.get(a)`. Cluster members are addresses of owned inputs, and `_State` puts every owned coin's address in `by_address`, so the default is never used.
- **engine.x__cluster__mutmut_22**: `mine < held[a]` becomes `<=`. `mine` ends with `_key(c)`, which is unique per coin (each outpoint is a validated, canonical txid:vout, so `_key` is injective), and each coin is visited once per address. Two holders are never equal.
- **engine.xǁ_Stateǁ__init____mutmut_6**: `c.owned and c.outpoint not in owned` becomes `c.owned or ...`. Third parties' coins go into `owned` and `by_address`. But no rule gives a third party's coin a tag: paid_to and forward check `.owned`; received and override facts are checked against `doxx()`'s own owned set; and every address has one owner (`_check_owners`), so cluster and reuse never reach such a coin. An owned coin seen twice gets appended twice to `by_address`. Then reuse's top two can be [c, c], but only when c is the strongest holder. Other coins still get c, and c gains nothing from a holder that is no stronger (`give` replaces only a strictly stronger tag). Duplicate gives in the cluster rule do nothing.
- **engine.xǁ_Stateǁ__init____mutmut_14**: `address_of[...] = c.address` becomes `None`. Nothing reads `address_of` (grep: it is only written).
- **engine.xǁ_Stateǁ__init____mutmut_15**: the initial `changed = True` becomes `None`. Every seed or paid_to tag calls `give`, which sets `changed = True`. With no tag given, the rules have nothing to spread, so skipping the loop gives the same empty result.
- **engine.x__clusters__mutmut_42, _46**: `groups.setdefault(find(a))` becomes the key None (or `find(None)`, which returns None). All clusters merge into one group. The BFS moves only along co-spend edges, so components stay separate. Within each component, the FIFO order of its nodes is unchanged when other components' nodes are interleaved. `_holding` and `give` for an entity touch only that component's coins. So every tag, txid and source stays the same.
- **engine.x__clusters__mutmut_47**: `len(g) > 1` becomes `>= 1`. Every address in `parent` comes from a co-spend of at least two addresses that `find` unites, so every group has at least two members.
- **engine.x__key__mutmut_9**: the sort key `-1` for a malformed outpoint becomes `-2`. Both sort below every real vout (0 or more). Two malformed outpoints with the same first key element are the same string, so their order doesn't change.
- **engine.x__vout__mutmut_20**: `len(vout) > 10` becomes `> 11`. An 11-digit vout with no leading zero is at least 10^10, above MAX_VOUT, so `int(vout) > MAX_VOUT` still rejects it. 11 digits is far below int()'s digit limit.

## `tax/tracing.py`, `tax/reports.py` and `tax/rules/`

- `reports.x__check_overrides__mutmut_18`: `chosen in "ABCDEF"` -> `chosen in "XXABCDEFXX"`. The line above
  already raised unless `chosen` is one of the single letters in BOXES ("A".."L"); no box letter is "X" and a
  single letter is a substring of either string exactly when it is one of A-F.
- `reports.x__totals__mutmut_7`: the default `Total(r.box, ...)` -> `Total(None, ...)`. Only the default's
  rows/proceeds/basis/gain are read; the stored Total is rebuilt with `r.box`, so the default's box is never seen.
- `reports.x__unrealized__mutmut_3`: `value >= basis` -> `value > basis`. Differs only at `value == basis`
  with a loss basis: the original returns `value - basis` = 0.00, the mutant falls through; since the engine
  keeps `loss_basis <= basis` (set only when FMV < basis, opening allocations refuse loss >= basis, fee
  carries add `_lower(...)` to the loss side, splits cap the rest with `min(...)`), `value < loss_basis` is
  false and it returns ZERO = 0.00. Same value.
- `reports.x__unrealized__mutmut_8`: `value < loss_basis` -> `value <= loss_basis`. At `value == loss_basis`
  the mutant returns `value - loss_basis` = 0.00 instead of ZERO = 0.00 (both cent amounts, so equal Decimals).
- `reports.x__of__mutmut_6`: `sort(key=lambda e: e[0])` -> `sort(key=None)`. The entries are
  `(position, record)` with positions unique (enumerate), so tuple comparison is decided by the position and
  never compares records: same order.

## Found by the second run (2026-12-01 #2)

The first run counted these as killed, but the unit tests don't catch them: its kill was spurious (see "Spurious kills" above). The second run found 23 such mutants: 15 are now killed by `tests/unit/tax/test_engine_kills_d_*.py` and `test_tax_kills_d_*.py`, and these 8 are equivalent.

- engine.xǁ_Engineǁ_apply_traced__mutmut_26 (`account == c.account and v not in paid` -> `or`): every traced output is either paid (event == leaving.id), and then owned by the leaving's other account or by nobody (`tracing._owner_fits`; never c.account), or is change, which tracing lets through only when owned by tx.account (any other unpaid output blocks as `unclassified_output`, an event other than the leaving's raises). So `account == c.account` holds exactly when `v not in paid`, and `and`/`or` agree.
- engine.xǁ_Engineǁ_checked_picks__mutmut_30 (`else 0` -> `else 1` for a Disposal's fee): the fee is read only in `isinstance(d, Transfer) and ...`, which is False for a Disposal whatever the fee.
- engine.xǁ_Engineǁ_consolidated__mutmut_67 (`same and loss is not None` -> `same or loss is not None`): differs only (a) when `same` and loss is None, but then the entry is the fee's own lot (or its split-off), whose loss basis is None, so the `if entry.loss_basis is not None` branch isn't reached; and (b) when not `same` with a loss, where the mutant adds `loss` instead of `_lower(basis, loss) = min(basis, loss)`, which is `loss` because a loss share never exceeds the gain share (the invariant loss_basis <= basis, as in the existing `_consolidated__mutmut_68` entry).
- engine.xǁ_Engineǁ_fee_onto_coins__mutmut_47 (`held.get(op, {})` -> `held.get(op)`): same as the listed `_45`: every `op` in `order` was `setdefault` into `held` by `_link` before `_fee_onto_coins` runs, so the default is never used.
- engine.xǁ_Engineǁ_fifo_consolidation__mutmut_21 (`self._open.get(account, [])` -> `.get(account, None)`): same as the listed `_23`: the loop body runs only for picks `_standing` found in `self._open[account]`, so the account is a key.
- engine.xǁ_Engineǁrun__mutmut_16 (`in_2025 = False` -> `None`): only read for truth (`... and in_2025`) and in `in_2025 = in_2025 or (...)`, where `None or x` is `x` and `False or x` is `x`; it never leaves `run`.
- engine.xǁ_Engineǁ_traced_transfer__mutmut_18 (`Pick(lot, 0)` -> `Pick(lot, 1)`): like the listed `_15`: `_in_fifo_order` sorts by the lot's place only, and the loop reads only `pick.lot`.
- tracing.x__unsupported_outputs__mutmut_69 (`_owner_fits(o, tx.leaving, tx.account)` -> `..., None)`): `account` is read only in `leaving.account != account` for a deposit or transfer, and `_check` has already required such a leaving's account to be a non-empty name different from tx.account. So both `!= tx.account` and `!= None` are True.

## Found by the third run (2026-12-01 #3)

The first run with a temporary directory per test run (`tests/mutation_basetemp.py`). 10 survivors weren't listed: both earlier runs had counted them killed, spuriously. 7 are now killed by `tests/unit/tax/test_engine_kills_e_checks.py` and `test_tax_kills_e_refusals.py`, and these 2 are equivalent (a third, `_fee_onto_coins_11`, is now killed; see "Review" above).

- doxx.engine.xǁ_Stateǁ__init____mutmut_16 (`self.changed = True` -> `False`): the same as the listed `_15` (-> None; both falsy). Every seed or paid_to tag goes through `give`, which sets `changed = True`; `_forward`, `_reuse` and `_cluster` only spread tags already in `state.tags`, so with no tag given the loop has nothing to do and the result (empty tags) is the same.
- engine.xǁ_Engineǁ_opening_groups__mutmut_10 (`zip(..., strict=True)` -> `zip(...)` without strict): the same as the listed `_7`/`_11`: `_allocated`/`_allocated_places` and `_replaced`/`_replaced_places` are always appended together (in `_opening`), so the lengths are always equal.

## Found by the 2026-12-03 run (after #605, #623)

The full run on `tax/` at f56d4b4. 80 of its 114 survivors matched the entries above by diff. Of the other 38 (34 survivors and the 4 timeouts):

- 15 are now killed by `tests/unit/tax/test_engine_kills_f_opening.py` and `test_tax_kills_f_holdings.py`: `reports.x_holdings_100`, `_opening_traced_31`, `_43`, `_47`, `_fill_52`, `_53`, `_55`, `_56`, `_67`, `_75`, `_78`, `_85`, `_87`, `_split_twins_19` and `_spend_unlinked_8`.
- 3 still time out in a run, though a test fails on each at once when run alone: `_fill_13` (`while room and queue` -> `or`) and `_link_69` (`while need and queue` -> `or`) raise an `IndexError` once the lots run out with room left, in `test_an_opening_placeholder_is_an_unknown_basis_lot_of_the_wallet_from_the_opening_day` and `test_a_withdrawal_short_of_lots_links_only_the_sats_it_moved`; `_fill_39` (`n == take` -> `!=`) drops the rest of a lot that a coin's room cut short, in `test_one_allocated_lot_fills_each_coin_in_turn_until_its_sats_run_out`. mutmut runs the fastest tests first and stops at the first failure, and the earlier tests that hang on these mutants (a coin's room used up with lots left, or a lot used up exactly) can come first.
- 19 are equivalent (below), and `_standing_16` is a timeout on every input that tells it apart (at the end).

- engine.xǁ_Engineǁ__init____mutmut_46 (`self._chain_runs = 0` -> `1`), engine.xǁ_Engineǁ_receive__mutmut_26 and engine.xǁ_Engineǁ_apply_traced__mutmut_48 (`self._chain_runs += 1` -> `+= 2`): `_chain_runs` is read only into `_arrived`'s `(run, rank)` keys, and `_arrived` is read only as `_fill`'s sort key and for membership in `_receive`, which the values don't affect. A different start, or a step of 2, keeps the run numbers strictly increasing in the same event order, so every comparison, and the coins' order, is the same. The replay's engine counts on its own and is never compared with the real run's numbers.
- engine.xǁ_Engineǁ_opening_traced__mutmut_20 / _22 (`self._open.get(e.account, [])` -> `.get(e.account, None)` / `.get(e.account)`): unreachable with the default. Every lot on a wallet's coins was put in `_open[account]` by `_insert` first (acquisitions, moves, placeholders, the allocation's lots), and keys never leave `_open`. With no `_open` entry the coins hold no lots, so `kept` is empty and `replaceable` is 0, and `e.sats > replaceable` returns first (every lot's sats are at least 1, `_checked_opening`).
- engine.xǁ_Engineǁ_opening_traced__mutmut_78 (`self._recorded.add(e.account)` -> `.add(None)`): `_recorded` is read only in `_unrecorded_if_needed`, for a transfer of kind `withdrawal`, and such a transfer's account is never a coin-traced wallet: a plain transfer from a wallet raises (`_check_plain_transfer`), a wallet's leaving transfer is a deposit or a self-transfer (`_checked_event`), and `_mixed` re-runs only transfers from accounts that aren't wallets. `e.account` here is always a wallet, so whether it is in `_recorded` is never read.
- engine.xǁ_Engineǁ_allocate__mutmut_8 / _11 / _12 (`zip(..., strict=True)` -> `strict=None` / omitted / `False`): the same as the listed `_opening_47` / `_50` / `_51`, now in the shared `_allocate`: both callers pass `_checked_opening`'s bases, one per lot, so the lengths always match.
- engine.xǁ_Engineǁ_allocate__mutmut_17 (`_usd(lot.loss_basis, e.id)` -> `_usd(lot.loss_basis, None)`): the same as the listed `_opening_56`: `_checked_opening` already ran `_usd(lot.loss_basis, e.id)` on every loss basis, so it can't raise here, and only its message would differ.
- engine.xǁ_Engineǁ_fill__mutmut_28 (`coin.get(lot_id, 0) + take` -> `coin.get(None, 0) + take`): the lots `_fill` places are the allocation's own, `open@1`, `open@2` and so on, made by `_allocate` just before (`_insert` refuses an id that exists). No coin holds them before `_fill`, and within one coin each lot is placed once: the loop moves to the next lot only once one is used up, and leaves the coin once its room is. So the get always returns the default, 0.
- engine.xǁ_Engineǁ_fill__mutmut_76 / _86 (the placeholder's `_Open` `gift` `False` -> `None` / `True`): as the listed `_opening_129` / `_140` for the account path's placeholder. `gift` is read by `_allocation` (where the placeholder's unknown basis is checked first, and `inherited` needs `always_long`, False), by `_replaced_places` (which needs a later opening allocation: none can come, since the placeholder is made on 2025-01-01, and moving it is a 2025 event, after which no opening is accepted) and is copied by `_move` and `_split_off` to lots that have the same two readers.
- engine.xǁ_Engineǁ_receive__mutmut_81 (`drawn.get(lot, 0) + take` -> `drawn.get(None, 0) + take`): `drawn` is `_unlinked[account][outpoint]`, which is empty here. Its only other entries are the outputs of traced wallet transactions, set when their lots add up to their value; a coin's lots are only reduced in `_opening_traced`, which clears `_unlinked` at the same time (an untraced wallet's coin records are dropped whole, and `_receive` returns before the draws for it). A spent coin's entry leaves with it, and receiving a spent coin raises. So a coin with an entry is fully covered, and `_receive` returns at `need <= 0` before the draws. Within the loop `_pool` lists each lot once, so each get returns 0.
- engine.xǁ_Engineǁ_consolidated__mutmut_101 / _102 (`same and loss is not None` -> `same or loss is not None` / `same and loss is None`): the listed `_consolidated_67` and `_68`, renumbered: the same changes to the same line, for the same reasons.
- engine.x__unlinked_out__mutmut_15 (`linked.get(lot, 0) + n` -> `linked.get(lot, 1) + n` for the fee's lots): the default is used only for a lot on none of the leaving or change outputs. Then the extra sat changes only `place(fee)` for that lot, whose result is thrown away, and no later `place` sees that lot, so every output's drawn sats are the same.
- reports.x__movement__mutmut_109 (`fees=_of(index.fees, (e.id,))` dropped for a disposal or transfer): it is always empty. `audit_trail` builds a movement for the run's top-level events only, and the engine records a `FeeBasis` only under a wallet transaction's id (`_consolidated`, `_fifo_consolidation`) or a wallet transaction's leaving event's (a gift's, `_traced_disposal`, reached from `_apply_traced` and `_untrace`). Event ids are unique across both (`run` and `_wallet_tx` share `_seen`), so no top-level disposal or transfer has one.
- engine.xǁ_Engineǁ_split_twins__mutmut_13 (`self._uneven.get(f"{txid}:{v}", frozenset())` -> `.get(None, frozenset())` for a transaction's own uneven twins): the entry exists already only when an earlier transaction made a coin with the same txid. `_apply_traced` now refuses a wallet transaction whose outputs are known already (`_values`: a link, a receipt or a wallet transaction named them) (a wallet transaction's txid commits to the coins it spends, which are spent once; `test_a_wallet_tx_reusing_the_txid_of_coins_that_arrived_is_refused`), so every `get` here returns the default, and `.get(None, frozenset())` returns it too (no key is None).

Not equivalent, and not killed (a timeout):

- engine.xǁ_Engineǁ_standing__mutmut_16 (`first += 1` -> `first = 1`): with two or more used-up lots at the start of an account's FIFO order, the scan loops forever; with fewer, `first` ends where it would anyway. Every input that tells it apart hangs, so the run counts it a timeout, never a kill.

## The manual sample of `doxx/engine.py` (PR #492, before `mutmut`)

Two hand-made mutants from M4's manual sample of `doxx/`, which `mutmut` doesn't generate in this form. They're kept as a record of what that sample found.

- **E5, `_reuse`:** `next((h for h in best if h[3] != c), None)` → the first of `best`, even when it is `c` itself.
  - **Why it's equivalent:** when `c` is its own best holder, the mutant makes `c` give the entity to itself, at the rank of the tag `c` already holds. `give` never replaces a tag with an equal one, so the result is the same.
- **E7, `_clusters`:** `if len(at) < 2:` → `if len(at) < 1:`.
  - **Why it's equivalent:** a transaction with one address then reaches the join step, but has nothing to join it to (`find` is never called). `_cluster` skips its only address, which is already `reached`. Only the running time changes.
