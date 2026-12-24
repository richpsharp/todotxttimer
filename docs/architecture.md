# TodoTimerTXT: local storage and optional collaboration

**Design proposal for [#151](https://github.com/richpsharp/todotxttimer/issues/151).**
The desktop app defaults to text. The [local pilot](../README.md#upgrade-your-task-list)
offers a guided upgrade to SQLite on one computer. The [account pilot](account-pilot.md)
supports [manual sync for disposable lists](manual-sync.md),
[coordinated private upgrades](private-upgrade.md) and
[optional background sync](offline-sync.md). Shared tasks are still planned.

## Reading order

| Question | Design |
| --- | --- |
| What happens when I update at work, then open a laptop a week later? | [Migration and recovery](migration.md) |
| Where do my tasks, old totals and future sessions go? | [Local data model](database-schema.md) |
| How do two offline copies converge? Who can use the service? | [Synchronization](synchronization.md) |
| What can my colleagues see and change? | [Shared tags and assignments](collaboration.md) |
| What ships first, and when is it safe to switch? | [Implementation roadmap](implementation-roadmap.md) |

## What changes

- **Local only:** no account or network required. Keep the task list, timers,
  shortcuts, filters, idle handling, reports and archive workflow. Record
  detailed work history for personal tasks too.
- **Private sync:** activate an account and opt a list into sync across your
  own computers. Private does not mean device-only. Explain the upload before
  enabling it. No colleague gets access just because sync is on.
- **Shared tasks:** use the same desktop app and an explicitly shared tag.
  Everyone in any attached shared tag sees the task and its history. No
  separate manager application, public signup or billing system in this plan.

The desktop writes each change to SQLite first. In the same transaction it
queues any change that needs to travel. Network I/O runs outside Tk's event
loop; publication, retries and acknowledgments must not block a timer. The
service coordinates shared identities, permissions and accepted revisions.

```text
desktop A -> local SQLite A <-> sync worker A
                                      |
                               sync service
                          Firebase Auth + Firestore
                                      |
desktop B -> local SQLite B <-> sync worker B
```

Each device has its own live database. Never sync a live SQLite file through
Dropbox or keep writing both SQLite and text after switching. Text becomes
an import/export format; a full database backup is the recovery format.

## Boundaries in the existing app

Keep the parser and serializer in [todo_core.py](../todo_core.py) for text
interchange. Move persistence and timer mutations behind one store boundary
so [the Tk app](../todo_timer.pyw) does not update a timer, today's totals
and a sync queue in three independent steps. Keep [reports](../todo_report.py)
independent of storage by passing in selected tasks and dated work. Sharing
a task does not authorize sending its contents to an external report service.

The migration decision must precede opening the last text file, accepting a
new shadow baseline or recovering a timer. Updating the program is separate
from converting data. Ship recognition of already converted lists first.

## Decisions to validate in the pilot

1. Limit automatic enrollment to **one private library per account**. This
   gives two devices a common place to coordinate even if Dropbox is stale.
   Additional independent lists need an explicit later import flow.
2. Use a small trusted service for key redemption and access checks. This
   trades some operational cost for a simpler permission boundary. Confirm
   the hosting plan and approval to store work data before a real pilot.
3. Decide how long to retain local snapshots, change history and deleted
   record IDs. Until a safe expiry policy exists, keep deletion records and
   require a fresh sync for clients too old to replay changes safely.
