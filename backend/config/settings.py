import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.environ["DJANGO_SECRET_KEY"]
DEBUG = os.environ.get("DJANGO_DEBUG", "0") == "1"
ALLOWED_HOSTS = os.environ.get("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "api",
    "web",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ.get("POSTGRES_DB", "toolbox"),
        "USER": os.environ.get("POSTGRES_USER", "toolbox"),
        "PASSWORD": os.environ.get("POSTGRES_PASSWORD", "toolbox"),
        "HOST": os.environ.get("POSTGRES_HOST", "localhost"),
        "PORT": os.environ.get("POSTGRES_PORT", "5432"),
    }
}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "Europe/Berlin"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"
DATA_UPLOAD_MAX_MEMORY_SIZE = 50 * 1024 * 1024
FILE_UPLOAD_MAX_MEMORY_SIZE = 50 * 1024 * 1024

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

REST_FRAMEWORK = {
    "DEFAULT_PARSER_CLASSES": [
        "rest_framework.parsers.MultiPartParser",
        "rest_framework.parsers.FormParser",
        "rest_framework.parsers.JSONParser",
    ],
}

# Internal model services (docker compose service names).
STT_URL = os.environ.get("STT_URL", "http://stt:8000")
VISION_URL = os.environ.get("VISION_URL", "http://vision:8000")
VAULT_URL = os.environ.get("VAULT_URL", "http://vault:8000")
STEMS_URL = os.environ.get("STEMS_URL", "http://stems:8000")
VOICE_URL = os.environ.get("VOICE_URL", "http://voice:8000")
SERVICE_URLS = {"stt": STT_URL, "vision": VISION_URL, "stems": STEMS_URL, "voice": VOICE_URL}
SERVICE_TIMEOUT = int(os.environ.get("SERVICE_TIMEOUT", 600))
# stt / vision / stems / voice are started on demand through this Docker API (a socket proxy). Empty: manage them yourself.
DOCKER_URL = os.environ.get("DOCKER_URL", "")
# Audio studio "load from URL" (yt-dlp): longer or bigger media is refused before downloading.
AUDIO_FETCH_MAX_DURATION = int(os.environ.get("AUDIO_FETCH_MAX_DURATION", 1800))
AUDIO_FETCH_MAX_MB = int(os.environ.get("AUDIO_FETCH_MAX_MB", 300))
# How long a request waits for a stopped service to boot (vision loads several GB of weights).
SERVICE_START_TIMEOUT = int(os.environ.get("SERVICE_START_TIMEOUT", 300))

# Disk cleanup: the agent runs natively on Windows. Cleanup actions are only accepted on a second gunicorn
# port (DISK_LOCAL_INTERNAL_PORT in the container), which compose publishes on 127.0.0.1 only (DISK_LOCAL_PORT).
DISK_AGENT_URL = os.environ.get("DISK_AGENT_URL", "http://host.docker.internal:8765")
DISK_AGENT_TOKEN = os.environ.get("DISK_AGENT_TOKEN", "")
DISK_LOCAL_PORT = int(os.environ.get("DISK_LOCAL_PORT", 8001))
DISK_LOCAL_INTERNAL_PORT = 8001
