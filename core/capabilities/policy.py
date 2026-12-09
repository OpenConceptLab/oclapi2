import logging
from abc import ABC, abstractmethod

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils.module_loading import import_string

from core.capabilities.constants import (
    AUTHORING_CAPABILITY_DEFAULT_LIMITS, AUTHORING_CAPABILITY_IDS, CAPABILITY_NAME_BY_ID,
    MAPPER_PROJECTS_CAPABILITY_ID, MAPPER_ROWS_PER_PROJECT_CAPABILITY_ID,
)
from core.capabilities.exceptions import CapabilityExceeded
from core.capabilities.models import Capability, GroupCapability, UsageCounter, UsageEvent
from core.users.constants import PREVIEW_GROUP

logger = logging.getLogger('oclapi')


def get_capability_policy():
    return import_string(settings.CAPABILITY_POLICY)()


class CapabilityPolicy(ABC):
    """
    Decides and records the use of capabilities. settings.CAPABILITY_POLICY names the class in use,
    get_capability_policy() returns one, and core.capabilities.checks checks it at start-up.

    `user` is who is acting. `owner`, optional, is the user or organization whose content the use is for. A call site
    takes it from that content, never from a request field, and passes it only for content `user` may edit. A
    policy that decides by `owner` still checks that `user` may act for it. Every event records `user`; a policy that
    counts an organization's use together records that organization on the event (`UsageEvent.organization`), and
    its reverse() gives units back to the count the event names.
    """

    @abstractmethod
    def get_limit(self, user, capability_id, owner=None):
        """None = no access, -1 = blocked, 0 = unlimited, N > 0 = the limit."""
        raise NotImplementedError

    @abstractmethod
    def get_usage(self, user, capability_id, owner=None):
        """`used` (None where nothing accumulates), plus any other fields the policy reports."""
        raise NotImplementedError

    @abstractmethod
    def consume(  # pylint: disable=too-many-arguments
            self, user, capability_id, units=1, *, idempotency_key=None, owner=None, **attribution
    ):
        """
        Checks and records `units` in one transaction. Returns (usage_event, already_consumed). Raises UsageRefused,
        whose `detail` is the refusal body.
        """
        raise NotImplementedError

    @abstractmethod
    def reverse(self, usage_event, units):
        """Takes back up to `units` of an event's use. Returns the units taken back."""
        raise NotImplementedError

    @abstractmethod
    def refund(self, user, capability_id, units=1):
        """A staff correction, where there's no event to reverse: takes up to `units` off what `user` has used now."""
        raise NotImplementedError

    def describe(self, user, capability_id, owner=None):
        """What usage reports send: `limit`, then every usage field."""
        return {
            'limit': self.get_limit(user, capability_id, owner=owner),
            **self.get_usage(user, capability_id, owner=owner)
        }

    def get_highest_limit(self, user, capability_id):
        """
        The highest limit `user` could get for `capability_id` under any owner whose content they may edit, as
        get_limit() gives them: for a check that runs before a request shows whose content it writes. By default,
        get_limit()'s answer with no owner, so a policy whose get_limit() goes by `owner` overrides this too.
        """
        return self.get_limit(user, capability_id)

    def has_permission(self, user, permission, owner):  # pylint: disable=unused-argument
        """
        Whether `user` may use, on `owner`'s content, the feature that `permission` (`users.<codename>`) gates. Asked
        only where there's such an owner. By default, the user's own permission decides.
        """
        return user.has_own_permission(permission)

    def get_import_refusal(self, user, size_bytes, owners):  # pylint: disable=unused-argument
        """
        Whether an import may write to the content its lines name, asked once they can be read and before anything is
        queued. `size_bytes` is its size as the size check measured it (a zip file's own), which get_highest_limit()'s
        answer has allowed, except for staff: that check exempts them. `owners` is a function that reads every line, so
        call it only if the answer depends on it: it returns those of `user`'s organizations whose repositories the
        lines write to, and `user` for any other line (core.importers.models.BaseImporter.get_owners).

        Returns None to allow the import, or the refusal body to send. By default, allows every import.
        """
        return None

    def listed_capabilities(self, user):  # pylint: disable=unused-argument
        """The capabilities a user detail with `includeCapabilities` lists for `user`: by default, all of them."""
        return Capability.objects.all()

    def check_new_member(self, user, organization, member):  # pylint: disable=unused-argument
        """
        Runs before `member` joins `organization` at `user`'s request, once `user` may add them, in the transaction
        that adds them and under a lock on the organization. Raises UsageRefused, whose `detail` is the body sent, to
        refuse. By default, allows every new member.
        """
        return None

    def complete_refusal(self, user, capability_id, body, owner=None):  # pylint: disable=unused-argument
        """
        The body to send when a use of `capability_id` is refused by a check oclapi2 makes itself, from `body`, the one
        it built (a policy's own refusals are already as it built them): a policy may add keys to it. `user` and
        `owner` are as for get_limit(). It can run inside a transaction. By default, `body` as it is.
        """
        return body

    def get_write_refusal(self, user, content, action):  # pylint: disable=unused-argument
        """
        Whether `user` may write to `content`: a policy may keep content read-only and refuse writes to it. Asked only
        once the user's own access allows the write (core.capabilities.writes).

        `content` is the repository row written (a Source or a Collection: its HEAD, or the version a write to a
        version changes) or a MapProject. `action` is one of core.capabilities.constants' WRITE_ACTION_*: `edit`,
        `delete` (the whole repository or map project), `publish` (a write whose public_access value makes a
        repository row others can't view viewable by them), or `make_private`. A FHIR update is always an `edit`,
        since it never applies the public_access it's sent, and so is any change to a map project, its public_access
        included.

        `make_private` is asked whenever a repository row is saved as one others can't view by its own public_access
        (is_public_access) when it's new, when it could be viewed by its own public_access before, or when it moves to
        another owner. `content` is then the row as it will be saved, before it's saved (a new repository has no pk
        yet), and the question is asked on every path that saves it (ConceptContainerModel.persist_new and
        persist_changes: the REST routes, import lines and FHIR writes), after any question about the write itself.

        `set_banner` is the one action on an organization itself: `content` is the Organization, as it is before it gets
        a banner other than the one it has (Organization.gets_banner). Removing its banner isn't asked about, nor is any
        other change to it.

        Not asked: reads, and generating or downloading an export (uploading or removing an external export is an
        `edit` of its version); creating a repository others can view, and creating a version, which takes its HEAD's
        public_access; writes that change no content (`writes_content = False`);
        routes only staff may use (`IsAdminUser`: a mapping's hard delete, a concept or mapping version's DELETE, the
        hierarchy amend route); deleting an owner (an organization, by its route or an import line, or a user, by
        staff), which deletes its repositories without asking about each; and linking a parent's new version to the
        children it already has. Writes a worker makes on its own (a bulk import's lines, a parent's new version in
        another repository during a hierarchy update) are asked in the worker; an import that seeds a version asks
        about its source's HEAD before any line imports. Other queued writes are asked when
        they're requested, and a reference add asks again when it runs.

        Returns None to allow the write, or the refusal body to send. By default, every write is allowed.
        """
        return None


class GroupLimitPolicy(CapabilityPolicy):
    """
    Limits from a per-user override, else from the user's groups. Ignores `owner`: all of it is the user's, and no
    event records an organization.
    """

    def get_window_start(self, user, capability_id):  # pylint: disable=unused-argument
        """When the usage window counting now began. None is one window that never ends."""
        return None

    def get_limit(self, user, capability_id, owner=None):
        """
        There is no implicit-unlimited fallback: None means no override and no group row for this user, and
        consume() treats it as blocked. A new capability, or a new group, needs its limit configured (even to 0).
        Staff and superusers are the deliberate exception.

        A per-user override wins over every group; else the highest of the groups' limits, where a 0 from any one
        group wins outright.

        For the authoring capabilities (bulk import, $clone), which every account has always had, no row means the
        `preview` group's value, not blocked (ocl_online#230).
        """
        if user.is_superuser or user.is_staff:
            return 0
        override = self._get_capability_limit(user, capability_id)
        if override is not None:
            return override
        group_limits = self._get_group_capability_limit(user, capability_id)
        if not group_limits:
            return self._get_default_authoring_limit(capability_id)
        if 0 in group_limits:
            return 0
        return max(group_limits)

    @staticmethod
    def _get_group_capability_limit(user, capability_id):
        return list(GroupCapability.objects.filter(
            group__in=user.groups.all(), capability_id=capability_id
        ).values_list('limit', flat=True))

    @staticmethod
    def _get_capability_limit(user, capability_id):
        return user.capability_overrides.filter(capability_id=capability_id).values_list('limit', flat=True).first()

    @staticmethod
    def _get_default_authoring_limit(capability_id):
        """None (blocked) unless `capability_id` is an authoring capability, which falls back to `preview`."""
        if capability_id not in AUTHORING_CAPABILITY_IDS:
            return None
        limit = GroupCapability.objects.filter(
            group__name=PREVIEW_GROUP, capability_id=capability_id).values_list('limit', flat=True).first()
        if limit is None:
            logger.warning(
                'The %s group has no limit for capability %s; using the built-in default', PREVIEW_GROUP, capability_id)
            return AUTHORING_CAPABILITY_DEFAULT_LIMITS[capability_id]
        return limit

    def get_usage(self, user, capability_id, owner=None):
        if capability_id in AUTHORING_CAPABILITY_IDS or capability_id == MAPPER_ROWS_PER_PROJECT_CAPABILITY_ID:
            # per-request and per-project limits: nothing accumulates per user
            return {'used': None}
        if capability_id == MAPPER_PROJECTS_CAPABILITY_ID:
            # enforced against the live count (HasMapProjectCapacity), so deleting a project frees its slot
            return {'used': user.map_projects_used}
        return {'used': UsageCounter.get_used(user, capability_id, self.get_window_start(user, capability_id))}

    def consume(  # pylint: disable=too-many-arguments
            self, user, capability_id, units=1, *, idempotency_key=None, owner=None, **attribution
    ):
        """
        0 is unlimited and always succeeds; -1 is the kill switch (a per-user override blocks just that user).
        With an `idempotency_key` already consumed, consumes nothing and returns that event, even past the limit.
        Counts on `user`'s counter, even when a subclass's get_limit() answers by `owner`.
        """
        limit = self.get_limit(user, capability_id, owner=owner)

        with transaction.atomic():
            # the account first, so a user's requests serialize even when they count in different windows. No key
            # update, so a foreign-key check on the user (another transaction inserting a counter) isn't blocked.
            get_user_model().objects.select_for_update(no_key=True).only('id').get(pk=user.pk)
            counter = UsageCounter.get_locked(user, capability_id, self.get_window_start(user, capability_id))

            # under the lock and before the limit check, so a retry after the last unit still succeeds
            event = UsageEvent.find(user, capability_id, idempotency_key)
            if event:
                return event, True

            if limit is None or (limit and counter.used + units > limit):
                raise CapabilityExceeded(CAPABILITY_NAME_BY_ID.get(capability_id, capability_id), limit, counter.used)

            return counter.consume(units, idempotency_key=idempotency_key, **attribution), False

    def reverse(self, usage_event, units):
        return usage_event.reverse(units)

    def refund(self, user, capability_id, units=1):
        UsageCounter.refund(user, capability_id, units=units, window_start=self.get_window_start(user, capability_id))
