import os
from pathlib import Path

import environ

BASE_DIR = Path(__file__).resolve().parent.parent

env = environ.Env()

ENV = os.getenv("ENV", "docker")

if os.path.exists(os.path.join(BASE_DIR, f".env.{ENV}")):
    environ.Env.read_env(os.path.join(BASE_DIR, f".env.{ENV}"))

# --------------------------------------------------------------------------
# Core
# --------------------------------------------------------------------------
SECRET_KEY = env("SECRET_KEY", default="django-insecure-dev-only-change-me")
DEBUG = env.bool("DEBUG", default=True)
ALLOWED_HOSTS = env.list("ALLOWED_HOSTS", default=["localhost", "127.0.0.1"])

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # third party
    "rest_framework",
    "corsheaders",
    # local
    "app",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "deploy.urls"

# Django's own templates (only needed for the admin site).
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

WSGI_APPLICATION = "deploy.wsgi.application"
ASGI_APPLICATION = "deploy.asgi.application"

# --------------------------------------------------------------------------
# Database (PostgreSQL)
# --------------------------------------------------------------------------
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": env("POSTGRES_DB", default="deploy"),
        "USER": env("POSTGRES_USER", default="postgres"),
        "PASSWORD": env("POSTGRES_PASSWORD", default="postgres"),
        "HOST": env("DB_HOST", default="localhost"),
        "PORT": env("DB_PORT", default="5432"),
    }
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

AUTH_PASSWORD_VALIDATORS = []

# --------------------------------------------------------------------------
# i18n / static
# --------------------------------------------------------------------------
LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

# --------------------------------------------------------------------------
# CORS
# --------------------------------------------------------------------------
CORS_ALLOWED_ORIGINS = env.list("CORS_ALLOWED_ORIGINS", default=[])
CORS_ALLOW_ALL_ORIGINS = DEBUG

# --------------------------------------------------------------------------
# Django REST Framework
# --------------------------------------------------------------------------
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "app.authentication.JWTAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    "DEFAULT_RENDERER_CLASSES": [
        "rest_framework.renderers.JSONRenderer",
    ],
}

# --------------------------------------------------------------------------
# JWT (verification only: public key, RS256)
# --------------------------------------------------------------------------
JWT_PUBLIC_KEY_PATH = env("JWT_PUBLIC_KEY_PATH", default="")
JWT_ALGORITHM = "RS256"
JWT_USER_ID_CLAIM = env("JWT_USER_ID_CLAIM", default="user_id")
JWT_ISSUER = env("JWT_ISSUER", default="auth-service")
JWT_AUDIENCE = env("JWT_AUDIENCE", default="infraops")

JWT_PUBLIC_KEY = ""
if JWT_PUBLIC_KEY_PATH:
    with open(JWT_PUBLIC_KEY_PATH, "r", encoding="utf-8") as key_file:
        JWT_PUBLIC_KEY = key_file.read()

# --------------------------------------------------------------------------
# GitOps / Gitea
# --------------------------------------------------------------------------
GITEA_URL = env("GITEA_URL", default="")
GITEA_TOKEN = env("GITEA_TOKEN", default="")
GITEA_OWNER = env("GITEA_OWNER", default="")
GITEA_REPOSITORY = env("GITEA_REPOSITORY", default="")
GITOPS_BRANCH = env("GITOPS_BRANCH", default="main")

GIT_AUTHOR_NAME = env("GIT_AUTHOR_NAME", default="Deployment Service")
GIT_AUTHOR_EMAIL = env("GIT_AUTHOR_EMAIL", default="deployment-service@devyopsy.local")
GIT_TIMEOUT_SECONDS = env.int("GIT_TIMEOUT_SECONDS", default=60)

# --------------------------------------------------------------------------
# Kubernetes manifest generation
# --------------------------------------------------------------------------
GITOPS_BASE_DOMAIN = env("GITOPS_BASE_DOMAIN", default="devyopsy.local")
GATEWAY_NAME = env("GATEWAY_NAME", default="traefik-gateway")
GATEWAY_NAMESPACE = env("GATEWAY_NAMESPACE", default="traefik")

MANIFEST_TEMPLATES_DIR = BASE_DIR / "templates" / "kubernetes"

# --------------------------------------------------------------------------
# Application Service (synchronous HTTP lookup of the user's env vars)
# --------------------------------------------------------------------------
APP_SERVICE_URL = env("APP_SERVICE_URL", default="")
APP_SERVICE_TOKEN = env("APP_SERVICE_TOKEN", default="")

# --------------------------------------------------------------------------
# Deployments created from Build Service messages
# --------------------------------------------------------------------------
DEFAULT_ENVIRONMENT = env("DEFAULT_ENVIRONMENT", default="dev")

# --------------------------------------------------------------------------
# Celery (consumer only; no result backend)
# --------------------------------------------------------------------------
CELERY_BROKER_URL = env("CELERY_BROKER_URL", default="redis://localhost:6379/0")
CELERY_TASK_DEFAULT_QUEUE = "deployment"
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"