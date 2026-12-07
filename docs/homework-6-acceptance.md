# Homework 6 acceptance matrix

| Task | Instructor criterion | Evidence |
|---|---|---|
| 1 | Same agent, saved conversation after reload, operator reset and clock, refreshed data, server-only credentials | [Task 1 acceptance and user-observed Colab run](task-1-acceptance.md). |
| 2 | March 1–7 paper sales total 140 with 20 reams left, and one record per active product per elapsed date | Isolated PostgreSQL test checks all seven daily amounts and 84 rows in Budget. |
| 2 | March 8 sells the final 20, March 9 records 22 unmet, and stock stays nonnegative | Same test checks exact sales and unmet values and zero stock. |
| 2 | Deliveries available for their due day's sales | PostgreSQL test receives on March 4, observes no March 4 sales yet, and then sells from the delivery when March 4 elapses. |
| 2 | Same weekly pattern beyond March 15 and 90-day demand through March 9 | Test checks March 16–17 demand and March 10's inherited-plus-new 1,780 units. |
| 2 | Safe repeated receipt and clock retries | Tests cover receipt replay, a stale expected date, and two concurrent advances from one date. |
