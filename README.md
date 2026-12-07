# XVals · Backend

API de **XVals** (Prime Code S.A.C.): invitaciones a los XV años de Amanda Claribel. El anfitrión registra a los
invitados en el panel y les envía la invitación por WhatsApp (Meta Cloud API) o por correo (Mailtrap). Cada
invitado abre su enlace personal `https://www.xvals.net/i/<token>`, verifica un código de un solo uso (OTP) y
confirma si asistirá.

Django 6.1 + Django REST Framework, PostgreSQL en Railway. La guía funcional completa (endpoints, reglas,
contratos) está en [`docs/BACKEND.md`](docs/BACKEND.md).

## Estructura

```text
xvals-backend/
├── core/          # settings.py, urls.py, protección de la BD de producción, runner de tests sin red
├── api/           # modelos y migraciones, rutas de /api/
├── security/      # login, dos pasos, recuperación de contraseña, Mi cuenta, usuarios, clientes de la API
├── invitations/   # invitación pública (OTP, respuestas), panel de invitados, envíos, importar/exportar
├── messaging/     # transporte de correo y WhatsApp, webhook de Meta
├── common/        # IP del visitante (Cloudflare + Railway), throttling, diagnóstico de red
├── docs/          # documentación del backend
├── railway.json   # build, migrate previo y arranque en Railway
└── requirements.txt
```

Reglas de cada capa: las vistas solo coordinan HTTP; la lógica de negocio, las transacciones y las llamadas
externas viven en `*/services/`.

## Puesta en marcha (Windows, PowerShell)

No hay `python` global: usa el del entorno virtual.

```powershell
python -m venv venv                 # solo la primera vez
.\venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env              # y completa los valores
python manage.py runserver          # salud: http://127.0.0.1:8000/api/salud/
```

### Base de datos

- Orden: `USE_SQLITE=True` usa `db.sqlite3` (gana sobre todo lo demás); si no, **`DATABASE_URL`**; y solo si esa
  está vacía, `DB_NAME/USER/PASSWORD/HOST/PORT` (PostgreSQL local `xvals_db`).
- El `.env` local apunta a la base de **QA** en Railway: `migrate`, `shell` y los comandos de gestión actúan sobre QA.
  Para otra base en un solo comando: `$env:DATABASE_URL='postgresql://…'; python manage.py …`.
- **Protección de producción:** fuera de Railway, cualquier comando que pueda escribir contra un host de
  `BD_HOSTS_PRODUCCION` pide escribir `si` (o `--prod` sin terminal).
- Si `runserver` falla con `failed to resolve host '…rlwy.net'`, la máquina no tiene red o DNS: revisa la conexión
  o trabaja con `USE_SQLITE=True`.

### Migraciones

```powershell
python manage.py makemigrations api -n <nombre>
python manage.py sqlmigrate api <número>     # revisar el SQL antes de aplicarla
python manage.py migrate
```

Nunca edites una migración ya aplicada en QA o producción: crea una nueva. Railway corre `migrate` antes de
levantar el contenedor nuevo, así que cada migración debe funcionar con la versión anterior del código.

## Tests

Corren sobre SQLite y bloquean la red (todo envío a Meta, Mailtrap o Prime Code debe ir parcheado con
`return_value`). Por memoria, corre una clase a la vez:

```powershell
$env:USE_SQLITE='True'; python manage.py test invitations.tests.test_publica.InvitacionPublicaTests
$env:USE_SQLITE='True'; python manage.py test api common messaging security invitations   # suite completa
```

## Comandos de gestión

```powershell
python manage.py cliente_api crear <nombre> [--acceso invitacion|panel]   # muestra AUTH_TOKEN y SECRET_TOKEN una vez
python manage.py cliente_api listar | rotar <nombre> | revocar <nombre>
python manage.py cliente_api bearer --auth xva_… --secret xvs_… --dias 365
python manage.py plantilla_waba crear --waba-id <ID> [--nombre X] [--formato completa|breve]
python manage.py plantilla_waba estado | activar [--nombre X] [--formato …]
```

## Autenticación

Todo endpoint pide `Authorization: Bearer <JWT>` salvo login, dos pasos, recuperación de contraseña, `auth/token`,
`auth/refresh`, `auth/logout`, `salud/` y el webhook de WhatsApp. Hay dos tipos de Bearer: el de un usuario del
panel (roles `superadmin`, `administrador`, `cliente`) y el de un cliente de la API (`acceso` `invitacion` o `panel`).
El frontend público de la invitación solo debe llevar un token de acceso `invitacion`.

## Despliegue (Railway)

`railway.json`: build con `collectstatic`, `migrate` previo al despliegue, arranque con
`gunicorn core.wsgi:application` y healthcheck en `/api/salud/`. Con `DEBUG=False` son obligatorias `SECRET_KEY` y
`JWT_SECRET`, y hay que definir `CORS_ALLOWED_ORIGINS` (y `ALLOWED_HOSTS` para dominios propios). Tras cambiar
`core/settings.py`, corre `python manage.py check --deploy`. Las variables están documentadas en `.env.example`.
