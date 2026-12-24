from __future__ import annotations

import pytest


def _scheduler():
    from xdist.scheduler.loadgroup import LoadGroupScheduling

    class Scheduler(LoadGroupScheduling):
        # pytest-xdist 3.8.0 puts the finished tests of a lost worker back in the queue. A worker that takes only those has
        # nothing to report, so it gets no more work and the run never ends.
        def remove_node(self, node):
            left = {}
            for scope, unit in self.assigned_work.pop(node).items():
                if todo := {test: done for test, done in unit.items() if not done}:
                    left[scope] = todo
            if not left:
                return None
            scope = next(iter(left))
            crashed = next(iter(left[scope]))
            del left[scope][crashed]
            if not left[scope]:
                del left[scope]
            self.workqueue.update(left)
            for other in self.assigned_work:
                self._reschedule(other)
            return crashed

        # a worker holds back its last test until it hears what follows, so one waiting test is not enough
        def _reschedule(self, node):
            if node.shutting_down or node not in self.registered_collections:
                return
            while self.workqueue and self._pending_of(self.assigned_work[node]) <= 2:
                self._assign_work_unit(node)
            if not self.workqueue:
                node.shutdown()

    return Scheduler


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_make_scheduler(config, log):
    return _scheduler()(config, log) if config.getoption("dist", "no") == "loadgroup" else None
