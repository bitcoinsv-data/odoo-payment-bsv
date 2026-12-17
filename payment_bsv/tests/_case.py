"""Base class of the pure-core tests.

Inside Odoo it is an Odoo test case without a database, so the module's test run
collects the core tests too. Outside Odoo it is a plain `unittest.TestCase`.
"""

import unittest

try:
    from odoo.tests.common import BaseCase, tagged

    @tagged("post_install", "-at_install", "payment_bsv")
    class CoreCase(BaseCase):
        """No database is used by these tests."""
except ImportError:
    class CoreCase(unittest.TestCase):
        """Plain unittest case."""
