from django.contrib.auth.models import AnonymousUser
from django.contrib.syndication.views import Feed
from django.http import Http404
from django.utils.feedgenerator import Atom1Feed

from core.common.feeds import FeedFilterMixin
from core.concepts.models import Concept


class ConceptFeed(Feed, FeedFilterMixin):
    feed_type = Atom1Feed
    user = None
    org = None
    source = None
    updated_since = None
    limit = 0

    def get_object(self, request, *args, **kwargs):
        if kwargs.pop('user_is_self', False):  # /user/ routes: the signed-in user's own source
            if not request.user.is_authenticated:
                raise Http404()
            kwargs['user'] = request.user.username
        concept = Concept.get_base_queryset(kwargs, requester=AnonymousUser()).first()
        # feeds are served without authentication, so only concepts of public sources, under public versions, have one
        if not concept or not concept.parent.public_can_view or not self.is_public_url_version(kwargs):
            raise Http404()

        self.source = concept.parent
        self.updated_since = request.GET.get('updated_since', None)
        self.limit = request.GET.get('limit', None)
        return concept

    @staticmethod
    def is_public_url_version(kwargs):
        """
        Whether the URL names the source's owner and, when it names a version, that version exists and is public
        (for `latest`, each it reads).
        """
        from core.sources.models import Source
        if 'org' in kwargs:
            owner_filters = {'organization__mnemonic': kwargs['org']}
        elif 'user' in kwargs:
            owner_filters = {'user__username': kwargs['user']}
        else:  # /sources/<source>/: no owner names the source
            return False
        if 'version' not in kwargs:
            return True
        versions = Source.get_url_versions(kwargs['source'], kwargs['version'], owner_filters, AnonymousUser())
        return bool(versions) and all(version.is_publicly_viewable for version in versions)

    def title(self, obj):
        return f"Updates to {self.source.mnemonic}:{obj.mnemonic}"

    def link(self, obj):
        return obj.url

    def description(self, obj):
        return f"Updates to concept {obj.mnemonic} in source {self.source.mnemonic}"

    def items(self, obj):
        return self.filter_queryset(Concept.objects.filter(versioned_object_id=obj.id))

    def item_author_name(self, item):
        return item.created_by.username

    def item_title(self, item):
        return item.mnemonic

    def item_description(self, item):
        return item.comment

    def item_link(self, item):
        return item.url

    def item_pubdate(self, item):
        return item.created_at
