"""Let the jobs keep in PostgreSQL what they have announced. The tests are those without a database."""

from integration.test_history_feature import PostgresBotTestCase
import test_jobs


class BilibiliTests(PostgresBotTestCase, test_jobs.BilibiliTests):
    test_one_query_reads_everything = None  # Only the fake counts.


class PizzaIndexTests(PostgresBotTestCase, test_jobs.PizzaIndexTests):
    pass
