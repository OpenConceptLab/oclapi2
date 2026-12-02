from django.urls import path

from . import views

urlpatterns = [
    path('', views.CodeSystemListView.as_view(), name='code-system-list'),
    path('$lookup/', views.CodeSystemLookupView.as_view(), name='code-system-list-lookup'),
    path('$lookup', views.CodeSystemLookupView.as_view(), name='code-system-list-lookup_no_slash'),
    path('$subsumes/', views.CodeSystemSubsumesView.as_view(), name='code-system-list-subsumes'),
    path('$subsumes', views.CodeSystemSubsumesView.as_view(), name='code-system-list-subsumes_no_slash'),
    path('$validate-code/', views.CodeSystemValidateCodeView.as_view(), name='code-system-validate-code'),
    path('$validate-code', views.CodeSystemValidateCodeView.as_view(), name='code-system-validate-code_no_slash'),
    path('$batch-validate-code/', views.CodeSystemBatchValidateCodeView.as_view(),
         name='code-system-batch-validate-code'),
    path('$batch-validate-code', views.CodeSystemBatchValidateCodeView.as_view(),
         name='code-system-batch-validate-code_no_slash'),
    path("<str:source>/$lookup/", views.CodeSystemLookupView.as_view(), name='code-system-lookup'),
    path("<str:source>/$lookup", views.CodeSystemLookupView.as_view(), name='code-system-lookup_no_slash'),
    path("<str:source>/$subsumes/", views.CodeSystemSubsumesView.as_view(), name='code-system-subsumes'),
    path("<str:source>/$subsumes", views.CodeSystemSubsumesView.as_view(), name='code-system-subsumes_no_slash'),
    path("<str:source>/$validate-code/", views.CodeSystemValidateCodeView.as_view(),
         name='code-system-instance-validate-code'),
    path("<str:source>/$validate-code", views.CodeSystemValidateCodeView.as_view(),
         name='code-system-instance-validate-code_no_slash'),
    path("<str:source>/", views.CodeSystemRetrieveUpdateView.as_view(), name='code-system-detail'),
    path("<str:source>", views.CodeSystemRetrieveUpdateView.as_view(), name='code-system-detail_no_slash'),
]
