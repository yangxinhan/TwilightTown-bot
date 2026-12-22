"""Schedule persistence. Call these blocking operations with asyncio.to_thread."""

import functools
import random
import time
from contextlib import contextmanager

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
# Several lessons in the slot may be the caller's; they must give an ID.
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
    def _find_owned(cursor, date, stime, user_id, lesson_id):
        """Return (status, lessons), locking the slot until the transaction ends.

        OK returns exactly one lesson; AMBIGUOUS returns the lessons to choose from.
        """
        cursor.execute(
            """SELECT id, title, etime, description, teacher, teacher_id
               FROM schedule WHERE date = %s AND stime = %s ORDER BY id FOR UPDATE""",
            (date, stime),
        )
        lessons = cursor.fetchall()
        if lesson_id is not None:
            lessons = [lesson for lesson in lessons if lesson['id'] == lesson_id]
        if not lessons:
            return NOT_FOUND, []
        if not any(lesson['teacher_id'] == user_id for lesson in lessons):
            has_legacy = any(lesson['teacher_id'] is None for lesson in lessons)
            return (OWNER_MISSING if has_legacy else NOT_OWNER), []
        # A lesson without an owner ID may be the one the caller means.
        choices = [lesson for lesson in lessons if lesson['teacher_id'] in (user_id, None)]
        return (OK if len(choices) == 1 else AMBIGUOUS), choices

    @retry_deadlock
    def edit_lesson(self, date, stime, user_id, *, lesson_id=None, new_date=None, new_stime=None,
                    new_etime=None, new_title=None, new_description=None):
        """Return (status, [lesson before the edit]), or the choices when ambiguous."""
        with self._cursor(write=True) as cursor:
            status, lessons = self._find_owned(cursor, date, stime, user_id, lesson_id)
            if status != OK:
                return status, lessons
            lesson = lessons[0]
            update_date = new_date or date
            update_stime = new_stime or stime
            update_etime = new_etime or lesson['etime']
            update_title = new_title or lesson['title']
            # A new description alone cannot conflict, even among existing duplicates.
            if new_date or new_stime or new_etime or new_title:
                cursor.execute(
                    """SELECT id FROM schedule
                       WHERE date = %s AND stime = %s AND etime <=> %s AND title = %s
                         AND (teacher_id = %s OR (teacher_id IS NULL AND teacher = %s))
                         AND id <> %s
                       FOR UPDATE""",
                    (update_date, update_stime, update_etime, update_title,
                     user_id, lesson['teacher'], lesson['id']),
                )
                if cursor.fetchall():
                    return CONFLICT, []
            cursor.execute(
                """UPDATE schedule
                   SET date = %s, stime = %s, etime = %s, title = %s, description = %s
                   WHERE id = %s""",
                (update_date, update_stime, update_etime, update_title,
                 new_description or lesson['description'], lesson['id']),
            )
            return OK, lessons

    @retry_deadlock
    def cancel_lesson(self, date, stime, user_id, *, lesson_id=None):
        """Return (status, [cancelled lesson]), or the choices when ambiguous."""
        with self._cursor(write=True) as cursor:
            status, lessons = self._find_owned(cursor, date, stime, user_id, lesson_id)
            if status == OK:
                cursor.execute("DELETE FROM schedule WHERE id = %s", (lessons[0]['id'],))
            return status, lessons
