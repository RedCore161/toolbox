from django.contrib import admin

from .models import AudioJob, ImageJob, Snippet, TranceTrack, Transcription


@admin.register(Transcription)
class TranscriptionAdmin(admin.ModelAdmin):
    list_display = ("id", "language", "text", "duration_s", "created_at")


@admin.register(ImageJob)
class ImageJobAdmin(admin.ModelAdmin):
    list_display = ("id", "kind", "task", "query", "created_at")
    list_filter = ("kind", "task")


@admin.register(Snippet)
class SnippetAdmin(admin.ModelAdmin):
    list_display = ("id", "key_fingerprint", "created_at", "updated_at")
    readonly_fields = ("ciphertext", "key_fingerprint", "created_at", "updated_at")


@admin.register(TranceTrack)
class TranceTrackAdmin(admin.ModelAdmin):
    list_display = ("id", "name", "created_at", "updated_at")


@admin.register(AudioJob)
class AudioJobAdmin(admin.ModelAdmin):
    list_display = ("id", "kind", "name", "model", "created_at")
    list_filter = ("kind", "model")
