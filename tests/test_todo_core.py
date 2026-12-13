from datetime import datetime, timedelta
import unittest

from todo_core import (
    TodoFormatError,
    TodoItem,
    TodoStore,
    compose_task_description,
    is_date_string,
    parse_todo_line,
    serialize_todo_line,
    split_task_description_tags,
)


class TaskTagHelperTest(unittest.TestCase):
    def test_split_task_description_tags_keeps_non_project_tokens(self) -> None:
        description, tags = split_task_description_tags(
            "Write report +client @desk +urgent"
        )

        self.assertEqual(description, "Write report @desk")
        self.assertEqual(tags, ["+client", "+urgent"])

    def test_compose_task_description_normalizes_tags(self) -> None:
        self.assertEqual(
            compose_task_description("Write report", "client +urgent"),
            "Write report +client +urgent",
        )

    def test_compose_task_description_moves_inline_tags_to_end(self) -> None:
        self.assertEqual(
            compose_task_description("Write +client report", "+urgent"),
            "Write report +client +urgent",
        )

    def test_todo_item_projects_uses_split_task_description_tags(self) -> None:
        item = TodoItem(description="Task +one @ctx +two")

        self.assertEqual(item.projects, ["+one", "+two"])


class TaskFormatTest(unittest.TestCase):
    def test_calendar_dates(self) -> None:
        self.assertTrue(is_date_string("2024-02-29"))
        self.assertFalse(is_date_string("2025-02-29"))

    def test_invalid_calendar_values_raise_format_errors(self) -> None:
        for line in ("2025-02-29 Task", "Task active:2026-02-30-09-00-00"):
            with self.subTest(line=line), self.assertRaises(TodoFormatError):
                parse_todo_line(line)

    def test_preserve_sentence_ending_with_spent_label(self) -> None:
        item = parse_todo_line("Budget spent: ask Pat spent:90s")
        self.assertEqual(item.description, "Budget spent: ask Pat")
        self.assertEqual(serialize_todo_line(item), "Budget spent: ask Pat spent:00:01:30")

    def test_leading_metadata_keeps_literal_description_prefixes(self) -> None:
        for line in (
            "tid:a x text",
            "spent:1s (B) literal priority",
            "tid:b 2025-02-30 literal date",
            "x 2026-03-01 tid:c 2025-04-10 literal date",
        ):
            with self.subTest(line=line):
                task = parse_todo_line(line)
                loaded = parse_todo_line(serialize_todo_line(task))
                self.assertEqual(loaded.description, task.description)
                self.assertEqual(loaded.completed, task.completed)
                self.assertEqual(loaded.priority, task.priority)
                self.assertEqual(loaded.creation_date, task.creation_date)


class TaskMutationTest(unittest.TestCase):
    def setUp(self) -> None:
        self.store = TodoStore()
        self.first = self.store.add_from_text("First tid:first")
        self.start = datetime(2026, 5, 1, 11)
        self.store.start_timer(self.first.id, self.start)

    def test_switch_timer_uses_one_instant(self) -> None:
        second = self.store.add_from_text("Second")
        switch = self.start + timedelta(seconds=75)
        self.store.start_timer(second.id, switch)
        self.assertEqual(self.first.time_spent_seconds, 75)
        self.assertEqual(self.first.last_worked_at, second.timer_started_at)

    def test_bad_timer_target_does_not_stop_previous_timer(self) -> None:
        with self.assertRaises(KeyError):
            self.store.start_timer("missing")
        self.assertEqual(self.store.running_items(), [self.first])

    def test_completed_task_cannot_start_a_timer(self) -> None:
        done = self.store.add_from_text("x Done")
        with self.assertRaises(ValueError):
            self.store.start_timer(done.id)
        self.assertEqual(self.store.running_items(), [self.first])

    def test_invalid_edit_leaves_item_unchanged(self) -> None:
        before = self.store.serialize_content()
        with self.assertRaises(ValueError):
            self.store.update_item(self.first.id, description="Edited", priority="AB")
        self.assertEqual(self.store.serialize_content(), before)

    def test_cannot_add_a_duplicate_task_id(self) -> None:
        with self.assertRaises(TodoFormatError):
            self.store.add_from_text("Another tid:first")
        self.assertEqual(self.store.items, [self.first])

    def test_new_active_metadata_cannot_introduce_a_second_timer(self) -> None:
        with self.assertRaises(TodoFormatError):
            self.store.add_from_text("Second active:2026-05-01-12-00-00")
        self.assertEqual(self.store.running_items(), [self.first])

    def test_edit_cannot_silently_turn_a_note_into_timer_metadata(self) -> None:
        with self.assertRaises(TodoFormatError):
            self.store.update_item(self.first.id, description="First spent:3600s")
        self.assertEqual(self.first.description, "First")

    def test_multiple_values_for_a_metadata_field_do_not_silently_overwrite(self) -> None:
        for line in ("Task tid:a tid:b", "Task spent:20s spent:3s"):
            with self.subTest(line=line), self.assertRaises(TodoFormatError):
                parse_todo_line(line)
