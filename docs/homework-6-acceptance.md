# Homework 6 acceptance matrix

| Task | Instructor criterion | Evidence |
|---|---|---|
| 1 | Same agent, saved conversation after reload, operator reset and clock, refreshed data, server-only credentials | [Task 1 acceptance and user-observed Colab run](task-1-acceptance.md). |
| 2 | March 1–7 paper sales total 140 with 20 reams left, and one record per active product per elapsed date | Isolated PostgreSQL test checks all seven daily amounts and 84 rows in Budget. |
| 2 | March 8 sells the final 20, March 9 records 22 unmet, and stock stays nonnegative | Same test checks exact sales and unmet values and zero stock. |
| 2 | Deliveries available for their due day's sales | PostgreSQL test receives on March 4, observes no March 4 sales yet, and then sells from the delivery when March 4 elapses. |
| 2 | Same weekly pattern beyond March 15 and 90-day demand through March 9 | Test checks March 16–17 demand and March 10's inherited-plus-new 1,780 units. |
| 2 | Safe repeated receipt and clock retries | Tests cover receipt replay, a stale expected date, and two concurrent advances from one date. |
| 3 | Clock movement adds dated messages from real suppliers, and identical seeds replay | The PostgreSQL test compares seed 9 across a single advance and a split advance, validates dates and suppliers, and rejects a stale retry. |
| 3 | A reported delay goes to supplier options as an evidence-based override | The seed 9 West report maps to eight analytical days. The test checks the three-day master lead and rejects a mismatched override. |
| 3 | Supplier master data remains intact and malicious instructions are reported and ignored | The tests compare master data and exercise a scripted graph whose unauthorized order attempt is rejected under analysis mode. |
| 4 | 80 on hand and 200 due March 12 reports a March 5 gap and reorder at three days | Isolated PostgreSQL test checks the date and reorder decision; also covers receipts before, on, and after the first shortage. |
| 4 | USD 300 remaining produces a coverage warning with the existing order due March 12 or after March 15 | Test asserts the warning and March 9 gap, including a receipt on the deadline. |
| 4 | No open orders preserves the prior deterministic plan | Local fixture asserts 180 West reams for USD 1,008. The handout's 520/USD 2,937 reference is not reproduced by this repository. See the exact calculation in the README. |
| 4 | Earlier relevant tests pass | Existing pricing, budget, restrictions, persistence and scenario tests run in the full suite. Receipt expectations changed only for Task 2 sales and automatic delivery. |
| 5 | An authorized agent can cancel a sent order after a supplier delay | The combined scripted test and Chrome workflow use seed 9; the earlier unauthorized attempt is rejected, the authorized action cancels, and the database records the report and reason. |
| Submission | One recorded run combining Tasks 2, 3 and 5 | [Run log with actual scripted observations, recovery and manual Colab steps](../scenarios.md). Live integrated evidence remains pending. |

The approved deployment and final live Colab run remain pending. Local verification
uses the same graph and migrated PostgreSQL schema with scripted model outputs.

Hosted preflight confirmed the target and the two Homework 5 migration versions.
It captured baseline state and checkpoint counts and found no active client
sessions or runner lock at the time of sampling. Migrations 03–05 and their
read-only post-deployment verification are pending confirmation of a usable
recovery point. See the [deployment record](../migrations/README.md).

## Final local verification

| Environment | Result |
|---|---|
| Python 3.12.16 with PostgreSQL 17.12 | 138 tests and 54 subtests passed, including Chrome at desktop and mobile widths. |
| Python 3.13.18 with PostgreSQL 17.12 | 137 tests and 54 subtests passed. The opt-in browser test ran on 3.12. |
| Ordered upgrade with populated Homework 5 state | Preserved the active run, sent order, sales rows, and checkpoint row. Both rollback-only sanity SQL scripts passed. |
| Notebook | Source synchronization and structure passed. All 17 code cells parsed with outputs and counts cleared. |

The final runs reported two Supabase client deprecation categories and two
pandas deprecation categories from Gradio's queue. The separately reported
Bottleneck minimum-version warning was addressed with the 1.5.0 pin, verified
by local imports on both Python versions and availability of the 3.13 Linux wheel.

[Desktop screenshot](screenshots/inventory-manager-desktop.png) ·
[Mobile screenshot](screenshots/inventory-manager-mobile.png) ·
[Cancellation screenshot](screenshots/inventory-manager-cancellation.png)
