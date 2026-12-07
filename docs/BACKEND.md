# Backend de XVals (`b-XVals`)

Guía del backend de XVals (Prime Code S.A.C.): qué hace, cómo está organizado y cómo se opera. Actualizado al
30/11/2026.

## Qué hace

XVals gestiona las invitaciones a los XV años de **Amanda Claribel**:

1. El anfitrión registra a los invitados en el panel (uno por uno o importando un Excel).
2. Les envía la invitación por **WhatsApp** (Meta Cloud API) o por **correo** (Mailtrap).
3. Cada invitado abre su enlace personal `https://www.xvals.net/i/<token>`, verifica un **código de un solo uso
   (OTP)** por WhatsApp o correo y responde si asistirá.
4. Recibe una **confirmación** con los datos que registró, por el medio que eligió.

## Tecnología

| Pieza | Uso |
|---|---|
| Django 6 + Django REST Framework | API REST, todo en la app `api`, montada en `/api/` |
| PostgreSQL en Railway | Base de datos (SQLite solo para tests) |
| JWT HS256 (`JWT_SECRET`) | Sesiones del panel y clientes de la API |
| Meta WhatsApp Cloud API | Invitaciones y confirmaciones con plantilla |
| API de WhatsApp de Prime Code | Código OTP |
| Mailtrap (HTTP) | Correos: invitación, OTP, confirmación |
| openpyxl | Exportar e importar participantes en Excel |
| gunicorn + whitenoise | Servidor y archivos estáticos en Railway |

## Organización del código

```
b-XVals/
├── core/            settings.py (configuración por variables de entorno), urls.py
├── api/
│   ├── models.py         modelos (Evento, Invitado, Pase, Tutor, Envio, RespuestaInvitado, …)
│   ├── serializers.py    validación de entrada y forma de las respuestas
│   ├── views.py          vistas APIView: solo coordinan HTTP
│   ├── urls.py           rutas
│   ├── authentication.py Bearer (JWT de usuario o de cliente)
│   ├── permissions.py    PermisoPanel / PermisoCliente
│   ├── services/         reglas de negocio y llamadas externas
│   ├── management/commands/  cliente_api, plantilla_waba
│   ├── templates/emails/ correos (HTML + texto)
│   └── tests.py          suite completa (todas las llamadas externas simuladas)
└── docs/BACKEND.md   este documento
```

**Regla de capas:** los serializers validan, las vistas coordinan y los servicios (`api/services/`) contienen la
lógica, las transacciones y las llamadas externas. Los servicios nunca reciben `request`: la vista les pasa lo que
necesitan (IP, user agent…) y ellos lanzan errores de dominio (`InvitacionError(status, data)`) que la vista
convierte en respuesta HTTP.

| Servicio | Responsabilidad |
|---|---|
| `auth_service.py` | Login del panel (JWT + refresh), clientes de la API |
| `invitacion_service.py` | Invitación pública: datos enmascarados, OTP, permiso de un solo uso, respuesta, confirmación |
| `waba_service.py` | WhatsApp: invitación y confirmación por Meta, OTP por Prime Code |
| `mailtrap_service.py` | Correos |
| `enlaces.py` | Arma todos los enlaces públicos (`https://www.xvals.net/i/<token>`) |
| `exportacion_service.py` | Excel de participantes |
| `importacion_service.py` | Importación de participantes desde Excel |
| `confirmacion_service.py` | Confirmación de asistencia desde el panel |

## Modelo de datos

```
Evento ─┬─< Invitado ─┬─< Pase              (pase 1 = titular)
        │             ├── Tutor (1 a 1)     consentimiento Ley 29733 y tutor del menor de 14
        │             ├─< RespuestaInvitado historial de respuestas desde la invitación
        │             ├─< CodigoVerificacion  OTP (guardado como HMAC)
        │             ├─< Envio             cada intento de envío por canal
        │             └─< MensajeChat
LoteEnvio ─< Envio
ConfiguracionWABA, ConfiguracionCorreo     filas únicas editadas desde el panel
SesionPanel, ClienteApi                    autenticación
```

Campos de `Invitado` que conviene conocer:

| Campo | Significado |
|---|---|
| `token` | Identificador del enlace público (nunca se usa el id numérico) |
| `nombres`, `ap_paterno`, `ap_materno` | Nombre separado; `nombre_completo` es una propiedad |
| `tipo_doc` + `documento` | Documento; `dni` es una propiedad |
| `estado` | `pendiente`, `confirmado`, `rechazado`, `cancelado` |
| `canal_preferido` | Medio que eligió el invitado (`whatsapp` / `correo`); la última elección manda |
| `activa` | `False` = enlace de la invitación anulado (responde 404) |
| `registro_activo` | `False` = eliminado desde el panel (borrado lógico, ver abajo) |
| `origen` | `manual` o `importacion` |

### Borrado lógico

Eliminar un participante (uno o varios) solo pone `registro_activo = False` y guarda `eliminado_en`. El manager por
defecto `Invitado.objects` **oculta los eliminados** en todo el sistema: lista del panel, exportación, envíos,
estadísticas y la invitación pública (404). Para verlos se usa `Invitado.todos`. El historial (envíos, respuestas)
se conserva.

## Autenticación

**Toda la API exige `Authorization: Bearer <token>`**, salvo `auth/login`, `auth/token`, `auth/refresh`, `salud/` y
`webhook/whatsapp/`.

| Tipo de Bearer | Cómo se obtiene | Acceso |
|---|---|---|
| Usuario del panel | `POST /api/auth/login` → `access_token` (60 min) + `refresh_token` (7 días) | Todo |
| Cliente `panel` | `POST /api/auth/token` con AUTH TOKEN + SECRET TOKEN | Todo salvo credenciales (WABA, Mailtrap) |
| Cliente `invitacion` | Igual | Solo los endpoints de la invitación pública |
| Permiso del OTP | `POST …/otp/verificar/` | Solo `POST /api/respuestas/`, una vez |

El frontend público de la invitación **solo** debe llevar un token de acceso `invitacion`: lo que va en un build de
navegador es público.

## Endpoints

### Invitación pública

| Método y ruta | Qué hace |
|---|---|
| `GET /api/invitacion/<token>/` | Nombre, contactos enmascarados, respuesta actual, `datos_registrados`, `canal_preferido`. 404 si no existe, está anulada o eliminada; 410 si venció. |
| `POST /api/invitacion/<token>/otp/` | Envía un código de 6 dígitos por `canal` (5 min). Espera de 30 s **por canal** (cambiar de canal, p. ej. tras un 502 de WhatsApp, es inmediato) y tope de 5 por hora **por invitado, sumando ambos canales**. 429 `{motivo, reenviar_en, error}` con `motivo` `espera_reenvio` (solo ese canal) o `limite_envios` (los dos). Un código nuevo anula el anterior de cualquier canal. |
| `POST /api/invitacion/<token>/otp/verificar/` | Valida el código y devuelve el permiso firmado y los datos completos (incluye `pases_extra`, que el GET sin verificar no trae). |
| `GET /api/invitacion/<token>/permiso/` | Vigencia restante del permiso. |
| `POST /api/respuestas/` | Registra la respuesta con `Bearer <permiso>`. 201 con `confirmacion: {canal, enviada}`. |

Flujo:

```
abrir enlace → GET invitacion → POST otp → POST otp/verificar → (permiso) → POST respuestas → confirmación
```

- **Permiso de un solo uso:** cada respuesta consume el permiso. Uno vencido o usado responde
  `401 {motivo, advertencia, pedir_otp: true}` y hay que pedir otro código.
- **"Sí" sin formulario:** si el invitado ya confirmó antes con sus datos, un `"si"` sin edad ni consentimiento
  reutiliza esa confirmación. Si no hay ninguna, responde 400.
- **Canal de la confirmación:** `canal_confirmacion` del cuerpo → `canal_preferido` → canal del código. Si falla,
  se intenta el otro medio.

### Panel

| Método y ruta | Qué hace |
|---|---|
| `GET/POST /api/invitados/` | Lista (solo activos, `?search=`) y registro |
| `GET/PATCH/DELETE /api/invitados/<id>/` | Detalle, edición y eliminación (lógica) |
| `POST /api/invitados/eliminar/` | Eliminación de varios: `{ "ids": [1, 2] }` |
| `GET /api/invitados/exportar/` | Excel: DNI, NOMBRE, APELLIDO PATERNO, APELLIDO MATERNO, CORREO, TELEFONO, PASES EXTRA |
| `POST /api/invitados/importar/` | Excel (`archivo`) o filas corregidas (`{filas}`); ver abajo |
| `POST /api/invitados/<id>/enviar-waba/` y `/enviar-correo/` | Invitación a un invitado |
| `POST /api/invitados/enviar-masivo-waba/` y `/enviar-masivo-correo/` | Envío masivo |
| `GET /api/envios/` | Historial de envíos |
| `GET/POST /api/invitados/<id>/mensajes/` | Chat de WhatsApp con el invitado |
| `GET/POST /api/invitados/token/<token>/` | Confirmación desde el panel |
| `GET/POST /api/waba/config/`, `POST /api/waba/test/` | Credenciales de Meta (solo usuarios) |
| `GET/POST/DELETE /api/correo/config/`, `POST /api/correo/test/` | Credenciales de Mailtrap (solo usuarios) |
| `GET /api/status/` | Estado del sistema y estadísticas |
| `GET /api/salud/` | Healthcheck público |

### Importación desde Excel

- Columnas reconocidas por nombre, sin importar el orden ni las tildes: DNI, NOMBRE(S), APELLIDO PATERNO,
  APELLIDO MATERNO (opcional), CORREO, TELEFONO o CELULAR, PASES EXTRA o PASES ADICIONALES (opcional). Sirven tanto la exportación como el formato de
  `Formatos/Formato lista de invitados.xlsx`.
- PASES EXTRA (`pases_asignados`): entero de 0 a 19; vacío o sin columna = 0. `PASES` a secas no se reconoce (podría
  ser el total). No cambia los pases de un participante ya registrado y `modo=completar` la ignora.
- Las filas válidas se registran al momento. La respuesta resume `importados`, `omitidos` (DNI ya registrado: no se
  duplica ni se sobrescribe) y `errores` (fila, datos y error por campo).
- El panel muestra solo las filas con error en una tabla editable y las reenvía como `{filas: [...]}`.
- Límites: 5 MB y 2000 filas.

## Mensajes

### WhatsApp

| Mensaje | Cómo sale |
|---|---|
| Invitación | Plantilla de Meta en `ConfiguracionWABA.template_name` (imagen, texto y botón "Confirmar asistencia" con el token) |
| Confirmación | **Siempre por la API oficial de Meta**: `plantilla_confirmacion` o, si está vacía, `confirmacion_si_xv` / `confirmacion_no_xv`. Si Meta falla, sale por correo (nunca por Prime Code) |
| Código OTP | Texto por la API de Prime Code (no usa Meta) |

Plantillas definidas en `plantilla_waba`:

| Plantilla | Formato | Uso |
|---|---|---|
| `invitacion_xv_oficial` | `oficial` | Invitación activa hoy |
| `invitacion_xv_corona` | `corona` | Invitación con el diseño del cliente (en revisión en Meta) |
| `confirmacion_si_xv` | `confirmacion_asiste` | Confirmación de "Asistiré" (en revisión) |
| `confirmacion_no_xv` | `confirmacion_no_asiste` | Confirmación de "No podré asistir" (en revisión) |

El enlace de las confirmaciones termina en `/confirmar` (`https://www.xvals.net/i/<token>/confirmar`), por texto, por correo y en el botón. Meta solo admite la variable al final de la URL del botón, así que la plantilla dice `…/i/{{1}}` y el backend manda `{{1}} = "<token>/confirmar"`.

La confirmación son dos plantillas porque Meta no admite líneas condicionales: el backend usa la de asistencia o
la de rechazo según la respuesta.

```powershell
python manage.py plantilla_waba estado --nombre invitacion_xv_corona
python manage.py plantilla_waba activar --nombre invitacion_xv_corona --formato corona
python manage.py plantilla_waba activar --nombre confirmacion_si_xv --formato confirmacion_asiste  # exige las dos aprobadas
```

Reglas de Meta que ya costaron rechazos: no mencionar el "código de verificación" en invitaciones ni
confirmaciones (las clasifica como AUTHENTICATION), no empezar ni terminar el cuerpo con una variable y no enviar
parámetros vacíos (se reemplazan por "—" o "Por confirmar"). La URL del botón queda fija al aprobarse.

### Correo

Plantillas en `api/templates/emails/`: `invitacion`, `codigo_otp` y `confirmacion` (HTML + texto). Las credenciales
de Mailtrap del panel tienen prioridad sobre las variables `MAILTRAP_*`.

## Configuración

Variables principales (todas en `.env.example`):

| Variable | Para qué |
|---|---|
| `SECRET_KEY`, `DEBUG`, `ALLOWED_HOSTS` | Django |
| `DATABASE_URL` | Base de datos. `DB_NAME/USER/PASSWORD/HOST/PORT` solo se usan si está vacía |
| `JWT_SECRET`, `JWT_*` | Firma y duración de los tokens |
| `OTP_*`, `PERMISO_INVITACION_MINUTOS` | Vigencia del código y del permiso |
| `INVITACION_BASE_URL` | Dominio de los enlaces (`https://www.xvals.net`) |
| `WHATSAPP_API_URL/KEY/INSTANCE` | API de WhatsApp de Prime Code |
| `MAILTRAP_*` | Correo (si el panel no tiene credenciales) |
| `CATERING_CORREO` | Recibe las alergias de quienes confirman |
| `CORS_*`, `THROTTLE_*` | Orígenes permitidos y límites por IP |

## Entornos

| Entorno | API | Base de datos |
|---|---|---|
| Producción | `https://xvals-backend-production.up.railway.app/api` | PostgreSQL de Railway (`DATABASE_URL`) |
| QA | `https://qa-api.xvals.net/api` | PostgreSQL de Railway (`DATABASE_URL`) |
| Local | `http://localhost:8000/api` | `xvals_db` local (`DB_*`, con `DATABASE_URL` vacía) o SQLite con `USE_SQLITE=True` |

Si el `.env` local tiene `DATABASE_URL`, `migrate`, `shell` y los comandos actúan sobre esa base (con la de
producción, sobre datos reales). Para otra base en un solo comando: `$env:DATABASE_URL='postgresql://…'`
(la variable de la terminal gana al `.env`). `BD_ENTORNO` ya no existe: si está definida, Django no arranca.

**Freno para producción** (`core/proteccion_bd.py`): fuera de Railway, si la base es la de producción
(`BD_HOSTS_PRODUCCION`, por defecto `viaduct.proxy.rlwy.net:19968`), `manage.py` pide escribir `si` antes de
`migrate`, `shell`, `runserver` o cualquier comando que pueda escribir. Sin terminal interactiva se cancela salvo
que se agregue `--prod`. `showmigrations`, `check`, `makemigrations` y `sqlmigrate` no preguntan. En Railway no aplica.

## Operación

```powershell
.\venv\Scripts\Activate.ps1
python manage.py runserver
$env:USE_SQLITE='True'; python manage.py test api            # tests
python manage.py makemigrations api -n <nombre>
$env:DATABASE_URL='postgresql://…qa…'; python manage.py migrate   # migrar QA desde local
python manage.py cliente_api crear <nombre> --acceso invitacion
```

**Despliegue en Railway** (`railway.json`): `collectstatic` al construir, `migrate` antes de arrancar, gunicorn y
healthcheck en `/api/salud/`. Si un deploy no corre las migraciones, los endpoints que tocan columnas nuevas
responden 500 (pasó en QA con la migración 0012): revisar con `showmigrations` y migrar con la `DATABASE_URL` de ese entorno.

## Documentos relacionados

- `../.agents/skills/cambios-backend/RESPUESTA-BACKEND.md`: contrato de la invitación pública.
- `../.agents/skills/cambios-backend/RESPUESTA-PEDIDOS-INVITACION.md`: datos registrados, canal de confirmación y
  canal preferido.
- `../.agents/skills/cambios-backend/CAMBIOS-IMPLEMENTADOS.md`: autenticación y clientes de la API.
- `CLAUDE.md`: guía corta para trabajar en el código.
