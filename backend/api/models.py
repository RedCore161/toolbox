from django.db import models
from django.utils import timezone


class Transcription(models.Model):
    audio = models.FileField(upload_to="audio/%Y/%m/")
    language = models.CharField(max_length=16)
    text = models.TextField(blank=True)
    words = models.JSONField(default=list, blank=True)
    duration_s = models.FloatField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.language}: {self.text[:60]}"


class ImageJob(models.Model):
    class Kind(models.TextChoices):
        MATTE = "matte"
        EDIT = "edit"
        ANALYZE = "analyze"

    kind = models.CharField(max_length=16, choices=Kind.choices)
    source = models.ImageField(upload_to="images/source/%Y/%m/")
    task = models.CharField(max_length=32)
    query = models.CharField(max_length=500, blank=True)
    params = models.JSONField(default=dict, blank=True)
    # Raw model output: response text, boxes, latency.
    result = models.JSONField(default=dict, blank=True)
    # name -> storage path of generated files (alpha, cutout, background, edited, mask_0, ...).
    outputs = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.kind}/{self.task}: {self.query}"


class AudioJob(models.Model):
    """Audio studio results. separate: the uploaded file, its stems (FLAC) and per-stem levels.
    voice: the message (source), spoken with the voice of another recording."""

    class Kind(models.TextChoices):
        SEPARATE = "separate"
        VOICE = "voice"

    kind = models.CharField(max_length=16, choices=Kind.choices, default=Kind.SEPARATE)
    source = models.FileField(upload_to="audio/source/%Y/%m/")
    name = models.CharField(max_length=255)
    model = models.CharField(max_length=32)
    # duration_s, sample_rate, latency_s, mix and stems: [{name, rms_db, peak_db, active, share, present}].
    result = models.JSONField(default=dict, blank=True)
    # voice: voice_name, reference_s, similarity, ... (see services/voice).
    # name -> storage path: mix, vocals, drums, bass, other (, guitar, piano); voice: converted, reference.
    outputs = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.model}: {self.name}"


class TranceTrack(models.Model):
    """A track from the Trance studio. The song is only data (patterns, sounds, arrangement); the browser plays it."""

    name = models.CharField(max_length=100)
    song = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at"]

    def __str__(self):
        return self.name


class Snippet(models.Model):
    """A code snippet stored only as an OpenPGP message (title, language and content as JSON).
    The private key lives in the vault service; the database never sees plaintext."""

    ciphertext = models.TextField()
    key_fingerprint = models.CharField(max_length=64)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-updated_at"]

    def __str__(self):
        return f"snippet {self.pk}"
