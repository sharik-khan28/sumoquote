from .router import Router
from buildlink.apps.sumoquotes.api.viewsets import SumoQuoteViewSet

router.register('sumoquote/integration', SumoQuoteViewSet, basename='sumoquote-integration')
