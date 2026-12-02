# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

Backend of **XVals** (Prime Code S.A.C.): invitations to a quinceañera (Amanda Claribel, `Evento.nombre_quinceanera`). Hosts register guests, send invitations by WhatsApp (Meta Cloud API) and email (Mailtrap), and guests confirm at `https://www.xvals.net/i/<token>` after verifying a one-time code (OTP). Django 6 + DRF, PostgreSQL on Railway. Remote: `PrimeCode-corp/xvals-backend`.

Code, models, fields and messages are in **Spanish** (`Invitado`, `pases_asignados`, `EstadoEnvio.FALLIDO`…); keep it that way. `RF-0xx` / `RNF-0xx` in docstrings refer to the requirements PDF in the parent workspace (`../Requerimientos/`). Frontend contracts written for other teams live in `../.agents/skills/cambios-backend/` (`RESPUESTA-BACKEND.md` = public invitation API, `CAMBIOS-IMPLEMENTADOS.md` = auth and API clients, `WHATSAPP-OTP.md` = Prime Code WhatsApp API).

## Commands

PowerShell, from this folder. There is no global `python` (Windows Store alias): activate the venv or call `.\venv\Scripts\python.exe`.

```powershell
.\venv\Scripts\Activate.ps1
python manage.py runserver                     # health: /api/salud/ (public); /api/status/ needs a Bearer
python manage.py makemigrations api -n <nombre>; python manage.py migrate
$env:USE_SQLITE='True'; python manage.py test api                                   # full suite on SQLite
$env:USE_SQLITE='True'; python manage.py test api.tests.InvitacionPublicaTests.test_otp_vencido_410
```

Tests mock every external HTTP call (Meta, Mailtrap, Prime Code). Without `USE_SQLITE=True` they create a test DB on the server in `.env`.

**The DB connection is `DATABASE_URL` only**; `DB_NAME/USER/PASSWORD/HOST/PORT` (local `xvals_db`) apply only when it is empty. The local `.env` holds the **QA** Railway PostgreSQL URL (`roundhouse.proxy.rlwy.net:16940`; production is `viaduct.proxy.rlwy.net:19968`), so `migrate`, `manage.py shell` and management commands act on QA; for another DB in one command use `$env:DATABASE_URL='postgresql://…'` (shell env wins over `.env`). `BD_ENTORNO` was removed: if set, settings raise `ImproperlyConfigured`. **Production guard** (`core/proteccion_bd.py`, called from `manage.py`): outside Railway, any command that can write (`migrate`, `shell`, `runserver`, custom commands…; not `showmigrations`/`check`/`makemigrations`/`sqlmigrate`) against a host in `BD_HOSTS_PRODUCCION` (default `viaduct.proxy.rlwy.net:19968`) asks to type `si`, or needs `--prod` when there is no terminal (Claude's shell: it cancels with exit 1). Never add `--prod` without the user's explicit OK. `.env.production` (git-ignored, contains secrets) is the variable set pasted into Railway; its `JWT_SECRET` differs from the local one.

Management commands (`api/management/commands/`):

```powershell
python manage.py cliente_api crear <nombre> [--acceso invitacion|panel]   # prints AUTH_TOKEN + SECRET_TOKEN once
python manage.py cliente_api rotar|revocar <nombre>                       # rotar also invalidates every Bearer issued before
python manage.py cliente_api listar
python manage.py cliente_api bearer --auth xva_… --secret xvs_… --dias 365   # long-lived Bearer; run with $env:JWT_SECRET = production value
python manage.py plantilla_waba crear --waba-id <ID> [--nombre X] [--formato completa|breve] [--categoria MARKETING|UTILITY]
python manage.py plantilla_waba estado|activar [--nombre X] [--formato …]  # activar sets template_name (or plantilla_confirmacion with --formato confirmacion)
```

**Deploy (Railway, `railway.json`)**: build `collectstatic`, pre-deploy `migrate`, start `gunicorn core.wsgi:application`, healthcheck `/api/salud/`. With `DEBUG=False`, `SECRET_KEY` and `JWT_SECRET` are required at startup; `RAILWAY_PUBLIC_DOMAIN` is added to `ALLOWED_HOSTS`/`CSRF_TRUSTED_ORIGINS` automatically. Static files via whitenoise.

**Machine quirks:** drive C: is often full, which breaks Bash heredocs and pip temp files. Use PowerShell; for multi-line Python against the DB write a temp script here and run `python manage.py shell -c "exec(open('x.py', encoding='utf-8').read())"` (the interactive console breaks on multi-line blocks and on a UTF-8 BOM); set `TMP`/`TEMP` to a folder on D: for pip.

## Architecture

Single app `api`, mounted at `/api/` (`core/urls.py`). Every route in `api/urls.py` is a class-based `APIView` (no ViewSets/routers).

**Layering:** serializers validate and shape output; views only coordinate HTTP; business rules, `transaction.atomic` work and external calls live in `api/services/`, which never receive `request` (views pass `ip`, `user_agent`, etc.). Services raise domain errors (e.g. `InvitacionError(status, data)`) that the view's `handle_exception` turns into responses. Some legacy logic (rule-based `ChatAssistantView`, mass-send loops) still lives in `views.py`.

| Service | Responsibility |
|---|---|
| `auth_service.py` | Panel sessions (JWT + refresh) and API clients (`ClienteApi`) |
| `invitacion_service.py` | Public invitation: masked data, OTP, single-use permission, guest response |
| `waba_service.py` | Meta WhatsApp sends (invitation template, chat) + Prime Code OTP send |
| `mailtrap_service.py` | Email (invitation, OTP, confirmations) |
| `enlaces.py` | Every public URL: `{INVITACION_BASE_URL}/i/<token>`, https forced (except localhost) |
| `exportacion_service.py` | Participants Excel (`GET /api/invitados/exportar/[?search=]`, openpyxl): DNI, NOMBRE, APELLIDO PATERNO, APELLIDO MATERNO, CORREO, TELEFONO |
| `importacion_service.py` | Participants import (`POST /api/invitados/importar/`): multipart `archivo` (.xlsx, same columns as the export; APELLIDO MATERNO optional) or JSON `{filas}` to retry rows fixed in the panel. Valid rows are created right away (`origen=importacion`) with `InvitadoSerializer` rules; returns `{total, importados, omitidos (DNI already registered, never overwritten), errores [{fila, datos, errores{campo}}]}` |
| `confirmacion_service.py` | Panel-side RSVP (`/api/invitados/token/<token>/`), syncs all passes |

### Authentication: every endpoint needs `Authorization: Bearer`

`BearerTokenAuthentication` (`api/authentication.py`) accepts two HS256 JWTs signed with `settings.JWT_SECRET` (not `SECRET_KEY`):

- **User** (`type: access`): `POST /api/auth/login` returns `access_token` (60 min) + `refresh_token` (7 days, stored only as HMAC in `SesionPanel`, rotated by `POST /api/auth/refresh`); `POST /api/auth/logout` revokes the session.
- **API client** (`type: cliente`): `ClienteApi` = AUTH TOKEN `xva_…` (public) + SECRET TOKEN `xvs_…` (stored as plain SHA-256 so it works across environments). `POST /api/auth/token` exchanges them for a Bearer. The client row is re-read on every request (`activo`, `acceso`, `tokens_validos_desde`), so revoking/rotating/downgrading takes effect immediately even for long-lived Bearers.

`api/permissions.py`: `PermisoPanel` (DRF default) = user Bearer, or client with `acceso=panel`; views with `solo_usuarios = True` (WABA and Mailtrap credential endpoints, which return secrets) accept users only. `PermisoCliente` (public invitation views) = any client or user Bearer. Open without Bearer: `auth/login`, `auth/token`, `auth/refresh`, `salud/`, `webhook/whatsapp/`. `API_REQUIERE_TOKEN=False` disables all of this (dev only; then invalid tokens are ignored instead of 401).

A token baked into a browser build is public. The guest invitation frontend must only carry an `invitacion`-access token; a `panel` one exposes every guest's DNI, email and phone.

### Public invitation flow (`invitacion_service.py`)

1. `GET /api/invitacion/<token>/` → names + masked contacts (`*** *** 321`, `ma***@correo.com`), current answer, `datos_registrados` (a past "si" with form data exists) and `canal_preferido` (`canal_preferido_publico`: preferred channel, else the last response's `verificado_por`; `null` before any response; never a channel without contact data). `404` if missing or `activa=False`; `410` past `Invitado.vence` or, if empty, the end of the event day in `Evento.zona_horaria`.
2. `POST …/otp/ {canal}` → 6-digit code stored as HMAC in `CodigoVerificacion`, valid `OTP_VALIDEZ_SEGUNDOS` (5 min), previous codes invalidated, limits 30 s / 5 per hour per guest (`429 {reenviar_en}`). If sending fails the code is voided and the API answers `502`. Never log codes.
3. `POST …/otp/verificar/ {canal, otp}` → `400 {intentos_restantes}` / `410` expired or used / `429` after 5 failures; success marks the code used and returns a signed permission (`TimestampSigner`, salt `xvals.invitacion.permiso`, payload `i,c,t,e,n`, lifetime `PERMISO_INVITACION_MINUTOS`) plus full data.
4. `POST /api/respuestas/` with `Bearer <permission>` (not the client token; the view disables auth classes and validates it itself). The permission is **single-use**: `RespuestaInvitado.permiso_id` is unique and checked again inside the row lock. Errors are `401 {motivo, advertencia, pedir_otp: true, contacto}` with `motivo` in `permiso_falta|permiso_vencido|permiso_usado|permiso_invalido|permiso_otra_invitacion`. A `400` (validation) or `409` (already confirmed) does not consume it. Only pass #1 (titular) is created/deleted; companion passes and `pases_confirmados` belong to the panel. After commit it sends the confirmation synchronously and returns `confirmacion: {canal, enviada}` (or `null`). Channel order (`canales_para_invitado`): body `canal_confirmacion` → `Invitado.canal_preferido` (updated by every response that sends `canal_confirmacion`) → permission channel; falls back to the other channel on failure. Both channels carry the data the guest registered (`resumen_respuesta`): email `emails/confirmacion.{html,txt}` (same design as the invitation); WhatsApp **always goes through the official Meta API** (`enviar_confirmacion_waba`): `ConfiguracionWABA.plantilla_confirmacion` or, if empty, `PLANTILLA_CONFIRMACION_DEFECTO` (`confirmacion_si_xv` + sibling `confirmacion_no_xv`). It never uses Prime Code: if Meta fails it returns the error and the email channel is tried. The text says the invitation includes no extra passes (`AVISO_SIN_PASES_EXTRA`) on the verified channel and emails allergies to `CATERING_CORREO` (failures are logged, never raised).
5. `GET …/permiso/` lets the frontend check remaining validity before submitting.

`RespuestaInvitacionSerializer` receives every field as text and applies the form rules (age 1–120, `consentimiento` `on` ≥14 / `tutor` <14 with parent data, `ap_materno` required if missing and always updatable; `nombres`/`ap_paterno` are ignored once set). A "si" with neither `edad` nor `consentimiento` reuses the last "si" response (`datos_de_confirmacion_anterior`); without one it fails with 400.

### Data model (`api/models.py`)

- **Soft delete:** `Invitado.registro_activo` (+ `eliminado_en`). `DELETE /api/invitados/<id>/` and `POST /api/invitados/eliminar/ {ids}` (bulk) only set it to `False`. The default manager `Invitado.objects` hides deleted rows everywhere (panel list, export, sends, stats, public invitation → 404); use `Invitado.todos` to see them (`base_manager_name = "todos"`, so FK access still works). Not the same as `activa`, which only voids the invitation link.
- `Evento` → `Invitado` → `Pase` (pass #1 is the holder, `es_titular=True`). `pases_asignados` means **extra** passes (0–19, default 0): registering a guest already grants their own pass; `pases_totales` (property, read-only in the API) = 1 + extras and caps `pases_confirmados`. Migration 0014 converted old totals (total − 1). `Invitado` stores `nombres`, `ap_paterno`, `ap_materno` (`nombre_completo` is a property with a setter that splits a full name, also used by the serializer for compatibility) and `tipo_doc` + `documento` (`dni` property). `token = secrets.token_urlsafe(16)`; public URLs always use it, never numeric ids.
- `Tutor` (table `tutor`, 1:1, `invitado.tutor` or `invitado.tutor_o_none`): consent (`consentimiento`, `consentimiento_en`, Ley 29733) and, for guests under 14, `dni`/`nombre`/`parentesco`. The serializer exposes it as `tutor` and repeats `consentimiento`/`consentimiento_en` at top level.
- `InvitadoSerializer` requires `nombres`, `ap_paterno` and whatever `ConfiguracionPanel` marks as required (see below), and refuses blanking required ones on edit; error keys follow what the client sent (`dni` vs `documento`, `nombre_completo`). A blank `dni` never wipes a passport/carné. Peruvian 9-digit numbers get `+51` (`normalizar_telefono_e164`).
- `LoteEnvio` → `Envio`: one row per send attempt and channel (`en_cola/enviado/entregado/leido/fallido`, provider id in `proveedor_id`); failures also create a row with `error_codigo`/`error_detalle`. Filter "already sent" by `canal` too. OTP and confirmation messages deliberately create no `Envio`.
- **Configurable fields:** `ConfiguracionPanel` (singleton pk=1, `GET/PATCH|POST /api/configuracion/`) has `<campo>_activo` + `<campo>_obligatorio` for `dni`, `ap_materno`, `correo`, `telefono` (defaults: all active and required except `ap_materno_obligatorio=False`; `solicitar_dni` is a compat alias of `dni_activo`). Rule (`errores()`, 400 `{contacto}`): correo or telefono, at least one active **and** required. `obligatorio(c)` = active and required, so an inactive field keeps its stored `obligatorio` preference for when it is re-enabled. `nombres`/`ap_paterno` are always required. Inactive field: dropped from input before validation in `InvitadoSerializer.to_internal_value` (never wipes stored values), returned as `null` (`ocultar_inactivos`; `nombre_completo` without materno), excluded from search, export columns and import (ignored even if present), and, for correo/telefono, never used to contact the guest (`contacto_invitado()` backs `tiene_canal`/`_destino`: OTP, confirmations, `canal_confirmacion`; individual and mass sends return 400 `CANAL_INACTIVO`). Public `datos_publicos` adds `campos.ap_materno` and masks only active channels; the public form neither asks nor saves `ap_materno` when inactive. Config is read once per response via `config_de(serializer)` (`context={"config": …}`). Import matches existing guests by DNI when the row has one, else by nombres + ap_paterno + correo **or** celular (one key per active channel, `claves_persona`; a different DNI means another person). Tutor DNI (minors' consent, Ley 29733) is always required.
- **Missing data** (guests registered while a field was inactive/optional, then made required): records stay valid and are never blocked; the requirement only applies on create and when the field is sent on edit. `InvitadoSerializer.datos_faltantes` lists required-but-empty fields; `?incompletos=1` filters the list and the export (`config.filtro_incompletos()`); `GET/PATCH /api/configuracion/` return `faltantes: {campo: n, total}`. Import `modo=completar` (multipart or JSON field) only fills empty fields of matched guests (never overwrites, format errors per row, rows matching nobody are `omitidos` and are NOT created) and returns `completados: [{fila, id, campos}]`; in that mode only NOMBRE/APELLIDO PATERNO columns are required.
- `ConfiguracionWABA` and `ConfiguracionCorreo` are singleton rows edited from the panel (`.objects.first()` / pk=1). The Mailtrap token is write-only in the API (masked; posting an empty token keeps it) and overrides the `MAILTRAP_*` env vars.
- `MensajeChat` (two-way chat per guest), `WebhookWhatsapp` (raw Meta payloads, stored but not processed), `CodigoVerificacion`, `RespuestaInvitado`, `SesionPanel`, `ClienteApi`.

### WhatsApp

- **Invitation** (`enviar_invitacion_waba`): template named in `ConfiguracionWABA.template_name` (`language_code`). Components: header image (`imagen_cabecera_waba()`: `WABA_IMAGEN_CABECERA_URL` → `https://<RAILWAY_PUBLIC_DOMAIN>/static/wsp/wsp-cabecera.jpg` → email image), body params, and a dynamic URL button whose only param is the guest token (template URL `https://www.xvals.net/i/{{1}}`, fixed once approved, so it must match `INVITACION_BASE_URL`). Layout from `formato_plantilla()`: **corona** (`PLANTILLAS_CORONA`, `invitacion_xv_corona`, client's design 👑✨, `CUERPO_INVITACION_CORONA`: quinceañera, invitee, quinceañera, link; pending Meta approval), **oficial** (`PLANTILLAS_OFICIALES`, `invitacion_xv_oficial`: quinceañera, invitee, link; body starts with "✨ Invitación Oficial — XV de …", button on `https://www.xvals.net`), **breve** (`PLANTILLAS_BREVES`: invitee, quinceañera, link) or **completa** (adds Spanish date, place, dress code). Older approved templates keep the `https://xvals.net/i/{{1}}` button (no www), since Meta fixes it at approval. `_param()` strips newlines/extra spaces and never sends empty values ("Por confirmar"). The panel's `base_url` is ignored.
- **Confirmation design:** two sibling Meta templates (Meta has no conditional lines and no newlines in params): `confirmacion_si_xv` (7 params) and `confirmacion_no_xv` (5 params), `PAREJAS_CONFIRMACION`. `plantilla_confirmacion` stores the "asiste" one and `enviar_confirmacion_waba` picks its sibling for "no". `texto_confirmacion_whatsapp` (plain-text render, not sent anymore) uses the same bodies (`CUERPO_CONFIRMACION_ASISTE/NO_ASISTE`). The legacy single template `confirmacion_xv` (9 params) still works. `activar --formato confirmacion_asiste` requires both approved. Confirmation links end in `/confirmar` (`enlaces.enlace_confirmar`, used by the WhatsApp text and the confirmation email); since Meta only allows the variable at the end of a button URL, these templates keep `…/i/{{1}}` and the backend sends `{{1}} = "<token>/confirmar"`. Superseded drafts in Meta, never activated: `invitacion_xv_elegante`, `confirmacion_asistencia_xv`, `confirmacion_rechazo_xv`.
- Template definitions live in the `plantilla_waba` command (it uploads the example header via the Resumable Upload API, using the app id from `debug_token`). Meta rejects invitation templates that mention a verification code with `INCORRECT_CATEGORY`; keep that wording out.
- **OTP** (`enviar_codigo_otp_waba`) does not use Meta; it goes through `enviar_texto_whatsapp`: Prime Code API `POST {WHATSAPP_API_URL}/message/sendText/{WHATSAPP_INSTANCE}`, header `apiKey`, number without `+`, UTF-8 body.
- Mass send (`enviar-masivo-waba/`, `enviar-masivo-correo/`) picks recipients in `envio_masivo_service.py`: `invitado_ids`, else `destinatarios=todos|pendientes` (`estado=pendiente`) + `omitir_enviados` (default `true`: skip guests with a successful `Envio` on that channel; `false` resends); never anulled (`activa=False`) or `cancelado` guests; guests without the channel's data (`telefono` for WhatsApp, `correo` for email) are silently skipped, also with `invitado_ids`, creating no `Envio` (count in `omitidos_sin_dato`, top level and in `filtros`); if the channel's field is inactive in `ConfiguracionPanel` the whole send is 400 `{canal}`. The response echoes `filtros`. It loops synchronously; Meta allows ~250 conversations/24 h, so send in batches. Current account/number/template are stored in the DB (`ConfiguracionWABA`), not in code.

### Email (Mailtrap)

HTTP API via `requests` (sandbox URL with inbox id, or `send.api.mailtrap.io`). Invitation templates `api/templates/emails/invitacion.{html,txt}`: subject `"{quinceañera} 👑 te invita a sus XV años ✨"` (emojis kept by the owner's choice; no Google Fonts `<link>` and no invisible preheader filler, both spam signals for the new xvals.net domain), every send carries `reply_to` (`MAILTRAP_REPLY_TO`, else the sender; `invitaciones@xvals.net` receives mail via Cloudflare Email Routing), header image `CORREO_IMAGEN_CABECERA_URL` (Cloudinary with `f_jpg`, because Outlook doesn't render WebP) linked to the guest URL, greeting with the guest's full name, no event details, quinceañera name forced to one line (size from `tamano_nombre()` + `white-space:nowrap`, since email clients have no fit-to-width CSS). OTP mail: `emails/codigo_otp.{html,txt}` (plain white background). Sender profile photo: `ConfiguracionCorreo.foto_perfil_url`; Mailtrap has no avatar, so the API returns the BIMI/DMARC DNS records to create (`foto_perfil_bimi`). `enviar_correo_simple` is for transactional mail without `Envio` rows.

### Configuration (`core/settings.py`, documented in `.env.example`)

`API_REQUIERE_TOKEN`, `JWT_SECRET`, `JWT_ACCESS_MINUTOS`, `JWT_REFRESH_DIAS`, `JWT_CLIENTE_MINUTOS`, `OTP_*`, `PERMISO_INVITACION_MINUTOS`, `INVITACION_BASE_URL`, `WABA_IMAGEN_CABECERA_URL`, `CORREO_IMAGEN_CABECERA_URL`, `WHATSAPP_API_URL/KEY/INSTANCE/OTP_APP`, `CATERING_CORREO`, `THROTTLE_INVITACION` (shared by the public endpoints, per IP), `THROTTLE_LOGIN` (login, token, refresh), `META_WEBHOOK_VERIFY_TOKEN`, `CORS_*`.
