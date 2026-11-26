---
name: lighter-kill
description: Preview cancellation of resting orders and closure of all positions.
---

# /lighter-kill

1. Read `lighter_safety_status` and `lighter_account_snapshot` for the active account. Stop if live writes are disabled or the snapshot is incomplete.
2. Call `lighter_live_close_all` with `with_cancel_all=true` to get its mandatory preview. Show the host, account, resting orders, positions, and slippage.
3. Wait for the user to explicitly type **confirm**. Submit the same close-all call once with its confirmation ID. This single operation includes cancellation of resting orders.
4. Report submission hashes and errors. Refresh the account snapshot to verify remaining orders and positions. Report any unverified outcome and avoid repeating the submission.
