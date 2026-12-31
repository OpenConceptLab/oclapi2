from django.db.models.signals import pre_save, post_save
from django.dispatch import receiver

from core.common.models import BaseModel
from core.orgs.models import Organization
from core.users.models import UserProfile


@receiver(pre_save)
def stamp_uri(sender, instance, **kwargs):  # pylint: disable=unused-argument
    if issubclass(sender, BaseModel):
        instance.uri = instance.calculate_uri()


@receiver(post_save, sender=Organization)
@receiver(post_save, sender=UserProfile)
def propagate_owner_status(sender, instance=None, created=False, update_fields=None, **kwargs):  # pylint: disable=unused-argument
    if created and instance.__class__ == Organization and instance.id != 1:
        instance.record_create_event()
    if not created and instance:
        if isinstance(instance, UserProfile):
            instance.push_profile_to_keycloak()
        if update_fields is not None and 'is_active' not in update_fields:
            return  # the status wasn't saved, and the row's may be another by now
        updated_sources = 0
        updated_collections = 0
        updated_sources += instance.source_set.exclude(
            is_active=instance.is_active).update(is_active=instance.is_active)
        updated_collections += instance.collection_set.exclude(
            is_active=instance.is_active).update(is_active=instance.is_active)

        # indexed once committed, as committed
        if updated_sources:
            instance.queue_index_resources('source', {'id__in': list(instance.source_set.values_list('id', flat=True))})
        if updated_collections:
            instance.queue_index_resources(
                'collection', {'id__in': list(instance.collection_set.values_list('id', flat=True))})
