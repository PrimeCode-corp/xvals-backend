"""
Django settings for core project.
"""

from pathlib import Path
from urllib.parse import unquote, urlparse
import os
from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

# Cargar variables de entorno desde .env
load_dotenv(BASE_DIR / '.env')

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = os.getenv('DEBUG', 'True').lower() in ('true', '1', 't')

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = os.getenv('SECRET_KEY', '')
if not SECRET_KEY:
    if not DEBUG:
        raise RuntimeError('Define SECRET_KEY en las variables de entorno (obligatoria con DEBUG=False).')
    SECRET_KEY = 'django-insecure-tf98p@o8%b!1v=btydf68-4^cd&d#2(w(96^7g!_i7bzr--vz%'

ALLOWED_HOSTS = [host.strip() for host in os.getenv('ALLOWED_HOSTS', 'localhost,127.0.0.1,*').split(',') if host.strip()]

# Railway: el dominio público del servicio se agrega solo
RAILWAY_PUBLIC_DOMAIN = os.getenv('RAILWAY_PUBLIC_DOMAIN', '')
if RAILWAY_PUBLIC_DOMAIN and RAILWAY_PUBLIC_DOMAIN not in ALLOWED_HOSTS:
    ALLOWED_HOSTS.append(RAILWAY_PUBLIC_DOMAIN)

# Orígenes de confianza para formularios con CSRF (admin de Django)
CSRF_TRUSTED_ORIGINS = [o.strip() for o in os.getenv('CSRF_TRUSTED_ORIGINS', '').split(',') if o.strip()]
if RAILWAY_PUBLIC_DOMAIN:
    CSRF_TRUSTED_ORIGINS.append(f'https://{RAILWAY_PUBLIC_DOMAIN}')

# Detrás del proxy HTTPS de Railway
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
if not DEBUG:
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True


# Application definition

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',

    # Third-party libraries
    'rest_framework',
    'corsheaders',

    # Local apps
    'api',
]

MIDDLEWARE = [
    'corsheaders.middleware.CorsMiddleware',  # Debe ir lo más arriba posible
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',  # Archivos estáticos (admin) en producción
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'core.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'core.wsgi.application'


# Database Configuration (PostgreSQL por defecto, con soporte para SQLite si se desea)
# https://docs.djangoproject.com/en/6.1/ref/settings/#databases

USE_SQLITE = os.getenv('USE_SQLITE', 'False').lower() in ('true', '1', 't')

if USE_SQLITE:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
        }
    }
elif os.getenv('DATABASE_URL'):
    # Railway inyecta DATABASE_URL (postgresql://usuario:clave@host:puerto/base)
    _db = urlparse(os.environ['DATABASE_URL'])
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': unquote(_db.path.lstrip('/')),
            'USER': unquote(_db.username or ''),
            'PASSWORD': unquote(_db.password or ''),
            'HOST': _db.hostname or '',
            'PORT': str(_db.port or 5432),
            'CONN_MAX_AGE': 60,
            'CONN_HEALTH_CHECKS': True,
        }
    }
else:
    # BD_ENTORNO=prod|qa|local elige el juego de variables <ENTORNO>_DB_* del .env
    # (p. ej. QA_DB_HOST). Sin BD_ENTORNO se usan DB_* tal cual.
    BD_ENTORNO = os.getenv('BD_ENTORNO', '').strip().lower()
    if BD_ENTORNO and BD_ENTORNO not in ('prod', 'qa', 'local'):
        raise ImproperlyConfigured(f"BD_ENTORNO='{BD_ENTORNO}' no válido: usa prod, qa o local.")
    _prefijo = f"{BD_ENTORNO.upper()}_" if BD_ENTORNO else ""

    def _var_db(nombre, defecto):
        return os.getenv(f"{_prefijo}DB_{nombre}", defecto)

    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': _var_db('NAME', 'xvals_db'),
            'USER': _var_db('USER', 'postgres'),
            'PASSWORD': _var_db('PASSWORD', 'postgres'),
            'HOST': _var_db('HOST', 'localhost'),
            'PORT': _var_db('PORT', '5432'),
        }
    }


# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]


# Internationalization
LANGUAGE_CODE = 'es-es'
TIME_ZONE = 'UTC'
USE_I18N = True
USE_TZ = True


# Static files (CSS, JavaScript, Images)
STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
STORAGES = {
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'whitenoise.storage.CompressedManifestStaticFilesStorage'},
}
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'


# CORS Configuration
CORS_ALLOW_ALL_ORIGINS = os.getenv('CORS_ALLOW_ALL_ORIGINS', 'True').lower() in ('true', '1', 't')
CORS_ALLOWED_ORIGINS = [
    origin.strip() for origin in os.getenv(
        'CORS_ALLOWED_ORIGINS',
        'http://localhost:5173,http://127.0.0.1:5173,http://localhost:3000,http://127.0.0.1:3000'
    ).split(',') if origin.strip()
]
CORS_ALLOW_CREDENTIALS = True


# Toda la API exige `Authorization: Bearer <token>`:
# - panel: login de usuario (`POST /api/auth/login`);
# - invitación pública y otros sistemas: AUTH TOKEN + SECRET TOKEN (`POST /api/auth/token`).
# Sin Bearer solo responden: auth/login, auth/token, auth/refresh, salud/ y webhook/whatsapp/.
# API_REQUIERE_TOKEN=False abre todo (solo para desarrollo). Acepta el nombre viejo PANEL_REQUIERE_AUTH.
API_REQUIERE_TOKEN = os.getenv('API_REQUIERE_TOKEN', os.getenv('PANEL_REQUIERE_AUTH', 'True')).lower() in ('true', '1', 't')

# Tokens del panel: access token JWT (HS256) firmado con JWT_SECRET + refresh token guardado como HMAC.
# JWT_SECRET es distinto de SECRET_KEY: cambiarlo cierra todas las sesiones del panel.
JWT_SECRET = os.getenv('JWT_SECRET', '')
if not JWT_SECRET:
    if not DEBUG:
        raise RuntimeError('Define JWT_SECRET en el .env (python -c "import secrets; print(secrets.token_urlsafe(64))").')
    JWT_SECRET = 'dev-solo-local-' + SECRET_KEY
JWT_ACCESS_MINUTOS = int(os.getenv('JWT_ACCESS_MINUTOS', '60'))
JWT_REFRESH_DIAS = int(os.getenv('JWT_REFRESH_DIAS', '7'))
JWT_CLIENTE_MINUTOS = int(os.getenv('JWT_CLIENTE_MINUTOS', '60'))

# Django REST Framework Configuration
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'api.authentication.BearerTokenAuthentication',
    ],
    'DEFAULT_PERMISSION_CLASSES': [
        'api.permissions.PermisoPanel',
    ],
    'DEFAULT_RENDERER_CLASSES': [
        'rest_framework.renderers.JSONRenderer',
        'rest_framework.renderers.BrowsableAPIRenderer',
    ],
    # Límites por IP: invitación pública (evita probar tokens al azar) y login del panel
    'DEFAULT_THROTTLE_RATES': {
        'invitacion': os.getenv('THROTTLE_INVITACION', '30/min'),
        'login': os.getenv('THROTTLE_LOGIN', '10/min'),
    },
}


# Invitación pública: OTP y permiso firmado
OTP_VALIDEZ_SEGUNDOS = 5 * 60         # sin usar, el código vence a los 5 min (usado, vence al instante)
OTP_REENVIO_SEGUNDOS = 30             # espera mínima entre envíos
OTP_MAX_ENVIOS_HORA = 5               # envíos por invitado por hora
OTP_MAX_INTENTOS = 5                  # intentos fallidos antes de bloquear el código
# Cuánto tiempo, después de verificar el OTP, puede enviar su respuesta (asistiré / no asistiré).
# Pasado ese tiempo, /api/respuestas/ responde 401 "Tu código OTP ya venció" y hay que pedir otro.
PERMISO_INVITACION_SEGUNDOS = int(os.getenv('PERMISO_INVITACION_MINUTOS', '30')) * 60

# WhatsApp (API de Prime Code) para el envío del código OTP. Ver WHATSAPP-OTP.md
WHATSAPP_API_URL = os.getenv('WHATSAPP_API_URL', 'https://api-whatsapp.prime-code.net')
WHATSAPP_API_KEY = os.getenv('WHATSAPP_API_KEY', '')
WHATSAPP_INSTANCE = os.getenv('WHATSAPP_INSTANCE', '')
WHATSAPP_OTP_APP = os.getenv('WHATSAPP_OTP_APP', 'XVals')  # "tu código para ingresar a *XVals*"

# Dominio público de la invitación: todos los enlaces son {INVITACION_BASE_URL}/i/<token>, siempre https.
# Debe coincidir con la URL fija del botón de la plantilla de WhatsApp (https://www.xvals.net/i/{{1}}).
INVITACION_BASE_URL = os.getenv('INVITACION_BASE_URL') or 'https://www.xvals.net'

# Imagen de cabecera de la plantilla de WhatsApp (wsp-cabecera.jpg, 1200×628). Vacía = la sirve el backend
# en https://<RAILWAY_PUBLIC_DOMAIN>/static/wsp/wsp-cabecera.jpg
WABA_IMAGEN_CABECERA_URL = os.getenv('WABA_IMAGEN_CABECERA_URL', '')

# Imagen de cabecera del correo de invitación (correo-cabecera.jpg, 1120×640, en un hosting público)
CORREO_IMAGEN_CABECERA_URL = (
    os.getenv('CORREO_IMAGEN_CABECERA_URL')
    # Cabecera "Érase una vez…" (1120×640). f_jpg: Cloudinary la entrega en JPG, que Outlook sí muestra (WebP no)
    or 'https://res.cloudinary.com/dtg0w0v8v/image/upload/f_jpg/v1795845259/unnamed_v82g6v.webp'
)

# Correo del catering: recibe solo nombre + alergias cuando un invitado las indica (vacío = no se avisa)
CATERING_CORREO = os.getenv('CATERING_CORREO', '')


# Mailtrap (envío de invitaciones por correo)
# - Sandbox (pruebas): MAILTRAP_USE_SANDBOX=True + MAILTRAP_INBOX_ID → los correos llegan al inbox de Mailtrap.
# - Producción: MAILTRAP_USE_SANDBOX=False → Email Sending API (remitente de un dominio verificado).
MAILTRAP_API_TOKEN = os.getenv('MAILTRAP_API_TOKEN', '')
MAILTRAP_SENDER_EMAIL = os.getenv('MAILTRAP_SENDER_EMAIL', '')
MAILTRAP_SENDER_NAME = os.getenv('MAILTRAP_SENDER_NAME', 'XVals Invitaciones')
MAILTRAP_USE_SANDBOX = os.getenv('MAILTRAP_USE_SANDBOX', 'True').lower() in ('true', '1', 't')
MAILTRAP_INBOX_ID = os.getenv('MAILTRAP_INBOX_ID', '')
# Dirección de respuesta (Reply-To) de todos los correos. Vacía = el mismo remitente
MAILTRAP_REPLY_TO = os.getenv('MAILTRAP_REPLY_TO', '')
