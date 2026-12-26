"""
test_models.py

Rules every table keeps.
"""

from sqlalchemy import DateTime

from app.db.models import Base


def test_saved_times_come_from_python_not_the_database():
    """
    ``func.now()`` is in whatever time zone Postgres runs in, and everything
    else is in UTC. SQLite's is always UTC, so no other test would notice.
    """
    by_database = [
        f"{column} {default}"
        for table in Base.metadata.sorted_tables
        for column in table.columns
        if isinstance(column.type, DateTime)
        for default in (column.default, column.onupdate)
        if default is not None and default.is_clause_element
    ]
    assert by_database == []
