import json
import re
from pathlib import Path, PurePosixPath

from django.conf import settings
from django.core.files.base import ContentFile, File
from django.core.files.storage import default_storage
from django.core.serializers.json import DjangoJSONEncoder
from django.http import FileResponse, HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from PIL import Image
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, NotFound, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from . import clients, containers, disk, downloads, imaging, transcode
from .models import AudioJob, ImageJob, Snippet, TranceTrack, Transcription
from .serializers import (
    AnalyzeInput,
    AudioJobSerializer,
    EditInput,
    FetchAudioInput,
    ImageJobSerializer,
    MatteInput,
    SeparateInput,
    SnippetExportInput,
    SnippetImportInput,
    SnippetImportItem,
    SnippetInput,
    TranceTrackListSerializer,
    TranceTrackSerializer,
    TranceVoiceInput,
    TranscribeInput,
    TranscriptionSerializer,
    VoiceInput,
    VoiceMessageInput,
)


class NothingFound(APIException):
    status_code = status.HTTP_422_UNPROCESSABLE_ENTITY
    default_detail = "The model found nothing matching the query."


def _save_outputs(job: ImageJob, images: dict[str, Image.Image]) -> None:
    for name, img in images.items():
        path = default_storage.save(f"images/output/{job.pk}/{name}.png", ContentFile(imaging.to_png_bytes(img)))
        job.outputs[name] = path
    job.save(update_fields=["outputs"])


def _open(file) -> Image.Image:
    file.seek(0)
    image = Image.open(file)
    image.load()
    return image


def _matte(image_file, query: str) -> tuple[dict, Image.Image]:
    """Run promptable matting and return the raw result plus the combined alpha map."""
    result = clients.predict(image_file, "matting", query)
    masks = imaging.decode_masks(result.pop("masks"))
    if not masks:
        raise NothingFound(f"Nothing matching {query!r} found in the image.")
    return result, imaging.combined_alpha(masks)


def _service_health(service: str) -> dict:
    try:
        state = containers.state(service)
    except containers.ContainerError as exc:
        return {"ok": False, "state": "unknown", "detail": str(exc.detail)}
    if state not in ("running", "unmanaged"):
        return {"ok": False, "state": state, "detail": state}
    return {"state": state, **clients.health(settings.SERVICE_URLS[service])}


class HealthView(APIView):
    def get(self, request):
        return Response({
            "backend": {"ok": True},
            "stt": _service_health("stt"),
            "vision": _service_health("vision"),
            "stems": _service_health("stems"),
            "voice": _service_health("voice"),
            "vault": clients.health(settings.VAULT_URL),
            "disk": clients.health(settings.DISK_AGENT_URL),
        })


class ServiceControlView(APIView):
    """POST /api/services/<stt|vision|stems|voice>/<start|stop>/: the frontend wakes a service before it's needed.
    Services also start on their first request and stop themselves after IDLE_TIMEOUT."""

    def post(self, request, service, action):
        if not containers.enabled():
            raise NotFound("On-demand services are disabled (DOCKER_URL is not set).")
        containers.start(service) if action == "start" else containers.stop(service)
        return Response({"state": containers.state(service)})


class TranscribeView(APIView):
    """POST audio (any format ffmpeg can read) -> text with word timings."""

    def post(self, request):
        data = TranscribeInput(data=request.data)
        data.is_valid(raise_exception=True)
        audio = data.validated_data["audio"]
        result = clients.transcribe(audio, data.validated_data.get("language", ""))
        transcription = Transcription.objects.create(
            audio=audio,
            language=result["language"],
            text=result["text"],
            words=result["words"],
            duration_s=result["duration_s"],
        )
        return Response(TranscriptionSerializer(transcription, context={"request": request}).data,
                        status=status.HTTP_201_CREATED)


class MatteView(APIView):
    """POST image + query -> alpha map, cutout (RGBA) and background mask."""

    def post(self, request):
        data = MatteInput(data=request.data)
        data.is_valid(raise_exception=True)
        image_file, query = data.validated_data["image"], data.validated_data["query"]

        result, alpha = _matte(image_file, query)
        image = _open(image_file)
        job = ImageJob.objects.create(kind=ImageJob.Kind.MATTE, source=image_file, task="matting",
                                      query=query, result=result)
        _save_outputs(job, {
            "alpha": alpha,
            "cutout": imaging.cutout(image, alpha),
            "background_mask": imaging.background_mask(alpha),
            "foreground_mask": imaging.threshold(alpha),
        })
        return Response(ImageJobSerializer(job, context={"request": request}).data, status=status.HTTP_201_CREATED)


class EditView(APIView):
    """POST image + query + operation -> edited image, using the matte of `query` as the subject."""

    def post(self, request):
        data = EditInput(data=request.data)
        data.is_valid(raise_exception=True)
        v = data.validated_data
        image_file, op = v["image"], v["operation"]

        result, alpha = _matte(image_file, v["query"])
        image = _open(image_file)
        if op == "remove_background":
            edited = imaging.cutout(image, alpha)
        elif op == "replace_background":
            background = _open(v["background"]) if v.get("background") else None
            edited = imaging.replace_background(image, alpha, color=v.get("color"), background=background)
        elif op == "blur_background":
            edited = imaging.blur_background(image, alpha, radius=v["blur_radius"])
        else:
            edited = imaging.grayscale_background(image, alpha)

        params = {"operation": op, "color": v.get("color"), "blur_radius": v["blur_radius"]}
        job = ImageJob.objects.create(kind=ImageJob.Kind.EDIT, source=image_file, task="matting",
                                      query=v["query"], params=params, result=result)
        _save_outputs(job, {"edited": edited, "alpha": alpha})
        return Response(ImageJobSerializer(job, context={"request": request}).data, status=status.HTTP_201_CREATED)


class AnalyzeView(APIView):
    """POST image + task + query -> raw WeVisOne-VL output (boxes, text, masks as PNGs)."""

    def post(self, request):
        data = AnalyzeInput(data=request.data)
        data.is_valid(raise_exception=True)
        image_file, task, query = (data.validated_data[k] for k in ("image", "task", "query"))

        result = clients.predict(image_file, task, query)
        masks = imaging.decode_masks(result.pop("masks"))
        job = ImageJob.objects.create(kind=ImageJob.Kind.ANALYZE, source=image_file, task=task,
                                      query=query, result=result)
        if task == "segmentation":
            masks_out = {f"mask_{i}": imaging.threshold(imaging.combined_alpha([m])) for i, m in enumerate(masks)}
        else:
            masks_out = {f"mask_{i}": imaging.combined_alpha([m]) for i, m in enumerate(masks)}
        _save_outputs(job, masks_out)
        return Response(ImageJobSerializer(job, context={"request": request}).data, status=status.HTTP_201_CREATED)


STEM_FILE = re.compile(r"[a-z0-9_]{1,32}\.flac")


def _save_audio_outputs(job: AudioJob, archive) -> None:
    """Store every <name>.flac of a service archive as audio/<stems|voice>/<job id>/<name>.flac."""
    folder = "stems" if job.kind == AudioJob.Kind.SEPARATE else "voice"
    for info in archive.infolist():
        if not STEM_FILE.fullmatch(info.filename):
            continue
        with archive.open(info) as f:
            job.outputs[PurePosixPath(info.filename).stem] = default_storage.save(
                f"audio/{folder}/{job.pk}/{info.filename}", File(f, name=info.filename))
    job.save(update_fields=["outputs"])


class SeparateView(APIView):
    """POST audio (any format ffmpeg reads, including video) -> stems as FLAC plus per-stem levels."""

    def post(self, request):
        data = SeparateInput(data=request.data)
        data.is_valid(raise_exception=True)
        audio = data.validated_data["audio"]

        with clients.separate(audio, data.validated_data["model"]) as (result, archive):
            job = AudioJob.objects.create(source=audio, name=audio.name[:255], model=result["model"], result=result)
            _save_audio_outputs(job, archive)
        return Response(AudioJobSerializer(job, context={"request": request}).data, status=status.HTTP_201_CREATED)


class VoiceConvertView(APIView):
    """POST source (the message: what to say and how) + voice (a sample of the target speaker)
    -> the message spoken with that voice (FLAC), the voice excerpt used, and speaker similarity."""

    def post(self, request):
        data = VoiceInput(data=request.data)
        data.is_valid(raise_exception=True)
        source, voice = data.validated_data["source"], data.validated_data["voice"]

        with clients.convert_voice(source, voice) as (result, archive):
            result["voice_name"] = voice.name
            job = AudioJob.objects.create(kind=AudioJob.Kind.VOICE, source=source, name=source.name[:255],
                                          model=result["model"], result=result)
            _save_audio_outputs(job, archive)
        return Response(AudioJobSerializer(job, context={"request": request}).data, status=status.HTTP_201_CREATED)


class FetchAudioView(APIView):
    """POST {"url": ...} -> the audio track of a YouTube (or other yt-dlp supported) video as a file.
    Nothing is stored; the studio loads it as a local file, so Separate uploads it like any other."""

    def post(self, request):
        data = FetchAudioInput(data=request.data)
        data.is_valid(raise_exception=True)
        file, filename, content_type = downloads.fetch_audio(data.validated_data["url"])
        return FileResponse(file, as_attachment=True, filename=filename, content_type=content_type)


class VoiceMessageView(APIView):
    """POST audio -> the same audio as a voice message (mono OGG/Opus, 32 kbit/s). Nothing is stored."""

    def post(self, request):
        data = VoiceMessageInput(data=request.data)
        data.is_valid(raise_exception=True)
        file = transcode.voice_message(data.validated_data["audio"])
        return FileResponse(file, as_attachment=True, filename="voice-message.ogg", content_type="audio/ogg")


class AudioJobViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.DestroyModelMixin,
                      viewsets.GenericViewSet):
    """Past separations and voice conversions. DELETE also removes the uploaded file and the results."""

    queryset = AudioJob.objects.all()
    serializer_class = AudioJobSerializer

    def perform_destroy(self, job):
        for path in [job.source.name, *job.outputs.values()]:
            if path:
                default_storage.delete(path)
        job.delete()


class TranceVoiceView(APIView):
    """POST source (a short recording) + voice (one of the reference voices) -> the same words, spoken with that
    voice (FLAC). Nothing is stored: the Trance studio keeps it in the track."""

    voices = Path(__file__).parent / "voices"

    def post(self, request):
        data = TranceVoiceInput(data=request.data)
        data.is_valid(raise_exception=True)
        name = f"{data.validated_data['voice']}.flac"
        with (self.voices / name).open("rb") as sample:
            with clients.convert_voice(data.validated_data["source"], File(sample, name=name)) as (_, archive):
                return HttpResponse(archive.read("converted.flac"), content_type="audio/flac")


class TranceTrackViewSet(viewsets.ModelViewSet):
    """Saved tracks of the Trance studio. The list leaves out the songs themselves."""

    queryset = TranceTrack.objects.all()

    def get_queryset(self):
        return super().get_queryset().defer("song") if self.action == "list" else super().get_queryset()

    def get_serializer_class(self):
        return TranceTrackListSerializer if self.action == "list" else TranceTrackSerializer


class TranscriptionViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Transcription.objects.all()
    serializer_class = TranscriptionSerializer


class ImageJobViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = ImageJob.objects.all()
    serializer_class = ImageJobSerializer


# --- snippets -----------------------------------------------------------------

SNIPPET_FIELDS = ("title", "language", "content")
EXPORT_FORMAT = "toolbox-snippets"


def _encrypt_snippets(items: list[dict]) -> tuple[list[str], str]:
    result = clients.encrypt([json.dumps({k: item[k] for k in SNIPPET_FIELDS}) for item in items])
    return result["items"], result["fingerprint"]


def _snippet_data(snippet: Snippet, fields: dict) -> dict:
    return {"id": snippet.pk, **fields, "created_at": snippet.created_at, "updated_at": snippet.updated_at}


def _decrypt_snippets(snippets) -> list[dict]:
    """Snippets the vault key can't open (encrypted on another server) are returned as `locked`."""
    snippets = list(snippets)
    plaintexts = clients.decrypt([s.ciphertext for s in snippets]) if snippets else []
    out = []
    for snippet, text in zip(snippets, plaintexts):
        if text is None:
            fields = {"title": f"Cannot decrypt (key ...{snippet.key_fingerprint[-16:]})", "language": "",
                      "content": "", "locked": True}
        else:
            fields = {k: v for k, v in json.loads(text).items() if k in SNIPPET_FIELDS}
        out.append(_snippet_data(snippet, fields))
    return out


class SnippetViewSet(viewsets.ViewSet):
    """Encrypted code snippets. Plaintext only exists in memory here and in the response."""

    permission_classes = [IsAuthenticated]

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        return response

    def list(self, request):
        return Response(_decrypt_snippets(Snippet.objects.all()))

    def retrieve(self, request, pk=None):
        return Response(_decrypt_snippets([get_object_or_404(Snippet, pk=pk)])[0])

    def create(self, request):
        data = SnippetInput(data=request.data)
        data.is_valid(raise_exception=True)
        [ciphertext], fingerprint = _encrypt_snippets([data.validated_data])
        snippet = Snippet.objects.create(ciphertext=ciphertext, key_fingerprint=fingerprint)
        return Response(_snippet_data(snippet, data.validated_data), status=status.HTTP_201_CREATED)

    def update(self, request, pk=None):
        snippet = get_object_or_404(Snippet, pk=pk)
        data = SnippetInput(data=request.data)
        data.is_valid(raise_exception=True)
        [snippet.ciphertext], snippet.key_fingerprint = _encrypt_snippets([data.validated_data])
        snippet.updated_at = timezone.now()
        snippet.save()
        return Response(_snippet_data(snippet, data.validated_data))

    def destroy(self, request, pk=None):
        get_object_or_404(Snippet, pk=pk).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=["post"])
    def export(self, request):
        """All snippets as a portable JSON document; with a passphrase they are sealed with AES-256."""
        data = SnippetExportInput(data=request.data)
        data.is_valid(raise_exception=True)
        passphrase = data.validated_data["passphrase"]

        decrypted = _decrypt_snippets(Snippet.objects.all())
        items = [{k: d[k] for k in (*SNIPPET_FIELDS, "created_at", "updated_at")}
                 for d in decrypted if not d.get("locked")]
        document = {"format": EXPORT_FORMAT, "version": 1, "exported_at": timezone.now(), "count": len(items)}
        if passphrase:
            sealed = clients.encrypt([json.dumps(items, cls=DjangoJSONEncoder)], passphrase)["items"][0]
            document |= {"encrypted": True, "cipher": "OpenPGP symmetric, AES-256", "data": sealed}
        else:
            document |= {"encrypted": False, "snippets": items}
        return Response({"document": document, "skipped": len(decrypted) - len(items)})

    @action(detail=False, methods=["post"], url_path="import")
    def import_(self, request):
        """Import an export from any toolbox; every snippet is re-encrypted with this server's key.
        Snippets identical (title, language, content) to existing ones are skipped."""
        data = SnippetImportInput(data=request.data)
        data.is_valid(raise_exception=True)
        document, passphrase = data.validated_data["document"], data.validated_data["passphrase"]
        if not isinstance(document, dict) or document.get("format") != EXPORT_FORMAT:
            raise ValidationError({"document": "Not a toolbox snippets export."})

        if document.get("encrypted"):
            if not passphrase:
                raise ValidationError({"passphrase": "This export is encrypted, enter its passphrase."})
            items = json.loads(clients.decrypt([str(document.get("data", ""))], passphrase)[0])
        else:
            items = document.get("snippets")
        parsed = SnippetImportItem(data=items, many=True)
        parsed.is_valid(raise_exception=True)

        existing = {tuple(d[k] for k in SNIPPET_FIELDS)
                    for d in _decrypt_snippets(Snippet.objects.all()) if not d.get("locked")}
        new = []
        for item in parsed.validated_data:
            key = tuple(item[k] for k in SNIPPET_FIELDS)
            if key not in existing:
                existing.add(key)
                new.append(item)

        if new:
            ciphertexts, fingerprint = _encrypt_snippets(new)
            now = timezone.now()
            Snippet.objects.bulk_create([
                Snippet(ciphertext=c, key_fingerprint=fingerprint,
                        created_at=item.get("created_at", now), updated_at=item.get("updated_at", now))
                for c, item in zip(ciphertexts, new)
            ])
        return Response({"imported": len(new), "skipped": len(parsed.validated_data) - len(new)},
                        status=status.HTTP_201_CREATED)


# --- disk cleanup ---------------------------------------------------------------


class DiskView(APIView):
    permission_classes = [IsAuthenticated]

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        return response


class DiskStatusView(DiskView):
    """GET -> whether this request may run cleanup actions (only on the local-only port) and the agent's health."""

    def get(self, request):
        return Response({"can_act": disk.is_local_request(request),
                         "local_url": f"http://localhost:{settings.DISK_LOCAL_PORT}/",
                         "agent": clients.health(settings.DISK_AGENT_URL)})


class DiskProxyView(DiskView):
    """/api/disk/<path>: forwards the routes in disk.ROUTES to the agent, status code and JSON unchanged."""

    def _forward(self, request, sub):
        route = disk.match_route(request.method, sub)
        if route is None:
            raise NotFound()
        local_only, timeout = route
        if local_only and not disk.is_local_request(request):
            return Response({"detail": f"Cleanup actions only work on the PC itself. "
                                       f"Open http://localhost:{settings.DISK_LOCAL_PORT}/ there."},
                            status=status.HTTP_403_FORBIDDEN)
        body = request.data if request.method == "POST" and request.content_type == "application/json" else None
        resp = disk.agent(request.method, "/" + sub.rstrip("/"), params=dict(request.query_params.lists()), json=body,
                          timeout=timeout)
        if resp.status_code == 204:
            return Response(status=204)
        try:
            data = resp.json()
        except ValueError:
            if not resp.text:
                return Response(status=resp.status_code)
            data = {"detail": resp.text}
        return Response(data, status=resp.status_code)

    def get(self, request, sub):
        return self._forward(request, sub)

    def post(self, request, sub):
        return self._forward(request, sub)

    def http_method_not_allowed(self, request, *args, **kwargs):
        raise NotFound()
