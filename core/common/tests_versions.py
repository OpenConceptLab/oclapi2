"""
Tests for version strings (core.common.utils): which versions a version or a wildcard names, as the HL7
Terminology Ecosystem IG's version cases use them (1.x.x, 1.0.x, an exact version; 1 is not a wildcard), and which of
several versions is the newest, by a version algorithm (semver per semver.org, integer, date, alpha, natural).
"""
from django.test import SimpleTestCase

from core.common.utils import is_version_wildcard, version_matches, newest_version, version_order_key


def compare(left, right, algorithm=None):
    """-1, 0 or 1 as `left` is older than, as new as, or newer than `right`, by the order newest uses"""
    key = version_order_key([left, right], algorithm)
    return (key(left) > key(right)) - (key(left) < key(right))


class MatchesTest(SimpleTestCase):
    def test_no_version_names_every_version(self):
        self.assertTrue(version_matches(None, '1.0.0'))
        self.assertTrue(version_matches('', None))

    def test_an_exact_version(self):
        self.assertTrue(version_matches('1.0.0', '1.0.0'))
        self.assertFalse(version_matches('1.0.0', '1.2.0'))
        self.assertFalse(version_matches('1.0.0', None))

    def test_a_wildcard_segment_matches_anything_there(self):
        for spec, version, expected in (('1.x.x', '1.0.0', True), ('1.x.x', '1.2.0', True), ('1.x.x', '2.4.0', False),
                                        ('1.0.x', '1.0.0', True), ('1.0.x', '1.2.0', False), ('1.X.X', '1.2.0', True),
                                        ('1.*', '1.2.0', True), ('1.x', '1.2.0', True), ('*', '2.4.0', True),
                                        ('1.0.x', '1.0', True), ('1.0.x', '1.0.1-draft', True),
                                        ('1.x.0', '1.2.0', True), ('1.x.0', '1.2.1', False), ('1.x.x', None, False)):
            with self.subTest(f'{spec} {version}'):
                self.assertEqual(version_matches(spec, version), expected)

    def test_a_partial_version_is_not_a_wildcard(self):
        """The IG's version-w-bad cases: an include of version 1 doesn't select 1.0.0 or 1.2.0."""
        self.assertFalse(version_matches('1', '1.0.0'))
        self.assertFalse(version_matches('1.0', '1.0.0'))

    def test_is_wildcard(self):
        self.assertTrue(is_version_wildcard('1.x.x'))
        self.assertTrue(is_version_wildcard('*'))
        self.assertFalse(is_version_wildcard('1'))
        self.assertFalse(is_version_wildcard('1.0.0'))
        self.assertFalse(is_version_wildcard(None))
        self.assertFalse(is_version_wildcard('2.x-alpha'))  # x only as a whole segment


class CompareTest(SimpleTestCase):
    def test_semver_orders_by_number_not_text(self):
        self.assertLess(compare('1.2.0', '1.10.0', 'semver'), 0)
        self.assertGreater(compare('2.0.0', '1.99.99', 'semver'), 0)
        self.assertEqual(compare('1.0.0', '1.0.0', 'semver'), 0)

    def test_semver_pre_releases_come_before_the_release(self):
        """semver.org 11: 1.0.0-alpha < 1.0.0-alpha.1 < 1.0.0-alpha.beta < 1.0.0-beta < 1.0.0-beta.2 <
        1.0.0-beta.11 < 1.0.0-rc.1 < 1.0.0; build metadata doesn't count."""
        ordered = ['1.0.0-alpha', '1.0.0-alpha.1', '1.0.0-alpha.beta', '1.0.0-beta', '1.0.0-beta.2', '1.0.0-beta.11',
                   '1.0.0-rc.1', '1.0.0']
        for lower, higher in zip(ordered, ordered[1:]):
            with self.subTest(f'{lower} < {higher}'):
                self.assertLess(compare(lower, higher, 'semver'), 0)
                self.assertGreater(compare(higher, lower, 'semver'), 0)
        self.assertEqual(compare('1.0.0+build.1', '1.0.0+build.2', 'semver'), 0)

    def test_integer_date_alpha_and_natural(self):
        self.assertLess(compare('9', '10', 'integer'), 0)
        self.assertLess(compare('2023-04-01', '2024-01', 'date'), 0)
        self.assertLess(compare('10', '9', 'alpha'), 0)
        self.assertLess(compare('2.9a', '2.10a', 'natural'), 0)
        self.assertLess(compare('v2', 'v10', 'natural'), 0)

    def test_without_an_algorithm_semver_when_both_parse_else_natural(self):
        self.assertLess(compare('1.2.0', '1.10.0'), 0)
        self.assertLess(compare('1.0.0-draft', '1.0.0'), 0)
        self.assertLess(compare('2.70', '2.81'), 0)
        self.assertLess(compare('20230301', '20240901'), 0)

    def test_an_algorithm_it_cannot_apply_falls_back(self):
        self.assertLess(compare('abc', 'abd', 'integer'), 0)
        self.assertLess(compare('1.2', '1.10', 'semver'), 0)
        self.assertLess(compare('1.2', '1.10', 'an-expression'), 0)


class NewestTest(SimpleTestCase):
    def test_newest(self):
        self.assertEqual(newest_version(['1.0.0', '1.2.0', '1.10.0']), '1.10.0')
        self.assertEqual(newest_version(['1.0.0', None, '0.1.0']), '1.0.0')
        self.assertIsNone(newest_version([]))
        self.assertEqual(newest_version(['9', '10'], 'alpha'), '9')

    def test_of_two_as_new_the_first(self):
        self.assertEqual(newest_version(['1.0.0+b', '1.0.0+a'], 'semver'), '1.0.0+b')
        self.assertEqual(newest_version(['1.0.0+a', '1.0.0+b'], 'semver'), '1.0.0+a')

    def test_one_order_whatever_order_the_versions_come_in(self):
        """A label that isn't semver among semver versions: natural for them all, never a cycle"""
        labels = ['1.0.0', '1.0.0-rc.1', '1.0.0-final_rc']
        found = {newest_version(labels[start:] + labels[:start], 'semver') for start in range(len(labels))}
        self.assertEqual(found, {'1.0.0-rc.1'})
        self.assertEqual(newest_version(['1.0.0', '1.0.0-rc.1'], 'semver'), '1.0.0')

    def test_a_digit_that_is_not_decimal_is_text(self):
        self.assertEqual(newest_version(['1', '\u00b2'], 'natural'), '\u00b2')
        self.assertEqual(newest_version(['2', '10'], 'natural'), '10')

    def test_the_newest_a_wildcard_names_by_a_declared_algorithm(self):
        known = ['1.0.0', '1.2.0', '2.4.0']

        def pick(spec):
            return newest_version([version for version in known if version_matches(spec, version)], 'semver')
        self.assertEqual(pick('1.x.x'), '1.2.0')
        self.assertEqual(pick('1.0.x'), '1.0.0')
        self.assertEqual(pick(None), '2.4.0')
        self.assertEqual(pick('2.4.0'), '2.4.0')
        self.assertIsNone(pick('1'))
