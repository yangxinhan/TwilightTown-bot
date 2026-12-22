"""Schedule persistence. Call these blocking operations with asyncio.to_thread."""

import functools
import random
import time
from contextlib import contextmanager
from datetime import timedelta

from mysql.connector import Error, errorcode

from tutoring_store import BaseStore

# Results of the write operations.
OK = 'ok'
DUPLICATE = 'duplicate'
CONFLICT = 'conflict'
NOT_FOUND = 'not_found'
NOT_OWNER = 'not_owner'
# The slot has lessons created before teacher_id existed; nobody can claim them
# by display name, so an administrator has to backfill the owner.
OWNER_MISSING = 'owner_missing'
# Several of the caller's lessons match; they must say which one.
AMBIGUOUS = 'ambiguous'

DEADLOCK_ATTEMPTS = 3


def retry_deadlock(operation):
    """Rerun a transaction that InnoDB rolled back as a deadlock victim.

    Locking reads of an empty slot take gap locks, so two unrelated writes can
    deadlock. The whole transaction was undone, so repeating it is safe.
    """
    @functools.wraps(operation)
    def wrapper(*args, **kwargs):
        for attempt in range(1, DEADLOCK_ATTEMPTS + 1):
            try:
                return operation(*args, **kwargs)
            except Error as error:
                if error.errno != errorcode.ER_LOCK_DEADLOCK or attempt == DEADLOCK_ATTEMPTS:
                    raise
            time.sleep(random.uniform(0.02, 0.1) * attempt)
    return wrapper


def _seconds(value):
    """Compare TIME columns (timedelta) with HH:MM input."""
    if value is None:
        return None  # Lessons older than the etime column.
    if isinstance(value, timedelta):
        return int(value.total_seconds())
    hours, minutes, seconds = (*str(value).split(':'), 0)[:3]
    return int(hours) * 3600 + int(minutes) * 60 + int(seconds)


def _is_chosen(lesson, title, etime, *, exact):
    """Match the optional selectors; loosely, ignore outer spaces and seconds."""
    if title and (lesson['title'] != title if exact else lesson['title'].strip() != title.strip()):
        return False
    if not etime:
        return True
    stored, chosen = _seconds(lesson['etime']), _seconds(etime)
    return stored is not None and (stored == chosen if exact else stored // 60 == chosen // 60)


class ScheduleStore(BaseStore):
    @contextmanager
    def _cursor(self, *, write=False):
        with super()._cursor(write=write) as cursor:
            if write:
                # Locking an empty slot needs gap locks, which READ COMMITTED lacks.
                cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
            yield cursor

    def list_lessons(self, date):
        with self._cursor() as cursor:
            cursor.execute(
                """SELECT stime, etime, title, description, teacher
                   FROM schedule WHERE date = %s ORDER BY stime""",
                (date,),
            )
            return cursor.fetchall()

    @retry_deadlock
    def add_lesson(self, date, stime, etime, title, description, teacher_id, teacher):
        with self._cursor(write=True) as cursor:
            # Legacy rows have no ID, so duplicates of them are matched by name.
            cursor.execute(
                """SELECT id FROM schedule
                   WHERE date = %s AND stime = %s AND etime = %s AND title = %s
                     AND (teacher_id = %s OR (teacher_id IS NULL AND teacher = %s))
                   FOR UPDATE""",
                (date, stime, etime, title, teacher_id, teacher),
            )
            if cursor.fetchall():
                return DUPLICATE
            cursor.execute(
                """INSERT INTO schedule (date, stime, etime, title, description, teacher, teacher_id)
                   VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                (date, stime, etime, title, description, teacher, teacher_id),
            )
            return OK

    @staticmethod
    def _find_owned(cursor, date, stime, user_id, title, etime):
        """Return (status, lessons), locking the slot until the transaction ends.

        OK returns the caller's lesson, plus any copies equal in title and both
        times; AMBIGUOUS returns the lessons to choose from.
        """
        cursor.execute(
            """SELECT id, title, etime, description, teacher, teacher_id
               FROM schedule WHERE date = %s AND stime = %s ORDER BY id FOR UPDATE""",
            (date, stime),
        )
        lessons = cursor.fetchall()
        if not lessons:
            return NOT_FOUND, []
        has_legacy = any(lesson['teacher_id'] is None for lesson in lessons)
        if not any(lesson['teacher_id'] == user_id for lesson in lessons):
            return (OWNER_MISSING if has_legacy else NOT_OWNER), []
        # A lesson without an owner ID may be the one the caller means.
        candidates = [lesson for lesson in lessons if lesson['teacher_id'] in (user_id, None)]
        matches = ([lesson for lesson in candidates if _is_chosen(lesson, title, etime, exact=True)]
                   or [lesson for lesson in candidates if _is_chosen(lesson, title, etime, exact=False)])
        if not matches:
            return NOT_FOUND, []
        if len({(lesson['title'], _seconds(lesson['etime'])) for lesson in matches}) > 1:
            return AMBIGUOUS, matches
        owned = [lesson for lesson in matches if lesson['teacher_id'] == user_id]
        return (OK, owned) if owned else (OWNER_MISSING, [])

    @retry_deadlock
    def edit_lesson(self, date, stime, user_id, *, title=None, etime=None, new_date=None, new_stime=None,
                    new_etime=None, new_title=None, new_description=None):
        """Return (status, lessons before the edit), or the choices when ambiguous."""
        with self._cursor(write=True) as cursor:
            status, lessons = self._find_owned(cursor, date, stime, user_id, title, etime)
            if status != OK:
                return status, lessons
            lesson = lessons[0]
            ids = [copy['id'] for copy in lessons]
            update_date = new_date or date
            update_stime = new_stime or stime
            update_etime = new_etime or lesson['etime']
            update_title = new_title or lesson['title']
            placeholders = ', '.join(['%s'] * len(ids))
            cursor.execute(
                f"""SELECT id FROM schedule
                    WHERE date = %s AND stime = %s AND etime <=> %s AND title = %s
                      AND (teacher_id = %s OR (teacher_id IS NULL AND teacher = %s))
                      AND id NOT IN ({placeholders})
                    FOR UPDATE""",
                (update_date, update_stime, update_etime, update_title,
                 user_id, lesson['teacher'], *ids),
            )
            if cursor.fetchall():
                return CONFLICT, []
            for copy in lessons:
                cursor.execute(
                    """UPDATE schedule
                       SET date = %s, stime = %s, etime = %s, title = %s, description = %s
                       WHERE id = %s""",
                    (update_date, update_stime, update_etime, update_title,
                     new_description or copy['description'], copy['id']),
                )
            return OK, lessons

    @retry_deadlock
    def cancel_lesson(self, date, stime, user_id, *, title=None, etime=None):
        """Return (status, cancelled lessons), or the choices when ambiguous."""
        with self._cursor(write=True) as cursor:
            status, lessons = self._find_owned(cursor, date, stime, user_id, title, etime)
            if status == OK:
                for lesson in lessons:
                    cursor.execute("DELETE FROM schedule WHERE id = %s", (lesson['id'],))
            return status, lessons
