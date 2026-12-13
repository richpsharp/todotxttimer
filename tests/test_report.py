from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from todo_core import TodoItem, TodoStore
from todo_report import activity_date, generate_openai_report, report_tasks_in_range


class ReportTest(unittest.TestCase):
    def test_running_session_spanning_report_period_is_included(self) -> None:
        item = TodoItem(timer_started_at=datetime(2026, 5, 1, 23))
        self.assertEqual(
            activity_date(item, "2026-05-02", "2026-05-03", "2026-05-04"),
            "2026-05-03",
        )

    def test_report_does_not_present_incomplete_output_as_finished(self) -> None:
        response = b'{"status":"incomplete","output_text":"Partial"}'
        with patch("urllib.request.urlopen") as urlopen:
            urlopen.return_value.__enter__.return_value.read.return_value = response
            with self.assertRaisesRegex(RuntimeError, "incomplete"):
                generate_openai_report("test", [], "2026-05-01", "2026-05-31")

    def test_report_cannot_group_active_and_archive_from_same_file(self) -> None:
        with TemporaryDirectory() as folder:
            path = Path(folder) / "todo.txt"
            path.write_text("x 2026-05-01 Done\n", encoding="utf-8")
            store = TodoStore()
            store.load(path)
            with self.assertRaises(ValueError):
                report_tasks_in_range(store, path, "2026-05-01", "2026-05-31")

    def test_report_includes_matching_task_snapshots_and_no_internal_ids(self) -> None:
        with TemporaryDirectory() as folder:
            archive = Path(folder) / "archive.txt"
            archive.write_text(
                "x 2026-05-01 Archived tid:hidden\nx 2026-04-30 Outside\n",
                encoding="utf-8-sig",
            )
            store = TodoStore()
            task = store.add_from_text(
                "Open +work spent:123:00:01 lastworked:2026-05-17-10-05-05"
            )
            store.add_from_text("x 2026-05-31 Finished")
            tasks = report_tasks_in_range(store, archive, "2026-05-01", "2026-05-31")
            task.description = "Edit after submission"

        with patch("urllib.request.urlopen") as urlopen:
            response = {"output": [{"content": [{"text": "Report"}]}]}
            urlopen.return_value.__enter__.return_value.read.return_value = json.dumps(response)
            result = generate_openai_report("test-key", tasks, "2026-05-01", "2026-05-31")

        self.assertEqual(result, "Report")
        request = urlopen.call_args.args[0]
        payload = json.loads(request.data)
        rows = json.loads(payload["input"])["tasks"]
        self.assertEqual([row["description"] for row in rows], [
            "Archived", "Open +work", "Finished"
        ])
        self.assertEqual(rows[1]["lifetime_spent"], "123:00:01")
        self.assertNotIn(b"test-key", request.data)
        self.assertNotIn(b"hidden", request.data)
