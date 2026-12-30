# ADR-014: A graphics card that can't be read is unknown, not safe

**Status:** Accepted
**Date:** 2026-12-22, updated 2026-12-24
**Deciders:** BASTION maintainer
**Related:** the swap-velocity brake design of 2026-06-26 (section F5, which this narrows), ADR-012 (strain governor), the watchdog

## The short version

BASTION used to treat a failed reading of the graphics card as a safe one. Now a
failed reading is its own answer, "unknown". Two failed readings in a row, at
least a second apart, pause all new work. A model load is refused on the first.
Status, health and the dashboard say "unknown" and name the cause.

Bad news first. **A long sensor outage now stops work.** The June design kept
going through one, with only the swap brake left as a guard. An operator can
resume by hand and run blind, or set `gpu.hardware_gate_fail_mode: open`. And
**this prevents no crash by itself**: it stops BASTION from sending more work to
a card it can't see, and does nothing for the request already running.

## Words first

| Term | Plain meaning |
|---|---|
| Reading | One `nvidia-smi` call: temperature, power and memory |
| Tick | One pass of the scheduler, about ten a second. It looks at the queue each time, and at the card about once a second (rule 10) |
| Watchdog | A separate check every ten seconds; three failures in a row drain the broker |
| Blind | Working while the card can't be read |
| Gate | The one function that says whether new work may go to the card |

## Context

When `nvidia-smi` failed, every field of the status came back empty. An empty
status exceeds no limit, so the safety check answered "safe" and the scheduler
sent the next request. `/broker/status` showed `gpu_is_safe: true`. The watchdog
did count the failures, and drained the broker 20 to 50 seconds later.

Five more places had the same fault, each in its own way:

- A cold swap refused twice, unloading a resident model for nothing each time,
  and went ahead blind on the third try.
- Agent batches, and routes that skip the scheduler (`/v1/messages`,
  `/v1/responses`, `/api/embeddings`), never looked at the card.
- The dashboard's "Safety" row read a field the broker never sent, and always
  said "OK".
- The temperature and power metrics kept their last good value.
- The scheduler and the watchdog judged the same output by different rules, so
  one could call a card broken for good while the other called it fine.

## Decision

**One gate for a card that can't be read, asked by every path that sends work.**
It lives in `bastion.health`. Each reading has one of three states:

| State | When | New work | `gpu_is_safe` |
|---|---|---|---|
| `ok` | The query answered | Scheduled work and loads: allowed if temperature, power and memory are under their limits. Routes that skip the scheduler: allowed if temperature and power are (rule 9) | `true` or `false` |
| `unknown` | The query failed, hung or vanished, or a safety field held an error text | Paused | `null` |
| `unmonitored` | No `nvidia-smi` when the broker started, or a card that reports none of the three | Allowed | `true` |

The rules that go with it:

1. **Two failures, a second apart, pause new work.** One flaky reading is
   forgiven, so one more scheduled request can reach a card that is gone; the
   rest wait for the second reading. The maintainer chose this over pausing on
   the first failure. Routes that skip the scheduler stay open until the second.
2. **One failure refuses a model load.** Loading is the riskiest thing to do
   blind. The swap is tried again on a later tick, and nothing is unloaded: more
   free memory does not cure a missing reading. A load that waited behind another
   one reads the card again before it starts.
3. **The first good reading ends the pause, and any resume with it.** Whoever
   took that reading: a card can come back and go again between two watchdog
   checks, and the second loss must not run on the resume given for the first.
4. **An operator resume wins at once.** It lasts until the card can be read again
   or a different fault appears. While blind, the swap brake refills at half
   speed. Resume needs the management token when that gate is on.
5. **`gpu.hardware_gate_fail_mode: open` lifts the pause for good.** The state is
   still reported as unknown, and the broker says at startup that it is set.
6. **The scheduler and the watchdog use one reading.** The same command, rules
   and time limit.
7. **A status page never waits for a hung card.** While a failure is on record,
   `/broker/status` and `/broker/health` answer from it. The snapshot loop and the
   watchdog keep trying.
8. **A low free-memory figure is an answer, not a missing one.** While
   `nvidia-smi` says a model does not fit, no number of tries lets it through.
   The June design called a figure "stale" when it was below what the ledger had
   in use, and after three of those went ahead. That compared free memory with
   used memory. On a card over half full it distrusted true readings, and with
   another program holding the card it loaded a model that did not fit.
9. **A request that skips the scheduler is refused while the card is too hot or over
   its power limit** (added 2026-12-23). The scheduler holds its own work then. These
   requests have no queue to wait in, so they get a 503 at once, with the figure, the
   limit and a `Retry-After`. The maintainer chose this over holding them for a while:
   it is simpler, and most clients try again a few times by themselves. The proxy
   judges the latest reading, which the snapshot loop renews every two seconds by
   default, and asks the card nothing itself. A reading that nobody renews counts for 80
   seconds by default: long enough for a card that hangs while hot to be found
   unreadable, and not for ever. `POST /broker/preload` follows the same rule. It used
   to look at heat only, and not at all for a model that is always allowed.
10. **While requests wait, the scheduler reads the card about once a second** (added
    2026-12-24). A reading less than a second old is used again, whoever took it, but
    only to let work through. Before work is held back, the card is asked again. A model
    load that the scheduler decides on still takes its own reading right before it
    starts. A load it does not know of can't (the first point under "Known limits").
    Rules 1 and 2 stay as they are.

### What rule 10 costs, and why it is worth it

**The price: a card that is lost or gets too hot can be noticed up to a second later.**
Until then, requests for a loaded model still reach it. The first failed reading lets one
more through, and the second one, a second later, pauses the rest. So work pauses at most
about two seconds after a loss, where it was a little over one. An `nvidia-smi` that hangs
adds its time limit to that, as before.

How many requests get through depends on their length. In a test on 2026-12-24 with the
real command and a stand-in card, four clients sent requests of a twentieth of a second,
and the card was lost just after a good reading. Up to 13 requests still reached it, against
up to 4 before. A long request keeps its model busy, so there little changes.

The gain is far fewer starts of `nvidia-smi` for as long as requests wait. These are the
readings a second in the same test, by all loops of the broker together:

| Requests wait for | Before | Now |
|---|---|---|
| their own model, which is busy | 8 | 1 |
| their turn, in a steady stream of short ones | 8 | 1 |
| a busy model to make room for theirs | 14 to 18 | 1.3 |

The old rate did no known harm. On the one machine where it was measured, it took about
0.2 processor cores. The later pause is worth it because:

- Loading a model is the riskiest step, and it does not pay the price, but for the one
  case under "Known limits".
- Heat builds up over seconds, not over tenths of a second.
- Requests that skip the scheduler were already judged on a reading up to two seconds old.

A model that waits for a busy one used to go through a full try at every tick, and a full
try reads the card three times. Now the scheduler first compares the figures it has. While
they say that room is coming but not there yet, the model waits. That comparison never
loads or unloads anything, and it never passes a model over: a busy model that Ollama has
just dropped is off the list, and its memory may not show as free yet. For everything else
there is a full try, on new readings. A model that nothing can make room for gets one
every five seconds. That comes to about 1.7 readings a second, where it was 9.

Memory that another program gives back can also be noticed up to a second later.

## Consequences

- An NVIDIA driver update without a reboot stops new work within about two seconds.
  Every reading fails until the reboot. Before, it took the watchdog about 30
  seconds.
- Requests already waiting still time out after `proxy.queue_timeout_seconds`.
  The answer now names the card.
- `/broker/readyz` answers 503 while work is paused for a card that can't be read
  (not for one over its limits, which cools by itself), so an orchestrator stops
  sending traffic.
- `hardware_gate_miss_degrade_after` now matters only on hosts that have no
  free-memory figure to give.
- After an unload, BASTION waits up to five seconds for the freed memory to show
  before it judges again. Without that wait a late figure cost a second model its
  place.
- When unloading every idle model would still leave too little room, nothing is
  unloaded. The wait shows as `card_full` when the card is the limit, and as
  `budget_full` when the broker's own memory budget is. If not even the busy
  models would make room, because another program or a model that always stays
  holds it, the model is passed over for five seconds at a time, so others can
  load.
- An unload takes seconds, so the card is read again after it. A card that
  dropped out meanwhile gets no load, and no further model is unloaded.
- The same goes for a card that got too hot meanwhile (added 2026-12-24). The request
  keeps its place in line and the other idle models stay loaded. Before, "too hot"
  was taken for "still no room", and every idle model was unloaded for nothing.
- High power does not stop the unloading. A busy card sits right at its limit, and one
  reading over it is often gone a second later. The check just before the load judges
  heat and power both.
- A hung `nvidia-smi` or `dmesg` that ignores being killed no longer holds the
  scheduler: every such wait ends after two seconds. While a status query is stuck
  that way, no other `nvidia-smi` is started and every reading counts as failed.
  While only a side query is stuck, such as the process list, the status query
  goes on and the other side queries wait.

## Known limits

- **One kind of load goes by a reading up to a second old.** Ollama loads a loaded model
  again when a request asks for another load option, such as a new context size. BASTION
  does not see that and sends the request on as ordinary work, so the checks right
  before a load are not made. If the card got too hot since the last reading, that load
  still starts. Until 2026-12-24 it was judged on a reading taken a moment before. On a card
  that was just lost, the first failed reading lets it through, before as now. A model that
  Ollama has dropped by itself is not such a case: BASTION asks Ollama again right before
  it sends work to a loaded model.
- When the broker's own budget is the limit, a waiting model can lose five seconds. If
  Ollama drops the busy model by itself, the budget counts it for another second or two.
  The waiting model is then passed over once, as if nothing could make room for it.
- The routes that skip the scheduler are judged on heat and power, not on memory.
  Until 2026-12-23 heat and power did not stop them either. Until 2026-12-24 a card more
  than 95 % full held scheduled work back. That could lock itself: the model that filled
  the card got no work, so it stayed until Ollama dropped it.
- At full load a card sits right at its power limit, and one reading can be a little
  over it. Such a request is refused then, too.
- An agent's batch gets one turn from the scheduler and sends its other prompts by
  itself. A card that can't be read stops it, and one over its limits makes it wait. No
  running request is ever stopped for heat or power.
- The routes that skip the scheduler meet neither the strain governor nor the swap
  brake. Right after a start they pass until the first reading is in.
- BASTION reads one card, the first unless `gpu.index` names another, and asks
  `nvidia-smi` for that card alone. Heat or a failure on any other card goes unseen.
- A broker that starts while the card can't be read, with `total_vram_gb: 0`,
  assumes 8 GB and 300 W. Since 2026-12-23 the first good reading replaces both,
  before any load is judged on them; it used to take a restart. Both figures come
  out of that reading: a second query could hang on a card that has just come back. A host without
  `nvidia-smi` never gets a reading, so there the 8 GB stay, less the headroom.
- The September 2026 log holds the error text of a lost card but not the exit
  code. Both cases are tested.

## Alternatives considered

- **Keep waiting for the watchdog's three failures.** That is the gap this closes.
- **Block only new loads and let resident models run.** The September 2026
  failures came under steady load on a resident model, not only on swaps.
- **A new setting for the pause.** An existing one already says "do not block on
  a blind sensor".
- **Hold a request that skips the scheduler until the card has cooled** (rule 9).
  It would need a waiting line of its own beside the queue.
