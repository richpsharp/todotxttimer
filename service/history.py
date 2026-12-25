"""Account-scoped, append-only sync logs stored in bounded Firestore documents."""

from collections import Counter
import json

from todo_sync_protocol import SyncConflict


PAGE_BYTES = 512 * 1024


class History:
    """Pack newline-delimited batches into numbered pages under a list.

    The list document holds the cursor and page count. A batch can span pages.
    The last page and metadata change together in the grant-check transaction.
    """

    def __init__(self, transaction, reference, state: dict, usage: Counter):
        """Separate storage metadata from the public list state.

        Args:
            transaction: Current Firestore transaction.
            reference: Private or manual list under the authenticated account.
            state: Mutable document dict. Remove the storage-only fields before
                returning any remaining metadata to a client.
            usage: Per-request document operation counters.
        """
        self.transaction = transaction
        self.reference = reference
        self.pages = reference.collection("history_pages")
        self.usage = usage
        self.tail = b""
        self.legacy = None
        if "history" in state:
            self.legacy = json.loads(state.pop("history"))
            self.cursor, self.page_count = len(self.legacy), 0
        elif "cursor" in state:
            self.cursor, self.page_count = state.pop("cursor"), state.pop("pages")
            if bool(self.cursor) != bool(self.page_count):
                raise SyncConflict("Inconsistent history length.")
        elif state.get("state") == "published" or "pages" in state:
            raise SyncConflict("Missing library history.")
        else:
            self.cursor = self.page_count = 0

    def read(self, after: int = 0) -> list[dict]:
        """Read only pages needed for a pull, or all receipts for validation.

        Args:
            after: Number of batches already accepted by the requesting device.

        Returns:
            Ordered batches strictly after the cursor. An up-to-date poll
            performs no page reads.

        Raises:
            SyncConflict: Unknown cursor or an incomplete stored log.
        """
        if not 0 <= after <= self.cursor:
            raise SyncConflict("Unknown library revision.")
        if after == self.cursor:
            return []
        if self.legacy is not None:
            return self.legacy[after:]

        needed = self.cursor - after
        pieces = []
        lines = 0
        for index in reversed(range(self.page_count)):
            self.usage["read_attempts"] += 1
            page = self.pages.document(str(index)).get(transaction=self.transaction)
            if not page.exists:
                raise SyncConflict("Missing history page.")
            block = page.get("data")
            if not block or (not pieces and not block.endswith(b"\n")):
                raise SyncConflict("Incomplete history page.")
            if not pieces:
                self.tail = block
            pieces.append(block)
            lines += block.count(b"\n")
            # The first record may begin on an earlier page. Stop only after
            # finding its preceding newline or reaching the start of the log.
            if lines > needed:
                break
        if lines < needed or (len(pieces) == self.page_count and lines != self.cursor):
            raise SyncConflict("Incomplete history.")
        return [json.loads(line) for line in b"".join(reversed(pieces)).splitlines()[-needed:]]

    def append(self, batch: dict, state: dict) -> None:
        """Commit a validated batch and its list state without rewriting full pages.

        Args:
            batch: New batch accepted by exchange after reading this log, or
                the empty snapshot for an initial publication.
            state: Public slot fields, including any timer decision. An empty
                dict for disposable lists. Never mutated by this method.
        """
        if self.legacy is not None:
            # Migrate the previous inline format only on a successful commit.
            self.tail = b"".join(json.dumps(entry).encode() + b"\n" for entry in self.legacy)
        elif self.page_count and not self.tail:
            raise SyncConflict("History was not read before appending.")
        start = self.page_count
        if start and len(self.tail) < PAGE_BYTES:
            start -= 1
        elif start:
            self.tail = b""
        data = self.tail
        if batch["changes"]:
            data += json.dumps(batch).encode() + b"\n"
            self.cursor += 1
        for offset in range(0, len(data), PAGE_BYTES):
            self.transaction.set(self.pages.document(str(start)), {"data": data[offset:offset + PAGE_BYTES]})
            self.usage["writes"] += 1
            start += 1
        self.transaction.set(self.reference, {**state, "cursor": self.cursor, "pages": start})
        self.usage["writes"] += 1
