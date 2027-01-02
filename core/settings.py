"""
Django settings for core project.
"""

from pathlib import Path
from urllib.parse import unquote, urlparse
import os
import tempfile
import warnings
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

# Sin variable: '*' solo en desarrollo. Un valor explícito (incluso '*') se respeta tal cual.
_HOSTS_POR_DEFECTO = 'localhost,127.0.0.1,*' if DEBUG else 'localhost,127.0.0.1'
ALLOWED_HOSTS = [host.strip() for host in os.getenv('ALLOWED_HOSTS', _HOSTS_POR_DEFECTO).split(',') if host.strip()]

# Railway: el dominio público del servicio y el host del healthcheck se agregan solos
# (el healthcheck llega con Host: healthcheck.railway.app; sin él Django responde 400 y el deploy falla)
RAILWAY_PUBLIC_DOMAIN = os.getenv('RAILWAY_PUBLIC_DOMAIN', '')
EN_RAILWAY = bool(RAILWAY_PUBLIC_DOMAIN or os.getenv('RAILWAY_ENVIRONMENT', ''))
for _host in ([RAILWAY_PUBLIC_DOMAIN] if RAILWAY_PUBLIC_DOMAIN else []) + (['healthcheck.railway.app'] if EN_RAILWAY else []):
    if _host not in ALLOWED_HOSTS:
        ALLOWED_HOSTS.append(_host)

# Orígenes de confianza para formularios con CSRF (admin de Django)
CSRF_TRUSTED_ORIGINS = [o.strip() for o in os.getenv('CSRF_TRUSTED_ORIGINS', '').split(',') if o.strip()]
if RAILWAY_PUBLIC_DOMAIN:
    CSRF_TRUSTED_ORIGINS.append(f'https://{RAILWAY_PUBLIC_DOMAIN}')

# Detrás del proxy HTTPS de Railway
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
if not DEBUG:
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    # HSTS solo para este host (sin subdominios ni preload)
    SECURE_HSTS_SECONDS = int(os.getenv('SECURE_HSTS_SECONDS', '31536000'))
    # Sin SECURE_SSL_REDIRECT: el healthcheck interno de Railway entra por HTTP sin X-Forwarded-Proto y recibiría 301.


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

    # Apps del proyecto, en orden de dependencia (cada una solo importa de las anteriores)
    'common',        # transversal: IP real, throttle, utilidades, salud y diagnóstico
    'messaging',     # proveedores: Mailtrap, Meta, Prime Code
    'security',      # usuarios del panel, clientes de la API, autenticación y permisos
    'invitations',   # evento, invitados, invitación pública, respuestas, envíos
    'api',           # historial de migraciones 0001–0029, raíz de URLs y tests de integración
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
elif os.getenv('BD_ENTORNO', '').strip():
    # Ya no existe: un BD_ENTORNO olvidado haría creer que se apunta a QA/local cuando manda DATABASE_URL
    raise ImproperlyConfigured("BD_ENTORNO ya no se usa: la base se elige solo con DATABASE_URL (o DB_* si está vacía).")
elif os.getenv('DATABASE_URL', '').strip():
    # Conexión principal (Railway inyecta DATABASE_URL: postgresql://usuario:clave@host:puerto/base)
    _db = urlparse(os.environ['DATABASE_URL'].strip())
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
    # Solo si DATABASE_URL está vacía: Postgres por campos sueltos (normalmente la base local xvals_db)
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': os.getenv('DB_NAME', 'xvals_db'),
            'USER': os.getenv('DB_USER', 'postgres'),
            'PASSWORD': os.getenv('DB_PASSWORD', 'postgres'),
            'HOST': os.getenv('DB_HOST', 'localhost'),
            'PORT': os.getenv('DB_PORT', '5432'),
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
# Textos por defecto de Django y DRF en tuteo; gana a los catálogos de los dos
LOCALE_PATHS = [BASE_DIR / 'core' / 'locale']
USE_TZ = True


# Static files (CSS, JavaScript, Images)
STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
STORAGES = {
    'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
    'staticfiles': {'BACKEND': 'whitenoise.storage.CompressedManifestStaticFilesStorage'},
}
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Tests sin red y con el entorno fijo: cualquier llamada HTTP real sin `patch` falla en vez de salir, y los
# ajustes de los que dependen los tests no cambian con el `.env` de cada máquina (core/pruebas.py)
TEST_RUNNER = 'core.pruebas.RunnerSinRed'


# Registro a consola (stderr), que es lo que recoge Railway. Sin esto, con DEBUG=False un error 500 no dejaba
# traza en ningún sitio y los avisos del proyecto por debajo de WARNING se perdían.
# - `django.request` escribe cada 5xx con su traza (ERROR) y cada 4xx en una línea (WARNING). Sin `mail_admins`.
# - Los `logger` del proyecto (eventos de seguridad, inscripción manual, avisos) salen desde LOG_LEVEL (INFO).
# - `core.registro.FormatoConsola` recorta de cada línea el token del invitado que va en la ruta, los valores
#   que cita PostgreSQL en sus errores y los correos electrónicos.
# - LOG_LEVEL=DEBUG solo abre el DEBUG del proyecto: Django y urllib3 se quedan en INFO / WARNING (su DEBUG
#   escribe consultas SQL con sus valores y URL completas de los proveedores).
_NIVELES_LOG = ('DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL')
LOG_LEVEL = os.getenv('LOG_LEVEL', 'INFO').strip().upper() or 'INFO'
if LOG_LEVEL not in _NIVELES_LOG:
    warnings.warn(f'LOG_LEVEL={LOG_LEVEL!r} no es un nivel válido ({", ".join(_NIVELES_LOG)}): se usa INFO.')
    LOG_LEVEL = 'INFO'
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'consola': {
            'class': 'core.registro.FormatoConsola',
            'format': '{asctime} {levelname} {name}: {message}',
            'style': '{',
        },
    },
    'handlers': {
        'consola': {'class': 'logging.StreamHandler', 'formatter': 'consola'},
    },
    'root': {'handlers': ['consola'], 'level': LOG_LEVEL},
    'loggers': {
        # Sustituye los handlers por defecto de Django (consola solo con DEBUG=True y correo a los ADMINS)
        'django': {
            'handlers': ['consola'],
            'level': 'INFO' if LOG_LEVEL == 'DEBUG' else LOG_LEVEL,
            'propagate': False,
        },
        'urllib3': {'level': 'WARNING' if LOG_LEVEL in ('DEBUG', 'INFO') else LOG_LEVEL},
    },
}


# Caché (hoy solo la usan los límites por IP de DRF).
# Producción: FileBasedCache, compartida entre los workers de gunicorn del mismo contenedor (LocMemCache es por
# proceso: con 2 workers cada límite se duplicaba). Se vacía en cada despliegue; con más de una réplica en Railway
# dejaría de ser compartida (ahí tocaría Redis o base de datos). Desarrollo y tests (DEBUG=True): LocMemCache.
# Si la carpeta no se puede crear o escribir se vuelve a LocMemCache: un throttle sin caché daría 500 en el login.
def _cache_en_disco():
    carpeta = os.getenv('CACHE_DIR', '').strip() or os.path.join(tempfile.gettempdir(), 'xvals-cache')
    try:
        os.makedirs(carpeta, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=carpeta, prefix='.prueba-escritura-'):
            pass
    except OSError as error:
        warnings.warn(f'CACHE_DIR {carpeta!r} no se puede escribir ({error}); se usa LocMemCache por proceso.')
        return None
    return {
        'BACKEND': 'django.core.cache.backends.filebased.FileBasedCache',
        'LOCATION': carpeta,
        'OPTIONS': {'MAX_ENTRIES': 5000},  # el valor por defecto (300) descarta contadores demasiado pronto
    }


CACHES = {
    'default': (None if DEBUG else _cache_en_disco())
    or {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'},
}


# CORS Configuration
# Sin variable: abierto solo en desarrollo (DEBUG=True). Un valor explícito se respeta.
CORS_ALLOW_ALL_ORIGINS = os.getenv('CORS_ALLOW_ALL_ORIGINS', str(DEBUG)).lower() in ('true', '1', 't')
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

# Quinceaños que puede tener un planner, activos o finalizados (`eventos_service`)
EVENTOS_POR_PLANNER = int(os.getenv('EVENTOS_POR_PLANNER', '5'))

# Login del panel: bloqueo por cuenta (username normalizado, exista o no), 2FA por correo y recuperación.
AUTH_BLOQUEO_INTENTOS = int(os.getenv('AUTH_BLOQUEO_INTENTOS', '5'))   # fallos seguidos antes de bloquear
AUTH_BLOQUEO_MINUTOS = int(os.getenv('AUTH_BLOQUEO_MINUTOS', '15'))    # duración del bloqueo
# Apagado por defecto: encenderlo solo tras comprobar que el correo sale en ese entorno
AUTH_2FA_ACTIVO = os.getenv('AUTH_2FA_ACTIVO', 'False').lower() in ('true', '1', 't')
AUTH_2FA_VALIDEZ_SEGUNDOS = 5 * 60    # vida del código (reenviar la renueva)
AUTH_2FA_REENVIO_SEGUNDOS = 30        # espera mínima entre envíos
AUTH_2FA_MAX_ENVIOS = 5               # envíos por desafío (el primero incluido)
AUTH_2FA_MAX_INTENTOS = 5             # códigos incorrectos por desafío
AUTH_RECUPERACION_MINUTOS = int(os.getenv('AUTH_RECUPERACION_MINUTOS', '30'))
AUTH_RECUPERACION_ESPERA_SEGUNDOS = 60  # un enlace nuevo por usuario como máximo cada minuto
# Invitación a un usuario nuevo del panel: el mismo enlace /restablecer/<token>, con más validez
AUTH_INVITACION_HORAS = int(os.getenv('AUTH_INVITACION_HORAS', '72'))
# Panel de administración: el correo de recuperación enlaza a {PANEL_BASE_URL}/restablecer/<token>
PANEL_BASE_URL = (os.getenv('PANEL_BASE_URL') or 'http://localhost:5173').rstrip('/')

# IP real del visitante: CF-Connecting-IP solo se acepta si quien se conectó a Railway está en los rangos de
# Cloudflare (constante en common/services/ip_cliente.py). PROXIES_CONFIABLES (CIDR separados por coma, opcional)
# agrega rangos, p. ej. si Cloudflare publica nuevos antes de actualizar el código.
PROXIES_CONFIABLES = tuple(c.strip() for c in os.getenv('PROXIES_CONFIABLES', '').split(',') if c.strip())

# Django REST Framework Configuration
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'security.authentication.BearerTokenAuthentication',
    ],
    'DEFAULT_PERMISSION_CLASSES': [
        'security.permissions.PermisoPanel',
    ],
    # API navegable solo en desarrollo; en producción solo JSON
    'DEFAULT_RENDERER_CLASSES': [
        'rest_framework.renderers.JSONRenderer',
    ] + (['rest_framework.renderers.BrowsableAPIRenderer'] if DEBUG else []),
    # Límites por IP: invitación pública (evita probar tokens al azar) y login del panel
    'DEFAULT_THROTTLE_RATES': {
        'invitacion': os.getenv('THROTTLE_INVITACION', '30/min'),
        'login': os.getenv('THROTTLE_LOGIN', '10/min'),
        # Canjear una credencial (`/api/auth/token`): lo hace cada visita a una tarjeta, así que sin variable vale lo
        # mismo que la invitación y nunca corta antes que ella
        'credencial': os.getenv('THROTTLE_CREDENCIAL') or os.getenv('THROTTLE_INVITACION', '30/min'),
        # Recuperación de contraseña (olvidé / validar / restablecer)
        'recuperacion': os.getenv('THROTTLE_RECUPERACION', '10/min'),
        # Búsqueda de soporte por referencia, por usuario: por hora, para que no se puedan recorrer todas
        'soporte': os.getenv('THROTTLE_SOPORTE', '60/hour'),
    },
}


# Invitación pública: OTP y permiso firmado
OTP_VALIDEZ_SEGUNDOS = 5 * 60         # sin usar, el código vence a los 5 min (usado, vence al instante)
OTP_REENVIO_SEGUNDOS = 30             # espera mínima entre envíos
OTP_MAX_ENVIOS_HORA = 5               # envíos por invitado por hora
# De esos, por WhatsApp (cada uno cuesta) a quien tiene correo: para él es solo el respaldo
OTP_MAX_WHATSAPP_HORA = int(os.getenv('OTP_MAX_WHATSAPP_HORA', '2'))
OTP_MAX_INTENTOS = 5                  # intentos fallidos antes de bloquear el código
# Cuánto tiempo, después de verificar el OTP, puede enviar su respuesta (asistiré / no asistiré).
# Pasado ese tiempo, /api/respuestas/ responde 401 "Tu código OTP ya venció" y hay que pedir otro.
PERMISO_INVITACION_SEGUNDOS = int(os.getenv('PERMISO_INVITACION_MINUTOS', '30')) * 60

# Idioma con el que se aprobó en Meta la plantilla de autenticación del OTP (`ConfiguracionWABA.plantilla_otp`,
# `codigo_verificacion`). No es el `language_code` de la invitación; si no coincide, Meta responde 132001.
WABA_OTP_IDIOMA = os.getenv('WABA_OTP_IDIOMA', 'es_PE')

# WhatsApp (API de Prime Code): mensaje de texto libre. Sin uso desde que el OTP va por la plantilla de Meta.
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

# Webhook de WhatsApp de Meta (/api/webhook/whatsapp/). Sin valores por defecto:
# - META_WEBHOOK_VERIFY_TOKEN vacío = la verificación de suscripción (GET) siempre responde 403.
# - META_APP_SECRET (App Secret de la app de Meta) firma cada POST (X-Hub-Signature-256). Vacío: con DEBUG=True
#   se acepta sin firma; con DEBUG=False se rechaza todo (403).
META_WEBHOOK_VERIFY_TOKEN = os.getenv('META_WEBHOOK_VERIFY_TOKEN', '')
META_APP_SECRET = os.getenv('META_APP_SECRET', '')
# Interruptor del webhook: apagado por defecto (GET y POST → 404, no guarda ni valida nada). Encender solo cuando
# el webhook esté registrado en Meta y META_APP_SECRET + META_WEBHOOK_VERIFY_TOKEN estén definidos.
META_WEBHOOK_ACTIVO = os.getenv('META_WEBHOOK_ACTIVO', 'False').lower() in ('true', '1', 't')

# Chat por WhatsApp del panel: apagado por pedido del dueño. Sus rutas responden 409 `chat_desactivado`; el historial se
# conserva. No afecta al webhook
CHAT_ACTIVO = os.getenv('CHAT_ACTIVO', 'False').lower() in ('true', '1', 't')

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
