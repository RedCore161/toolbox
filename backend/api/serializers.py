import json

from django.core.files.storage import default_storage
from rest_framework import serializers

from .models import AudioJob, ImageJob, TranceTrack, Transcription

VISION_TASKS = [
    "detection", "referring", "point", "count_box", "count_point",
    "ocr", "ocr_grounding", "segmentation", "matting",
]
EDIT_OPERATIONS = ["remove_background", "replace_background", "blur_background", "grayscale_background"]


# --- inputs -----------------------------------------------------------------

class TranscribeInput(serializers.Serializer):
    audio = serializers.FileField()
    language = serializers.CharField(required=False, allow_blank=True, max_length=16)


class SeparateInput(serializers.Serializer):
    audio = serializers.FileField(help_text="any format ffmpeg reads: mp3, wav, flac, webm, mp4, ...")
    model = serializers.RegexField(r"^[a-z0-9_]*$", max_length=32, required=False, allow_blank=True, default="",
                                   help_text="empty: the service default (htdemucs)")


class VoiceInput(serializers.Serializer):
    source = serializers.FileField(help_text="the message: what to say and how (any format ffmpeg reads)")
    voice = serializers.FileField(help_text="a recording of the target speaker; 10 s of its speech are used")


class TranceVoiceInput(serializers.Serializer):
    source = serializers.FileField(help_text="a short recording of someone speaking (any format ffmpeg reads)")
    voice = serializers.ChoiceField(["kerstin", "thorsten"], help_text="api/voices/<voice>.flac")


class VoiceMessageInput(serializers.Serializer):
    audio = serializers.FileField(help_text="any format ffmpeg reads; encoded as mono OGG/Opus")


class FetchAudioInput(serializers.Serializer):
    url = serializers.URLField(max_length=2000, help_text="a YouTube link, or any page yt-dlp supports")

    def validate_url(self, value):
        if not value.lower().startswith(("http://", "https://")):
            raise serializers.ValidationError("Use an http(s) link.")
        return value


class MatteInput(serializers.Serializer):
    image = serializers.ImageField()
    query = serializers.CharField(max_length=500, default="the main subject")


class EditInput(MatteInput):
    operation = serializers.ChoiceField(EDIT_OPERATIONS)
    color = serializers.CharField(required=False, max_length=32, help_text="replace_background: CSS color")
    background = serializers.ImageField(required=False, help_text="replace_background: image")
    blur_radius = serializers.FloatField(required=False, default=12, min_value=1, max_value=100)


class SnippetInput(serializers.Serializer):
    title = serializers.CharField(max_length=200)
    language = serializers.CharField(max_length=40, required=False, allow_blank=True, default="")
    # Indentation and trailing newlines matter in code.
    content = serializers.CharField(max_length=100_000, trim_whitespace=False)


class SnippetImportItem(SnippetInput):
    created_at = serializers.DateTimeField(required=False)
    updated_at = serializers.DateTimeField(required=False)


class SnippetExportInput(serializers.Serializer):
    passphrase = serializers.CharField(required=False, allow_blank=True, default="", trim_whitespace=False,
                                       help_text="empty: export as plaintext")

    def validate_passphrase(self, value):
        if value and len(value) < 8:
            raise serializers.ValidationError("Use at least 8 characters.")
        return value


class SnippetImportInput(serializers.Serializer):
    document = serializers.JSONField(help_text="the exported JSON file")
    passphrase = serializers.CharField(required=False, allow_blank=True, default="", trim_whitespace=False)


class AnalyzeInput(serializers.Serializer):
    image = serializers.ImageField()
    task = serializers.ChoiceField(VISION_TASKS)
    query = serializers.CharField(max_length=500, required=False, allow_blank=True, default="",
                                  help_text="detection: one label per line")


# --- outputs ----------------------------------------------------------------

class TranscriptionSerializer(serializers.ModelSerializer):
    class Meta:
        model = Transcription
        fields = ["id", "audio", "language", "text", "words", "duration_s", "created_at"]


def _output_urls(serializer, outputs: dict) -> dict:
    request = serializer.context.get("request")
    urls = {name: default_storage.url(path) for name, path in outputs.items()}
    return {k: request.build_absolute_uri(v) for k, v in urls.items()} if request else urls


class AudioJobSerializer(serializers.ModelSerializer):
    output_urls = serializers.SerializerMethodField()

    class Meta:
        model = AudioJob
        fields = ["id", "kind", "name", "model", "source", "result", "output_urls", "created_at"]

    def get_output_urls(self, job):
        return _output_urls(self, job.outputs)


class TranceTrackListSerializer(serializers.ModelSerializer):
    class Meta:
        model = TranceTrack
        fields = ["id", "name", "created_at", "updated_at"]


class TranceTrackSerializer(serializers.ModelSerializer):
    MAX_SONG_BYTES = 16_000_000  # about 100 kB, and up to 1.2 MB for each of the vocals (six, twice with an AI voice)

    class Meta:
        model = TranceTrack
        fields = ["id", "name", "song", "created_at", "updated_at"]

    def validate_song(self, song):
        """Only the outline: the page checks every value when it opens a track."""
        if not (isinstance(song, dict) and isinstance(song.get("channels"), dict) and isinstance(song.get("sections"), list)):
            raise serializers.ValidationError("Not a Trance studio track.")
        if len(json.dumps(song)) > self.MAX_SONG_BYTES:
            raise serializers.ValidationError("The track is too large.")
        return song


class ImageJobSerializer(serializers.ModelSerializer):
    output_urls = serializers.SerializerMethodField()

    class Meta:
        model = ImageJob
        fields = ["id", "kind", "task", "query", "params", "source", "result", "output_urls", "created_at"]

    def get_output_urls(self, job):
        return _output_urls(self, job.outputs)
