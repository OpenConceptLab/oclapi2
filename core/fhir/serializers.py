"""Shared fields and resource representations for FHIR repository serializers."""
import re

from django.db import transaction
from django.utils import timezone
from rest_framework.fields import CharField, DateTimeField

from core.common.constants import HEAD

SUBSETTED = {'system': 'http://terminology.hl7.org/CodeSystem/v3-ObservationValue', 'code': 'SUBSETTED'}


class CanonicalUrlField(CharField):
    """A resource's canonical URL: the version's own, else its repository's."""

    def get_attribute(self, instance):
        return super().get_attribute(instance) or instance.repository_canonical_url


class TitleField(CharField):
    """
    A repository's FHIR title: its full name, or its name when it has no full name (empty or only whitespace). Writes
    still go to full_name.
    """

    def get_attribute(self, instance):
        full_name = instance.full_name
        return full_name if full_name and full_name.strip() else instance.name


class FhirDateTimeField(DateTimeField):
    """
    A FHIR dateTime written to a date and time. A year (2020) or a year and month (2020-02), which FHIR allows, is read
    as its first day.
    """
    default_error_messages = {
        **DateTimeField.default_error_messages,
        'invalid': 'Datetime has wrong format. Use YYYY, YYYY-MM or one of these formats instead: {format}.'}

    def to_internal_value(self, value):
        if isinstance(value, str) and re.fullmatch(r'\d{4}(-\d{2})?', value):
            value = (value + '-01-01')[:10]
        return super().to_internal_value(value)


class FhirRepositorySerializerMixin:
    """
    For the CodeSystem, ValueSet and ConceptMap serializers: the opaque id at the global base (context opaque_ids), and
    in a search (many=True, context has_many) the summary, marked SUBSETTED, without `content_field`.
    """
    content_field = None

    @classmethod
    def many_init(cls, *args, **kwargs):
        kwargs['context'] = {**kwargs.get('context', {}), 'has_many': True}
        return super().many_init(*args, **kwargs)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.context.get('has_many'):
            self.fields.pop(self.content_field, None)

    def with_fhir_view(self, instance, rep):
        """
        The id (opaque at the global base), and meta.versionId: the version's opaque id at both bases, so the
        releases of one repository, which share their mnemonic id at an owner base, stay distinct in a Bundle (bdl-7).
        A search entry or a read whose content field is subsetted is tagged SUBSETTED. meta keeps its existing values
        and tags.
        """
        if instance.id:
            if self.context.get('opaque_ids'):
                rep['id'] = str(instance.id)
            rep['meta'] = {'versionId': str(instance.id), **(rep.get('meta') or {})}
        if self.context.get('has_many') or getattr(self.fields.get(self.content_field), 'subsetted', False):
            meta = rep.get('meta') or {}
            tags = list(meta.get('tag') or [])
            if SUBSETTED not in tags:
                tags.append(SUBSETTED)
            rep['meta'] = {**meta, 'tag': tags}
        return rep

    def refuses_another_id(self, instance, validated_data):
        """
        Whether an update of `instance` is refused because the resource's id names another repository: the update
        finds the HEAD it writes by that id, so it would write that repository instead. The refusal is an `id` error.
        """
        mnemonic = validated_data.get('mnemonic', instance.mnemonic)
        if mnemonic == instance.mnemonic:
            return False
        self._errors.update({'id': [f'The id must be {instance.mnemonic}, the id of the resource being updated.']})
        return True

    def update_head(self, instance, validated_data, prepare_object):
        """
        Saves an update onto the HEAD of the repository whose version `instance` the URL resolved, and returns HEAD and
        the save's errors. HEAD is the stored HEAD with what the resource says: a field the resource leaves out keeps
        HEAD's value, not `instance`'s, so an edit made to HEAD since that version stays. HEAD is read for update in the
        transaction that saves it, so an edit committed meanwhile is the one kept. That includes HEAD's access, which a
        FHIR resource doesn't carry: a concurrent write that makes HEAD private, or publishes it, isn't undone
        (persist_changes keep_private and keep_access). Its validation schema is HEAD's, which a FHIR resource can't
        change, so its concepts aren't revalidated. The resource's id never renames HEAD.
        """
        klass, head_id = type(instance), instance.head.id
        with transaction.atomic():
            head = klass.objects.select_for_update(no_key=True).get(id=head_id)
            mnemonic, schema = head.mnemonic, head.custom_validation_schema
            repo = prepare_object(validated_data, head)
            repo.mnemonic = mnemonic
            repo.version = HEAD
            repo.released = False  # HEAD is never released
            return repo, klass.persist_changes(
                repo, self.context['request'].user, schema, keep_private=True, keep_access=True,
                revalidates_schema=False)

    @staticmethod
    def as_unreleased_head(repo):
        """
        Makes a create's repository the HEAD it saves first, which is never released, and returns whether the version
        it then makes from it is. That version takes HEAD's revision date (update_version_data), so when it's released
        and the resource gives no date, HEAD is dated now, as saving a released repository dates it (clean).
        """
        released, repo.released = repo.released, False
        if released and not repo.revision_date:
            repo.revision_date = timezone.now()
        return released

    @staticmethod
    def as_new_version(head, instance, validated_data):
        """
        HEAD as it's stored once the update has written it, made into the update's new version (unsaved), so the
        version says what HEAD says, a concurrent edit since included. Its version label and status (released, retired)
        are the resource's, else those of the version the URL resolved (`instance`). It's the latest version, and like
        any new version it starts with no background tasks, member counts or record of removed members. When it's
        released and neither the resource nor HEAD gives a date, HEAD is dated now, as as_unreleased_head does for a
        create: the version takes HEAD's date (update_version_data). Only here, once the update's content is written,
        so an update refused before leaves HEAD undated.
        """
        released = validated_data.get('released', instance.released)
        if released:
            type(head).objects.filter(id=head.id, revision_date__isnull=True).update(revision_date=timezone.now())
        head.refresh_from_db()
        head.id = None
        head.version = validated_data.get('version', instance.version)
        head.released = released
        head.retired = validated_data.get('retired', instance.retired)
        head.is_latest_version = True
        head._background_process_ids = []  # pylint: disable=protected-access
        head.active_concepts = head.active_mappings = None
        head.last_child_removal_at = None
        return head

    def refuses_version_id(self, version):
        """Whether the write is refused as its version can't take `version` as its id (a `version` error). Asked before
        its first save, so a refused write leaves HEAD and its content as they were."""
        error = self.Meta.model.get_version_id_error(version)
        if error:
            self._errors.update({'version': [error]})
        return bool(error)
