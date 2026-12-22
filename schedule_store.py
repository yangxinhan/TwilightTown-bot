"""Schedule persistence. Call these blocking operations with asyncio.to_thread."""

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


class ScheduleStore(BaseStore):
    def list_lessons(self, date):
        with self._cursor() as cursor:
            cursor.execute(
                """SELECT stime, etime, title, description, teacher
                   FROM schedule WHERE date = %s ORDER BY stime""",
                (date,),
            )
            return cursor.fetchall()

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
    def _find_owned(cursor, date, stime, user_id):
        """Return (status, lesson), locking the slot until the transaction ends."""
        cursor.execute(
            """SELECT id, title, etime, description, teacher, teacher_id
               FROM schedule WHERE date = %s AND stime = %s ORDER BY id FOR UPDATE""",
            (date, stime),
        )
        lessons = cursor.fetchall()
        for lesson in lessons:
            if lesson['teacher_id'] == user_id:
                return OK, lesson
        if not lessons:
            return NOT_FOUND, None
        if any(lesson['teacher_id'] is None for lesson in lessons):
            return OWNER_MISSING, None
        return NOT_OWNER, None

    def edit_lesson(self, date, stime, user_id, *, new_date=None, new_stime=None,
                    new_etime=None, new_title=None, new_description=None):
        """Return (status, lesson as it was before the edit)."""
        with self._cursor(write=True) as cursor:
            status, lesson = self._find_owned(cursor, date, stime, user_id)
            if status != OK:
                return status, None
            update_date = new_date or date
            update_stime = new_stime or stime
            update_etime = new_etime or lesson['etime']
            update_title = new_title or lesson['title']
            update_description = new_description or lesson['description']
            cursor.execute(
                """SELECT id FROM schedule
                   WHERE date = %s AND stime = %s AND etime = %s AND title = %s
                     AND (teacher_id = %s OR (teacher_id IS NULL AND teacher = %s))
                     AND id != %s
                   FOR UPDATE""",
                (update_date, update_stime, update_etime, update_title,
                 user_id, lesson['teacher'], lesson['id']),
            )
            if cursor.fetchall():
                return CONFLICT, None
            cursor.execute(
                """UPDATE schedule
                   SET date = %s, stime = %s, etime = %s, title = %s, description = %s
                   WHERE id = %s""",
                (update_date, update_stime, update_etime, update_title,
                 update_description, lesson['id']),
            )
            return OK, lesson

    def cancel_lesson(self, date, stime, user_id):
        """Return (status, cancelled lesson)."""
        with self._cursor(write=True) as cursor:
            status, lesson = self._find_owned(cursor, date, stime, user_id)
            if status == OK:
                cursor.execute("DELETE FROM schedule WHERE id = %s", (lesson['id'],))
            return status, lesson
