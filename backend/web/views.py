from django.utils.decorators import method_decorator
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.generic import TemplateView

# The toolbox's modules, in display order. The sidebar, the overview cards and each module's page header are all
# rendered from this. A key is the module's address (/#/speech), its panel (#tab-speech) and its icon (#icon-speech).
# "services" maps keys of /api/health/ to a label; "url" marks a module with a page of its own.
MODULES = {
    "speech": {
        "name": "Speech to text",
        "summary": "Record or upload audio and get the text.",
        "services": {"stt": "Speech"},
    },
    "vision": {
        "name": "Image tools",
        "summary": "Cut out, replace or blur backgrounds, find objects, read text.",
        "services": {"vision": "Vision"},
    },
    "audio": {
        "name": "Audio studio",
        "summary": "Split songs into stems, edit and mix tracks, convert voices.",
        "services": {"stems": "Stems", "voice": "Voice"},
    },
    "trance": {
        "name": "Trance studio",
        "summary": "Compose goa and trance: synths, 303, drums, your own vocals, WAV export.",
        "note": "Runs in the browser; only the AI voices need a service",
    },
    "live": {
        "name": "Live voice",
        "summary": "Change your microphone's voice during a call.",
        "note": "Separate page on this PC, needs the voice agent",
        # Served by the voice agent on this PC: works without Docker.
        "url": "http://127.0.0.1:8766/",
    },
    "snippets": {
        "name": "Snippets",
        "summary": "Encrypted commands, notes and credentials, ready to copy.",
        "services": {"vault": "Vault"},
    },
    "disk": {
        "name": "Disk cleanup",
        "summary": "Find what fills the drive, then recycle, zip or move it.",
        "services": {"disk": "Disk agent"},
    },
}


# The page posts to the API with fetch(); the cookie lets it send X-CSRFToken when a session (admin login) exists.
@method_decorator(ensure_csrf_cookie, name="dispatch")
class IndexView(TemplateView):
    template_name = "web/index.html"
    extra_context = {"modules": MODULES}
