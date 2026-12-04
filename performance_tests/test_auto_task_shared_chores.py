"""
Performance reminders ("N appraisal(s) in your team are overdue", "Your results for ... are due") read the same for everybody, so every person
gets their OWN task for the same chore. Refreshing the list must leave each person's task alone - it used to treat the other people's copies as
"handed over to someone else", cancelling them, then re-opening them on the next person's turn: every 10 minutes the task history filled with
"Handed over to someone else." / "Back with this person." and only the last person in the loop kept an open task.
"""

from app.models.task import Task, TaskUpdate
from app.services import auto_tasks
from performance_tests.conftest import add_user

ROW = {"message": "10 appraisal(s) in your team are overdue.", "link": "/admin/performance/appraisals"}


def _run(monkeypatch, db, who):
    monkeypatch.setattr("app.services.performance_ops.due_items", lambda _db, _today: {u.id: [dict(ROW)] for u in who})
    auto_tasks.refresh_performance_tasks(db)
    db.expire_all()


def test_everyone_keeps_their_own_copy_of_a_shared_chore(client, db, monkeypatch):
    who = [add_user(db, name, "hr") for name in ("agnes1", "boaz22", "carol3")]
    for _ in range(4):  # four refresh cycles = 40 minutes of housekeeping
        _run(monkeypatch, db, who)
        for u in who:
            task = db.query(Task).filter_by(source_type="perf_due", assigned_to_id=u.id).one()
            assert task.status == "todo", (u.username, task.status)  # still open for every one of them, every time
    notes = [t.note for t in db.query(TaskUpdate).all()]
    assert not any("Handed over" in n or "Back with this person" in n for n in notes)  # no flip-flopping in the history


def test_a_finished_chore_still_closes_for_the_person_it_belongs_to(client, db, monkeypatch):
    who = [add_user(db, name, "hr") for name in ("agnes1", "boaz22")]
    _run(monkeypatch, db, who)
    _run(monkeypatch, db, who[:1])  # boaz22's chore is no longer flagged
    mine = db.query(Task).filter_by(source_type="perf_due", assigned_to_id=who[0].id).one()
    theirs = db.query(Task).filter_by(source_type="perf_due", assigned_to_id=who[1].id).one()
    assert mine.status == "todo" and theirs.status == "done"