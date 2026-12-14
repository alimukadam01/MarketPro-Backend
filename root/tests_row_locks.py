"""
A row lock never reaches across a nullable join.

PostgreSQL refuses FOR UPDATE on the nullable side of an outer join, and
select_related joins a nullable foreign key with one. SQLite ignores
select_for_update altogether, so a test that runs the query cannot catch it:
every stock transfer failed with a 500 in production (14 Dec 2026) while the
suite passed. This reads the source instead. A select_for_update() chained with
select_related() must say which rows it locks, with of=('self',) or similar.
"""
import ast
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

APPS = ('accounts', 'audit', 'backlog', 'core', 'inventory', 'projects',
        'root', 'sales', 'targets')


def _chain(node):
    """The method calls of one chained expression, outermost first."""
    calls = []
    while isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        calls.append(node)
        node = node.func.value
    return calls


def unsafe_locks(source, filename='<source>'):
    """Line numbers of select_for_update() calls with no of= in a chain that
    also uses select_related()."""
    found = set()
    for node in ast.walk(ast.parse(source, filename)):
        calls = _chain(node)
        names = [call.func.attr for call in calls]
        if 'select_related' not in names:
            continue
        for call in calls:
            if (call.func.attr == 'select_for_update'
                    and not any(kw.arg == 'of' for kw in call.keywords)):
                found.add(call.lineno)
    return sorted(found)


class RowLockTests(SimpleTestCase):

    def test_the_check_finds_the_pattern(self):
        source = ("items = (Item.objects.select_for_update()\n"
                  "         .filter(pk=1).select_related('product'))\n"
                  "safe = Item.objects.select_for_update(of=('self',)).select_related('product')\n"
                  "plain = Item.objects.select_for_update().filter(pk=1)\n")
        self.assertEqual(unsafe_locks(source), [1])

    def test_no_lock_reaches_across_a_join(self):
        base = Path(settings.BASE_DIR)
        offenders = []
        for app in APPS:
            for path in sorted((base / app).rglob('*.py')):
                if 'migrations' in path.parts:
                    continue
                for line in unsafe_locks(path.read_text(encoding='utf-8'), str(path)):
                    offenders.append(f'{path.relative_to(base)}:{line}')
        self.assertEqual(offenders, [], "select_for_update() with select_related() needs of=('self',)")
