"""Short transactions, entity-scoped locks and atomic conflict handling."""

from contextlib import contextmanager
import hashlib
import json

from sqlalchemy import BigInteger, bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import insert as postgres_insert


# Commit database operations that complete normally; roll back on any exception and continue propagating the error.
@contextmanager
def transaction(engine):
    with engine.connect() as connection:
        try:
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise


# Hash domain and entity identities into transaction-level advisory locks to serialize processing for the same business entity.
def lock_entity(connection, domain, *identity):
    connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _lock_key(domain, *identity)})


def _lock_key(domain, *identity):
    data = json.dumps([domain, *identity], separators=(",", ":")).encode()
    return int.from_bytes(hashlib.blake2b(data, digest_size=8).digest(), "big", signed=True)


def lock_entities(connection, identities):
    keys = [_lock_key(*identity) for identity in identities]
    if keys:
        connection.execute(text(
            "SELECT pg_advisory_xact_lock(key) FROM unnest(:keys) WITH ORDINALITY AS keys(key, position) "
            "ORDER BY position"
        ).bindparams(bindparam("keys", type_=ARRAY(BigInteger))), {"keys": keys}).all()


# Create PostgreSQL insert statements for the target table to reuse for conflict handling.
def insert_statement(connection, table):
    return postgres_insert(table)


# Ignore duplicate inserts based on the specified unique key to support idempotent record initialization.
def insert_missing(connection, table, values, keys):
    return connection.execute(insert_statement(connection, table).values(**values)
                              .on_conflict_do_nothing(index_elements=keys))
