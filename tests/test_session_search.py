"""PostgreSQL search isolation, filters, literal input and atomic replacement."""

from concurrent.futures import ThreadPoolExecutor
import unittest

from database.engine import engine_for
from storage.session_search import session_search
from tests.database_fixtures import use_postgres


class SessionSearchTests(unittest.TestCase):
    # Create an independent search database and fixed host namespace.
    def setUp(self):
        self.engine = engine_for(use_postgres(self))
        self.host = 'a' * 64

    # Completely replace the test text of the specified session with the search document, optionally overriding host identity.
    def replace(self, session, texts, host=None):
        return session_search(self.engine, 'replace', {
            'host_id': host or self.host, 'session_id': session,
            'documents': [dict(seq=i, time=i, type='user/message', surface='current', text=text)
                          for i, text in enumerate(texts)],
        })

    # Construct search requests for fixed hosts and session sets, allowing tests to override filter and pagination parameters.
    def query(self, **options):
        return session_search(self.engine, 'query', dict(
            host_id=self.host, sessions=['session-a', 'session-b'], query='Scene', **options))

    # Verify that search enforces both host and session scope constraints, hiding text from other principals.
    def test_host_and_session_scope_are_enforced(self):
        self.replace('session-a', ['Scene A', 'Scene B'])
        self.replace('session-secret', ['Scene private'])
        self.replace('session-b', ['Scene other host'], host='b' * 64)
        self.assertEqual([row['seq'] for row in self.query()['items']], [1, 0])
        self.assertEqual(len(self.query(grouped=True)['items']), 1)

    # Verify filter boundaries for sequence numbers, display surfaces, and pagination cursor behavior.
    def test_inclusive_filters_and_pagination(self):
        self.replace('session-a', ['Scene one', 'Scene two', 'Scene three'])
        filters = [{'kind': 'seq', 'from': 1, 'to': 2}, {'kind': 'surface', 'values': ['current']}]
        first = self.query(filters=filters, limit=1)
        self.assertTrue(first['hasMore'])
        self.assertEqual(first['items'][0]['seq'], 2)
        second = self.query(filters=filters, limit=1, offset=1)
        self.assertFalse(second['hasMore'])
        self.assertEqual(second['items'][0]['seq'], 1)

    # Verify that during concurrent index replacement, reads only see the complete old or new version.
    def test_replacement_is_atomic_for_concurrent_readers(self):
        self.replace('session-a', ['Scene'] * 40)
        # Alternate between full batch index replacement and count reads to detect partial batch reads.
        def operation(i):
            if i % 2:
                self.replace('session-a', ['Scene new'] * 60)
            else:
                return len(self.query(limit=100)['items'])
        with ThreadPoolExecutor(max_workers=8) as pool:
            counts = [n for n in pool.map(operation, range(24)) if n is not None]
        self.assertTrue(all(n in (40, 60) for n in counts), counts)

    # Verify that special characters in queries are treated literally, and invalid substitutions do not corrupt original data.
    def test_literals_and_invalid_replace_preserve_existing_data(self):
        self.replace('session-a', ["Scene ' OR 1=1 -- %_", 'Plain text'])
        result = session_search(self.engine, 'query', {
            'host_id': self.host, 'sessions': ['session-a'], 'query': '%_',
        })
        self.assertEqual(len(result['items']), 1)
        with self.assertRaises(ValueError):
            session_search(self.engine, 'replace', {
                'host_id': self.host, 'session_id': 'session-a', 'documents': [None],
            })
        self.assertEqual(len(self.query()['items']), 1)

    def test_incremental_replace_preserves_unaffected_rows_and_deletes_explicit_sequences(self):
        self.replace('session-a', ['Scene zero', 'Scene one', 'Scene two'])
        session_search(self.engine, 'replace', {
            'host_id': self.host, 'session_id': 'session-a', 'incremental': True,
            'removed_seqs': [1], 'documents': [
                dict(seq=0, time=0, type='user/message', surface='shadowed', text='Scene zero'),
                dict(seq=3, time=3, type='user/message', surface='current', text='Scene three'),
            ],
        })
        self.assertEqual([row['seq'] for row in self.query()['items']], [3, 2, 0])
        current = self.query(filters=[{'kind': 'surface', 'values': ['current']}])
        self.assertEqual([row['seq'] for row in current['items']], [3, 2])
        with self.assertRaises(ValueError):
            session_search(self.engine, 'replace', {
                'host_id': self.host, 'session_id': 'session-a', 'incremental': True,
                'removed_seqs': [True], 'documents': [],
            })
        self.assertEqual([row['seq'] for row in self.query()['items']], [3, 2, 0])

    def test_grouped_query_deduplicates_sessions_and_orders_by_native_time(self):
        self.replace('session-a', ['Scene early', 'Scene late'])
        self.replace('session-b', ['Scene another session'])
        session_search(self.engine, 'replace', {
            'host_id': self.host, 'session_id': 'session-a', 'incremental': True,
            'documents': [dict(seq=0, time=100, type='user/message', surface='current', text='Scene native time')],
        })
        request = {'host_id': self.host, 'sessions': ['session-a', 'session-a', 'session-b'],
                   'query': 'Scene', 'grouped': True, 'limit': 1}
        first = session_search(self.engine, 'query', request)
        self.assertEqual(first['items'][0]['sessionId'], 'session-a')
        self.assertEqual(first['items'][0]['seq'], 0)
        self.assertTrue(first['hasMore'])
        second = session_search(self.engine, 'query', {**request, 'offset': 1})
        self.assertEqual(second['items'][0]['sessionId'], 'session-b')
        self.assertFalse(second['hasMore'])
