"""Thread lifecycle and subscription-facing queries."""

from ..ports.repositories import Repository


class ThreadManager:
    def __init__(self, store: Repository):
        self.store = store

    def list(self):
        return self.store.threads()

    def get(self, thread_id):
        return self.store.thread(thread_id)

    def poll_assignment(self, assignment_id):
        return self.store.poll_assignment_events(assignment_id)
