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
