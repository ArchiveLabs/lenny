
import logging
from sqlalchemy import create_engine
from sqlalchemy.orm import scoped_session, sessionmaker, declarative_base
from lenny.configs import DB_URI, DEBUG

logger = logging.getLogger(__name__)
# Only use client_encoding for PostgreSQL, not SQLite
engine_kwargs = {'echo': DEBUG}
if not DB_URI.startswith('sqlite'):
    engine_kwargs['client_encoding'] = 'utf8'
    # Per worker process. docker/utils/pg_tune.sh sizes max_connections from this:
    # workers x (POOL_SIZE + MAX_OVERFLOW) + 10. Keep the two in step.
    engine_kwargs.update(pool_size=10, max_overflow=10, pool_timeout=10, pool_pre_ping=True)
elif ':memory:' in DB_URI:
    # An in-memory SQLite database lives inside a single connection, so the
    # default pool hands each checkout a fresh, empty database. That is
    # invisible until something returns a connection mid-test — the app's
    # `db_session.remove()` teardown does exactly that after every request —
    # at which point the schema appears to vanish. StaticPool keeps one
    # connection for the process; `check_same_thread` lets TestClient's worker
    # thread reuse it. Applies only under TESTING, where DB_URI is :memory:.
    from sqlalchemy.pool import StaticPool
    engine_kwargs['poolclass'] = StaticPool
    engine_kwargs['connect_args'] = {'check_same_thread': False}
engine = create_engine(DB_URI, **engine_kwargs)
session = scoped_session(sessionmaker(
    bind=engine, autocommit=False, autoflush=False))

class LennyBase:
    @classmethod
    def get_many(cls, offset=None, limit=None):
        return session.query(cls).offset(offset).limit(limit).all()

Base = declarative_base(cls=LennyBase)

_ol_threads = None


def ol_threads():
    """Threads for routes that wait on Open Library, kept apart from the shared pool:
    a slow Open Library then fills these, never the threads readers' auth checks need.
    Created on first use, inside the worker's event loop."""
    global _ol_threads
    if _ol_threads is None:
        import anyio
        _ol_threads = anyio.CapacityLimiter(4)
    return _ol_threads


async def run_blocking(fn, *args, limiter=None, **kwargs):
    """Run blocking `fn` in the thread pool so a slow call (Open Library, the
    mailer) cannot stall every other request on this worker.

    `session` is thread-local and the app's cleanup middleware only clears the
    event-loop thread's, so the pool thread clears its own when done; otherwise
    a failed transaction would be inherited by whichever request lands there next.
    `limiter` (e.g. `ol_threads()`) caps how many such calls run at once.
    """
    import anyio

    def call():
        try:
            return fn(*args, **kwargs)
        finally:
            session.remove()

    return await anyio.to_thread.run_sync(call, limiter=limiter)


def init():
    """Initialize database session.

    Schema creation is handled by Alembic migrations.
    Run `alembic upgrade head` to apply migrations.
    """
    return session
