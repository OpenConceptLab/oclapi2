import json
from datetime import datetime, timezone as dt_timezone
from io import StringIO
from unittest.mock import Mock, patch

from django.contrib.auth.models import Group, Permission
from django.core.checks.registry import registry
from django.core.management import call_command, CommandError
from django.db import connection
from django.test import SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext

from core.capabilities.checks import check_capability_policy
from core.capabilities.constants import (
    AI_ASSISTANT_CALLS_CAPABILITY_ID, AI_ASSISTANT_CHANGE_COMMENTS_CAPABILITY_ID,
    AI_ASSISTANT_DECISION_CALLS_CAPABILITY_ID,
    CLONE_RESOURCES_PER_CALL_CAPABILITY_ID, IMPORTS_FILE_SIZE_CAPABILITY_ID,
    MAPPER_MATCH_OPERATIONS_CAPABILITY_ID, MAPPER_PROJECTS_CAPABILITY_ID,
)
from core.capabilities.exceptions import CapabilityExceeded, UsageRefused
from core.capabilities.models import Capability, GroupCapability, UsageCounter, UsageEvent, UserCapabilityOverride
from core.capabilities.policy import CapabilityPolicy, GroupLimitPolicy, get_capability_policy
from core.common.tests import OCLAPITestCase, PREVIEW_GROUP_NAME
from core.map_projects.tests.factories import AutomatchRunFactory, MapProjectFactory
from core.orgs.models import Organization
from core.orgs.tests.factories import OrganizationFactory
from core.users.constants import PREVIEW_GROUP, PREVIEW_GRANDFATHERED_GROUP
from core.users.tests.factories import UserProfileFactory


class UserCapabilityOverrideViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.target = UserProfileFactory()
        self.staff = UserProfileFactory(is_staff=True)
        self.non_staff = UserProfileFactory()
        self.url = f'/users/{self.target.username}/capabilities/overrides/'

    def test_list_requires_staff(self):
        response = self.client.get(self.url, HTTP_AUTHORIZATION='Token ' + self.non_staff.get_token())
        self.assertEqual(response.status_code, 403)

    def test_list_empty_by_default(self):
        response = self.client.get(self.url, HTTP_AUTHORIZATION='Token ' + self.staff.get_token())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])

    def test_list_unknown_user_404(self):
        response = self.client.get(
            '/users/no-such-user/capabilities/overrides/', HTTP_AUTHORIZATION='Token ' + self.staff.get_token())
        self.assertEqual(response.status_code, 404)

    def test_get_unknown_capability_404(self):
        response = self.client.get(
            self.url + 'totally.bogus/', HTTP_AUTHORIZATION='Token ' + self.staff.get_token())
        self.assertEqual(response.status_code, 404)

    def test_get_before_created_404(self):
        response = self.client.get(
            self.url + 'mapper.projects/', HTTP_AUTHORIZATION='Token ' + self.staff.get_token())
        self.assertEqual(response.status_code, 404)

    def test_put_unknown_capability_404(self):
        response = self.client.put(
            self.url + 'totally.bogus/', data={'limit': 5}, format='json',
            HTTP_AUTHORIZATION='Token ' + self.staff.get_token())
        self.assertEqual(response.status_code, 404)

    def test_put_requires_staff(self):
        response = self.client.put(
            self.url + 'mapper.projects/', data={'limit': 5}, format='json',
            HTTP_AUTHORIZATION='Token ' + self.non_staff.get_token())
        self.assertEqual(response.status_code, 403)
        self.assertFalse(UserCapabilityOverride.objects.filter(user=self.target).exists())

    def test_put_creates_then_updates(self):
        create_response = self.client.put(
            self.url + 'mapper.projects/', data={'limit': 5}, format='json',
            HTTP_AUTHORIZATION='Token ' + self.staff.get_token())
        self.assertEqual(create_response.status_code, 200)
        self.assertEqual(
            create_response.data,
            {'capability': {'name': 'mapper.projects', 'limit': 5, 'used': 0}, 'limit': 5})
        self.assertEqual(self.target.get_capability_limit(MAPPER_PROJECTS_CAPABILITY_ID), 5)

        update_response = self.client.put(
            self.url + 'mapper.projects/', data={'limit': 9}, format='json',
            HTTP_AUTHORIZATION='Token ' + self.staff.get_token())
        self.assertEqual(update_response.status_code, 200)
        self.assertEqual(
            update_response.data,
            {'capability': {'name': 'mapper.projects', 'limit': 9, 'used': 0}, 'limit': 9})
        self.assertEqual(self.target.get_capability_limit(MAPPER_PROJECTS_CAPABILITY_ID), 9)
        # upsert, not a duplicate row
        self.assertEqual(UserCapabilityOverride.objects.filter(user=self.target).count(), 1)

    def test_put_zero_limit_means_unlimited(self):
        response = self.client.put(
            self.url + 'mapper.projects/', data={'limit': 0}, format='json',
            HTTP_AUTHORIZATION='Token ' + self.staff.get_token())
        self.assertEqual(response.status_code, 200)
        # 0 is returned as-is, on both the raw override field and the resolved capability
        # limit - it is not translated to null, so staff can see at a glance that this
        # user was deliberately granted unlimited access, not just left unconfigured.
        self.assertEqual(
            response.data,
            {'capability': {'name': 'mapper.projects', 'limit': 0, 'used': 0}, 'limit': 0})
        self.assertEqual(self.target.get_capability_limit(MAPPER_PROJECTS_CAPABILITY_ID), 0)

    def test_put_rejects_negative_limit(self):
        response = self.client.put(
            self.url + 'mapper.projects/', data={'limit': -2}, format='json',
            HTTP_AUTHORIZATION='Token ' + self.staff.get_token())
        self.assertEqual(response.status_code, 400)
        self.assertIn('limit', response.data)

    def test_put_minus_one_blocks_the_user(self):
        response = self.client.put(
            self.url + 'mapper.match_operations/', data={'limit': -1}, format='json',
            HTTP_AUTHORIZATION='Token ' + self.staff.get_token())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.target.get_capability_limit(MAPPER_MATCH_OPERATIONS_CAPABILITY_ID), -1)
        with self.assertRaises(CapabilityExceeded) as ctx:
            self.target.check_and_consume_capability(MAPPER_MATCH_OPERATIONS_CAPABILITY_ID)
        self.assertTrue(ctx.exception.no_access)

    def test_list_reflects_created_overrides(self):
        self.client.put(
            self.url + 'mapper.projects/', data={'limit': 5}, format='json',
            HTTP_AUTHORIZATION='Token ' + self.staff.get_token())

        response = self.client.get(self.url, HTTP_AUTHORIZATION='Token ' + self.staff.get_token())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data, [{'capability': {'name': 'mapper.projects', 'limit': 5, 'used': 0}, 'limit': 5}])

    def test_delete_removes_override_and_falls_back_to_group_limit(self):
        UserCapabilityOverride.objects.create(
            user=self.target, capability_id=MAPPER_PROJECTS_CAPABILITY_ID, limit=5)

        response = self.client.delete(
            self.url + 'mapper.projects/', HTTP_AUTHORIZATION='Token ' + self.staff.get_token())
        self.assertEqual(response.status_code, 204)
        self.assertFalse(UserCapabilityOverride.objects.filter(user=self.target).exists())

    def test_delete_requires_staff(self):
        UserCapabilityOverride.objects.create(
            user=self.target, capability_id=MAPPER_PROJECTS_CAPABILITY_ID, limit=5)

        response = self.client.delete(
            self.url + 'mapper.projects/', HTTP_AUTHORIZATION='Token ' + self.non_staff.get_token())
        self.assertEqual(response.status_code, 403)
        self.assertTrue(UserCapabilityOverride.objects.filter(user=self.target).exists())

    def test_delete_nonexistent_override_404(self):
        response = self.client.delete(
            self.url + 'mapper.projects/', HTTP_AUTHORIZATION='Token ' + self.staff.get_token())
        self.assertEqual(response.status_code, 404)

    def test_get_returns_existing_override(self):
        UserCapabilityOverride.objects.create(
            user=self.target, capability_id=MAPPER_PROJECTS_CAPABILITY_ID, limit=7)

        response = self.client.get(
            self.url + 'mapper.projects/', HTTP_AUTHORIZATION='Token ' + self.staff.get_token())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data, {'capability': {'name': 'mapper.projects', 'limit': 7, 'used': 0}, 'limit': 7})

    def test_override_does_not_leak_across_users(self):
        other_user = UserProfileFactory()
        UserCapabilityOverride.objects.create(
            user=other_user, capability_id=MAPPER_PROJECTS_CAPABILITY_ID, limit=99)

        response = self.client.get(self.url, HTTP_AUTHORIZATION='Token ' + self.staff.get_token())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, [])


class SelfUserCapabilityOverrideViewTest(OCLAPITestCase):
    """/user/capabilities/overrides/... - the same views, self-scoped via user_is_self (user_urls.py)."""
    def setUp(self):
        super().setUp()
        self.staff = UserProfileFactory(is_staff=True)
        self.non_staff = UserProfileFactory()
        self.url = '/user/capabilities/overrides/'

    def test_requires_staff(self):
        response = self.client.get(self.url, HTTP_AUTHORIZATION='Token ' + self.non_staff.get_token())
        self.assertEqual(response.status_code, 403)

    def test_staff_can_crud_their_own_override(self):
        list_response = self.client.get(self.url, HTTP_AUTHORIZATION='Token ' + self.staff.get_token())
        self.assertEqual(list_response.status_code, 200)
        self.assertEqual(list_response.data, [])

        put_response = self.client.put(
            self.url + 'mapper.projects/', data={'limit': 3}, format='json',
            HTTP_AUTHORIZATION='Token ' + self.staff.get_token())
        self.assertEqual(put_response.status_code, 200)
        self.assertEqual(
            put_response.data,
            {'capability': {'name': 'mapper.projects', 'limit': 0, 'used': 0}, 'limit': 3})
        self.assertEqual(self.staff.get_capability_limit(MAPPER_PROJECTS_CAPABILITY_ID), 0)

        delete_response = self.client.delete(
            self.url + 'mapper.projects/', HTTP_AUTHORIZATION='Token ' + self.staff.get_token())
        self.assertEqual(delete_response.status_code, 204)
        self.assertFalse(UserCapabilityOverride.objects.filter(user=self.staff).exists())


class GroupCapabilityZeroMeansUnlimitedTest(OCLAPITestCase):
    """ocl_issues#2781: a GroupCapability row of limit=0 must win as unlimited over a
    numeric limit from another of the user's groups - max() alone would pick the numeric
    one instead, since 0 < 1."""

    def test_zero_group_limit_wins_over_other_groups_numeric_limit(self):
        user = UserProfileFactory()
        preview_group = Group.objects.get(name=PREVIEW_GROUP_NAME)  # mapper.projects limit=1
        unlimited_group = Group.objects.create(name='mapper-approved-test')
        GroupCapability.objects.create(
            group=unlimited_group, capability_id=MAPPER_PROJECTS_CAPABILITY_ID, limit=0)
        user.groups.add(preview_group, unlimited_group)

        self.assertEqual(user.get_capability_limit(MAPPER_PROJECTS_CAPABILITY_ID), 0)

    def test_nonzero_group_limits_still_take_the_max(self):
        user = UserProfileFactory()
        preview_group = Group.objects.get(name=PREVIEW_GROUP_NAME)  # mapper.projects limit=1
        higher_group = Group.objects.create(name='higher-limit-test')
        GroupCapability.objects.create(
            group=higher_group, capability_id=MAPPER_PROJECTS_CAPABILITY_ID, limit=5)
        user.groups.add(preview_group, higher_group)

        self.assertEqual(user.get_capability_limit(MAPPER_PROJECTS_CAPABILITY_ID), 5)


class CheckAndConsumeCapabilityZeroLimitTest(OCLAPITestCase):
    """
    ocl_issues#2781 regression guard: get_capability_limit() returns a raw 0 (not None)
    for an explicit unlimited grant, so every enforcement call site must treat exactly 0
    (never a missing config) as uncapped - a naive `is not None`/`is None` check would
    block a "grandfathered unlimited" user on their very first unit of usage instead of
    freeing them.
    """

    def test_zero_override_never_raises_regardless_of_usage(self):
        user = UserProfileFactory()
        # mapper.match_operations (not mapper.projects): get_capability_usage() special-cases
        # mapper.projects to report the live map_projects_used count (see UserProfile.
        # get_capability_usage), which stays 0 here since no MapProject rows are created -
        # this test is about the UsageCounter ledger the other capabilities still use.
        user.groups.add(Group.objects.get(name=PREVIEW_GROUP_NAME))  # mapper.match_operations limit=100
        UserCapabilityOverride.objects.create(
            user=user, capability_id=MAPPER_MATCH_OPERATIONS_CAPABILITY_ID, limit=0)

        # would exceed the preview group's real limit of 100 many times over
        for _ in range(150):
            user.check_and_consume_capability(MAPPER_MATCH_OPERATIONS_CAPABILITY_ID)

        self.assertEqual(user.get_capability_usage(MAPPER_MATCH_OPERATIONS_CAPABILITY_ID), 150)


class UnconfiguredCapabilityIsBlockedTest(OCLAPITestCase):
    """
    A capability with no per-user override and no group row for this user at all must be
    BLOCKED, not silently unlimited - the opposite of the previous (buggy) behavior. This
    is what makes it safe to add a new capability, or a new Mapper-granting group, without
    it being wide open to everyone by default until someone remembers to configure a limit.
    """

    def test_capability_with_no_config_anywhere_blocks_on_first_unit(self):
        user = UserProfileFactory()  # no groups, no override at all

        self.assertIsNone(user.get_capability_limit(MAPPER_PROJECTS_CAPABILITY_ID))
        with self.assertRaises(CapabilityExceeded):
            user.check_and_consume_capability(MAPPER_PROJECTS_CAPABILITY_ID)
        self.assertEqual(user.get_capability_usage(MAPPER_PROJECTS_CAPABILITY_ID), 0)

    def test_staff_are_unconditionally_unlimited_even_with_no_config(self):
        # mapper.match_operations (not mapper.projects): get_capability_usage() special-cases
        # mapper.projects to report the live map_projects_used count, which this doesn't
        # exercise - see UserProfile.get_capability_usage.
        user = UserProfileFactory(is_staff=True)  # no groups, no override at all

        self.assertEqual(user.get_capability_limit(MAPPER_MATCH_OPERATIONS_CAPABILITY_ID), 0)
        user.check_and_consume_capability(MAPPER_MATCH_OPERATIONS_CAPABILITY_ID)
        self.assertEqual(user.get_capability_usage(MAPPER_MATCH_OPERATIONS_CAPABILITY_ID), 1)

    def test_superusers_are_unconditionally_unlimited_even_with_no_config(self):
        user = UserProfileFactory(is_superuser=True)  # no groups, no override at all

        self.assertEqual(user.get_capability_limit(MAPPER_MATCH_OPERATIONS_CAPABILITY_ID), 0)
        user.check_and_consume_capability(MAPPER_MATCH_OPERATIONS_CAPABILITY_ID)
        self.assertEqual(user.get_capability_usage(MAPPER_MATCH_OPERATIONS_CAPABILITY_ID), 1)


class CapabilityConsumeViewTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory()
        UserCapabilityOverride.objects.create(
            user=self.user, capability_id=MAPPER_MATCH_OPERATIONS_CAPABILITY_ID, limit=2)

    def consume(self, **data):
        return self.client.post(
            '/capabilities/consume/', data={'capability': 'mapper.match_operations', **data}, format='json',
            HTTP_AUTHORIZATION='Token ' + self.user.get_token())

    def test_same_idempotency_key_charges_once(self):
        first = self.consume(idempotency_key='run-1:row-1')
        self.assertEqual(first.status_code, 200)
        self.assertFalse(first.data['already_consumed'])
        self.assertEqual(first.data['used'], 1)

        retry = self.consume(idempotency_key='run-1:row-1')
        self.assertEqual(retry.status_code, 200)
        self.assertTrue(retry.data['already_consumed'])
        self.assertEqual(retry.data['usage_event_id'], first.data['usage_event_id'])
        self.assertEqual(retry.data['used'], 1)
        self.assertEqual(UsageEvent.objects.filter(user=self.user).count(), 1)

    def test_retry_after_last_unit_still_succeeds(self):
        self.assertEqual(self.consume(idempotency_key='a').status_code, 200)
        self.assertEqual(self.consume(idempotency_key='b').status_code, 200)

        self.assertEqual(self.consume(idempotency_key='c').status_code, 403)
        retry = self.consume(idempotency_key='b')
        self.assertEqual(retry.status_code, 200)
        self.assertTrue(retry.data['already_consumed'])
        self.assertEqual(retry.data['used'], 2)

    def test_without_key_every_call_charges(self):
        self.assertEqual(self.consume().status_code, 200)
        response = self.consume()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['used'], 2)

    def test_invalid_idempotency_key_400(self):
        self.assertEqual(self.consume(idempotency_key='x' * 256).status_code, 400)
        self.assertEqual(self.consume(idempotency_key=5).status_code, 400)

    def test_blocked_reports_not_available(self):
        UserCapabilityOverride.objects.filter(user=self.user).update(limit=-1)

        response = self.consume()

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['error_code'], 'mapper_match_operations_not_entitled')
        self.assertIsNone(response.data['limit'])


class AIAssistantChangeCommentsCapabilityTest(OCLAPITestCase):
    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory()
        self.user.groups.add(Group.objects.get(name=PREVIEW_GROUP_NAME))

    def consume(self):
        return self.client.post(
            '/capabilities/consume/', data={'capability': 'ai_assistant.change_comments'}, format='json',
            HTTP_AUTHORIZATION='Token ' + self.user.get_token())

    def test_has_its_own_allowance(self):
        response = self.consume()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['limit'], 100)
        self.assertEqual(response.data['used'], 1)
        self.assertEqual(self.user.get_capability_usage(AI_ASSISTANT_CALLS_CAPABILITY_ID), 0)

    def test_limit_reached_reports_its_own_code(self):
        UserCapabilityOverride.objects.create(
            user=self.user, capability_id=AI_ASSISTANT_CHANGE_COMMENTS_CAPABILITY_ID, limit=1)
        self.assertEqual(self.consume().status_code, 200)

        response = self.consume()

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['error_code'], 'ai_assistant_change_comments_limit_reached')


class AIAssistantDecisionCallsCapabilityTest(OCLAPITestCase):
    """Decision-model runs have their own allowance; entitlement to it is independent of ai_assistant.calls."""

    def setUp(self):
        super().setUp()
        self.user = UserProfileFactory()
        self.user.groups.add(Group.objects.get(name=PREVIEW_GROUP_NAME))

    def consume(self, capability='ai_assistant.decision_calls', user=None):
        return self.client.post(
            '/capabilities/consume/', data={'capability': capability}, format='json',
            HTTP_AUTHORIZATION='Token ' + (user or self.user).get_token())

    def test_has_its_own_allowance(self):
        response = self.consume()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['limit'], 100)
        self.assertEqual(response.data['used'], 1)
        self.assertEqual(self.user.get_capability_usage(AI_ASSISTANT_CALLS_CAPABILITY_ID), 0)
        self.assertEqual(self.user.get_capability_usage(AI_ASSISTANT_CHANGE_COMMENTS_CAPABILITY_ID), 0)

    def test_limit_reached_reports_its_own_code(self):
        UserCapabilityOverride.objects.create(
            user=self.user, capability_id=AI_ASSISTANT_DECISION_CALLS_CAPABILITY_ID, limit=1)
        self.assertEqual(self.consume().status_code, 200)

        response = self.consume()

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['error_code'], 'ai_assistant_decision_calls_limit_reached')

    def test_a_user_with_only_decision_calls_is_not_entitled_to_calls(self):
        """A tier can hold decision_calls without calls; each capability is entitled on its own row."""
        user = UserProfileFactory()
        UserCapabilityOverride.objects.create(
            user=user, capability_id=AI_ASSISTANT_DECISION_CALLS_CAPABILITY_ID, limit=5)

        self.assertEqual(self.consume(user=user).status_code, 200)
        response = self.consume('ai_assistant.calls', user=user)

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['error_code'], 'ai_assistant_calls_not_entitled')
        self.assertIsNone(response.data['limit'])

    def test_a_user_with_only_calls_is_not_entitled_to_decision_calls(self):
        user = UserProfileFactory()
        UserCapabilityOverride.objects.create(user=user, capability_id=AI_ASSISTANT_CALLS_CAPABILITY_ID, limit=5)

        response = self.consume(user=user)

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.data['error_code'], 'ai_assistant_decision_calls_not_entitled')
        self.assertIsNone(response.data['limit'])


class SeedGroupCapabilitiesTest(OCLAPITestCase):
    CONFIG = {
        'groups': {
            'pro': {
                'permissions': ['mapper_use', 'mapper_custom_algorithms', 'mapper_scispacy'],
                'capabilities': {'mapper.projects': 20, 'mapper.match_operations': 0},
            }
        }
    }

    @staticmethod
    def seed(config):
        out = StringIO()
        with patch.dict('os.environ', {'OCL_GROUPS_CONFIG': json.dumps(config)}):
            call_command('seed_group_capabilities', stdout=out)
        return out.getvalue()

    @staticmethod
    def limits(group_name):
        return dict(GroupCapability.objects.filter(group__name=group_name).values_list('capability__name', 'limit'))

    @staticmethod
    def codenames(group_name):
        return set(Group.objects.get(name=group_name).permissions.values_list('codename', flat=True))

    def test_no_config_is_a_noop(self):
        group_count = Group.objects.count()
        out = StringIO()
        with patch.dict('os.environ', {}, clear=False) as env:
            env.pop('OCL_GROUPS_CONFIG', None)
            call_command('seed_group_capabilities', stdout=out)

        self.assertEqual(Group.objects.count(), group_count)
        self.assertIn('nothing to seed', out.getvalue())

    def test_creates_group_with_permissions_and_limits(self):
        self.seed(self.CONFIG)

        self.assertEqual(self.codenames('pro'), {'mapper_use', 'mapper_custom_algorithms', 'mapper_scispacy'})
        self.assertEqual(self.limits('pro'), {'mapper.projects': 20, 'mapper.match_operations': 0})

    def test_seeds_and_syncs_the_capacity_tier(self):
        from core.capacity.models import GroupCapacityTier
        config = {'groups': {'group_a': {'capacity_tier': 'early_access'}, 'group_b': {}}}
        self.seed(config)
        self.assertEqual(GroupCapacityTier.objects.get(group__name='group_a').tier, 'early_access')
        self.assertFalse(GroupCapacityTier.objects.filter(group__name='group_b').exists())

        self.seed({'groups': {'group_a': {'capacity_tier': 'core'}}})
        self.assertEqual(GroupCapacityTier.objects.get(group__name='group_a').tier, 'core')

        self.seed({'groups': {'group_a': {'permissions': ['mapper_use']}}})
        self.assertFalse(GroupCapacityTier.objects.filter(group__name='group_a').exists())

    def test_rejects_an_unknown_capacity_tier(self):
        with self.assertRaisesMessage(CommandError, 'group_a: capacity_tier must be one of'):
            self.seed({'groups': {'group_a': {'capacity_tier': 'gold'}}})

    def test_reseed_syncs_permissions_and_limits(self):
        self.seed(self.CONFIG)
        self.seed({
            'groups': {
                'pro': {
                    'permissions': ['mapper_use', 'mapper_ai_assistant'],
                    'capabilities': {'mapper.projects': -1, 'ai_assistant.calls': 50},
                }
            }
        })

        self.assertEqual(self.codenames('pro'), {'mapper_use', 'mapper_ai_assistant'})
        self.assertEqual(self.limits('pro'), {'mapper.projects': -1, 'ai_assistant.calls': 50})

    def test_grants_permissions_to_existing_group(self):
        self.assertFalse(self.codenames('core_user'))

        self.seed({'groups': {'core_user': {'permissions': ['mapper_use'], 'capabilities': {'mapper.projects': 0}}}})

        self.assertEqual(self.codenames('core_user'), {'mapper_use'})
        self.assertEqual(self.limits('core_user'), {'mapper.projects': 0})

    def test_unknown_permission_and_capability_are_skipped(self):
        out = self.seed({
            'groups': {'pro': {'permissions': ['mapper_use', 'bogus'], 'capabilities': {'bogus.cap': 1}}}
        })

        self.assertEqual(self.codenames('pro'), {'mapper_use'})
        self.assertEqual(self.limits('pro'), {})
        self.assertIn('bogus', out)
        self.assertIn('bogus.cap', out)

    def test_invalid_config_raises(self):
        with patch.dict('os.environ', {'OCL_GROUPS_CONFIG': '{not json'}):
            with self.assertRaises(CommandError):
                call_command('seed_group_capabilities', stdout=StringIO())

        with self.assertRaises(CommandError):
            self.seed({'groups': {'pro': {'capabilities': {'mapper.projects': 'ten'}}}})

        with self.assertRaises(CommandError):
            self.seed({'pro': {}})


class LaunchGuardrailConfigTest(OCLAPITestCase):
    def test_capabilities_registered(self):
        self.assertEqual(Capability.objects.get(id=IMPORTS_FILE_SIZE_CAPABILITY_ID).name, 'imports.file_size_kb')
        self.assertEqual(
            Capability.objects.get(id=CLONE_RESOURCES_PER_CALL_CAPABILITY_ID).name, 'clone.resources_per_call')

    def test_permissions_registered(self):
        for codename in ('bulk_import_advanced', 'bulk_import_priority', 'list_unpaginated'):
            self.assertTrue(
                Permission.objects.filter(codename=codename, content_type__app_label='users').exists(), codename)

    def test_seeded_group_limits_and_permissions(self):
        preview = Group.objects.get(name=PREVIEW_GROUP)
        grandfathered = Group.objects.get(name=PREVIEW_GRANDFATHERED_GROUP)

        def limit(group, capability_id):
            return GroupCapability.objects.get(group=group, capability_id=capability_id).limit

        self.assertEqual(limit(preview, IMPORTS_FILE_SIZE_CAPABILITY_ID), 500)
        self.assertEqual(limit(preview, CLONE_RESOURCES_PER_CALL_CAPABILITY_ID), 100)
        self.assertEqual(limit(grandfathered, IMPORTS_FILE_SIZE_CAPABILITY_ID), 51200)
        self.assertEqual(limit(grandfathered, CLONE_RESOURCES_PER_CALL_CAPABILITY_ID), 1000)
        self.assertEqual(
            list(grandfathered.permissions.values_list('codename', flat=True)), ['bulk_import_advanced'])
        self.assertFalse(preview.permissions.filter(codename='bulk_import_advanced').exists())
        self.assertFalse(
            GroupCapability.objects.filter(group=grandfathered, capability__name__startswith='mapper.').exists())


class AuthoringCapabilityDefaultTest(OCLAPITestCase):
    def test_user_without_group_gets_preview_values(self):
        user = UserProfileFactory()
        self.assertEqual(user.get_capability_limit(IMPORTS_FILE_SIZE_CAPABILITY_ID), 500)
        self.assertEqual(user.get_capability_limit(CLONE_RESOURCES_PER_CALL_CAPABILITY_ID), 100)
        self.assertIsNone(user.get_capability_limit(MAPPER_PROJECTS_CAPABILITY_ID))  # Mapper keeps "no row = blocked"

    def test_grandfathered_gets_higher_authoring_values_and_preview_mapper_values(self):
        user = UserProfileFactory()
        user.groups.add(Group.objects.get(name=PREVIEW_GROUP), Group.objects.get(name=PREVIEW_GRANDFATHERED_GROUP))
        self.assertEqual(user.get_capability_limit(IMPORTS_FILE_SIZE_CAPABILITY_ID), 51200)
        self.assertEqual(user.get_capability_limit(CLONE_RESOURCES_PER_CALL_CAPABILITY_ID), 1000)
        self.assertEqual(user.get_capability_limit(MAPPER_PROJECTS_CAPABILITY_ID), 1)

    def test_override_and_staff(self):
        user = UserProfileFactory()
        UserCapabilityOverride.objects.create(
            user=user, capability_id=CLONE_RESOURCES_PER_CALL_CAPABILITY_ID, limit=-1)
        self.assertEqual(user.get_capability_limit(CLONE_RESOURCES_PER_CALL_CAPABILITY_ID), -1)
        self.assertEqual(
            UserProfileFactory(is_staff=True).get_capability_limit(CLONE_RESOURCES_PER_CALL_CAPABILITY_ID), 0)

    def test_missing_preview_row_falls_back_to_built_in_default(self):
        GroupCapability.objects.filter(
            group__name=PREVIEW_GROUP,
            capability_id__in=[IMPORTS_FILE_SIZE_CAPABILITY_ID, CLONE_RESOURCES_PER_CALL_CAPABILITY_ID]).delete()
        user = UserProfileFactory()
        self.assertEqual(user.get_capability_limit(IMPORTS_FILE_SIZE_CAPABILITY_ID), 500)
        self.assertEqual(user.get_capability_limit(CLONE_RESOURCES_PER_CALL_CAPABILITY_ID), 100)

    def test_per_request_limits_report_no_usage(self):
        user = UserProfileFactory()
        self.assertIsNone(user.get_capability_usage(IMPORTS_FILE_SIZE_CAPABILITY_ID))
        self.assertIsNone(user.get_capability_usage(CLONE_RESOURCES_PER_CALL_CAPABILITY_ID))


class ListedCapabilitiesDefaultTest(OCLAPITestCase):
    def test_a_user_lists_every_capability(self):
        user = UserProfileFactory()

        response = self.client.get('/user/?includeCapabilities=true', HTTP_AUTHORIZATION='Token ' + user.get_token())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            sorted(capability['name'] for capability in response.data['capabilities']),
            sorted(Capability.objects.values_list('name', flat=True)))


class FakePolicy(CapabilityPolicy):
    """Records every call, and answers with values GroupLimitPolicy never gives."""
    calls = []
    refusal = None
    listed = None  # the names listed_capabilities() keeps; None keeps them all
    made = 0

    def __init__(self):
        type(self).made += 1

    def listed_capabilities(self, user):
        self.calls.append(('listed_capabilities', user))
        capabilities = super().listed_capabilities(user)
        return capabilities if self.listed is None else capabilities.filter(name__in=self.listed)

    def get_limit(self, user, capability_id, owner=None):
        self.calls.append(('get_limit', user, capability_id, owner))
        return 7

    def get_usage(self, user, capability_id, owner=None):
        self.calls.append(('get_usage', user, capability_id, owner))
        return {'used': 3, 'window': 'fake'}

    def consume(  # pylint: disable=too-many-arguments
            self, user, capability_id, units=1, *, idempotency_key=None, owner=None, **attribution
    ):
        self.calls.append(('consume', user, capability_id, units, idempotency_key, owner, attribution))
        if self.refusal:
            raise UsageRefused(dict(self.refusal), no_access=self.refusal.get('error_code') == 'fake_no_access')
        return UsageEvent.objects.create(user=user, capability_id=capability_id, units=units), False

    def reverse(self, usage_event, units):
        self.calls.append(('reverse', usage_event, units))
        return units

    def refund(self, user, capability_id, units=1):
        self.calls.append(('refund', user, capability_id, units))


@override_settings(CAPABILITY_POLICY='core.capabilities.tests.tests.FakePolicy')
class CapabilityPolicyContractTest(OCLAPITestCase):
    """Every call site goes through CAPABILITY_POLICY, and sends what the policy reports."""

    def setUp(self):
        super().setUp()
        FakePolicy.calls = []
        FakePolicy.refusal = None
        FakePolicy.listed = None
        FakePolicy.made = 0
        self.user = UserProfileFactory()
        self.user.groups.add(Group.objects.get(name=PREVIEW_GROUP_NAME))  # mapper.use, for $match

    def calls(self, name):
        return [call for call in FakePolicy.calls if call[0] == name]

    def consume(self, **data):
        return self.client.post(
            '/capabilities/consume/', data={'capability': 'ai_assistant.calls', **data}, format='json',
            HTTP_AUTHORIZATION='Token ' + self.user.get_token())

    def match(self, rows=2):
        return self.client.post(
            '/concepts/$match/', {'rows': [{'name': 'Malaria'}] * rows, 'target_repo_url': '/orgs/OCL/sources/X/'},
            format='json', HTTP_AUTHORIZATION='Token ' + self.user.get_token())

    def test_user_profile_delegates(self):
        self.assertEqual(self.user.get_capability_limit(MAPPER_MATCH_OPERATIONS_CAPABILITY_ID), 7)
        self.assertEqual(self.user.get_capability_usage(MAPPER_MATCH_OPERATIONS_CAPABILITY_ID), 3)
        event, already_consumed = self.user.check_and_consume_capability(
            MAPPER_MATCH_OPERATIONS_CAPABILITY_ID, units=2, action='act', algorithm='alg', idempotency_key='key')

        self.assertFalse(already_consumed)
        self.assertEqual(event.units, 2)
        self.assertEqual(
            self.calls('consume'),
            [('consume', self.user, MAPPER_MATCH_OPERATIONS_CAPABILITY_ID, 2, 'key', None,
              {'action': 'act', 'algorithm': 'alg', 'map_project': None, 'run': None})])

    def test_the_owner_reaches_the_policy(self):
        owner = OrganizationFactory()
        capability_id = MAPPER_MATCH_OPERATIONS_CAPABILITY_ID

        self.user.get_capability_limit(capability_id, owner=owner)
        self.user.get_capability_usage(capability_id, owner=owner)
        self.user.check_and_consume_capability(capability_id, owner=owner)
        self.assertEqual(self.calls('get_limit'), [('get_limit', self.user, capability_id, owner)])
        self.assertEqual(self.calls('get_usage'), [('get_usage', self.user, capability_id, owner)])
        self.assertEqual(self.calls('consume')[0][5], owner)

        FakePolicy.calls = []
        self.assertEqual(
            FakePolicy().describe(self.user, capability_id, owner=owner), {'limit': 7, 'used': 3, 'window': 'fake'})
        self.assertEqual(
            FakePolicy.calls,
            [('get_limit', self.user, capability_id, owner), ('get_usage', self.user, capability_id, owner)])

    def test_a_consume_request_cannot_name_the_owner(self):
        response = self.consume(owner=OrganizationFactory().mnemonic)

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(self.calls('consume')[0][5])
        self.assertNotIn('owner', self.calls('consume')[0][6])

    def test_user_capabilities_report_every_usage_field(self):
        response = self.client.get(
            '/user/?includeCapabilities=true', HTTP_AUTHORIZATION='Token ' + self.user.get_token())

        self.assertEqual(response.status_code, 200)
        capabilities_by_name = {c['name']: c for c in response.data['capabilities']}
        self.assertEqual(
            capabilities_by_name['ai_assistant.calls'],
            {'name': 'ai_assistant.calls', 'limit': 7, 'used': 3, 'window': 'fake'})

    def test_the_policy_chooses_which_capabilities_a_user_lists(self):
        FakePolicy.listed = ['ai_assistant.calls', 'mapper.match_operations']

        response = self.client.get(
            '/user/?includeCapabilities=true', HTTP_AUTHORIZATION='Token ' + self.user.get_token())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            sorted(capability['name'] for capability in response.data['capabilities']),
            ['ai_assistant.calls', 'mapper.match_operations'])
        self.assertEqual(self.calls('listed_capabilities'), [('listed_capabilities', self.user)])

    def test_the_policy_lists_the_capabilities_of_the_user_shown(self):
        response = self.client.get(
            f'/users/{self.user.username}/?includeCapabilities=true',
            HTTP_AUTHORIZATION='Token ' + UserProfileFactory(is_staff=True).get_token())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.calls('listed_capabilities'), [('listed_capabilities', self.user)])

    def test_consume_reports_every_usage_field(self):
        response = self.consume(units=2, action='act', idempotency_key='key')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {key: response.data[key] for key in ['capability', 'limit', 'used', 'window', 'units', 'already_consumed']},
            {'capability': 'ai_assistant.calls', 'limit': 7, 'used': 3, 'window': 'fake', 'units': 2,
             'already_consumed': False})
        self.assertEqual(self.calls('consume')[0][3:5], (2, 'key'))

    def test_consume_refusal_is_sent_as_the_policy_built_it(self):
        FakePolicy.refusal = {'error_code': 'fake_limit_reached', 'limit': 5, 'used': 5, 'window': 'fake'}

        response = self.consume()

        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            dict(response.data),
            {'detail': 'ai_assistant.calls limit reached.', 'error_code': 'fake_limit_reached', 'limit': 5,
             'used': 5, 'window': 'fake'})

        FakePolicy.refusal = {'detail': 'From the policy.', 'error_code': 'fake_no_access'}

        response = self.consume()

        self.assertEqual(response.status_code, 403)
        self.assertEqual(dict(response.data), {'detail': 'From the policy.', 'error_code': 'fake_no_access'})

    def test_match_refusal_is_sent_as_the_policy_built_it(self):
        FakePolicy.refusal = {'error_code': 'fake_no_access', 'limit': None, 'used': 0, 'window': 'fake'}

        response = self.match()

        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            dict(response.data),
            {'detail': 'You do not have Mapper match access.', 'error_code': 'fake_no_access', 'limit': None,
             'used': 0, 'window': 'fake'})

    def test_match_reverses_its_event_when_the_search_fails(self):
        from core.concepts.views import MetadataToConceptsListView
        with patch.object(MetadataToConceptsListView, 'filter_queryset', side_effect=ValueError('es down')):
            with self.assertRaises(ValueError):
                self.match(rows=3)

        consume, = self.calls('consume')
        self.assertEqual(consume[1:4], (self.user, MAPPER_MATCH_OPERATIONS_CAPABILITY_ID, 3))
        reverse, = self.calls('reverse')
        self.assertEqual((reverse[1].user, reverse[1].units, reverse[2]), (self.user, 3, 3))

    def test_match_that_succeeds_is_not_reversed(self):
        from core.concepts.views import MetadataToConceptsListView
        with patch.object(MetadataToConceptsListView, 'filter_queryset', return_value=[]):
            response = self.match()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.calls('consume')), 1)
        self.assertEqual(self.calls('reverse'), [])

    def test_staff_refund_goes_through_the_policy(self):
        staff = UserProfileFactory(is_staff=True)
        UsageCounter.objects.create(user=self.user, capability_id=AI_ASSISTANT_CALLS_CAPABILITY_ID, used=5)

        response = self.client.post(
            '/capabilities/refund/', data={'user': self.user.username, 'capability': 'ai_assistant.calls', 'units': 2},
            format='json', HTTP_AUTHORIZATION='Token ' + staff.get_token())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            dict(response.data),
            {'user': self.user.username, 'capability': 'ai_assistant.calls', 'limit': 7, 'used': 3, 'window': 'fake'})
        self.assertEqual(self.calls('refund'), [('refund', self.user, AI_ASSISTANT_CALLS_CAPABILITY_ID, 2)])
        # the correction is the policy's to make
        self.assertEqual(UsageCounter.objects.get(user=self.user).used, 5)

    def test_a_consume_response_comes_from_the_policy_that_consumed(self):
        response = self.consume()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.calls('consume')), 1)
        self.assertEqual(len(self.calls('get_usage')), 1)
        self.assertEqual(FakePolicy.made, 1)

    def test_a_match_that_fails_is_reversed_by_the_policy_that_consumed(self):
        from core.concepts.views import MetadataToConceptsListView
        with patch.object(MetadataToConceptsListView, 'filter_queryset', side_effect=ValueError('es down')):
            with self.assertRaises(ValueError):
                self.match()

        self.assertEqual(len(self.calls('reverse')), 1)
        self.assertEqual(FakePolicy.made, 1)

    def test_a_staff_refund_response_comes_from_the_policy_that_refunded(self):
        response = self.client.post(
            '/capabilities/refund/', data={'user': self.user.username, 'capability': 'ai_assistant.calls'},
            format='json', HTTP_AUTHORIZATION='Token ' + UserProfileFactory(is_staff=True).get_token())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(FakePolicy.made, 1)

    def test_a_list_of_capabilities_comes_from_one_policy(self):
        response = self.client.get(
            '/user/?includeCapabilities=true', HTTP_AUTHORIZATION='Token ' + self.user.get_token())

        self.assertEqual(response.status_code, 200)
        self.assertGreater(len(response.json()['capabilities']), 1)
        self.assertEqual(len(self.calls('get_usage')), len(response.json()['capabilities']))
        self.assertEqual(FakePolicy.made, 1)

    def test_a_list_of_overrides_comes_from_one_policy(self):
        for capability_id in (AI_ASSISTANT_CALLS_CAPABILITY_ID, MAPPER_MATCH_OPERATIONS_CAPABILITY_ID):
            UserCapabilityOverride.objects.create(user=self.user, capability_id=capability_id, limit=5)
        FakePolicy.made = 0

        response = self.client.get(
            f'/users/{self.user.username}/capabilities/overrides/',
            HTTP_AUTHORIZATION='Token ' + UserProfileFactory(is_staff=True).get_token())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 2)
        self.assertEqual(FakePolicy.made, 1)

    def test_refund_is_for_staff(self):
        response = self.client.post(
            '/capabilities/refund/', data={'user': self.user.username, 'capability': 'ai_assistant.calls'},
            format='json', HTTP_AUTHORIZATION='Token ' + self.user.get_token())

        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.calls('refund'), [])


class WindowedPolicy(GroupLimitPolicy):
    window_start = None

    def get_window_start(self, user, capability_id):
        return self.window_start


@override_settings(CAPABILITY_POLICY='core.capabilities.tests.tests.WindowedPolicy')
class GroupLimitPolicyWindowTest(OCLAPITestCase):
    first_window = datetime(2030, 1, 1, tzinfo=dt_timezone.utc)
    second_window = datetime(2030, 2, 1, tzinfo=dt_timezone.utc)

    def setUp(self):
        super().setUp()
        WindowedPolicy.window_start = self.first_window
        self.user = UserProfileFactory()
        UserCapabilityOverride.objects.create(
            user=self.user, capability_id=MAPPER_MATCH_OPERATIONS_CAPABILITY_ID, limit=3)

    def tearDown(self):
        WindowedPolicy.window_start = None
        super().tearDown()

    def consume(self, units=1, idempotency_key=None):
        return self.user.check_and_consume_capability(
            MAPPER_MATCH_OPERATIONS_CAPABILITY_ID, units=units, idempotency_key=idempotency_key)

    def used_by_window(self):
        return dict(UsageCounter.objects.filter(user=self.user).values_list('window_start', 'used'))

    def test_each_window_counts_from_zero(self):
        event, _ = self.consume(units=3)
        with self.assertRaises(CapabilityExceeded):
            self.consume()

        WindowedPolicy.window_start = self.second_window
        self.consume()

        self.assertEqual(event.window_start, self.first_window)
        self.assertEqual(self.user.get_capability_usage(MAPPER_MATCH_OPERATIONS_CAPABILITY_ID), 1)
        self.assertEqual(self.used_by_window(), {self.first_window: 3, self.second_window: 1})

    def test_a_key_replays_in_a_later_window(self):
        event, _ = self.consume(units=2, idempotency_key='key')

        WindowedPolicy.window_start = self.second_window
        replay, already_consumed = self.consume(units=2, idempotency_key='key')

        self.assertTrue(already_consumed)
        self.assertEqual(replay.id, event.id)
        self.assertEqual(self.used_by_window(), {self.first_window: 2, self.second_window: 0})

    def test_reverse_lowers_the_window_the_units_counted_in(self):
        event, _ = self.consume(units=2)
        WindowedPolicy.window_start = self.second_window
        self.consume()

        self.assertEqual(WindowedPolicy().reverse(event, 2), 2)
        self.assertEqual(WindowedPolicy().reverse(event, 2), 0)

        event.refresh_from_db()
        self.assertEqual((event.units, event.reversed_units), (2, 2))
        self.assertEqual(self.used_by_window(), {self.first_window: 0, self.second_window: 1})

    def test_reverse_never_takes_back_more_than_the_event_or_the_counter(self):
        event, _ = self.consume(units=3)
        UsageCounter.refund(self.user, MAPPER_MATCH_OPERATIONS_CAPABILITY_ID, units=2, window_start=self.first_window)

        self.assertEqual(WindowedPolicy().reverse(event, 5), 3)

        event.refresh_from_db()
        self.assertEqual(event.reversed_units, 3)
        self.assertEqual(self.used_by_window(), {self.first_window: 0})

    def test_refund_corrects_the_window_counting_now(self):
        self.consume(units=3)
        WindowedPolicy.window_start = self.second_window
        self.consume(units=3)

        WindowedPolicy().refund(self.user, MAPPER_MATCH_OPERATIONS_CAPABILITY_ID, units=2)

        self.assertEqual(self.used_by_window(), {self.first_window: 3, self.second_window: 1})


class GroupLimitPolicyDefaultWindowTest(OCLAPITestCase):
    def test_consume_locks_the_account_without_blocking_foreign_key_checks(self):
        user = UserProfileFactory()
        UserCapabilityOverride.objects.create(user=user, capability_id=MAPPER_MATCH_OPERATIONS_CAPABILITY_ID, limit=0)

        with CaptureQueriesContext(connection) as context:
            user.check_and_consume_capability(MAPPER_MATCH_OPERATIONS_CAPABILITY_ID)

        self.assertTrue(any(
            'FROM "user_profiles"' in query['sql'] and query['sql'].endswith('FOR NO KEY UPDATE')
            for query in context.captured_queries))

    def test_an_event_inserted_without_the_newer_columns_gets_their_defaults(self):
        # code that predates reversed_units and window_start keeps serving while a deploy migrates
        user = UserProfileFactory()
        with connection.cursor() as cursor:
            cursor.execute(
                'INSERT INTO usage_events (user_id, capability_id, units, action, created_at) '
                'VALUES (%s, %s, 1, %s, now()) RETURNING id', [user.id, MAPPER_MATCH_OPERATIONS_CAPABILITY_ID, 'match'])
            event = UsageEvent.objects.get(id=cursor.fetchone()[0])

        self.assertEqual((event.reversed_units, event.window_start), (0, None))

    def test_usage_counts_in_the_window_that_never_ends(self):
        user = UserProfileFactory()
        UserCapabilityOverride.objects.create(user=user, capability_id=MAPPER_MATCH_OPERATIONS_CAPABILITY_ID, limit=0)

        event, _ = user.check_and_consume_capability(MAPPER_MATCH_OPERATIONS_CAPABILITY_ID, units=2)

        self.assertIsNone(event.window_start)
        self.assertEqual(
            list(UsageCounter.objects.filter(user=user).values_list('window_start', 'used')), [(None, 2)])
        self.assertEqual(get_capability_policy().reverse(event, 2), 2)
        self.assertEqual(user.get_capability_usage(MAPPER_MATCH_OPERATIONS_CAPABILITY_ID), 0)

    def test_staff_refund_lowers_the_counter_and_never_below_zero(self):
        user = UserProfileFactory()
        UsageCounter.objects.create(user=user, capability_id=AI_ASSISTANT_CALLS_CAPABILITY_ID, used=3)
        staff_token = 'Token ' + UserProfileFactory(is_staff=True).get_token()

        for units, used in ((2, 1), (5, 0)):
            response = self.client.post(
                '/capabilities/refund/',
                data={'user': user.username, 'capability': 'ai_assistant.calls', 'units': units},
                format='json', HTTP_AUTHORIZATION=staff_token)

            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data['used'], used)


class GroupLimitPolicyOwnerTest(OCLAPITestCase):
    """The default policy decides and counts by the user, whoever owns the content."""
    capability_id = MAPPER_MATCH_OPERATIONS_CAPABILITY_ID

    def setUp(self):
        super().setUp()
        self.owner = OrganizationFactory()
        self.user = UserProfileFactory()
        UserCapabilityOverride.objects.create(user=self.user, capability_id=self.capability_id, limit=3)

    def test_limit_and_usage_ignore_the_owner(self):
        self.user.check_and_consume_capability(self.capability_id, units=2)

        self.assertEqual(self.user.get_capability_limit(self.capability_id, owner=self.owner), 3)
        self.assertEqual(self.user.get_capability_usage(self.capability_id, owner=self.owner), 2)

    def test_consume_charges_the_user_at_the_users_limit(self):
        event, already_consumed = self.user.check_and_consume_capability(self.capability_id, units=3, owner=self.owner)

        self.assertFalse(already_consumed)
        self.assertEqual((event.user, event.units), (self.user, 3))
        self.assertEqual(
            list(UsageCounter.objects.filter(capability_id=self.capability_id).values_list('user', 'used')),
            [(self.user.id, 3)])
        with self.assertRaises(CapabilityExceeded):
            self.user.check_and_consume_capability(self.capability_id, owner=self.owner)


class PolicyPermissionTest(OCLAPITestCase):
    def test_staff_have_every_permission(self):
        self.assertTrue(get_capability_policy().has_permission(
            UserProfileFactory(is_staff=True), 'users.mapper_custom_algorithms', OrganizationFactory()))


class PolicyImportTest(OCLAPITestCase):
    def test_every_import_is_allowed_without_reading_its_lines(self):
        owners = Mock()
        self.assertIsNone(get_capability_policy().get_import_refusal(UserProfileFactory(), 1024, owners))
        owners.assert_not_called()


class OrgContentPolicy(GroupLimitPolicy):
    """An organization's members have every permission on its content. On anything else, they have their own."""

    def has_permission(self, user, permission, owner):
        return isinstance(owner, Organization) or super().has_permission(user, permission, owner)


class OwnerLimitPolicy(GroupLimitPolicy):
    """Replaces only get_limit: with an owner, a positive limit becomes this one. Blocked and unlimited stay."""
    owner_limit = 5

    def get_limit(self, user, capability_id, owner=None):
        limit = super().get_limit(user, capability_id, owner=owner)
        return self.owner_limit if owner and limit and limit > 0 else limit


@override_settings(CAPABILITY_POLICY='core.capabilities.tests.tests.OwnerLimitPolicy')
class ReplacedPolicyOwnerTest(OCLAPITestCase):
    capability_id = MAPPER_MATCH_OPERATIONS_CAPABILITY_ID

    def setUp(self):
        super().setUp()
        self.owner = OrganizationFactory()
        self.user = UserProfileFactory()
        UserCapabilityOverride.objects.create(user=self.user, capability_id=self.capability_id, limit=1)

    def test_limit_follows_the_owner(self):
        self.assertEqual(self.user.get_capability_limit(self.capability_id, owner=self.owner), 5)
        self.assertEqual(self.user.get_capability_limit(self.capability_id), 1)

    def test_inherited_consume_enforces_the_limit_the_owner_gets(self):
        self.user.check_and_consume_capability(self.capability_id, units=4, owner=self.owner)

        with self.assertRaises(CapabilityExceeded):
            self.user.check_and_consume_capability(self.capability_id)
        with self.assertRaises(CapabilityExceeded):
            self.user.check_and_consume_capability(self.capability_id, units=2, owner=self.owner)

        self.user.check_and_consume_capability(self.capability_id, owner=self.owner)
        self.assertEqual(self.user.get_capability_usage(self.capability_id), 5)


class OwnerRecordingPolicy(GroupLimitPolicy):
    """Decides as the default does, and records the owner each call is given. Reset `calls` in setUp."""
    calls = []

    def get_limit(self, user, capability_id, owner=None):
        self.calls.append(('get_limit', capability_id, owner))
        return super().get_limit(user, capability_id, owner=owner)

    def get_usage(self, user, capability_id, owner=None):
        self.calls.append(('get_usage', capability_id, owner))
        return super().get_usage(user, capability_id, owner=owner)

    def consume(  # pylint: disable=too-many-arguments
            self, user, capability_id, units=1, *, idempotency_key=None, owner=None, **attribution
    ):
        self.calls.append(('consume', capability_id, owner))
        return super().consume(
            user, capability_id, units, idempotency_key=idempotency_key, owner=owner, **attribution)

    @classmethod
    def owners(cls, method, capability_id=None):
        return [owner for name, capability, owner in cls.calls
                if name == method and capability_id in (None, capability)]


@override_settings(CAPABILITY_POLICY='core.capabilities.tests.tests.OwnerRecordingPolicy')
class CapabilityConsumeOwnerTest(OCLAPITestCase):
    """/capabilities/consume/ is for the owner of the project it names, and only of a project the user may edit."""

    def setUp(self):
        super().setUp()
        OwnerRecordingPolicy.calls = []
        self.user = UserProfileFactory()
        self.org = OrganizationFactory()
        self.org.members.add(self.user)
        self.project = MapProjectFactory(organization=self.org, created_by=UserProfileFactory())

    def consume(self, user=None, **data):
        user = user or self.user
        UserCapabilityOverride.objects.get_or_create(
            user=user, capability_id=MAPPER_MATCH_OPERATIONS_CAPABILITY_ID, defaults={'limit': 0})
        response = self.client.post(
            '/capabilities/consume/', data={'capability': 'mapper.match_operations', **data}, format='json',
            HTTP_AUTHORIZATION='Token ' + user.get_token())
        self.assertEqual(response.status_code, 200)
        return UsageEvent.objects.get(id=response.data['usage_event_id'])

    def test_a_members_use_of_an_organization_project_is_for_the_organization(self):
        event = self.consume(map_project=self.project.id)

        self.assertEqual((event.user, event.map_project), (self.user, self.project))
        self.assertIsNone(event.organization)
        self.assertEqual(OwnerRecordingPolicy.owners('consume'), [self.org])
        # the response reports what was counted for that owner
        self.assertEqual(OwnerRecordingPolicy.owners('get_usage'), [self.org])

    def test_a_run_alone_brings_its_project(self):
        run = AutomatchRunFactory(map_project=self.project)

        event = self.consume(run=run.id)

        self.assertEqual((event.map_project, event.run), (self.project, run))
        self.assertEqual(OwnerRecordingPolicy.owners('consume'), [self.org])

    def test_a_project_the_user_may_not_edit_is_left_out(self):
        project = MapProjectFactory(created_by=self.user)
        run = AutomatchRunFactory(map_project=project)

        event = self.consume(map_project=project.id, run=run.id)

        self.assertEqual((event.map_project, event.run), (None, None))
        self.assertEqual(OwnerRecordingPolicy.owners('consume'), [None])

    def test_an_inactive_project_and_its_runs_are_left_out(self):
        run = AutomatchRunFactory(map_project=self.project)
        self.project.is_active = False
        self.project.save(update_fields=['is_active'])

        for data in ({'map_project': self.project.id}, {'run': run.id}):
            with self.subTest(**data):
                event = self.consume(**data)
                self.assertEqual((event.map_project, event.run), (None, None))
        self.assertEqual(OwnerRecordingPolicy.owners('consume'), [None, None])

    def test_a_personal_project_is_for_its_user(self):
        project = MapProjectFactory(organization=None, user=self.user)

        self.consume(map_project=project.id)

        self.assertEqual(OwnerRecordingPolicy.owners('consume'), [self.user])

    def test_staff_may_name_any_project_and_the_policy_decides(self):
        staff = UserProfileFactory(is_staff=True)

        event = self.consume(user=staff, map_project=self.project.id)

        self.assertEqual(event.map_project, self.project)
        self.assertEqual(OwnerRecordingPolicy.owners('consume'), [self.org])


class PartialPolicy(CapabilityPolicy):
    """Implements everything except reverse() and refund()."""

    def get_limit(self, user, capability_id, owner=None):
        return 0

    def get_usage(self, user, capability_id, owner=None):
        return {'used': None}

    def consume(  # pylint: disable=too-many-arguments
            self, user, capability_id, units=1, *, idempotency_key=None, owner=None, **attribution
    ):
        return None, False


class NarrowRefundPolicy(GroupLimitPolicy):
    """refund() can't take `units`."""

    def refund(self, user, capability_id):  # pylint: disable=arguments-differ
        return None


class NoOwnerPolicy(GroupLimitPolicy):
    """get_limit() can't take `owner`, as a policy written before it couldn't."""

    def get_limit(self, user, capability_id):  # pylint: disable=arguments-differ
        return 0


class NoUserListPolicy(GroupLimitPolicy):
    """listed_capabilities() can't take `user`."""

    def listed_capabilities(self):  # pylint: disable=arguments-differ
        return Capability.objects.all()


class NoMemberCheckArgumentsPolicy(GroupLimitPolicy):
    """check_new_member() can't take who is added."""

    def check_new_member(self, user, organization):  # pylint: disable=arguments-differ
        return None


class NoActionWriteRefusalPolicy(GroupLimitPolicy):
    """get_write_refusal() can't take `action`."""

    def get_write_refusal(self, user, content):  # pylint: disable=arguments-differ
        return None


class RequiredInitPolicy(GroupLimitPolicy):
    def __init__(self, setting):
        self.setting = setting


class OptionalInitPolicy(GroupLimitPolicy):
    def __init__(self, setting=None, **options):
        self.setting = setting
        self.options = options


class AnyArgumentsPolicy(GroupLimitPolicy):
    """Every call fits, and `owner` is taken only by name, as call sites pass it."""

    def get_limit(self, user, capability_id, *, owner=None):  # pylint: disable=arguments-differ
        return 0

    def get_usage(self, *args, **kwargs):  # pylint: disable=arguments-differ,unused-argument
        return {'used': None}


class KeywordUnitsPolicy(GroupLimitPolicy):
    """Takes `units` only by name, which the check allows: call sites must pass it that way."""

    def consume(  # pylint: disable=too-many-arguments,arguments-differ
            self, user, capability_id, *, units=1, idempotency_key=None, owner=None, **attribution
    ):
        return super().consume(user, capability_id, units, idempotency_key=idempotency_key, owner=owner, **attribution)


@override_settings(CAPABILITY_POLICY='core.capabilities.tests.tests.KeywordUnitsPolicy')
class CallSitesFitTheCheckTest(OCLAPITestCase):
    def test_a_policy_the_check_passes_can_be_called(self):
        user = UserProfileFactory()
        UserCapabilityOverride.objects.create(user=user, capability_id=MAPPER_MATCH_OPERATIONS_CAPABILITY_ID, limit=0)

        self.assertEqual(check_capability_policy(), [])

        event, _ = user.check_and_consume_capability(MAPPER_MATCH_OPERATIONS_CAPABILITY_ID, units=2)
        self.assertEqual(event.units, 2)


class CapabilityPolicyInterfaceTest(SimpleTestCase):
    def test_a_method_left_to_the_interface_says_so(self):
        for call in (
                lambda: CapabilityPolicy.get_limit(None, None, None),
                lambda: CapabilityPolicy.get_usage(None, None, None),
                lambda: CapabilityPolicy.consume(None, None, None),
                lambda: CapabilityPolicy.reverse(None, None, None),
                lambda: CapabilityPolicy.refund(None, None, None),
        ):
            with self.assertRaises(NotImplementedError):
                call()

    def test_a_policy_missing_a_method_cannot_be_made(self):
        for policy in (CapabilityPolicy, PartialPolicy):
            with self.subTest(policy=policy), self.assertRaises(TypeError):
                policy()  # pylint: disable=abstract-class-instantiated

    @override_settings(CAPABILITY_POLICY='core.capabilities.policy.GroupLimitPolicy')
    def test_the_setting_names_the_policy_in_use(self):
        self.assertIsInstance(get_capability_policy(), GroupLimitPolicy)


class CapabilityPolicyCheckTest(SimpleTestCase):
    def errors(self, path):
        with override_settings(CAPABILITY_POLICY=path):
            return check_capability_policy()

    def test_it_runs_at_start_up(self):
        self.assertIn(check_capability_policy, registry.get_checks())

    def test_the_default_passes(self):
        self.assertEqual(self.errors('core.capabilities.policy.GroupLimitPolicy'), [])

    def test_a_policy_that_does_not_import_fails(self):
        for path in ('core.capabilities.policy.NoSuchPolicy', 'no_such_package.policy.Policy'):
            with self.subTest(path):
                self.assertEqual([error.id for error in self.errors(path)], ['capabilities.E001'])

    def test_a_policy_whose_module_fails_to_load_fails(self):
        with patch('core.capabilities.checks.import_string', side_effect=RuntimeError('not in INSTALLED_APPS')):
            self.assertEqual(
                [error.id for error in self.errors('core.capabilities.policy.GroupLimitPolicy')], ['capabilities.E001'])

    def test_something_other_than_a_policy_fails(self):
        for path in ('django.contrib.auth.models.Group', 'core.capabilities.policy.logger'):
            with self.subTest(path):
                self.assertEqual([error.id for error in self.errors(path)], ['capabilities.E002'])

    def test_a_policy_missing_a_method_fails_and_names_it(self):
        error, = self.errors('core.capabilities.tests.tests.PartialPolicy')

        self.assertEqual(error.id, 'capabilities.E003')
        self.assertIn('refund, reverse', error.msg)

        error, = self.errors('core.capabilities.policy.CapabilityPolicy')
        self.assertEqual(error.id, 'capabilities.E003')

    def test_a_method_that_cannot_take_the_interface_s_arguments_fails_and_is_named(self):
        for path, misfits in (
                ('core.capabilities.tests.tests.NarrowRefundPolicy', 'refund'),
                ('core.capabilities.tests.tests.NoOwnerPolicy', 'get_limit'),
                ('core.capabilities.tests.tests.NoUserListPolicy', 'listed_capabilities'),
                ('core.capabilities.tests.tests.NoMemberCheckArgumentsPolicy', 'check_new_member'),
                ('core.capabilities.tests.tests.NoActionWriteRefusalPolicy', 'get_write_refusal'),
                ('core.capabilities.tests.tests.RequiredInitPolicy', '__init__'),
        ):
            with self.subTest(path):
                error, = self.errors(path)
                self.assertEqual(error.id, 'capabilities.E004')
                self.assertIn(misfits, error.msg)

    def test_a_policy_is_not_made_by_the_check(self):
        with patch.object(GroupLimitPolicy, '__init__', side_effect=RuntimeError('read at start-up')) as init:
            self.assertEqual(check_capability_policy(), [])
        init.assert_not_called()

    def test_a_policy_that_takes_the_arguments_another_way_passes(self):
        for path in ('core.capabilities.tests.tests.AnyArgumentsPolicy',
                     'core.capabilities.tests.tests.OptionalInitPolicy'):
            with self.subTest(path):
                self.assertEqual(self.errors(path), [])
