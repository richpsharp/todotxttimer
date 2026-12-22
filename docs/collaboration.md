# Sharing work in the desktop app

[Design overview](architecture.md) | [Authorization and sync](synchronization.md)

Both people already use TodoTimerTXT. Use the same desktop interface for
assigning, doing and following work. Keep the task table, keyboard controls
and tag filters. Add **My tasks**, **Inbox** and **Team activity** views.
The latter two are optional when using the app locally.

## Who sees a task?

Any activated account can create a shared tag and invite other activated
accounts. Use stable tag IDs, not matching strings. A local or privately
synced `+research` does not join somebody else's `+research`. Manage tags
shows scope, owner and members. Selecting a shared tag in the editor shows
the audience before publication. Adding an existing tag to sharing requires
a preview of affected tasks, not automatic exposure on upgrade.

A task belongs to **every attached shared tag's audience combined**. For
example, Rich and Sarah belong to both tags below:

| Tag | Members |
| --- | --- |
| `+research` | Rich, Sarah, Alex |
| `+management` | Rich, Sarah, Bob |

All four can read the single proposal task tagged with both, including
its conversation, shared updates, changes and **all prior time**, even a
20-hour imported balance. Rich and Sarah each see one row and one total.
Alex cannot read unrelated management tasks. Removing the research tag
removes Alex's access but not Sarah's. Inviting a new member exposes prior
history too; show this consequence before confirming.

Keep unrelated tag rosters, private labels, private notes, local paths,
keyboard/mouse data and unrelated timers out of that view. Shared comments
are task-wide, not private to one of its tags. Show the audience when
posting. Never include the previous private description in a shared edit
event. An existing quick note stays private; replying is a distinct action.

## Who can act?

| Action | Proposed rule |
| --- | --- |
| Invite or remove members | Owner of that shared tag. |
| View, follow, comment or ask a question | Any current task viewer. |
| Add another shared tag | Task creator with permission to use the destination tag, after audience review. |
| Propose an assignment, edit priority or due date | Creator or owner of an attached shared tag. Notify the assignee. |
| Start, stop, adjust or reallocate time | Only the accepted assignee for shared tasks. No contributor timers. |
| Complete or reopen | Accepted assignee. Preserve earlier work when responsibility changes. |

The single-assignee and visibility rules are requirements. The other edit
permissions are proposed defaults to review in the pilot. Losing access
must not leave an active assignment that grants access by itself.

## Assigning work

1. Choose a shared tag, task, one eligible member, priority and optional due
   date. A pending request appears in **Inbox**, not in the person's active
   queue. It does not interrupt their timer.
2. **Accept** adds it to My tasks; **Decline** informs the sender;
   **Ask question** posts to the conversation and leaves the request pending.
   Keep one pending offer at a time. A replacement does not take over until
   acceptance. Declining a replacement leaves the current assignee in
   place. Require an open session to be resolved before changing assignees.
3. Only the accepted assignee can start a timer. A self-created task can be
   explicitly self-assigned at creation. First start marks it in progress.
   Stopping is not completion. Keep an unassigned task visible
   to the group, but not runnable.
4. Show a sortable **Due** column with overdue, today and upcoming dates.
   A priority change such as "Sarah changed A to AAAA" appears on the row
   until acknowledged and remains in task history. Do the same for due date
   changes. Show assignment responses and replies without blocking popups.

## Following work

Task details separate private notes, conversation, time log and change
history. Team activity shows permitted running tasks, current session,
last confirmed update and deduplicated daily/weekly totals. Calculate
elapsed time from the shared start, not a write every second. A periodic
heartbeat while running distinguishes a current timer from a stale one.
After missed heartbeats show **Status unknown**, not indefinite work.
Switching to private work shows **No shared timer running** without naming
the private task or disclosing idle events.

A later personal timeline and calendar use real recorded intervals. Shared
views use the same records restricted to authorized tasks. Show imported
undated balances separately, never as invented appointments.
