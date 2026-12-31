from django.urls import path, re_path
from rest_framework.routers import DefaultRouter

from . import views

router = DefaultRouter()
router.register("transcriptions", views.TranscriptionViewSet)
router.register("image-jobs", views.ImageJobViewSet)
router.register("audio-jobs", views.AudioJobViewSet)
router.register("trance-tracks", views.TranceTrackViewSet)
router.register("snippets", views.SnippetViewSet, basename="snippet")

urlpatterns = [
    path("health/", views.HealthView.as_view()),
    re_path(r"^services/(?P<service>stt|vision|stems|voice)/(?P<action>start|stop)/$", views.ServiceControlView.as_view()),
    path("stt/transcribe/", views.TranscribeView.as_view()),
    path("vision/matte/", views.MatteView.as_view()),
    path("vision/edit/", views.EditView.as_view()),
    path("vision/analyze/", views.AnalyzeView.as_view()),
    path("audio/separate/", views.SeparateView.as_view()),
    path("audio/fetch/", views.FetchAudioView.as_view()),
    path("audio/voice/", views.VoiceConvertView.as_view()),
    path("audio/voice-message/", views.VoiceMessageView.as_view()),
    path("trance-voice/", views.TranceVoiceView.as_view()),
    path("disk/status/", views.DiskStatusView.as_view()),
    re_path(r"^disk/(?P<sub>.+)$", views.DiskProxyView.as_view()),
    *router.urls,
]
