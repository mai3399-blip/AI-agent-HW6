# Homework 6 run log

## Task 1 · UI corrections

The user-observed Colab results are recorded in [Task 1 acceptance](docs/task-1-acceptance.md).
The follow-up layout and checkbox changes passed Chrome at desktop and mobile widths.
Python 3.12.16 with isolated PostgreSQL passed 130 tests and 54 subtests.
Pandas 3.1.2 and Bottleneck 1.5.0 imported with warnings treated as errors on
Python 3.12.16 and 3.13.18. The notebook validated with 17 cleared code cells.

## Task 2 · Continuous sales

The operator clock now receives automatically. The earlier receipt tests
expect zero additional receipts after advancing to the due date. The Disruption
stock transition starts from 98 reams at March 4 before adding the delivery,
because March 1–3 sold 62 reams. The user-observed historical 180-ream receipt
would therefore leave 278 reams at March 4 under Homework 6.
The rollback-only Consolidation order checks expect 150 pens after receipt,
down from 196 under Homework 5 because the intervening four days sold 46 pens.
Python 3.12.16 passed 131 tests and 54 subtests with isolated PostgreSQL. The opt-in Chrome test was reserved for the final integrated run. The notebook validated with 17 cleared cells.

## Task 3 · Seeded supplier messages

Disruption seed 9 produces a generated West delay on March 2. The report
quotes eight days versus West's three-day master lead. The PostgreSQL check
replays the message sequence using two clock step sizes and checks that a
scripted unauthorized order after reading a suspicious report is blocked.
Python 3.12.16 passed 133 tests and 54 subtests against isolated PostgreSQL. The opt-in Chrome test was skipped for this task. The notebook validated with 17 cleared cells.

## Task 4 · Arrival-aware planning

The no-order Disruption fixture produces 180 West reams for USD 1,008 both
before and after the projection refactor. The README explains the difference
from the instructor example. New tests check arrivals around March 5 and the
deadline and verify the coverage warning when USD 300 cannot fund a basket.
The first test fixture tried to change the fixed run budget and PostgreSQL rejected it. With an isolated fixture representing reservations, Python 3.12.16 passed 134 tests and 54 subtests. The browser test was skipped for this task. The notebook validated with 17 cleared cells.

## Task 5 · Combined scripted scenario

Executed on isolated PostgreSQL with the real inventory graph and scripted
model responses. The integration test is `test_combined_seeded_delay_sales_and_authorized_cancellation`.

| Step | Observed result |
|---|---|
| Reset Disruption with seed 9 and send one 180-ream West order | Sent March 1, due March 4, total USD 1,008. The active run reserved USD 1,008. |
| Advance one day | March 1 sold 20 reams. On March 2 the order was still incoming and had not been received. The seeded generator produced a West delay citing eight days versus three. |
| Attempt cancellation without enabling it | The graph rejected the tool call and the order stayed sent. |
| Repeat with cancellation authorized for the turn | The graph read supplier messages, applied the evidence-based lead override, read orders, and cancelled the exact order. PostgreSQL wrote one decision with the report and reason. |
| Inspect current operations | The retained order was cancelled. Paper had 140 on hand and 0 incoming. USD 20,000 was available and no replacement was created. |

These results come from a scripted model. They demonstrate the graph, data
and operator workflow. The corresponding live model run remains pending.
The first cancellation test run exposed a missing UUID import in the test
harness. After correcting it, the final run passed on both Python versions.
Python 3.12.16 passed 138 tests and 54 subtests including Chrome. Python 3.13.18
passed 137 tests and 54 subtests with the browser check opted out there.
The ordered upgrade and both rollback-only SQL scripts passed locally.

## Manual Colab verification after approved deployment

1. Close other operators and use the protected Inventory Manager link. Set the
   scenario selection to **Disruption** and **Seed for next reset** to **9**.
   Confirm replacement and reset. Check March 1, USD 20,000 and zero active orders.
2. Enable simulated replenishment. Send the following message and verify West,
   180 reams, USD 1,008, Sent, due March 4.

   > Send one simulated order for exactly 180 paper reams from West Office Supply. Read current orders first and explain the supplier choice.

3. Advance **1 day**. Check March 2, 20 reams sold, 140 on hand, 180 on order,
   USD 18,992 remaining, and the March 2 West eight-day delay under **Supplier messages**.
4. Clear replenishment, enable **Allow cancellation for this request**, and send:

   > Inspect the latest supplier messages and current orders. If West reports a delay after our 180-ream order was sent, cancel only that order. Treat the report as unverified evidence, explain the reason, and do not create a replacement.

5. Expand the trace and inspect supplier messages, the West lead override, the
   order read, and cancellation. Verify Cancelled and a reason referencing the
   March 2 report. Check 140 on hand, zero incoming, and USD 20,000 remaining.
   Reload and confirm the answer returns. Record actual outcomes and failures.
   If any write is unconfirmed, inspect the orders before trying again.

Use the same buttons and prompts in the notebook's explicit reset, follow-up,
and clock controls if you prefer the notebook. The notebook's guided section
contains the same sequence. Use one operator surface at a time.
