# Using coin-accounting

This guide walks through the main workflow: getting your history in, tagging who owns what, seeing which of your coins are linked to which identity-knowing party, and capital gains. It assumes the app is set up and running ([`SETUP.md`](SETUP.md)).

Each section says what to do, **what you should see**, and **what would be wrong**. The last part is there for testing: if you see it, report it as described in [`RELEASE.md`](RELEASE.md#reporting-a-problem-without-real-data).

## The screen

At the top are the connection status ("Connected to Bitcoin Core (main)." or "Offline mode:" with the reasons) and **Quit**. Below them is a row of tabs, one per view: **Holdings**, **Import**, **Events**, **Graph** (the transaction graph), **Coin tracing**, **Sell planner**, **Reports** and **Prices**. Click a tab to show its view; the arrow keys move between tabs too (Home and End go to the first and last). Switching tabs keeps what you typed and lets running jobs carry on, and the app remembers the open tab when you reload. Most views load once and have their own **Refresh** button. After a change in one view, press Refresh in another to see its effect there. **Import** has no Refresh: after adding an exchange under Events, reload the browser tab (the session survives a reload) to see it in Import's Owner list.

A few terms used throughout:

- **Address, output, coin.** A transaction pays bitcoin to *outputs*, each locked to an address. An unspent output is a *coin* (also called a UTXO).
- **Wallet** (in this app): one of your self-custody accounts, the coins you hold yourself. Its coins are counted together for tax.
- **Exchange account:** an account at an exchange, which holds coins for you (custodial).
- **Owner** (also *entity*): who an address belongs to: you, or someone else, such as an exchange.
- **Lot:** a batch of bitcoin acquired at one time, with its *basis* (what it cost, in USD) and its acquisition date.

## 1. Getting your history in

### Wallets and addresses (Import tab)

1. Under **Into**, keep **Owner** set to **Me**. Type a name in **New wallet name** and click **Add wallet**. Make one wallet per self-custody wallet you want counted separately. Once you have wallets, choose the one to import into in the wallet list under **Into**, and check it before every import: imported addresses can't be moved to another wallet later.
2. Optionally, under **Wallet clients**, add the app or device that holds it: type a name, choose its kind (hardware, mobile, desktop, web, paper or other) and click **Add client**, which ticks it. Later imports can tick it again. This is a label only.
3. Optionally set **Scan from block** to a block before the wallet's first transaction. The app then skips older blocks, which makes the first scan shorter. Leave it at 0 if unsure.
4. Under **What**, choose one:
   - **Addresses, one per line.**
   - **A public descriptor (xpub).** A *descriptor* is a text that describes a set of addresses: the address type, and an *xpub* (an extended public key, which generates many addresses). Paste the full descriptor, for example `wpkh([<fingerprint>/84h/0h/0h]<xpub>/0/*)`. Your wallet software can usually export it. A bare xpub on its own isn't accepted yet (#188). A descriptor with `<0;1>` (receive and change together) is refused: import the receive (`/0/*`) and change (`/1/*`) descriptors one after the other. `combo()` descriptors are refused too, and `pk()`, `raw()` and bare `multi()` aren't supported yet. Descriptors need the node, so this option is off in offline mode.
   - **Gap limit** (descriptors only, 1 to 1000, default 20): how many unused addresses in a row the app scans past the last used one before it stops looking.
5. Click **Preview**. Then click **Import**.

Only public data is accepted: a private key (xprv, WIF) in the text refuses the whole upload, and nothing of it is stored. The check looks for whole keys only (#312), so never paste a real private key, not even to test it; to test the refusal, use a made-up or testnet key.

**You should see:** the preview lists the new addresses (a descriptor's with their index numbers), any already known and which wallet they stay in, and any lines skipped as not addresses of this chain. After Import: "Imported N new addresses. … They are being scanned." or "Imported the descriptor. Its addresses are being scanned."

**Wrong:** a valid address of your chain listed as skipped; an address that was already in another wallet moved to this one (an import never moves addresses); a made-up or testnet private key accepted.

### The sync and its progress (Holdings tab)

After an import, the app scans the chain for every transaction paying or spending those addresses, using your node. It checks for new blocks every 30 seconds and keeps up from then on. The first scan of a wallet reads through the whole chain from its "Scan from block", one bounded range at a time, so on a hard drive it can take a long time. Price refreshes and syncs share one queue, so a sync waits while prices download.

In **Holdings**, press **Refresh** to see progress:

- "As of block N." is the last finished sync. "A sync is running; newer blocks aren't counted yet." while one runs.
- Each address's **Scan** column reads "not scanned yet", "scanned to block N", or "scanned".
- **Total** adds up your addresses' balances, with "(some addresses aren't fully scanned yet, so this may be incomplete)" until every scan is through.
- **History** on an address lists its receives and spends; **Unspent outputs** lists your coins.

**You should see:** every address end up "scanned", and balances that match your wallet software as of that block.

**Busy addresses.** A scan stops on purpose when an address (or a descriptor's addresses) has activity in more than about 1,000 blocks, such as an exchange's hot wallet you tagged (THREAT_MODEL T-205). If it is one of your addresses, it then stays "not scanned yet" or "scanned to block N"; another owner's address shows no scan state at all. v1 has no button to let it continue. Your own wallets rarely come near this.

**Wrong:** an address with ordinary activity that stays "not scanned yet" while the app is online; a balance that differs from your wallet once everything is scanned; a coin your wallet shows that is missing here.

### Exchange records and other events (Events tab)

There is **no exchange CSV import in v1** (it is listed under "Later" in PLAN). Exchange activity, and anything else with a dollar value, is entered by hand as *events*.

1. **Add an exchange account:** type the exchange's name (and optionally an account name) and click **Add**. Tick "It sends me Form 1099-DA" if it does, and "I choose which lots each sale … uses" if you pick lots yourself; otherwise the account uses first in, first out. **Neither can be changed later** (#319), so decide before adding.
2. **Add an event:** choose its kind: Buy (exchange), Buy (peer to peer), Income, Gift received, Inheritance, Sell, Spend, Gift given, Deposit to an exchange, Withdrawal from an exchange, Transfer between wallets, or 2025 opening allocation. Choose the account (and for a deposit, withdrawal or transfer, the account it goes to), the time **in UTC**, the BTC amount, the USD value, and a fee where asked. The BTC amount is the gross: when you enter a BTC fee, the amount includes it (for a buy, what you bought before the exchange withheld its fee; for a deposit, withdrawal or transfer, what left before the network fee). Some kinds differ:
   - **Deposits, withdrawals, transfers and gifts given** have no USD value. A withdrawal can also carry the basis and acquisition date of sats the exchange account has no lots for (optional).
   - **Gift received:** the USD amount is the donor's basis (leave it empty if unknown, which blocks reports), plus the gift's USD value when you received it, the date the donor acquired it, and whether the donor's lot was always long-term (which sets the holding period).
   - **2025 opening allocation:** its own form: when you made the allocation, the method you used, and one row per lot: BTC, basis, acquisition date, and whether the lot was inherited or received as a gift (then the date you received it and, if lower than the donor's basis, the loss basis).
3. **Transaction id:** for anything that happened on-chain (a withdrawal to your wallet, a deposit from it, a transfer, a spend), enter its transaction ID. The app uses it to tie the event to your coins: for coin tracing (section 4), and so that a withdrawal marks the coins it paid you as known to that exchange (section 3).

**You should see:** the event in the list below the form, with its number (#), time, kind, account, BTC and USD.

**Wrong:** an amount or USD value shown differently from what you typed; an event you removed still affecting the reports.

## 2. Tags: who owns what

A *tag* records whose an address is. You tag in the **Graph** tab:

1. Find a transaction ID: in Holdings, from an address's **History** or from **Unspent outputs** (the part before the `:`).
2. Paste it into **Transaction id** and click **Open**. The transaction and its outputs appear in the graph, and as buttons in a list under it.
3. Click an **output**. The side panel shows its amount, address and owner ("Not tagged" if none). Under **Whose address is this?** choose the **Owner** (You, with the wallet, or an exchange you added under Events), optionally a label and clients, and click **Save tag**.
4. Click a **transaction** to mark it as **A mixing transaction (CoinJoin, PayJoin)** and **Save**. If the app thinks it looks like a CoinJoin and nobody has marked it, it says so; it never marks one by itself.
5. **Change history** lists every change to a tag or flag, and what made it.

You can also import a list of someone else's addresses (for example an exchange's deposit addresses) in the Import tab by choosing that owner instead of **Me**.

Owners you can create in the app are exchanges only (Events → Add an exchange account), and the app counts exchanges as knowing your identity. Other kinds (an employer, a person) can't be created from the screens in v1.

**What tags drive:** whose coins are whose (Holdings counts only yours), which addresses the sync scans (every tagged address, yours or not), and which parties can link your coins (section 3).

**You should see:** "Tag saved." (or "Tagged. The app is scanning this address's history." for a new address), and the output's colour change: green for yours, blue for someone else's, white for untagged, a grey diamond for unspendable. A mixing transaction gets a double purple border.

**Wrong:** a tag that doesn't stick after Refresh; a tagged address that never gets scanned; another address changing owner when you tagged one.

## 3. Clusters and linkage: who can link your coins

The question here: *which identity-knowing parties can tie each of your coins to you?* Two places answer it. There is no separate cluster screen, and graph badges for this are not in v1 (#493).

### Co-spend suggestions (Graph tab)

When a transaction spends several inputs, they usually belong to one wallet: the *common-input heuristic*. When you open a transaction (section 2), the side panel's **Co-spend suggestions** lists addresses spent together with ones you've tagged, with a likely owner ("Perhaps …"). **Accept** tags the address; **Reject** remembers that it isn't theirs. Nothing changes until you choose. Rejections are listed under **Rejected suggestions**, each with **Undo**.

The app withholds suggestions for a transaction you marked as mixing, and warns when several owners' coins are spent together (a likely PayJoin or shared payment).

### The sell planner

**Sell planner** lists your unspent coins grouped by who can link them: "Known to: …", "May be known to (inferred only): …", or "No known link". Each coin's **Links** say who and why, as *Certain* or *Inferred*:

- spent in a payment to them (you deposited coins to an exchange, so the exchange saw the coins spent with them and the change)
- the output of a transaction they can link
- received from them, as you recorded (a withdrawal event with its transaction ID)
- at an address that holds a coin they can link (address reuse)
- spent together with a coin they can link (inferred)
- set by you

To correct one, use **They can't link this** on a link, or choose an owner under "Someone else can link this (or confirm an inferred link)…" and **Add the link**. Your changes are listed under **Your overrides**, each with **Undo**, and pass on to the coins that come after.

"No known link" means only that the app knows of none. Others can link coins in ways the app doesn't model (amounts, timing, wallet fingerprints, network data), which the planner says at the top.

**You should see:** coins you withdrew from an exchange listed as known to that exchange; change from a deposit to an exchange known to it; links spreading forward to coins made from linked coins. A notice says when the plan isn't complete yet (addresses not scanned through the last sync) so links may be missing.

**Wrong:** a coin you know came from an exchange withdrawal (recorded with its transaction ID) listed with no known link once the sync has finished; a link that a coin inherited through a transaction you marked as mixing shown as certain; a removed link coming back. (When a mixing transaction pays an exchange, your change from it is still certainly linked to that exchange: it saw the payment.)

## 4. Coin tracing and transfers between your wallets

In your own wallets, the app follows each coin: when you move coins, their lots (and so their basis and acquisition date) move with them. This is *coin tracing*. Two things set it up, in the **Coin tracing** tab:

- **Tracking starts.** Each wallet needs one, entered in UTC like every time in the app (the app refuses a start in the future). Coins the wallet received before it draw from the wallet's recorded acquisitions and withdrawals in general; coins received after it must be linked to a specific one. **Until a wallet has a tracking start, every report is blocked** with "Wallet account N has no tracking start". The choice decides how much linking you do:
  - **Now** (the current UTC time, or any UTC time after the wallet's last receipt): coins it holds draw from its recorded acquisitions and withdrawals; only later receipts need links. The least work, and the simplest for a first test.
  - **At or before its first transaction:** every receipt must be linked, or the reports block on each one ("received from outside after its wallet's tracking start").

  A receipt at exactly the start's time counts as after it.
- **Links.** A link says which wallet output a recorded acquisition (a purchase, income, a gift received or an inheritance) or withdrawal arrived in. Enter the event's number, click **Show links**, then add the output's transaction ID, output number and BTC, and click **Link**.

Every on-chain transaction that spends from a wallet needs an event with its transaction ID (a sale, spend, gift, deposit or transfer between wallets), unless it only moves coins within that same wallet (a consolidation), which traces by itself. Otherwise the reports block and name the transaction.

**Block-time overrides** fix the rare case where a block's time (which can be up to two hours off) puts a transaction on the wrong side of another event.

## 5. Capital gains

The gains come from your events: a lot is made by each purchase, income, gift received or inheritance, and taken from by each sale, spend or gift given. The **lot method** decides which lot a sale takes: first in, first out (*FIFO*) by default, or the lots you choose with **Choose lots** on the event (accounts where you choose; one lot per line, its ID and the BTC). The app records when you chose: a choice made after the sale is flagged as late. In your wallets, coin tracing decides which lots a coin carries.

Where to look, in **Reports** (choose the **Tax year**: the reports load, and **Refresh** reloads them):

- **Year summary:** realized gains for the year, short-term and long-term, with proceeds, basis and gain or loss.
- **Form 8949:** one row per taxable disposal (a sale or a spend), per lot.
- **Lots held at the end of the year:** each lot's account, acquisition date, BTC, basis and term, "without a price".
- Income and the audit trail are also there; their tax-form use is in PLAN §8. Each report can be saved to the data folder (`exports/`, on the volume) or downloaded, after a warning that downloads land outside the volume.

The **Sell planner** tab (section 3, not part of Reports) also shows each coin's basis and short- or long-term, for a sale today.

**Not supported:** lost or stolen coins, forks and airdrops, state taxes (only US federal tax is figured), gift-tax basis adjustments under §1015(d), and tax years outside 2013 to 2026. If one of these applies to you, the figures don't account for it. Each report lists these under "Not supported".

**Coin-tracing blocks with no fix in v1:** a transaction that spends inputs that aren't yours (a coinjoin or other shared transaction), spends coins of several of your accounts, has more than one leaving event (two payments, or a payment and a deposit), pays two identical outputs (same value and script) that would get different lots, or spends everything to the fee. When no event names the transaction, the report says so ("Recording an event won't unblock it"). When an event does, it shows only a code: "Event N can't be traced: " followed by `shared`, `several_accounts`, `several_leaving_events`, `identical_outputs` or `fee_only` (#653). Either way, it's a v1 limit, not a bug (ADR 0041 §3).

**Not in v1:** the income summary's rows don't name the payer or source; unrealized gains, or any value at today's price (holdings are shown "without a price"); setting an account's standing lot order, or switching an exchange account between FIFO and choosing lots, after it's created (#319); overriding a sale's Form 8949 box (#360, #301); clearing a block caused by a transaction a reorg removed (#359).

**You should see:** for a year whose figures you know, the year summary's totals match. Expect the first load to show **"This report is blocked"** with a list of items instead of figures: a wallet without a tracking start, a scan not finished, an on-chain spend no event records, a sale with no lots to come from. Each item says what to do, or that v1 can't fix it (below). Working through them is normal.

**Wrong:** figures that differ from a trusted source for a year you know; a blocked item whose instruction, once followed, doesn't clear it; a long-term lot shown as short-term; "These reports were built from different data" that doesn't go away after Refresh.

## 6. Prices

In **Prices**, first choose how the app reaches the price sources: **Through a SOCKS5 proxy on this machine, such as Tor** (address and port, `127.0.0.1` and `9050` by default) or **Directly**, and click **Save**. **Change** lets you switch later. Then click **Refresh prices**. See README's [Price data](../README.md#price-data) for the sources and their terms.

In v1, prices are downloaded and checked, but no report or screen uses them yet: every USD value in your events is the one you typed.

**You should see:** "Refresh queued…", "Refreshing prices…", then **"The refresh finished."** A refresh finishes only when every source answered; any failure stops it with nothing stored. Under **Latest refresh**: when it ran (UTC), whether the USD prices are current ("Yes", and the reference rate's last day), and counts to review (days the sources disagree, gaps and jumps).

**Wrong:** "The refresh failed" on a working connection (the message names the source that didn't answer); a refresh that never leaves "Refreshing prices…".

**Not a failure:** "No" under "USD prices current as of today" right after a refresh that finished. The downloads were valid, but the reference rate's last day is more than seven days old: the source hasn't published newer days yet. Try again later; report it only if it persists for weeks.
