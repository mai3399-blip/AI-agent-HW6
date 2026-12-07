| Local migration | Supabase version | Status |
|---|---|---|
| `01_inventory_stage_one.sql` | `20261126195404` | Applied to `fqztfufxfwsacmkthjsq` |
| `02_inventory_checkpoints.sql` | `20261126195600` | Applied to `fqztfufxfwsacmkthjsq` |
| `03_continuous_sales.sql` | `20261207190744` | Applied. Verified the clock function, zero historical unmet units, and matching existing data. |
| `04_seeded_supplier_messages.sql` | `20261207190802` | Applied. Verified the seeded reset function, seed 0 on the existing run, zero generated messages, and matching existing data. |
| `05_cancel_simulated_orders.sql` | `20261207190818` | Applied. Verified the cancellation RPC, empty cancellation metadata on existing orders, and matching existing data. |

## Deployment plan

### Hosted preflight · December 7, 2026

The connector confirmed the healthy existing `inventory-agent-hw5` project
and exactly the two recorded Homework 5 migration versions. The read-only
baseline contained a Disruption run on March 7, one received order, 2,160 sales
rows, two decisions, and 122 checkpoint rows, 122 blobs, and 212 writes.
Activity samples found no active client sessions or inventory runner lock.
These samples do not guarantee that a closed or idle client will stay quiet
through deployment. Keep operator sessions closed and recheck immediately
before applying migration 03.

### Backup and deployment verification · December 7, 2026

The Free Plan project was backed up with a private OpenPGP-encrypted logical
export. The archive contains the inventory and checkpoint rows, original
migration SQL and function definitions, and a table schema manifest. It is
stored outside Git in a Windows access-restricted directory alongside the
local recovery key and restore verifier. Source fingerprints before and after
capture matched. A disposable PostgreSQL restore reproduced all 15 tables,
including checkpoint blobs and pending writes, and matched column definitions,
constraints, indexes, RLS settings and the archived function definitions.

After each hosted migration, fingerprints of the pre-existing columns on all
15 original tables matched the backup. The run remained Disruption on March 7,
with one received order, 2,160 sales rows, two decisions, 122 checkpoint rows,
122 blobs and 212 writes. Checkpoint migration versions remained 0–9.
No reset, live-model request or destructive hosted test was performed.

All 16 application tables have RLS enabled with no policies by design.
Anonymous and authenticated roles have no application schema usage, table
access or RPC execution. The eight public inventory RPCs are invoker functions
with a fixed search path and service-role execution. Private operator functions
deny service-role execution. Read-only service-role calls to the snapshot,
order list and generated-message RPCs succeeded. All catalog constraints
are validated. The final security advisor reported 16 informational
`rls_enabled_no_policy` entries, up from 15 with the addition of the private
message table, and no warning or critical findings.
[Advisor explanation](https://supabase.com/docs/guides/database/database-linter?lint=0008_rls_enabled_no_policy)

1. Confirm the existing Homework 5 project and obtain explicit approval for
   applying 03, 04, and 05. Stop Homework 5, Homework 6, and any other operator
   sessions. Use a provider snapshot or authorized database backup and verify
   access to a restore point before changing the project. Keep the backup private.
2. Verify the project has the two recorded Homework 5 migrations and take a
   read-only inventory of the active run, clock, orders and checkpoint counts.
   Apply 03, 04, and 05 in order using their exact files. Record the returned
   migration versions here. Stop on any error and inspect the recorded versions
   before retrying.
3. Verify schema, privilege, and state checks below without resetting the live run.
   A fresh simulation for the guided demo is a separate, explicitly confirmed
   reset. Run destructive and concurrency tests only on isolated PostgreSQL.
4. For a failed deployment, inspect the applied migrations and coordinate
   recovery using the captured restore point or a tested corrective migration.
   Restoring the project can discard later writes and requires separate approval.

The migrations preserved the existing run, orders, sales and checkpoint rows.
Existing sales get zero unmet units by default. Earlier elapsed days without
sales are not backfilled. Existing orders retain status and have empty cancellation
metadata. The old clock SQL signature still returns a date but now processes
sales and receipts. Homework 5 may assume receipt-only clock behavior and a
three-status order lifecycle, so keep its operator closed after deploying Homework 6.
Existing callers using the legacy clock signature cannot safely replay an uncertain
request. Homework 6 passes the expected starting date on each advance.

The new private clock and seeded reset functions are invoker functions for the
authorized operator database role. If a custom PostgreSQL role is used, verify
its existing operator privileges and grant only the explicit permissions required.
The two public RPCs use invoker security, and only `service_role` can execute them.
The generated-messages table has RLS enabled; verify anonymous and authenticated
roles have no inventory schema or data access.

### Read-only post-migration checks

```sql
select run_id, scenario, clock, supplier_seed from inventory.demo_state;
select status, count(*) from inventory.purchase_orders group by status;
select count(*) from inventory_checkpoints.checkpoints;
select count(*) from inventory.sales_history where unmet_units < 0;
select relrowsecurity from pg_class where oid = 'inventory.generated_supplier_messages'::regclass;
select oid::regprocedure, prosecdef,
       has_function_privilege('anon', oid, 'EXECUTE') as anon_execute,
       has_function_privilege('authenticated', oid, 'EXECUTE') as authenticated_execute,
       has_function_privilege('service_role', oid, 'EXECUTE') as service_execute
from pg_proc where oid in (
  'public.inventory_generated_messages(uuid)'::regprocedure,
  'public.inventory_cancel_order(uuid,uuid,text,date)'::regprocedure,
  'inventory.advance_simulation(uuid,date,integer)'::regprocedure,
  'inventory.reset_demo_seeded(text,integer)'::regprocedure
);
```

The predeployment counts and active run should match. The unmet count should
be zero and RLS enabled. All four functions should be invoker functions.
Anonymous and authenticated execution should be false for all four, and
service-role execution true for the public RPCs only.
