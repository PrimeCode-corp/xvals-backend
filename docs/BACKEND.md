# Backend de XVals (`b-XVals`)

Guía del backend de XVals (Prime Code S.A.C.): qué hace, cómo está organizado y cómo se opera. Actualizado al
30/11/2026.

> **Estado del documento (08/12/2026).** Están al día con el código: la respuesta de `POST /api/respuestas/`, la
> inscripción manual, "Mensajes: correo primero", los eventos, "marcar como confirmado", cancelar / reactivar / avisos, `/api/salud/`, `LOG_LEVEL`,
> "Operación" y "Documentos relacionados". El resto sigue como estaba el 30/11 y tiene partes viejas: el código ya
> no vive todo en la app `api` (hay `common`, `messaging`, `security` e `invitations`), el código OTP de WhatsApp
> sale por la plantilla de Meta y no por Prime Code, el panel tiene roles (superadmin, administrador, cliente),
> dos pasos y recuperación de contraseña, y hay más endpoints (historial de respuestas, configuración de campos,
> pedir datos). La referencia completa y vigente es `CLAUDE.md`.

## Qué hace

XVals gestiona las invitaciones a los XV años de **Amanda Claribel**:

1. El anfitrión registra a los invitados en el panel (uno por uno o importando un Excel).
2. Les envía la invitación por **correo** (Mailtrap), o la manda él mismo desde su WhatsApp ("Invitar a mano").
3. Cada invitado abre su enlace personal `https://www.xvals.net/i/<token>`, verifica un **código de un solo uso
   (OTP)** que le llega por correo (WhatsApp es el respaldo) y responde si asistirá.
4. Recibe por correo una **confirmación** con los datos que registró.

## Tecnología

| Pieza | Uso |
|---|---|
| Django 6 + Django REST Framework | API REST, todo en la app `api`, montada en `/api/` |
| PostgreSQL en Railway | Base de datos (SQLite solo para tests) |
| JWT HS256 (`JWT_SECRET`) | Sesiones del panel y clientes de la API |
| Mailtrap (HTTP) | Todos los mensajes: invitación, OTP, confirmación, avisos, pedir datos |
| Meta WhatsApp Cloud API | Solo el código OTP de respaldo (y el chat, apagado) |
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
| `waba_service.py` | WhatsApp por Meta: código de respaldo y chat (apagado) |
| `invitacion_manual_service.py` | Invitar a mano: mensaje y enlace `wa.me`, y la marca |
| `mailtrap_service.py` | Correos |
| `enlaces.py` | Arma todos los enlaces públicos, según el formato de cada quinceaños |
| `salida.py` | Si se le puede escribir a un invitado: se consulta antes de cada mensaje |
| `exportacion_service.py` | Excel de participantes |
| `importacion_service.py` | Importación de participantes desde Excel |
| `confirmacion_service.py` | Confirmación de asistencia desde el panel |

## Modelo de datos

```
Evento ─┬── ConfiguracionPanel (1 a 1)     campos y fecha límite de ese evento
        ├─< Invitado ─┬─< Pase              (pase 1 = titular)
        │             ├── Tutor (1 a 1)     consentimiento Ley 29733 y tutor del menor de 14
        │             ├─< RespuestaInvitado historial de respuestas desde la invitación
        │             ├─< CodigoVerificacion  OTP (guardado como HMAC)
        │             ├─< Envio             cada intento de envío por canal
        │             ├─< InvitacionManual  marca de que se le invitó a mano desde WhatsApp
        │             └─< MensajeChat
        └─< Mesa ─< Invitado                (`Invitado.mesa`, opcional: una sola mesa por invitado)
Evento ─< LoteEnvio ─< Envio
BusquedaSoporte                            quién buscó una referencia en soporte
ConfiguracionWABA, ConfiguracionCorreo     filas únicas editadas desde el panel
SesionPanel, ClienteApi                    autenticación
```

Campos de `Invitado` que conviene conocer:

| Campo | Significado |
|---|---|
| `token` | Identificador del enlace público (nunca se usa el id numérico) |
| `referencia` | 4 caracteres para nombrarlo en soporte. No es una credencial (ver "Referencia corta") |
| `nombres`, `ap_paterno`, `ap_materno` | Nombre separado; `nombre_completo` es una propiedad |
| `tipo_doc` + `documento` | Documento; `dni` es una propiedad |
| `estado` | `pendiente`, `confirmado`, `rechazado`, `cancelado` |
| `canal_preferido` | Canal por el que salió la última confirmación. Informativo: no decide ningún envío |
| `activa` | `False` = enlace de la invitación anulado (responde 404) |
| `registro_activo` | `False` = eliminado desde el panel (borrado lógico, ver abajo) |
| `origen` | `manual` o `importacion` |
| `anonimizado_en` | Desde cuándo no tiene datos personales, o null (ver "Anonimizar a los invitados") |
| `mesa` | Mesa donde se sienta (o ninguna). Se cambia solo con `POST /api/mesas/asignar/` (ver "Mesas") |

### Borrado lógico

Eliminar un participante (uno o varios) solo pone `registro_activo = False` y guarda `eliminado_en`. El manager por
defecto `Invitado.objects` **oculta los eliminados** en todo el sistema: lista del panel, exportación, envíos,
estadísticas y la invitación pública (404). Para verlos se usa `Invitado.todos`. El historial (envíos, respuestas)
se conserva. Un invitado eliminado deja su mesa (su asiento queda libre). También guarda quién lo eliminó y el número de la
mesa que tenía. El equipo puede verlos y restaurarlos: ver "Invitados eliminados".

## Autenticación

**Toda la API exige `Authorization: Bearer <token>`**, salvo `auth/login`, `auth/token`, `auth/refresh`, `salud/` y
`webhook/whatsapp/`.

| Tipo de Bearer | Cómo se obtiene | Acceso |
|---|---|---|
| Usuario del panel | `POST /api/auth/login` → `access_token` (60 min) + `refresh_token` (7 días) | Todo |
| Cliente `panel` | `POST /api/auth/token` con AUTH TOKEN + SECRET TOKEN | Todo salvo credenciales (WABA, Mailtrap) |
| Cliente `invitacion` | Igual | Solo los endpoints de la invitación pública; el de un quinceaños, solo sus invitados |
| Permiso del OTP | `POST …/otp/verificar/` | Solo `POST /api/respuestas/`, una vez |

El frontend público de la invitación **solo** debe llevar un token de acceso `invitacion`: lo que va en un build de
navegador es público.

## Endpoints

### Invitación pública

| Método y ruta | Qué hace |
|---|---|
| `GET /api/invitacion/<token>/` | Nombre, contactos enmascarados, respuesta actual, `datos_registrados`, `canal_otp`, `fecha_limite_respuesta` y `respuestas_cerradas`. 404 si no existe, está anulada o eliminada; 410 si venció. Pasada la fecha límite sigue en 200 (ver "Fecha límite para responder la invitación") |
| ↳ clave `referencia_soporte` (01/01/2027) | `"KX7M-4F2K"`, o null si falta una de las dos partes: la que el invitado dice al pedir ayuda (ver "Referencia corta"). No viene en los 404 ni en el 410, ni en `GET /api/tarjeta/` |
| ↳ clave `evento` (29/12/2026) | `{nombre_quinceanera, fecha, hora, zona_horaria, lugar_nombre, lugar_direccion, lugar_maps_url, codigo_vestimenta, nombre_completo_quinceanera, padres, padrinos, lugar_referencia, lugar_referencia_maps_url}` del quinceaños del invitado (las cinco últimas, desde el 31/12/2026). `fecha` es `YYYY-MM-DD` y `hora`, `HH:MM:SS` en la zona del evento. Lo que no esté registrado va en null. No viene en los 404 ni en el 410 |
| `POST /api/invitacion/<token>/otp/` | Envía un código de 6 dígitos (5 min) por correo; WhatsApp solo de respaldo. Reglas y errores en "Pedir el código". 410 `plazo_vencido` si pasó la fecha límite y el invitado no tiene respuesta vigente. |
| `POST /api/invitacion/<token>/otp/verificar/` | Valida el código y devuelve el permiso firmado y los datos completos (incluye `pases_extra` y `regalo`, que el GET sin verificar no trae). |
| `GET /api/tarjeta/` | Lo que la tarjeta de un quinceaños muestra solo con su credencial (ver "Tarjeta y credencial por quinceaños") |
| `GET /api/invitacion/<token>/permiso/` | Vigencia restante del permiso. |
| `POST /api/respuestas/` | Registra la respuesta con `Bearer <permiso>`. 201 con `confirmacion: {canal, enviada}` o `null` (ver "Confirmación al invitado"). 410 `plazo_vencido` pasada la fecha límite. |

Flujo:

```
abrir enlace → GET invitacion → POST otp → POST otp/verificar → (permiso) → POST respuestas → confirmación
```

- **Permiso de un solo uso:** cada respuesta consume el permiso. Uno vencido o usado responde
  `401 {motivo, advertencia, pedir_otp: true}` y hay que pedir otro código.
- **"Sí" sin formulario:** si el invitado ya confirmó antes con sus datos, un `"si"` sin edad ni consentimiento
  reutiliza esa confirmación. Si no hay ninguna, responde 400.
- **El contacto que falta:** si al invitado le falta el correo o el celular, `datos_faltantes_si_asiste` lo incluye
  (`correo`, `telefono`) y el "sí" con formulario lo exige: 400 `errores.correo` / `errores.telefono`, sin gastar el
  permiso. El "no", el "sí" sin formulario y `/datos/` lo aceptan sin exigirlo. El contacto ya registrado nunca se
  cambia desde aquí. Siempre hace falta el permiso del código: con solo el enlace no se puede poner un correo.

#### Pedir el código (29/12/2026)

`POST /api/invitacion/<token>/otp/` con `{"canal"?: "correo" | "whatsapp"}`. Sin `canal` usa el de `canal_otp` del GET:
`correo`; `whatsapp` si no tiene correo; `null` si no tiene ninguno.

WhatsApp es solo el respaldo, porque cada código cuesta. Para quien tiene correo se habilita después de haberlo pedido por
correo. Quien no tiene correo lo pide por WhatsApp directamente, sin el tope de 2.

200: `{"reenviar_en": 30, "expira_en": 300, "canal": "correo", "alternativa": {"canal": "whatsapp", "disponible_en": 30} | null}`.
`alternativa` dice si se puede ofrecer WhatsApp y en cuántos segundos; `null`: no ofrecerlo.

| Status | `motivo` | Cuándo |
|---|---|---|
| 400 | (ninguno) | La invitación no tiene ese medio, o `canal` no existe |
| 409 | `requiere_correo` | Pidió WhatsApp sin haber pedido por correo en la última hora |
| 429 | `espera_reenvio` | Menos de 30 s desde el último de ese canal, o desde el del correo si pide WhatsApp |
| 429 | `limite_whatsapp` | Más de `OTP_MAX_WHATSAPP_HORA` (2) por WhatsApp en una hora; el correo sigue |
| 429 | `limite_envios` | Más de 5 en una hora, sumando los dos canales |
| 502 | `envio_fallido` | El proveedor no lo aceptó. Trae `alternativa`; si falló el correo, WhatsApp está disponible ya |

Los 429 traen `reenviar_en` (segundos). Un código nuevo anula el anterior, sea del canal que sea: `otp/verificar/` lleva
`{canal, otp}` con el `canal` del último pedido.

#### Confirmación al invitado: qué significa `confirmacion`

`POST /api/respuestas/` guarda la respuesta y después, en la misma petición, envía la confirmación **por correo**. No hay
otro canal ni se puede elegir (`canal_confirmacion` se ignora).

| Valor | Significa |
|---|---|
| `{"canal": "correo", "enviada": true}` | Salió |
| `{"canal": "correo", "enviada": false}` | Se intentó y no salió |
| `null` | No se intentó: no tiene correo |

La respuesta del invitado **nunca** se pierde ni se revierte por un fallo de envío: el 201 llega igual.

#### Qué se rompe para la landing antigua (29/12/2026)

El sitio que atiende hoy `/i/<token>` no es compatible con este backend. **No desplegarlo en producción antes de adaptar
el sitio:** quien pida su código por WhatsApp no podría entrar.

1. **Pedir el código por WhatsApp de entrada** → 409 `requiere_correo`. Hay que pedirlo sin `canal` (o con `canal_otp`) y
   ofrecer WhatsApp solo cuando `alternativa` lo diga.
2. **El GET ya no trae `canal_preferido`**: usar `canal_otp`.
3. **El GET ya no trae `modo_formulario`**: el formulario pide siempre lo que digan `datos_faltantes_si_asiste` y
   `datos_opcionales`. Un sitio que solo los muestre con `modo_formulario: true` dejaría de pedirlos y el "sí" daría 400.
4. **`datos_faltantes_si_asiste` puede traer `correo` y `telefono`**, y el "sí" los exige (`errores.correo`,
   `errores.telefono`): hacen falta esos dos campos en el formulario.
5. **No se elige el medio de la confirmación**: quitar esa pregunta; `confirmacion.canal` es siempre `correo`.
6. **Errores nuevos al pedir el código**: 409 `requiere_correo`, 429 `limite_whatsapp` y `motivo` + `alternativa` en el 502.
7. **Quinceaños con enlace `uuid`**: su ruta es `/<uuid>/i/<token>` y todas las llamadas a `/api/invitacion/…` llevan
   `?evento=<uuid>` (ver "Enlaces de la invitación").

No cambian: la verificación del código, el permiso de un solo uso y sus 401, `/permiso/`, `/datos/`, el cuerpo de
`/respuestas/` en lo demás, los 404, los 410 ni el 409 por datos incompletos.

### Panel

| Método y ruta | Qué hace |
|---|---|
| `GET/POST /api/eventos/` | Quinceaños que ve quien llama, y alta de uno (ver "Eventos") |
| `GET/PATCH/DELETE /api/eventos/<id>/` | Detalle, edición y eliminación (lógica) de un quinceaños |
| `POST /api/eventos/<id>/desvincular/` | Separa al planner y al anfitrión eligiendo quién lo conserva (ver "Roles") |
| `POST /api/eventos/<id>/solicitar-desvinculacion/`, `/rechazar-desvinculacion/`, `/reportar-desvinculacion/` | El anfitrión pide separarse de su planner (ver "Solicitud de desvinculación") |
| `GET/POST /api/eventos/<id>/credencial/`, `POST …/credencial/rotar/`, `POST …/credencial/revocar/` | La credencial de API de su tarjeta; solo superadmin y administrador (ver "Tarjeta y credencial por quinceaños") |
| `POST /api/eventos/<id>/invitacion-web/` | Marca su tarjeta como publicada o retirada; solo superadmin y administrador |
| `GET/POST /api/invitados/` | Lista (solo activos, `?search=`) y registro |
| `GET/PATCH/DELETE /api/invitados/<id>/` | Detalle, edición y eliminación (lógica) |
| `POST /api/invitados/eliminar/` | Eliminación de varios: `{ "ids": [1, 2], "avisar"? }`; con `avisar` les avisa que su invitación se canceló |
| `GET /api/invitados/eliminados/`, `POST /api/invitados/restaurar/` | Ver y restaurar eliminados; solo superadmin y administrador (ver "Invitados eliminados") |
| `GET /api/invitados/exportar/` | Excel: DNI, NOMBRE, APELLIDO PATERNO, APELLIDO MATERNO, CORREO, TELEFONO, PASES EXTRA. Al superadmin (Prime Code) le agrega las columnas informativas: referencia, mesa, estado, pases, edad, alergias, mensaje, respuesta, consentimiento y tutor, datos faltantes, últimos envíos, ingreso, enlace, notas, origen y fechas (`exportacion_service.CATALOGO`; sin las de campos inactivos). Con `?columnas=` salen solo las elegidas y con `?estado=`, solo los de ese estado. Si sale PASES EXTRA, trae además la hoja "Balance" (ver "Exportación a Excel") |
| `GET /api/invitados/exportar/columnas/` | Columnas que quien llama puede elegir al exportar (ver "Exportación a Excel") |
| `POST /api/invitados/importar/` | Excel (`archivo`) o filas corregidas (`{filas}`); ver abajo |
| `POST /api/invitados/<id>/enviar-correo/` | Invitación por correo a un invitado (409 `sin_correo` si no tiene) |
| `POST /api/invitados/enviar-masivo-correo/` | Envío masivo por correo, por tandas (ver "Envíos a varios, por tandas") |
| `POST /api/invitados/pedir-datos/` | Pide por correo los datos que faltan, por tandas |
| `GET /api/envios/lotes/`, `POST /api/envios/lotes/<id>/continuar/` | Envíos a medias y su siguiente tanda |
| `GET/POST /api/invitados/<id>/invitacion-manual/` | Invitar a mano desde el WhatsApp de quien opera el panel (ver "Mensajes: correo primero") |
| `POST /api/invitados/<id>/enviar-waba/` y `/enviar-masivo-waba/` | Retiradas: 410 `canal_retirado` |
| `GET /api/envios/` | Historial de envíos (los últimos 100), con `invitado_nombre` e `invitado_referencia` |
| `GET/POST /api/invitados/<id>/mensajes/` | Chat de WhatsApp con el invitado. Apagado: 409 `chat_desactivado` |
| `GET/POST /api/invitados/token/<token>/` | Retirada: 410 `ruta_retirada` |
| `GET /api/invitados/<id>/inscripcion/` | Lo que debe pedir el formulario de inscripción manual |
| `PUT /api/invitados/<id>/acompanantes/` | Reemplaza la lista de acompañantes de un invitado (ver "Acompañantes") |
| `POST /api/invitados/<id>/inscribir/` | Inscripción manual: el anfitrión registra el "sí" por el invitado, sin código |
| `POST /api/invitados/<id>/cancelar/` y `/reactivar/` | Cancela la invitación (cierra su enlace) o la abre otra vez |
| `POST /api/invitados/avisar-datos/` | Envía a cada invitado sus datos actuales, por tandas |
| `GET/POST /api/mesas/` | Mesas del evento con su ocupación, y alta de una mesa (ver "Mesas") |
| `GET/PATCH/DELETE /api/mesas/<id>/` | Detalle, edición y eliminación de una mesa (sus invitados quedan sin mesa) |
| `POST /api/mesas/asignar/` | Sienta a varios invitados en una mesa, los mueve o les quita la mesa |
| `GET /api/asistencia/` | Todos los invitados con su ingreso al evento y el resumen de cuántos entraron (ver "Asistencia") |
| `POST /api/invitados/<id>/ingreso/` | Registra, corrige o deshace el ingreso de un invitado y de sus pases extra |
| `GET/POST /api/waba/config/`, `POST /api/waba/test/` | Credenciales de Meta (solo usuarios) |
| `GET/POST/DELETE /api/correo/config/`, `POST /api/correo/test/` | Credenciales de Mailtrap (solo usuarios) |
| `GET/PATCH/POST /api/configuracion/` | Campos activos y obligatorios, `faltantes`, y los datos del evento para el panel (ver abajo) |
| `POST /api/soporte/buscar-referencia/` | De una referencia (`KX7M-4F2K`) a su quinceaños e invitado, entre todos; solo superadmin y administrador (ver "Búsqueda de soporte") |
| `GET /api/status/` | Estado del sistema y estadísticas |
| `GET /api/salud/` | Healthcheck público: 503 si la base no responde o faltan migraciones (ver "Salud") |

**Datos del evento en `/api/configuracion/`** (09/12/2026). La respuesta de `GET` (y la de `PATCH`/`POST`) trae
claves de solo lectura, tomadas del evento de la petición (`?evento=<id>`, ver "Eventos"); si se envían, se
ignoran. Sin ningún evento visible responde 404 `sin_evento`. Las lee quien puede leer el endpoint: superadmin, administrador, el rol cliente y un `ClienteApi` con
`acceso=panel`.

| Clave | Tipo | Valor |
|---|---|---|
| `nombre_quinceanera` | string, nunca null ni vacío | `Evento.nombre_quinceanera` tal como está guardado (nombre completo, p. ej. "Amanda Claribel"; no hay campo corto). Con el nombre en blanco: "la quinceañera" (`NOMBRE_QUINCEANERA_DEFECTO`, el respaldo de los correos) |
| `fecha_evento` | string `YYYY-MM-DD` o null | `Evento.fecha` (la misma que `evento.fecha` en la invitación pública). null sin fecha; no hay fecha de respaldo |
| `zona_horaria` | string (IANA) | `Evento.zona_horaria` (p. ej. "America/Lima"; inválida, "America/Lima"). Es la zona en la que van `fecha_limite_respuesta` y la hora del texto del 410 |

### Fecha límite para responder la invitación (11/12/2026)

Una sola fecha y hora para todo el evento (`ConfiguracionPanel.fecha_limite_respuesta`, migración 0032; definición
única en `invitations/services/plazo_service.py`). Vacía = sin límite. Pasada esa hora se cierra toda respuesta
**pública** ("sí" y "no"); el panel no se cierra.

**A) Panel, `GET/PATCH/POST /api/configuracion/`.** Clave `fecha_limite_respuesta`: `null` o ISO 8601 siempre con el
desfase de la zona del evento, p. ej. `"2026-12-20T18:00:00-05:00"` (sin microsegundos), más `zona_horaria`
(arriba). El `PATCH` acepta `null`, un ISO con desfase (cualquiera: se guarda el instante y sale en la zona del
evento) o sin desfase (`"2026-12-20T18:00"`, que se interpreta en la zona del evento). Una fecha pasada se acepta (es
la forma de cerrar ya) y no se compara con la fecha del evento. Sin hora (`"2026-12-20"`), texto vacío, un número o
un formato inválido → 400:

```json
{"error": "Revisa la configuración.",
 "errores": {"fecha_limite_respuesta": ["Fecha y hora no válidas. Usa el formato AAAA-MM-DDTHH:MM, por ejemplo 2026-12-20T18:00."]},
 "fecha_limite_respuesta": ["…el mismo mensaje…"]}
```

Todo 400 de este endpoint trae ahora `error` y `errores`; los errores por campo siguen también en la raíz, como
antes. Permisos: los de siempre (escriben superadmin, administrador y `ClienteApi` `panel`; el rol cliente solo lee).

**B) Invitación pública.** `GET /api/invitacion/<token>/` y `datos_completos` (`otp/verificar/`, `…/datos/`) traen
`fecha_limite_respuesta` (mismo formato, o `null`) y `respuestas_cerradas` (bool: hay fecha y ya pasó, con la hora
del servidor). El GET sigue respondiendo 200 después de la fecha, para todos. Es distinto del 410 `invitacion_expirada`,
que cierra el enlace entero pasado el evento (ver "Eventos").

**C) `POST /api/respuestas/` con la fecha vencida** → 410, sea cual sea la respuesta ("sí" con formulario, "sí"
reutilizado, "no") o el estado del invitado. No guarda nada, no consume el permiso y no envía confirmación:

```json
{"motivo": "plazo_vencido",
 "error": "El plazo para responder esta invitación venció el domingo 20 de diciembre de 2026 a las 6:00 p. m.",
 "fecha_limite_respuesta": "2026-12-20T18:00:00-05:00"}
```

Orden de las comprobaciones: (1) permiso (401 `permiso_*`, sin cambios); (2) plazo (410), antes de revisar el
formulario, para no devolver un 400 a quien igual no puede responder; (3) formulario (400); y dentro del bloqueo de
la fila: (4) invitación cancelada (404), (5) permiso usado (401), (6) **plazo otra vez**, con la hora del momento de
escribir (un formulario que pasó el paso 2 justo antes de la hora no se guarda después), (7) "ya confirmada" (409) y
(8) datos incompletos (409 `datos_incompletos`). Así un confirmado que reenvía "sí" pasada la hora recibe el 410,
no el 409.

**D) `POST /api/invitacion/<token>/otp/`** con la fecha vencida y el invitado **sin respuesta vigente** (nunca
respondió o el panel la limpió) → el mismo 410, sin crear ni enviar código. Con respuesta vigente funciona como
siempre (ver su confirmación, completar datos). `otp/verificar/`, `permiso/` y `…/datos/` no cambian.

**E) El panel no se cierra.** Inscripción manual, `PATCH` de estado, limpiar / revertir /
restaurar respuesta, `simular-respuesta`, cancelar / reactivar y todos los envíos funcionan igual después de la
fecha.

### Inscripción manual desde el panel

Para el invitado que **no puede recibir el código** (no tiene su celular a mano, no usa correo): el anfitrión llena
en el panel el mismo formulario del "sí" que el invitado vería en su invitación. No se pide OTP ni permiso.

**Quién puede usarlo.** Superadmin, administrador y un cliente de la API con acceso `panel`. El rol `cliente` y un
cliente de la API con acceso `invitacion` reciben 403; sin Bearer, 401. Vale para los dos endpoints.

**`GET /api/invitados/<id>/inscripcion/`** → 200 siempre (los 409 los da el `POST`):

```json
{
  "invitado": {"nombres": "Beto", "ap_paterno": "Ruiz", "ap_materno": null},
  "campos": {"ap_paterno": true, "ap_materno": true, "alergias": true, "mensaje": false},
  "campos_obligatorios": {"alergias": true, "mensaje": false},
  "datos_faltantes_si_asiste": ["ap_materno"],
  "datos_opcionales": ["dni"],
  "edad_minima": 14,
  "inscripcion_registrada": false,
  "puede_inscribir": true
}
```

Son las mismas listas que usa la invitación pública (salvo `correo` y `telefono`, que aquí nunca aparecen), calculadas con lo que hoy diga Ajustes: `campos` (qué campos
están activos), `campos_obligatorios` (alergias y mensaje), `datos_faltantes_si_asiste` (vacíos y obligatorios: el
formulario debe pedirlos) y `datos_opcionales` (vacíos y no obligatorios: se ofrecen). `puede_inscribir` es `false`
si la invitación está cancelada o si ya está inscrito.

**`POST /api/invitados/<id>/inscribir/`**. Todos los valores van como texto, y solo los que tienen valor:

```json
{
  "edad": "34",
  "consentimiento": "on",
  "nombres": "María Elena",
  "ap_paterno": "Quispe",
  "ap_materno": "Rojas",
  "dni": "45678912",
  "alergias": "Mariscos",
  "mensaje": "¡Felices XV!",
  "avisar": true
}
```

| Campo | Regla |
|---|---|
| `edad` | Obligatoria, de 14 a 120 |
| `consentimiento` | Obligatorio y solo `"on"` (el invitado acepta el tratamiento de sus datos) |
| `nombres`, `ap_paterno` | Se guardan solo si el invitado no los tiene; si ya los tiene, se ignoran |
| `ap_materno` | Obligatorio u opcional según Ajustes. Se puede corregir; vacío conserva el guardado |
| `dni` | Obligatorio u opcional según Ajustes. Solo se guarda si el invitado no tiene documento |
| `alergias` (120), `mensaje` (150) | Según Ajustes: desactivado se ignora; activo y obligatorio se exige |
| `avisar` | Opcional. Con `true` se envía al invitado la confirmación con sus datos |
| `canal` | Opcional: `auto` o `correo`, sin diferencia: la confirmación sale por correo |
| `correo`, `telefono`, `tutor_*` | Se aceptan y se ignoran |

Siempre es un "sí" con formulario: nunca reutiliza una confirmación anterior, aunque exista.

**200**: `{"invitado": {…el invitado como en el detalle…}, "confirmacion": …}`. El invitado queda `confirmado` con
su pase de titular; los pases de acompañantes no se tocan. `confirmacion`:

| Valor | Significa |
|---|---|
| `null` | No se intentó enviar: no se pidió `avisar`, el invitado no tiene correo, o su invitación está anulada (el enlace no abriría) |
| `{"canal": "correo", "enviada": true, "error": null, "code": null}` | Salió |
| `{"canal": "correo", "enviada": false, "error": "Buzón lleno", "code": "422"}` | Se intentó y no salió. `code`: ver "Por qué no salió un correo" |

Un fallo de envío no revierte la inscripción: sigue siendo 200.

**400** `{"error": "Revisa los datos del formulario.", "errores": {"<campo>": ["…"]}}`. Las claves de `errores`
son los campos del formulario, y también `canal` si no es `auto` ni `correo` (con `motivo`, ver "Mensajes: correo
primero"). Nada se guarda.

**409** `{"motivo", "error"}`:

| `motivo` | Cuándo |
|---|---|
| `invitado_anonimizado` | Sus datos ya se retiraron (ver "Anonimizar a los invitados") |
| `cancelado` | La invitación está cancelada: hay que reactivarla antes |
| `ya_inscrito` | Ya está confirmado y su respuesta vigente es un "sí" con edad |

Sí se puede inscribir a quien respondió "no", a quien fue marcado confirmado a mano sin inscripción y a quien tiene
la invitación anulada.

**Menores de 14 años: no se inscriben por esta vía.** Con `edad` menor de 14 la respuesta es 400 con
`errores.edad`: "Los menores de 14 años no se pueden inscribir desde el panel: deben confirmar desde su invitación,
con la autorización de su madre, padre o tutor." Es una decisión del dueño: la Ley 29733 exige el consentimiento
del tutor de un menor de 14, y el anfitrión no puede marcarlo por él. Ese consentimiento solo se da en la
invitación pública, donde el tutor pasa por el código y deja sus datos. La invitación pública no cambió: sigue
aceptando menores con tutor.

**Qué queda registrado.** Una fila en el historial de respuestas, que pasa a ser la vigente, con
`verificado_por = "panel"` (las del invitado llevan `whatsapp` o `correo`), `registrado_por` (el usuario del panel
que la hizo; vacío si llamó un cliente de la API), su IP y su navegador. Es la evidencia de quién registró el
consentimiento. Además se anulan los códigos OTP y permisos pendientes del invitado.

**Correo al catering.** Si hay alergias y `CATERING_CORREO` está definido, el aviso al catering sale siempre, con
o sin `avisar`: no es un mensaje al invitado.

### Acompañantes

`PUT /api/invitados/<id>/acompanantes/` con `{"acompanantes": [{"id"?, "nombres"?, "apellidos"?, "dni"?,
"fecha_nacimiento"?}]}`. La lista es la que queda; todos los datos son opcionales. Responde 200 con el invitado, como en
el detalle. Puede quien tiene `permisos.gestionar_invitados`, también el anfitrión.

- Con `id` (el de cada elemento de `pases`) se edita; sin él se crea; quien existe y no viene se quita. `[]` los quita a
  todos. `numero` no identifica a nadie: al quitar a alguien no se renumera a los demás, pero ese número se reutiliza.
- Un campo ausente no cambia. `dni` y `fecha_nacimiento` se borran con `""` o null; `nombres` y `apellidos`, solo con `""`.
- Una fila sin datos es válida: un pase extra sin nombre. Si después la puerta corrige a menos sus ingresos, ese pase
  puede desaparecer (ver "Asistencia").
- El tope es `pases_asignados`, sea cual sea el estado. Bajar los pases del invitado no borra acompañantes: con sobrantes
  se puede editar y quitar, no añadir.
- No cambia `pases_asignados`, `pases_confirmados`, el estado, la respuesta ni el consentimiento. Limpiar la respuesta o
  volver a un "no" desde el historial sigue borrando a los acompañantes que no ingresaron.
- Si dos personas editan a la vez, queda lo que guardó la última.

En `pases`, `nombres` y `apellidos` salen null en el titular (los suyos están en el invitado) y en los acompañantes
registrados antes del 30/12/2026, que solo tienen `nombre_completo`. Reenviar esos null no cambia nada; para separar el
nombre hay que enviar los dos.

`dni`: 8 dígitos; con el DNI inactivo en Ajustes sale null y lo que llegue se ignora. Repetirlo no es un error.
`fecha_nacimiento`: `AAAA-MM-DD`, no futura; al cambiarla se recalcula `edad`.

| Error | Cuándo |
|---|---|
| 400 `{error, errores: {acompanantes: [{}, {"dni": ["…"]}]}}` | Datos no válidos: un objeto por fila enviada, en su orden (`{}` = sin error). Sin `errores` si no llegó una lista |
| 409 `invitado_anonimizado` | Sus datos ya se retiraron y alguna fila trae un dato además de `id`. Quitar acompañantes sí se puede |
| 409 `cancelado` | La invitación está cancelada |
| 409 `acompanante_no_encontrado` | Un `id` ya no existe o no es de este invitado: hay que volver a cargarlo |
| 409 `ingreso_registrado` | Falta en la lista alguien que ya ingresó. Sus datos sí se corrigen |
| 409 `excede_pases` | Más acompañantes que pases extra; trae `pases_asignados` |

La puerta registra cuántos pases extra entran, no quiénes: `ingreso_en` cae en los primeros libres.

### "Marcar como confirmado" exige la inscripción

Pasar a `estado = "confirmado"` a un invitado que **no está confirmado** y no tiene inscripción responde:

```json
{"motivo": "sin_inscripcion",
 "error": "Este invitado aún no tiene su inscripción: regístrala con «Inscribir» antes de marcarlo como confirmado."}
```

con estado **409**, y no guarda nada de lo enviado en esa petición. Aplica en dos sitios:

- `PATCH /api/invitados/<id>/` con `estado: "confirmado"`;
- `POST /api/invitados/` creando un invitado ya confirmado (no se crea).

"Tiene inscripción" significa que en su historial hay un "sí" con edad que todavía cuenta (del invitado o del
panel). No es retroactivo: editar a quien **ya está** confirmado sigue respondiendo 200 aunque no tenga inscripción
(el panel envía `estado` en cada edición). Si se limpia su respuesta, la exigencia vuelve. `simular-respuesta`
guarda el mensaje, pero solo confirma al invitado si tiene inscripción.

Claves nuevas, solo de lectura:

| Dónde | Clave | Significa |
|---|---|---|
| `/api/invitados/` (lista y detalle) | `inscripcion_registrada` | Hay un "sí" con edad que cuenta: se le puede marcar confirmado |
| `/api/invitados/` (lista y detalle) | `puede_inscribir` | No está cancelado, inscrito ni anonimizado: se puede mostrar "Inscribir" |
| `GET /api/invitados/<id>/respuestas/` | `registrado_por` | Nombre (o usuario) de quien hizo la inscripción manual; `null` en las respuestas del invitado |

En el historial, `verificado_por` puede valer ahora `panel`, además de `whatsapp` y `correo`.

### Corregir la edad de un confirmado

**`PATCH /api/invitados/<id>/` con `edad`** (entero de 1 a 120; junto con cualquier otro campo de la edición) → 200
con el invitado. Solo para quien está confirmado y su respuesta vigente es un "sí" con edad: lo dice la clave nueva
de solo lectura **`puede_editar_edad`** de `/api/invitados/` (lista y detalle). El panel muestra el campo "Edad" en
"Editar participante" solo con esa clave en `true`.

- No agrega una entrada al historial (pedido del dueño): cambia la `edad` de la respuesta vigente, la del invitado y
  la de su pase 1. Es la única escritura sobre una respuesta ya registrada; el valor anterior y quién la corrigió
  quedan solo en el log del servidor. "Revertir" o "Restaurar" esa respuesta devuelven la edad corregida.
- `respondido_en`, el consentimiento, `total_respuestas` y `puede_revertir` no cambian; no anula códigos ni permisos
  pendientes y no envía nada al invitado ni al catering.
- La misma edad que ya tiene, `edad: null` o no enviarla no hacen nada. Al crear (`POST /api/invitados/`) se ignora.
- Se decide con el estado guardado del invitado; un `estado` que llegue en la misma edición se aplica después, como
  el cambio manual de siempre.

| Status | Cuerpo | Cuándo |
|---|---|---|
| 400 | `{"edad": ["Ingresa una edad entre 1 y 120."]}` | Formato o rango |
| 400 | `{"edad": ["No se puede dejar en menos de 14 años: …"]}` | Menos de 14 y su confirmación no la autorizó un tutor (hay que limpiar su respuesta para que confirme de nuevo desde su invitación) |
| 409 | `{"motivo": "edad_no_editable", "error": …}` | No está confirmado con inscripción (pendiente, "no asistirá", cancelado, o confirmado a mano sin inscripción: se usa "Inscribir") |

Con un 400 o un 409 no se guarda nada de esa edición. Antes de este cambio un `PATCH` con `edad` la escribía
directo en el invitado y se perdía en la siguiente acción sobre el historial.

### Cancelar, reactivar y avisos al invitado

**`POST /api/invitados/<id>/cancelar/ {avisar?}`** → 200 `{"invitado": {…}, "aviso": … | null}`. Pone
`estado = "cancelado"` y cierra el enlace (la invitación pública responde 404). Conserva respuestas, pases y
acompañantes, y anula los códigos y permisos pendientes. 409 `ya_cancelado` o `ingreso_registrado` (ya entró a la
fiesta).

**`POST /api/invitados/<id>/reactivar/`** → 200 con el invitado: abre el enlace y devuelve el estado que tenía
antes de cancelar. No toca los pases. 409 `no_cancelado`.

Mientras está cancelado:

- un `PATCH` ignora `estado` y `activa` (solo `reactivar` lo trae de vuelta);
- la inscripción manual y las acciones del historial responden 409 `cancelado`;
- los envíos individuales responden 409 `{motivo: "cancelado"}`; los masivos, "pedir datos" y "avisar datos" lo
  dejan fuera (con `invitado_ids` se cuenta en `omitidos_cancelados`);
- una respuesta pública que llega con un permiso ya validado recibe 404.

**Avisos.** `avisar: true` al cancelar o al eliminar varios (`POST /api/invitados/eliminar/`) envía "tu invitación
fue cancelada"; `POST /api/invitados/avisar-datos/ {invitado_ids}` envía a cada uno sus datos actuales.
Salen solo por correo; quien no tiene cuenta en `omitidos_sin_contacto`. 400 `{error, invitado_ids}` si no es válido. El resultado
tiene siempre estas claves (a varios, además las de "Envíos a varios, por tandas"):

```json
{"total_procesados": 1, "enviados_exitosos": 1, "fallidos": 0, "omitidos_sin_contacto": 0,
 "omitidos_sin_invitacion": 0, "omitidos_cancelados": 0, "canal": "correo", "detalles": [ … ]}
```

- Salen después de guardar: un envío que falla cuenta en `fallidos` y no revierte la cancelación.
- No crean filas de envío (`Envio`).
- El aviso de cancelación solo va a quien recibió la invitación (por correo o a mano) o respondió (el resto: `omitidos_sin_invitacion`),
  nunca dos veces al mismo, y no lleva enlace.
- El aviso de datos enlaza a `/confirmar`, o a `/datos` si la invitación está bloqueada por datos incompletos; el
  documento va enmascarado.

**"Faltan datos" y conteos.** Un invitado cancelado no tiene aviso de "Faltan datos": `datos_faltantes: []` e
`invitacion_bloqueada: false`, y queda fuera de `?incompletos=1` (lista y exportación) y de los conteos `faltantes`
de la configuración. Lo mismo vale para quien está pendiente (se le pide todo al confirmar) y para quien dijo que
no asistirá; solo un invitado **confirmado** puede tener el aviso. Al reactivar, la regla vuelve a aplicarse. Una
invitación anulada (`activa = false`) con otro estado conserva su aviso. En `/api/status/` y en los totales del
chat, `total_invitados` no cuenta a los cancelados; la lista `/api/invitados/` y la exportación sin filtro sí los
incluyen.

### Eventos (29/12/2026)

Cada invitado, mesa, envío y configuración pertenece a un quinceaños (`Evento`). Reglas en
`invitations/services/eventos_service.py`; migraciones `0034_eventos_con_dueno` y `0035_datos_por_evento`.

**Qué evento usa cada petición del panel.** Todas aceptan `?evento=<id>`, también los `POST` (va en la URL, no en el
cuerpo):

| Caso | Respuesta |
|---|---|
| Con `?evento=<id>` visible | Trabaja con ese evento |
| Sin el parámetro y con un solo evento visible | Usa ese |
| Sin el parámetro y con varios visibles | 400 `evento_requerido` |
| Id inexistente, mal escrito o de un evento ajeno | 404 `evento_no_encontrado` |
| Quien llama no ve ningún evento | 404 `sin_evento` (`/api/status/` responde 200 con las estadísticas en cero) |

En las rutas con el id de un recurso (`/invitados/<id>/…`, `/envios/lotes/<id>/…`, `/mesas/<id>/`) el parámetro
es opcional: sin él se busca entre todos los eventos visibles; con él, un recurso de otro evento es 404. En las
acciones con listas (`ids`, `invitado_ids`) los ids de otro evento se ignoran, salvo al sentar en una mesa: 400
`invitados_no_encontrados`. La importación busca repetidos solo dentro del evento.

**Quién ve qué** (`eventos_visibles`): superadmin, administrador y un `ClienteApi` con acceso `panel`, todos; planner, los
que organiza; anfitrión, el suyo. El rol anterior `cliente` ve el más antiguo mientras no tenga dueño. Qué puede hacer
cada uno: ver "Roles".

**`GET /api/eventos/`** → 200, lista (el más reciente primero). **`POST`** → 201. **`PATCH /<id>/`** → 200.
**`DELETE /<id>/`** → 204, con o sin datos: ver "Eliminar y restaurar".
Error de validación: 400 `{error, errores: {campo: [...]}}`.

| Clave | Tipo | Notas |
|---|---|---|
| `id` | entero | |
| `nombre_quinceanera` | texto | Obligatorio, máximo 150 |
| `fecha` / `hora` | `YYYY-MM-DD` / `HH:MM[:SS]` o null | |
| `zona_horaria` | IANA | Por defecto `America/Lima` |
| `lugar_nombre`, `lugar_direccion`, `lugar_maps_url`, `codigo_vestimenta` | texto | Máximo 150, 255, 500 (URL válida; si no lo es, "Ingresa una URL válida.") y 150. Pueden ir vacíos |
| `nombre_completo_quinceanera`, `padres`, `padrinos`, `lugar_referencia`, `lugar_referencia_maps_url` | texto | Máximo 150, 500, 500, 255 y 500 (URL válida, mismo mensaje). Texto libre; `padres` y `padrinos` admiten saltos de línea. Pueden ir vacíos (`""`, no null) |
| `regalo_modo` | `ninguno` \| `opcional` \| `obligatorio` | Por defecto `opcional`, que por sí solo no muestra nada (ver "Contenido adicional de la tarjeta") |
| `regalo_texto`, `yape_titular` | texto | Máximo 1000 y 150. Pueden ir vacíos |
| `yape_numero` | texto | Celular del Perú: 9 dígitos que empiezan en 9. Acepta `+51`, espacios y guiones; se guarda y se devuelve sin ellos. Un `yape_titular` sin número: 400 en `yape_numero` |
| `estado` | `activo` \| `finalizado` | Por defecto `activo`. No depende de la fecha |
| `planner`, `anfitrion` | `{id, name}` o null | Solo lectura; si se envían, se ignoran |
| `planner_id`, `anfitrion_id` | id o null | Solo de entrada: cambian a los de arriba (ver "Roles") |
| `invitacion_expira_en`, `invitacion_expirada` | ISO con desfase o null, bool | Solo lectura. Las 23:59:59 de `fecha`, en su zona; null y false sin fecha. No dependen de `estado` |
| `uuid_publico` | UUID | Solo lectura. Va en los enlaces de los invitados; nunca cambia |
| `referencia` | texto | Solo lectura (si se envía, se ignora). 4 caracteres para soporte; no es una credencial (ver "Referencia corta") |
| `formato_enlace` | `token` \| `uuid` | Solo lectura. Ver "Enlaces de la invitación" |
| `invitacion_web` | `sin_tarjeta` \| `publicada` \| `retirada` | Solo lectura aquí: se cambia con `POST /api/eventos/<id>/invitacion-web/` |
| `enlace_disponible` | bool | Solo lectura. Si sus enlaces abren. En false no se puede invitar: 409 `enlace_no_disponible` (ver "Tarjeta y credencial por quinceaños") |
| `permisos` | objeto de bool | Solo lectura. Lo que puede quien llama en ese evento (ver "Roles") |
| `total_invitados` | entero | Solo lectura, sin los eliminados |
| `creado_en`, `actualizado_en` | fecha y hora | Solo lectura |

Un planner tiene como máximo `EVENTOS_POR_PLANNER` (5) eventos, activos o finalizados: crear o recibir uno más da 409
`limite_eventos`. Finalizar no libera lugar; eliminar el evento o quitárselo (`planner_id`), sí. Reabrir no revisa el cupo. Un anfitrión tiene un solo evento (409 `anfitrion_con_evento`), también si está finalizado.

**La invitación expira** al terminar el día del evento (23:59:59 en su zona; `plazo_service.expiracion`, con
`MARGEN_DE_EXPIRACION` en cero). El ingreso en la puerta no depende del enlace. `vence` de un invitado (se escribe con
`PATCH /api/invitados/<id>/`, quien pueda editar invitados) es el cierre de su enlace y reemplaza a esa fecha, sea
anterior o posterior. Pasada la hora, las rutas públicas de la invitación (`/api/invitacion/<token>/…` y `POST /api/respuestas/`) responden 410 `{"error": "La invitación ya venció.", "motivo": "invitacion_expirada"}`. El panel no se cierra.
Finalizar un evento es solo una etiqueta: no cierra sus invitaciones, no impide editarlo ni libera cupo.

**La fecha límite para responder** (`fecha_limite_respuesta` de `/api/configuracion/`) es otra cosa: cierra las respuestas,
no el enlace, y solo tiene efecto si es anterior a la expiración.

`/api/configuracion/` es la del evento elegido. Siguen siendo globales las credenciales de WhatsApp y de correo, las
plantillas y las imágenes de cabecera.

### Eliminar y restaurar un quinceaños (29/12/2026)

Borrado lógico (pedido del dueño): nada se borra, tampoco si está vacío. Reglas en `eventos_service.eliminar` y
`restaurar`; migración `0038_evento_borrado_logico`. Elimina quien puede editarlo, aunque la
fiesta no haya pasado, salvo el planner con una solicitud de desvinculación viva (ver "Solicitud de desvinculación"); los eliminados solo los ven y restauran superadmin y administrador.

- Para todos, equipo incluido, el evento y sus recursos responden 404 y desaparecen de las listas. `Evento.objects` no lo
  ve; `Evento.todos`, sí. Código nuevo que parta de `Invitado` sin pasar por el evento debe tenerlo en cuenta.
- Deja de contar para el cupo de su planner. Su anfitrión queda libre; quién era queda en `anfitrion_al_eliminar`.
- Los enlaces de sus invitados dan el mismo 404 que un token inexistente, y vuelven a abrir al restaurarlo.
- Nada sale de él: `salida.bloqueo_de_salida` se consulta antes de cada mensaje. Si se elimina a mitad de un lote, el
  resto sale como fallido con `code: "EVENTO_ELIMINADO"` y sin `Envio`. Un mensaje nuevo tiene que consultarlo también.

**`GET /api/eventos/eliminados/`** → 200, del más reciente al más antiguo: `{id, uuid_publico, referencia, nombre_quinceanera, fecha,
estado, total_invitados, planner, anfitrion, eliminado_en, eliminado_por}`. `anfitrion` es el que tenía; `eliminado_por`,
null si fue una aplicación.

**`POST /api/eventos/<id>/restaurar/`** `{planner_id?, anfitrion_id?}` → 200 el evento. Lo que no se envía vuelve como
estaba; null lo deja sin esa persona. Un error no cambia nada:

| Caso | Respuesta |
|---|---|
| La persona enviada no existe, no tiene ese rol o está desactivada | 400 `errores.<campo>` |
| La que tenía está desactivada o cambió de rol | 409 `planner_no_disponible` \| `anfitrion_no_disponible` |
| El planner ya tiene su máximo | 409 `limite_eventos` |
| El anfitrión ya tiene otro evento | 409 `anfitrion_con_evento` |
| No existe o no está eliminado | 404 `evento_no_encontrado` |

Eliminarlo no quita los datos personales de sus invitados: eso lo hace, 30 días después de la fiesta, la anonimización
(ver "Anonimizar a los invitados"). Un quinceaños sin fecha no entra en ella.

**No volver al código anterior** después de haber eliminado un evento: ese código no conoce `eliminado_en`, lo mostraría
como vigente y sus enlaces abrirían.

### Enlaces de la invitación (29/12/2026)

Los arma solo el backend (`enlaces.py`), con el dominio de `INVITACION_BASE_URL` y según `Evento.formato_enlace`
(migración `0037_enlace_por_evento`):

| `formato_enlace` | Enlace | Qué eventos |
|---|---|---|
| `token` | `/i/<token>` | Los que existían al migrar: sus enlaces ya se enviaron |
| `uuid` | `/<uuid_publico>/i/<token>` | Los que se crean con `POST /api/eventos/` |

Los derivados agregan `/confirmar` o `/datos`. El formato no se cambia por la API. `enlace_invitacion` viene en toda
respuesta que devuelve un invitado y en el Excel; el `base_url` que se envíe se ignora.
El token es el mismo de siempre y sigue siendo el secreto: el UUID es público y ningún endpoint devuelve nada solo con él.

**API pública:** las rutas `/api/invitacion/<token>/…` aceptan `?evento=<uuid_publico>`. Si no es el evento de ese
invitado, 404, igual que un token inexistente. En un evento `uuid` es obligatorio: así el sitio de `/i/<token>`, que
lleva datos fijos de una familia, no abre la invitación de otra. `POST /api/respuestas/` no lo lleva.

**Para invitar desde un evento `uuid`** su tarjeta tiene que estar publicada (sección siguiente).

- Solo si algún día se vuelve a invitar por la API de WhatsApp (hoy ninguna plantilla con enlace se envía): plantillas
  nuevas aprobadas por Meta. La URL del botón queda fija al aprobarlas, y las actuales dicen
  `https://www.xvals.net/i/{{1}}`: el texto llevaría el enlace correcto y el botón, uno que da "no se encontró". Hacen
  falta la de invitación, las dos de confirmación y `datos_actualizados_xv`, con el botón `https://www.xvals.net/{{1}}` y
  `{{1}}` = `<uuid>/i/<token>` (más `/confirmar` o `/datos`), y el cambio que mande ese valor.

**Quién tiene el token** abre los datos enmascarados y puede pedir el código, que llega al contacto del invitado. El panel
entrega el token a todos los roles que ven al invitado, también al `cliente` de solo lectura.

### Tarjeta y credencial por quinceaños (30/12/2026)

Las invitaciones públicas vivirán en un proyecto estático aparte (`invitaciones.xvals.net`), con la tarjeta de cada
quinceaños en su carpeta. Cada tarjeta usa la credencial de su quinceaños. Migración `0044_credencial_por_evento`;
`credencial_service.py`, `enlaces.py`.

**La credencial es pública.** La tarjeta es estática: cualquiera puede leer su AUTH TOKEN y su SECRET TOKEN en el navegador.
Lo que protege los datos es que solo alcanza a un quinceaños, más el token del invitado, el código y los límites. Es un
`ClienteApi` con acceso `invitacion` y `evento`; la base impide que una credencial de evento tenga acceso `panel`.

Las cuatro rutas son de superadmin y administrador (`permisos.gestionar_credencial`); los demás, 403 `sin_permiso`:

| Ruta | Respuesta | 409 |
|---|---|---|
| `GET /api/eventos/<id>/credencial/` | 200 `{credencial}` (null si nunca se generó) | |
| `POST /api/eventos/<id>/credencial/` | 201 `{credencial, secret_token}` | `credencial_existente` |
| `POST /api/eventos/<id>/credencial/rotar/` | 200 `{credencial, secret_token}`: mismo AUTH, otro SECRET | `sin_credencial` |
| `POST /api/eventos/<id>/credencial/revocar/` | 200 `{credencial}`, con `activa: false` | `sin_credencial` |

- `credencial`: `{auth_token, activa, creada_en, rotada_en, ultimo_uso}`. `secret_token` solo viene al generar y al rotar: no
  se puede volver a ver.
- **Rotar o revocar deja sin servicio a la tarjeta publicada** hasta que se despliegue con el par nuevo. Revocada, se genera
  otra con otro AUTH.
- Con ella, `/api/invitacion/<token>/…` responde a un invitado de otro quinceaños el mismo 404 que a un token inexistente.
  `?evento=<uuid>` sigue siendo obligatorio en los eventos `uuid`. No abre ninguna ruta del panel.
- Eliminar el quinceaños no la toca: se puede canjear, pero toda llamada da 404. Al restaurarlo vuelve a servir la misma.
- Las credenciales globales (`manage.py cliente_api crear`) siguen igual y alcanzan a todos los eventos.
- Volver al código anterior a la 0044 convierte estas credenciales en globales: revocarlas antes.

**`GET /api/tarjeta/`**, con el Bearer de la credencial de un quinceaños:

```json
{"uuid_publico": "…", "invitacion_web": "publicada",
 "evento": {"nombre_quinceanera": "Lía", "fecha": "2027-05-01", "hora": "20:00:00", "zona_horaria": "America/Lima",
            "codigo_vestimenta": "Elegante"}}
```

`evento` es null si está `retirada`. 404 si el quinceaños se eliminó; 403 `credencial_sin_evento` con una credencial global o un
usuario. **No trae el lugar a propósito**: lo puede leer quien no está invitado, y es la fiesta de una menor. El lugar viene en
`evento` de `GET /api/invitacion/<token>/`. Tampoco trae el contenido adicional ni el regalo.

**Contenido adicional de la tarjeta** (31/12/2026, migración `0045_contenido_de_la_tarjeta`). Todo es opcional. Se edita con
`PATCH /api/eventos/<id>/`, por quien ya edita el quinceaños: el equipo, su planner y el anfitrión solo si no hay planner.

| Qué | Dónde le llega al invitado | Si viene null |
|---|---|---|
| `nombre_completo_quinceanera` | `evento` de `GET /invitacion/<token>/` | Usar `nombre_quinceanera` |
| `padres`, `padrinos` (texto libre, con saltos de línea) | Igual | Ocultar esa sección |
| `lugar_referencia`, `lugar_referencia_maps_url` | Igual. Cada una puede venir sin la otra | Ocultar esa parte |
| `regalo`: `{modo, texto, yape_titular, yape_numero}` | Solo tras verificar el código: `otp/verificar/` y `datos/`, junto a `pases_extra` | Ocultar la sección |

- El regalo va tras el código porque el enlace se reenvía y lleva un número de Yape. Quien no puede pedir el código (plazo
  vencido y sin respuesta) no lo ve.
- `regalo` es null si `regalo_modo` es `ninguno` o si no hay texto ni número, aunque el modo diga `opcional`: es el valor con que
  nace y nadie lo eligió. Dentro, `texto`, `yape_titular` y `yape_numero` también pueden ser null; siempre viene texto o número.
- Cambiar el número deja una línea en el log con quién lo hizo, sin el número.

**Estado de la invitación web** (`invitacion_web`). No cambia solo ni caduca. `POST /api/eventos/<id>/invitacion-web/ {estado}` →
200 el evento; 400 `errores.estado`. Superadmin y administrador (`permisos.gestionar_invitacion_web`), de cualquier estado a
cualquier otro.

| Estado | Cuándo se marca | API pública de sus invitados | `enlace_disponible` |
|---|---|---|---|
| `sin_tarjeta` | Así nace | Funciona, para poder probar la tarjeta | false (true si el formato es `token`: su sitio es otro) |
| `publicada` | El pull request se fusionó y se desplegó | Funciona | true |
| `retirada` | El equipo lo decide | 410 `invitacion_retirada` en todas las rutas | false |

El 410 `invitacion_retirada` va después del 404 (no existe, cancelada, evento eliminado) y antes de `invitacion_expirada`.

**Con `enlace_disponible` en false no se invita.** Responden 409 `{motivo: "enlace_no_disponible", error}` sin enviar ni guardar
nada: `enviar-correo/`, `enviar-masivo-correo/`, `pedir-datos/`, `avisar-datos/` e `invitacion-manual/` (`GET` y `POST`). Si se retira
con un envío a medias, la siguiente tanda trae ese motivo en `detenido`: los que faltan siguen pendientes y salen si se vuelve
a publicar. Siguen saliendo el código, la confirmación y el aviso de cancelación. Antes salían correos con un enlace roto.

**Límites.** Las rutas públicas comparten 30 peticiones por minuto por IP (`THROTTLE_INVITACION`); canjear la credencial
(`/auth/token`) tiene su propio contador, `THROTTLE_CREDENCIAL`, que sin variable vale lo mismo; ya no gasta el del login. No hay límite por credencial: siendo pública,
cualquiera podría agotarlo y dejar sin invitación a todos los invitados de ese quinceaños.

#### Guía para construir una tarjeta

La API es `https://api.xvals.net/api` (QA: `https://qa-api.xvals.net/api`). La página se abre en `/<uuid_publico>/i/<token>` y también
en `…/confirmar` y `…/datos`. `<token>` es el secreto del invitado. Todo va y vuelve en JSON.

1. **Bearer.** `POST /auth/token {auth_token, secret_token}` → `{access_token, expira_en}`. Dura `expira_en` segundos: guardarlo en
   `sessionStorage` y reutilizarlo, no pedir uno por llamada. Con 401 en otra llamada, pedir uno nuevo una sola vez.
2. **Estado, opcional.** `GET /tarjeta/`. Con `retirada`, mostrar la página genérica.
3. **Invitación.** `GET /invitacion/<token>/?evento=<uuid>` → nombre, contactos enmascarados, `evento` (con el lugar, la referencia, padres y padrinos) y qué pide el
   formulario: `campos`, `campos_obligatorios`, `datos_faltantes_si_asiste`, `datos_opcionales`, `canal_otp`, `bloqueada`,
   `respuestas_cerradas`. No escribir esas reglas en la tarjeta: cambian por quinceaños.
4. **Código.** `POST /invitacion/<token>/otp/?evento=<uuid> {}`. Ofrecer WhatsApp solo cuando lo diga `alternativa`.
5. **Verificar.** `POST /invitacion/<token>/otp/verificar/?evento=<uuid> {canal, otp}`, con el `canal` que devolvió el paso 4 →
   `token` (el permiso), `expira_en` y los datos completos, con `regalo` (null = no mostrar la sección).
6. **Responder.** `POST /respuestas/` con `Authorization: Bearer <permiso>`, no el de la credencial, y sin `?evento=`:
   `{codigo: <token del invitado>, asistencia: "si" | "no", …}`. Campos, todos como texto: `edad`, `consentimiento` (`on` desde los
   14 años; `tutor` antes, con `tutor_nombre`, `tutor_dni` y `tutor_parentesco`: `Madre`, `Padre` o `Tutor legal`), `alergias`, `mensaje`
   y los de `datos_faltantes_si_asiste` y `datos_opcionales`. El permiso sirve para una sola respuesta.
7. **Completar datos** (`…/datos`): `POST /invitacion/<token>/datos/?evento=<uuid>`, también con el permiso, que no se gasta.

| Respuesta | Qué mostrar |
|---|---|
| 404, 410 `invitacion_retirada` | Página genérica, sin decir cuál de los casos es |
| 410 `invitacion_expirada` | La invitación ya venció |
| 410 `plazo_vencido` | El `error` de la respuesta: ya no se puede responder |
| 401 con `pedir_otp: true` | Volver a pedir el código |
| 400 con `errores` | Cada mensaje junto a su campo |
| 409 | El `error`; con `motivo: "datos_incompletos"`, llevar a completar datos |
| 429 | Esperar `reenviar_en` segundos (`reintentar_en` en `/auth/token`) |
| 502 `envio_fallido` | El `error`, y WhatsApp si viene `alternativa` |

**Nunca:**

- Escribir en los archivos el lugar, la dirección, el mapa, la referencia, los padres, los padrinos o el Yape. Cualquiera con la ruta los leería sin ser invitado: se muestran
  solo con lo que devuelve `GET /invitacion/<token>/`. El regalo, con lo que devuelve la verificación. Lo mismo con nombres, correos o celulares de invitados.
- Guardar el código, el permiso o los datos del invitado en `localStorage`, `sessionStorage`, cookies o la URL: solo en memoria.
  Todas las tarjetas comparten dominio, así que una puede leer lo que otra guardó.
- Enviar datos o el token del invitado a otro servidor: ni analítica, ni registro de errores, ni formularios de terceros.
- Cargar scripts de terceros. Tipografías e imágenes, dentro de la carpeta.
- Insertar como HTML un texto que viene de la API: siempre como texto.
- Usar una credencial global, una del panel o la de otro quinceaños.

**Revisión del equipo antes de aprobar un pull request:**

- [ ] Sin lugar, dirección, mapa, padres, padrinos, Yape ni datos personales en los archivos (también en imágenes y sus metadatos).
- [ ] Sin scripts ni rastreadores de terceros, ni código ofuscado o minificado que no se pueda leer.
- [ ] Las únicas llamadas de red van a la API de XVals.
- [ ] Códigos, permisos y datos del invitado solo en memoria.
- [ ] La credencial es la de ese quinceaños y ese entorno (`GET /tarjeta/` devuelve su `uuid_publico`).
- [ ] El pull request solo toca su carpeta.

**Probar en local.** Contra QA, con un quinceaños de prueba e invitados inventados cuyo correo sea del propio desarrollador, y
la credencial de ese evento en QA. Sin tocar CORS: el servidor de desarrollo hace de intermediario y el navegador solo habla
con localhost. Con Vite, y la API en `/api`:

```js
server: { proxy: { '/api': { target: 'https://qa-api.xvals.net', changeOrigin: true } } }
```

**Variables en Railway** para `invitaciones.xvals.net`:

| Variable | Producción | QA |
|---|---|---|
| `CORS_ALLOWED_ORIGINS` | Agregar `https://invitaciones.xvals.net` a los que ya tiene | Agregar el dominio de QA del sitio, si lo hay |
| `CORS_ALLOW_ALL_ORIGINS` | `False` | `False` |
| `INVITACION_BASE_URL` | `https://invitaciones.xvals.net`, cuando el sitio ya atienda enlaces | El dominio de QA del sitio |
| `THROTTLE_CREDENCIAL` | Opcional: sin ella vale lo que `THROTTLE_INVITACION` (30/min) | Igual |

Nunca poner `localhost` en los orígenes de producción. `INVITACION_BASE_URL` es una sola: al cambiarla, los mensajes nuevos de los
quinceaños de formato `token` también apuntan al dominio nuevo; los ya enviados conservan el anterior.

### Invitados eliminados (30/12/2026)

Pedido del dueño; `eliminados_service.py`, migración `0043_quien_elimino_invitado`. Solo superadmin y administrador
(`permisos.restaurar_invitados` del evento); los demás roles y toda aplicación, 403. Las dos rutas usan `?evento=<id>`; con el
evento eliminado dan 404 `evento_no_encontrado` (se restaura primero) y con uno finalizado funcionan igual.

**`GET /api/invitados/eliminados/`** → 200 `{total, invitados}`, del más reciente al más antiguo. Trae hasta 2000; `total` los
cuenta todos. Cada uno: `{id, referencia, nombre_completo, correo, telefono, tipo_doc, documento, estado, activa, anonimizado, pases_asignados,
eliminado_en, eliminado_por, eliminado_por_tipo, mesa_anterior, aviso_cancelacion}`.

- `eliminado_por_tipo`: `usuario` (con `eliminado_por: {id, name}`), `aplicacion` o `desconocido` (eliminado antes de esta
  migración); en los dos últimos, `eliminado_por` es null.
- `mesa_anterior`: el número de la mesa que tenía, o null si no tenía o no se sabe.
- `aviso_cancelacion`, si el invitado cree que su invitación se canceló por un aviso enviado al eliminarlo: `enviado`, `dudoso`
  (pudo llegar), `pendiente` (espera en un lote a medias) o null (no salió, o después se le volvió a invitar). Cuenta también
  el de una eliminación anterior. El de `cancelar/` a uno solo no queda registrado: se nota en `estado: "cancelado"`.
- Con el documento inactivo en Ajustes, `tipo_doc` y `documento` salen null.

**`POST /api/invitados/restaurar/`** `{ids, confirmar_duplicado?}` → 200, aunque alguno no entre. Hasta 2000 (400 `errores.ids`):

- `restaurados`: `{id, nombre_completo, estado, mesa_anterior, aviso_cancelacion, envios_pendientes}`. `envios_pendientes`: los
  envíos a medias que lo incluyen (`invitacion`, `pedir_datos`, `avisar_datos`); le llegarán si alguien los continúa.
- `no_restaurados`: `{id, nombre_completo, motivo, error, duplicados}`. `motivo`: `posible_duplicado`, `no_eliminado` (ya está
  activo) o `no_encontrado` (no existe o es de otro evento).
- `posible_duplicado`: ya hay otro con los mismos nombres, apellidos, correo y celular (`coincide: "datos"`) o el mismo
  documento, si está activo en Ajustes (`"documento"`). `duplicados`: `[{id, nombre, coincide}]`. Se comparan también entre sí.
  Con `confirmar_duplicado: true` entran igual. Un anonimizado no se compara con nadie.

Vuelve con sus datos, estado, respuestas, pases y acompañantes, **sin mesa**, y se borra el rastro de la eliminación (quién lo
restauró queda en el log). Su enlace abre otra vez con el mismo token; los códigos y permisos de antes no sirven. No sale ningún
correo, y si el aviso de cancelación aún esperaba en un lote, ya no sale. Un lote terminado no se reabre.

Solo `restaurar/` lo devuelve: guardar una edición (`PATCH /api/invitados/<id>/`) de quien otro acaba de eliminar da 404 y no
guarda nada (igual cualquier otra acción sobre él, y su respuesta pública, que no gasta el permiso), y la importación con `modo=completar` lo cuenta en `omitidos`.

### Referencia corta (31/12/2026)

Pedido del dueño: nombrar una invitación en soporte ("la KX7M-4F2K no abre") sin dictar su token. Tienen `referencia` el
quinceaños (`KX7M`) y el invitado (`4F2K`); la combinada `<evento>-<invitado>` no se guarda (`Invitado.referencia_soporte`). Código:
`ConReferencia` en `api/models.py`; migración `0047_referencia_corta`.

- **No es una credencial.** Ninguna ruta, pública ni del panel, la acepta para abrir ni autorizar nada: solo se muestra y se
  busca dentro del panel, ya autenticado. Una ruta nueva tampoco debe aceptarla: con 4 caracteres se adivina probando. La
  única que busca en todos los quinceaños es la de soporte (abajo), con límite y registro.
- **Forma:** 4 caracteres en mayúsculas de `23456789BCDFGHJKMNPQRSTVWXYZ` (sin 0/O ni 1/I/L, que se confunden, ni vocales, para
  que no forme palabras). La del quinceaños es única entre todos y la del invitado, dentro de su quinceaños; cuentan los
  eliminados.
- **En la API:** `referencia: string`, siempre presente en `/api/eventos/` e `/api/invitados/` (lista, detalle y toda acción
  que devuelve al quinceaños o al invitado) y en sus listas de eliminados. Es de solo lectura: si llega en un alta o un
  `PATCH`, se ignora. La del invitado sale también en cada fila de asistencia (`GET /api/asistencia/` y `POST …/ingreso/`) y,
  como `invitado_referencia`, en `GET /api/envios/`.
- **El invitado ve la suya** (pedido del dueño, 01/01/2027): `referencia_soporte`, la completa, en `GET /api/invitacion/<token>/`. No sale
  en los correos, en WhatsApp ni en `GET /api/tarjeta/`.
- **Búsqueda:** `?search=` de `/api/invitados/` y de `/api/invitados/exportar/` encuentra la del invitado entera, en mayúsculas o minúsculas.
  Un trozo no: "98" traería a cualquiera que la tenga con esas cifras.
  La combinada tampoco. `/api/eventos/` no tiene búsqueda.
- **Excel:** columna informativa `referencia` (REFERENCIA) con la completa, `KX7M-4F2K` (vacía si falta una de las dos); solo para el superadmin y sin marcar por defecto. La importación la ignora.
- La conservan restaurar y anonimizar. Crear a mano e importar generan una nueva. La pone `Invitado.save()`, y si choca con
  otra prueba de nuevo; `bulk_create` no pasa por ahí.
- La migración se la pone a todos los que ya existen. Sale `""` solo en quien creó la versión anterior del código mientras se
  desplegaba esta; la recibe la próxima vez que se guarde (editarlo en el panel basta). Volver a `0046` las borra, y al
  aplicar otra vez `0047` salen distintas.

#### Búsqueda de soporte (01/01/2027)

Pedido del dueño: el invitado dicta la referencia que ve en su invitación y soporte llega a él sin saber de qué quinceaños es.
Código: `soporte_service.py`, `invitations/views/soporte.py`; migración `0048_busqueda_soporte`.

`POST /api/soporte/buscar-referencia/ {"referencia": "KX7M-4F2K"}`, sin `?evento=` → 200:

```json
{"referencia": "KX7M-4F2K",
 "evento": {"id": 12, "referencia": "KX7M", "nombre_quinceanera": "Amanda Claribel", "fecha": "2027-05-08", "eliminado": false},
 "invitado": {"id": 40, "referencia": "4F2K", "nombre_completo": "Ana Ruiz Soto", "eliminado": false, "anonimizado": false}}
```

- Solo superadmin y administrador con su usuario. Los demás roles y cualquier credencial de API → 403; sin Bearer → 401, también
  con `API_REQUIERE_TOKEN=False`.
- Coincidencia entera, en mayúsculas o minúsculas; sobran los espacios y el guion puede faltar o ser largo. Solo los 4 caracteres
  del quinceaños → `invitado: null`. Los 4 del invitado solos no sirven: se repiten entre quinceaños.
- `fecha` puede ser null. `nombre_completo` es `""` si aún no tiene nombre, y `Invitado anonimizado` si sus datos se retiraron.
- Los eliminados salen con `eliminado: true`. Si se eliminó el quinceaños, la marca está en `evento`, no en cada invitado.
- Nunca lleva el token, el enlace, el correo, el celular ni una credencial.

| Código | Cuándo |
|---|---|
| 400 `errores.referencia` | No tiene la forma de una referencia entera. No se busca ni se registra, pero gasta el límite |
| 404 `referencia_no_encontrada` | Nada con esa referencia. Igual si no existe el quinceaños que si no existe el invitado |
| 429 `demasiadas_solicitudes` | Pasó de `THROTTLE_SOPORTE` (60 por hora **por usuario**). Trae `reintentar_en` y `Retry-After`; deja una línea en el log |

Cada búsqueda deja una fila en `busqueda_soporte` (`BusquedaSoporte`: usuario, referencia, si encontró, cuándo), también la que no
encuentra nada; si no se puede guardar, no hay respuesta. No hay pantalla ni ruta para leerla: se consulta en la base. Un usuario
con búsquedas no se puede borrar desde el admin de Django (se desactiva).

### Anonimizar a los invitados (31/12/2026)

Pedido del dueño: la política de privacidad del sitio promete eliminar o anonimizar los datos 30 días después del evento.
`anonimizacion_service.py`, migración `0046_invitado_anonimizado`. **Se corre a mano**; no hay tarea programada.

```powershell
python manage.py anonimizar_invitados                        # simulación: solo dice qué haría
python manage.py anonimizar_invitados --evento 12            # lo mismo, de un solo quinceaños
python manage.py anonimizar_invitados --evento 12 --aplicar  # lo hace. No se puede deshacer
```

Procedimiento: copia de seguridad si se quiere conservar algo, simulación, revisar los ids y las cantidades, `--aplicar`.
Contra producción pide confirmación también al simular (ver "Entornos"). La salida no lleva nombres ni contactos.

**A quién.** A los invitados de los quinceaños que pasaron hace más de 30 días, contados en la zona horaria del evento: la
fiesta del 20/12/2026 entra desde el 20/01/2027 a las 00:00. También los invitados eliminados del panel (la simulación los
cuenta aparte) y los de quinceaños eliminados (salen como `ELIMINADO`). No se tocan los quinceaños sin fecha, que se listan,
ni los anfitriones, planners y usuarios del equipo.

| Dato | Cómo queda |
|---|---|
| `nombres` | `Invitado anonimizado`; en un acompañante con datos, `Acompañante anonimizado` |
| Apellidos, correo, celular, documento, notas internas, alergias, mensaje | `""` |
| Fecha de nacimiento (invitado y acompañantes) | null |
| Tutor: nombre, DNI, parentesco (también en el historial de respuestas) | `""` |
| Historial: IP y navegador del invitado | null y `""`. En la inscripción manual se quedan: son del usuario del panel |
| Envíos: `destino` y `error_detalle`. Chat: texto y `error_detalle` | `""` |
| Enlace | Token nuevo, y responde 404. Códigos y permisos anulados |

Se conserva todo lo demás: estado, respuestas, edad, consentimiento y su fecha, pases, mesa, ingreso y el estado de cada
envío, así que los conteos del panel no cambian. También su `referencia`, que no es un dato personal. No se borra ninguna fila.

- `Invitado.anonimizado_en` dice desde cuándo. La API no da la fecha, solo `anonimizado: bool`, siempre presente en
  `/api/invitados/` (lista, detalle y toda acción que devuelve al invitado), en `/api/invitados/eliminados/` y en las filas de
  asistencia (`GET /api/asistencia/` y `POST …/ingreso/`).
- Un anonimizado no tiene "Faltan datos" ni contacto faltante, y no cuenta como duplicado de nadie (crear, importar, restaurar).
- Repetirlo no hace nada. Si un anonimizado volviera a tener datos, la siguiente corrida lo limpia otra vez.
- Cada quinceaños se guarda entero o nada. Queda una línea en el log con el quinceaños, cuántos y qué usuario del sistema lo
  corrió. El log sale por la consola donde se ejecuta: corrido desde una PC no llega a Railway.
- Un campo nuevo que identifique al invitado se agrega a `REGLAS` de ese servicio.
- **No se le pueden volver a cargar datos ni escribirle.** 409 sin guardar nada:

```json
{"motivo": "invitado_anonimizado", "error": "Los datos de este invitado ya se retiraron y no se pueden volver a cargar."}
```

| Rechazado | Detalle |
|---|---|
| `PATCH /api/invitados/<id>/` | Si trae alguna de estas claves, aunque sea con el mismo valor o vacía: `nombres`, `nombre_completo`, `ap_paterno`, `ap_materno`, `telefono`, `correo`, `dni`, `tipo_doc`, `documento`, `fecha_nacimiento`, `restricciones_alimentarias`, `mensaje_para_quinceanera`, `notas_internas`, `tutor`. Se rechaza entera |
| `POST …/inscribir/` | Siempre (un formulario no válido da antes su 400). `puede_inscribir` sale `false` |
| `PUT …/acompanantes/` | Si alguna fila trae algo además de `id` |
| `POST …/enviar-correo/`, `GET` y `POST …/invitacion-manual/` | Siempre |
| `POST …/mensajes/`, `POST …/simular-respuesta/` | Siempre (con el chat apagado, antes `chat_desactivado`) |

  Lo demás sigue igual, porque no guarda datos personales: eliminar, restaurar, cancelar, reactivar, mesa, ingreso, historial
  de respuestas y un `PATCH` solo con `pases_asignados`, `pases_confirmados`, `estado`, `edad`, `activa` o `vence`. Los envíos a
  varios lo omiten por no tener correo.
- **No volver al código anterior** después de aplicarlo: mostraría "Faltan datos" en los confirmados sin documento.

**Lo que no alcanza**, y hay que tratar aparte: los registros de Mailtrap y de Meta, `webhook_whatsapp` (respuestas crudas de
Meta), los logs de Railway, los Excel exportados, los correos ya entregados (también los de alergias al catering), las
copias de la base y los textos libres del quinceaños (nombres de mesas, motivos de desvinculación). `Envio.proveedor_id`
se conserva: con acceso a Mailtrap permite encontrar el mensaje mientras ellos lo guarden.

### Roles (29/12/2026)

`rol`: `superadmin`, `administrador`, `planner`, `anfitrion` y `cliente` (el anterior: solo lectura, ya no se asigna). La
matriz está en un solo lugar, `security/permissions.py` (`MATRIZ`, `ASIGNABLES`, `DUENOS_EDITABLES`); cada vista declara
su `area`. Donde este documento dice "el rol `cliente` solo lee", planner y anfitrión siguen esta tabla:

| | planner (sus eventos) | anfitrión (el suyo) |
|---|---|---|
| Invitados, importación, inscripción manual | escribe | escribe |
| Mesas, asistencia, exportación | escribe | escribe |
| Datos del evento y `/configuracion/` | escribe | escribe solo si el evento no tiene planner; si lo tiene, lee (403 `evento_con_planner`) |
| Envíos (masivos, individuales, pedir y avisar datos) y `avisar: true` en cancelar, eliminar e inscribir | sí | no (403 `sin_permiso`, sin hacer nada); lee `/envios/` |
| Invitar a mano (`invitacion-manual/`) | sí | sí |
| Chat (con `CHAT_ACTIVO`) y asistente | sí | no |
| Crear un evento | hasta su cupo; queda como planner | uno, si no tiene otro; queda como anfitrión, sin planner. No importa quién dio de alta su cuenta |
| Usuarios | crea al anfitrión de un evento suyo que no lo tenga | no |
| WhatsApp, Mailtrap, diagnóstico, `/api/invitacion/…` | no | no |

El administrador hace todo en todos los eventos, menos las credenciales, el diagnóstico y cambiar roles.

**`permisos` de un evento:** `editar` (incluye finalizar y reabrir), `eliminar`, `configurar`, `gestionar_invitados`, `restaurar_invitados` (ver y restaurar los eliminados: solo el equipo),
`gestionar_invitacion_web` y `gestionar_credencial` (solo el equipo; ver "Tarjeta y credencial por quinceaños"), `gestionar_mesas`, `registrar_asistencia`, `exportar`, `ver_envios`, `enviar`, `invitar_manual`, `chat` (false con el chat apagado), `asistente`, `asignar_planner`,
`asignar_anfitrion`, `desvincular_anfitrion` (quitarlo con `PATCH`), `desvincular` (true solo si tiene planner y anfitrión), `conservar_planner` (si ahora puede desvincular con `conserva: "planner"`),
`crear_anfitrion` (false si ya tiene), y `solicitar_desvinculacion`, `reportar_desvinculacion`, `rechazar_desvinculacion` (lo que
quien llama puede hacer ahora mismo con la solicitud).

**Planner y anfitrión de un evento** (`planner_id`, `anfitrion_id` en `POST` y `PATCH`): los cambian superadmin y
administrador; el planner dueño solo puede enviar `anfitrion_id: null`. Otro cambio → 403 `asignacion_no_permitida` (el anfitrión de
un evento con planner recibe antes `evento_con_planner`). Reenviar el valor que ya tiene no es un cambio: 200. La
id se acepta como texto (la forma en que sale en `/usuarios/`) o número; vale quien aún no acepta su invitación. La
cuenta no existe, no tiene ese rol o está desactivada → 400 `errores.<campo>`. Además 409 `anfitrion_con_evento` y
`limite_eventos`. Si el evento cambia de dueño mientras se guarda, se elimina o se crea a su anfitrión, vale el nuevo: 404
`evento_no_encontrado` a quien dejó de verlo, 403 `evento_con_planner` al anfitrión que acaba de recibir un planner.

**`/api/cuenta/`** agrega `chat_activo`, `roles_asignables` (vacía = no gestiona usuarios), `puede_crear_anfitrion_sin_evento`, `puede_restaurar_eventos` y `eventos: {puede_crear, motivo, total,
limite}`; `motivo` es el del error que daría el alta (`limite_eventos`, `anfitrion_con_evento`, `sin_permiso`) o null.
`total` (activos y finalizados) y `limite` solo para un planner; null para los demás.

**`/api/usuarios/`**: superadmin ve a todos; administrador, a planners, anfitriones y `cliente`; planner, a los
anfitriones de sus eventos. Cada usuario trae `evento: {id, nombre_quinceanera} | null`, `puede_editar`, `puede_desactivar` y
`puede_cerrar_sesiones`. `POST` acepta `evento` (id), solo
con `rol: anfitrion` y obligatorio si crea un planner: 400 `errores.evento`, 404 `evento_no_encontrado`, 409
`evento_con_anfitrion`. El planner corrige nombres y correo solo mientras el anfitrión no haya creado su contraseña
(`puede_editar`); no desactiva ni cierra sesiones. Cambiar el rol de quien tiene eventos → 409 `usuario_con_eventos`.
Al crear, un rol que no existe o que ya no se asigna (`cliente`) → 400 `errores.rol`; uno válido que quien llama no puede
dar → 403 `rol_no_permitido`.

**Desvincular** (`POST /api/eventos/<id>/desvincular/ {conserva: "planner" | "anfitrion"}`): separa a los dos y elige quién se
queda el quinceaños. Pueden el planner dueño, administrador y superadmin (`DUENOS_EDITABLES`); el
anfitrión no, pero puede solicitarlo (abajo). No acepta a un tercero: eso es `planner_id` / `anfitrion_id`, del equipo.

- 200 `{conserva, evento}`; `evento` es null si quien llama deja de verlo (el planner que lo entrega).
- `planner`: el anfitrión queda sin evento y puede crear el suyo. `anfitrion`: el planner lo pierde y recupera un lugar de su
  cupo; el anfitrión ya puede editarlo, configurarlo y eliminarlo, pero no enviar por correo.
- Finalizado, igual. Eliminado, 404. Las dos cuentas siguen activas. No toca invitados, mesas ni envíos.
- 400 `errores.conserva`; 403 `asignacion_no_permitida`; 409 `sin_vinculo` (no tiene a los dos) o `anfitrion_no_disponible` (su
  cuenta está desactivada o cambió de rol: nadie podría abrirlo).
- Si lo pidió el anfitrión, solo vale `conserva: "anfitrion"`: con `planner`, 409 `solicitud_del_anfitrion` (abajo).
- El planner no puede deshacerlo: ni volver a vincular a ese anfitrión ni recuperar el evento. Lo hace el equipo.

**Solicitud de desvinculación** (30/12/2026, pedido del dueño; `desvinculacion_service.py`, migración
`0042_solicitud_desvinculacion`). El anfitrión pide separarse y, si el planner no lo atiende o lo rechaza, lo reporta a
los administradores. Las tres rutas son `POST` bajo `/api/eventos/<id>/` y responden 200 con el evento:

| Ruta | Quién | Cuerpo | 409 |
|---|---|---|---|
| `solicitar-desvinculacion/` | su anfitrión | `{motivo?}` | `sin_vinculo` (no tiene planner), `solicitud_abierta` (pendiente o reportada) |
| `rechazar-desvinculacion/` | su planner; reportada, superadmin y administrador | `{respuesta}` obligatoria | `sin_solicitud`, `solicitud_reportada` (al planner), `solicitud_sin_reportar` (al equipo) |
| `reportar-desvinculacion/` | su anfitrión | `{reporte?}` | `sin_solicitud`, `ya_reportada` |

- Textos de hasta 500 caracteres (400 `errores.<campo>`). Otro rol, 403 `sin_permiso`; evento ajeno, 404.
- **Aceptarla es desvincular** con la ruta de siempre, y **el quinceaños se queda con el anfitrión** (decisión del dueño),
  la acepte el planner o el equipo: `conserva: "planner"` → 409 `solicitud_del_anfitrion`. Rige mientras la solicitud esté
  viva (`eventos_service.solicitud_viva`): pendiente, reportada, o rechazada por el planner y aún sin reportar. El planner
  tampoco puede quitarlo con `PATCH {anfitrion_id: null}` (mismo 409; `permisos.desvincular_anfitrion` en false).
  Cuando el equipo rechaza el reporte se vuelve a elegir, hasta que el anfitrión pida otra.
- **Mientras esté viva, el planner tampoco puede eliminar el evento** (decisión del dueño): `DELETE /api/eventos/<id>/` → 409
  `solicitud_del_anfitrion` y `permisos.eliminar` en false. Superadmin y administrador sí pueden.
- La solicitud viva se cierra sola al separarse, también si el equipo cambia al planner o al anfitrión con `PATCH` (eso no
  se le limita). La que el equipo rechazó no se cierra ni avisa: desvincular después es como sin solicitud. Reportada, el planner ya no puede rechazarla, pero sí desvincular.
- Se puede reportar en cualquier momento, sin plazo, una vez por solicitud. Rechazada, el anfitrión puede pedir otra.
- `solicitud_desvinculacion` en cada evento (lista y detalle): `{id, estado: "pendiente" | "rechazada" | "reportada", motivo,
  respuesta, reporte, respuesta_equipo, creado_en, respondida_en, reportada_en}`, o null si no hay o ya se atendió.
  `respuesta` es la del planner y `respuesta_equipo`, la de los administradores. Al planner `reporte` le llega null. Los
  administradores encuentran las reportadas en `GET /api/eventos/` (`estado: "reportada"`).
- Solo viaja la última solicitud: al pedir otra tras un rechazo, la anterior deja de verse (queda en la base).
- Eliminar el evento no avisa a nadie y las tres rutas dan 404; restaurado con los mismos dueños, la solicitud sigue igual.
- El botón de los correos abre `{PANEL_BASE_URL}/quinceanos/<id>`, o `PANEL_BASE_URL` sin ruta si quien lo recibe ya no ve el
  evento (el anfitrión, si el equipo lo quita con `PATCH`).
- Correos, en segundo plano: la solicitud al planner, el reporte a superadmin y administradores activos, y el resultado
  (rechazada o atendida) al anfitrión. Si uno falla, solo queda en el log.

Lo que puede cada uno según el estado (`permisos.<acción>_desvinculacion`). `permisos.desvincular` no depende de la solicitud:
true para el planner y el equipo mientras haya planner y anfitrión; false para el anfitrión.

| Estado | Anfitrión | Planner | superadmin y administrador | `conservar_planner` (planner y equipo) | `eliminar` del planner (el equipo, siempre true) |
|---|---|---|---|---|---|
| null (sin solicitud) | solicitar | — | — | true | true |
| `pendiente` | reportar | rechazar | — | false | false |
| `rechazada` por el planner (`reportada_en` null) | solicitar, reportar | — | — | false | false |
| `reportada` | — | — | rechazar | false | false |
| `rechazada` por el equipo (`reportada_en` con fecha) | solicitar | — | — | true | true |

**Orden de despliegue:** backend (migraciones 0034 a 0045), panel de administración, `convertir_clientes`, invitación
pública sin datos fijos de un evento y, recién entonces, un segundo quinceaños. Con el panel anterior, un usuario ya
convertido no podría iniciar sesión: no conoce el rol `anfitrion`.

**Pasar los `cliente` a anfitrión** (después de desplegar el panel nuevo): `python manage.py convertir_clientes` muestra qué
haría y `--aplicar` lo guarda. Solo actúa con un único `cliente` y un único evento sin anfitrión; si no, lista los
usuarios y eventos, no cambia nada y un superadmin lo resuelve en el panel. No es una migración porque correría antes de
cambiar de contenedor, y el código anterior niega todo al rol `anfitrion`.

### Mesas (20/12/2026)

Reglas (`invitations/services/mesas_service.py`, migración `0033_mesas`):

- Una mesa tiene varios invitados; **un invitado está en una sola mesa** o en ninguna (`Invitado.mesa`). Sentarlo
  en otra lo mueve.
- **Se cuenta al invitado, no sus pases.** Cada invitado ocupa un asiento; sus pases extra (`pases_asignados`) no
  cuentan. `ocupados` es el número de invitados de la mesa y nunca pasa de `capacidad`.
- Se puede sentar a cualquier invitado no eliminado, también sin confirmar. Quien responde "no" o es cancelado
  **conserva su asiento** hasta que el panel lo quite (`confirmados` dice cuántos de los sentados asistirán).
  Eliminar a un invitado sí libera su asiento. Eliminar una mesa deja a sus invitados sin mesa.

Permisos: leen (`GET`) superadmin, administrador, el rol `cliente` y un cliente de la API con acceso `panel`;
escriben (`POST`, `PATCH`, `DELETE`) los mismos menos el rol `cliente` (403 `sin_permiso`). Un cliente de la API
con acceso `invitacion` recibe 403; sin Bearer, 401.

**Una mesa** (así la devuelven la lista, el detalle, el alta y la edición):

```json
{"id": 4, "numero": 4, "nombre": "Familia", "capacidad": 10, "ocupados": 7, "disponibles": 3,
 "confirmados": 5, "creado_en": "2026-12-20T15:04:05Z"}
```

| Método y ruta | Cuerpo | Respuesta |
|---|---|---|
| `GET /api/mesas/` | | 200, lista por `numero` (sin paginar: hasta 300 mesas) |
| `POST /api/mesas/` | `{numero?, nombre?, capacidad?}` | 201, la mesa. Sin `numero`, el siguiente al mayor; sin `capacidad`, 10 |
| `GET /api/mesas/<id>/` | | 200, la mesa |
| `PATCH /api/mesas/<id>/` | `{numero?, nombre?, capacidad?}` | 200, la mesa |
| `DELETE /api/mesas/<id>/` | | 200 `{"liberados": 7}` (invitados que quedaron sin mesa) |
| `POST /api/mesas/asignar/` | `{"mesa": 4, "invitado_ids": [1, 2]}` (`"mesa": null` les quita la mesa) | 200 `{"mesa": 4, "asignados": 2, "movidos": 1, "sin_cambio": 0}` |

`numero`: entero de 1 a 9999, único en el evento. `nombre`: opcional, hasta 60 caracteres. `capacidad`: entero de
1 a 500. En `asignar`, `asignados` son los que cambiaron de mesa en esa llamada, `movidos` los que venían de otra
y `sin_cambio` los que ya estaban así; los ids repetidos cuentan una vez (hasta 2000 por llamada).

Errores (`{error, motivo?, errores?}`):

| Estado | `motivo` | Cuándo |
|---|---|---|
| 400 | | Datos inválidos: `errores.numero` (fuera de rango o "Ya existe la mesa 4."), `errores.nombre`, `errores.capacidad` (fuera de rango, o menor que los invitados ya sentados), `errores.mesa` (falta la clave o no es un id ni `null`), `errores.invitado_ids` (no es una lista de enteros, vacía o más de 2000) |
| 400 | `invitados_no_encontrados` | Algún id de `invitado_ids` no existe o fue eliminado. No se sienta a ninguno |
| 404 | `mesa_no_encontrada` | La mesa no existe (también como destino en `asignar`) |
| 409 | `mesa_llena` | No caben todos: trae `capacidad`, `ocupados` y `disponibles`. **Todo o nada:** no se sienta a ninguno |
| 409 | `limite_mesas` | Ya hay 300 mesas |

**En los invitados.** `GET /api/invitados/` y el detalle traen `mesa: {"id", "numero", "nombre"} | null`, de solo
lectura: un `PATCH` al invitado que la envíe la ignora. La exportación agrega la columna `MESA` (clave `mesa`, el
número; informativa, así que solo la recibe el superadmin, preseleccionada).

**Deploy.** Este código lee `invitado.mesa_id` en la lista del panel: la migración `0033_mesas` (tabla `mesa` y
columna opcional `invitado.mesa_id`; compatible con el código anterior) debe estar aplicada antes de recibir
tráfico. `/api/salud/` responde 503 mientras falte.

### Asistencia en la puerta (20/12/2026)

Reglas (`invitations/services/asistencia_service.py`; **sin migración**: usa la tabla `pase`):

- El ingreso se guarda en los pases (`Pase.ingreso_en`), uno por persona que entra: el pase 1 es el invitado y los
  pases 2..N, sus pases extra. Es el mismo dato que ya leían la cancelación y el historial de respuestas (409
  `ingreso_registrado`) y la columna "INGRESO AL EVENTO" de la exportación.
- Registrar el ingreso marca al invitado y dice **con cuántos de sus pases extra entra** (0 a `pases_asignados`).
  Volver a enviarlo corrige la cantidad; el invitado conserva su hora de ingreso.
- **Solo ingresa quien está confirmado.** A un pendiente o a quien dijo que no hay que inscribirlo antes; una
  invitación cancelada se reactiva primero.
- Los pases extra que no existían se crean sin nombre. Al corregir a menos (o deshacer), esos se borran y los
  acompañantes que el panel registró con datos solo pierden su ingreso.

Permisos: lee (`GET`) quien lee el panel, incluido el rol `cliente`; registra (`POST`) superadmin, administrador y
un cliente de la API con acceso `panel`. Un cliente de la API con acceso `invitacion` recibe 403; sin Bearer, 401.

**`GET /api/asistencia/`** → 200. Todos los invitados no eliminados, por nombre (sin paginar: hasta 5000):

```json
{"resumen": {"invitados": 179, "invitados_ingresados": 42, "personas": 231, "personas_ingresadas": 57},
 "invitados": [
  {"id": 40, "referencia": "4F2K", "nombre_completo": "Ana Ruiz Soto", "telefono": "+51987654321", "estado": "confirmado",
   "anonimizado": false, "puede_ingresar": true, "pases_extra": 2, "mesa": {"id": 7, "numero": 7, "nombre": "Familia"},
   "ingreso_en": "2026-12-21T01:14:05Z", "extras_ingresados": 1}
 ]}
```

- `ingreso_en`: cuándo entró el invitado (`null` si aún no llega). `extras_ingresados`: cuántos de sus pases extra
  ya entraron. `puede_ingresar`: `estado == "confirmado"`. `mesa`: `null` si no tiene.
  `anonimizado`: sus datos ya se retiraron y no se le puede inscribir (ver "Anonimizar a los invitados").
- `resumen`: se espera a los confirmados (y a quien ya tenga un ingreso). `personas` = invitado + pases extra de
  cada esperado; `personas_ingresadas` = invitados que entraron + sus pases extra que entraron.

**`POST /api/invitados/<id>/ingreso/`** → 200 con la fila del invitado, igual que en la lista.

| Cuerpo | Efecto |
|---|---|
| `{"ingreso": true}` | El invitado entra. Si ya había entrado no cambia nada (ni su hora ni sus pases extra) |
| `{"ingreso": true, "extras": 2}` | Entra con 2 de sus pases extra. Repetirlo con otro número corrige la cantidad |
| `{"ingreso": false}` | Deshace el ingreso del invitado y de todos sus pases extra |

Errores (`{error, motivo?, errores?}`):

| Estado | `motivo` | Cuándo |
|---|---|---|
| 400 | | `errores.ingreso` (falta o no es booleano) o `errores.extras` (no es un entero desde 0, pide más pases extra de los que tiene, o llega con `ingreso: false`). No se registra nada, tampoco al titular |
| 404 | `invitado_no_encontrado` | No existe o fue eliminado |
| 409 | `no_confirmado` | Está pendiente o respondió que no asistirá. Con un anonimizado, el `error` (también el de `cancelado`) no aconseja inscribirlo ni reactivarlo |
| 409 | `cancelado` | Su invitación está cancelada |

Mientras un invitado tenga un ingreso, `cancelar`, "no asistirá" y limpiar su respuesta responden 409
`ingreso_registrado`: primero hay que deshacer el ingreso.

### Salud (`GET /api/salud/`)

Público, sin Bearer. Es el healthcheck de Railway.

| Estado | Cuerpo | Cuándo |
|---|---|---|
| 200 | `{"ok": true}` | La base responde y todas las migraciones de este código están aplicadas |
| 503 | `{"ok": false, "motivo": "migraciones_pendientes", "error": "Hay migraciones de la base de datos sin aplicar.", "pendientes": 2}` | Este código trae migraciones que la base no tiene |
| 503 | `{"ok": false, "motivo": "base_no_disponible", "error": "La base de datos no responde."}` | No se pudo conectar o consultar |

`pendientes` es un número; los nombres de las migraciones van solo al registro del servidor.

**Qué significa para un deploy.** Railway arranca el contenedor nuevo y le manda tráfico cuando su healthcheck
responde 200; mientras tanto sirve el anterior. Con migraciones sin aplicar el contenedor nuevo responde 503, el
deploy **falla** y el anterior sigue sirviendo, en vez de quedar en línea un código que da 500 en cada consulta a
una columna que no existe. Esto solo protege si el healthcheck `/api/salud/` está configurado en el servicio. Si
alguien migra a mano, el contenedor se recupera solo en unos segundos. Lo contrario no es un error: un código
anterior sobre una base con migraciones más nuevas (un rollback) responde 200.

### Exportación a Excel

Quien puede exportar (superadmin, administrador y un cliente de la API con acceso `panel`) puede elegir qué columnas
salen. El rol `cliente` y un cliente de la API con acceso `invitacion` reciben 403; sin Bearer, 401. Vale para los
dos endpoints.

**`GET /api/invitados/exportar/columnas/`** → 200 con las columnas que **ese** llamador puede exportar hoy, en el
orden en que salen en el Excel (sin las de campos inactivos en Ajustes):

```json
{"columnas": [
  {"clave": "dni", "etiqueta": "DNI", "titulo": "DNI", "grupo": "Datos del participante", "preseleccionada": true},
  {"clave": "estado", "etiqueta": "Estado", "titulo": "ESTADO", "grupo": "Respuesta", "preseleccionada": true}
]}
```

- `clave`: identificador estable, el que se envía en `columnas`. `titulo`: encabezado en el Excel. `etiqueta`: texto
  del check. `preseleccionada`: si el check empieza marcado. Hoy: las del formato de importación y, de las
  informativas, `mesa`, `estado`, `acompanantes`, `edad`, `mensaje`, `consentimiento`, `tutor_nombre`, `tutor_parentesco` y
  `tutor_dni`. Solo marca los checks: sin `columnas`, el Excel sigue trayendo todas.
- `grupo`: sección del check ("Datos del participante", "Respuesta", "Tutor y consentimiento", "Envíos", "Otros").
  Las columnas de un grupo **no siempre van seguidas**: hay que agrupar por el nombre, no por cambios consecutivos.
- Solo el superadmin recibe las informativas (`exportacion_service.ROLES_INFORMATIVAS`); los demás, las del formato
  de importación.

**`GET /api/invitados/exportar/?columnas=dni,nombres,estado`** (junto a `search`, `incompletos` y `estado`): el Excel trae solo
esas, en el orden del catálogo y no en el del parámetro. Sin `columnas`, todas las de quien llama. Si llega vacío o con
una clave desconocida, de un campo inactivo o que ese llamador no puede exportar, no hay archivo:

```json
{"error": "No se pudo exportar con las columnas elegidas. Vuelve a elegirlas e inténtalo de nuevo.",
 "motivo": "columnas_invalidas", "errores": {"columnas": ["La columna «estado» no está disponible."]}}
```

**`GET /api/invitados/exportar/?estado=confirmado`** (se combina con `search`, `incompletos` y `columnas`): solo los
invitados con ese `estado`. Sin el parámetro salen todos, cancelados incluidos. El nombre del archivo lo indica:

| `estado` | Archivo |
|---|---|
| (sin el parámetro) | `participantes_<fecha>.xlsx` |
| `pendiente` | `participantes_pendientes_<fecha>.xlsx` |
| `confirmado` | `participantes_confirmados_<fecha>.xlsx` |
| `rechazado` | `participantes_no_asistiran_<fecha>.xlsx` |
| `cancelado` | `participantes_cancelados_<fecha>.xlsx` |

Solo los confirmados pueden tener el aviso "Faltan datos", así que `incompletos=1` con otro estado da un Excel sin
filas. Un solo estado por pedido; vacío, repetido o desconocido → 400:

```json
{"error": "No se pudo exportar: el estado elegido no es válido.",
 "motivo": "estado_invalido", "errores": {"estado": ["El estado «otro» no existe."]}}
```

**Hoja "Balance".** Si entre las columnas exportadas está `pases_asignados` (PASES EXTRA), elegida o por defecto al no
mandar `columnas`, el libro trae una segunda hoja con el balance de pases. Sin esa columna, el archivo tiene solo la
hoja "Participantes". La API no cambia: misma URL, parámetros, tipo y nombre de archivo.

| ESTADO | INVITADOS | PASES EXTRA | PASES TOTALES |
|---|---|---|---|
| Confirmados | 2 | 4 | 6 |
| Pendientes | 3 | 3 | 6 |
| No asistirán | 1 | 0 | 1 |
| Total | 6 | 7 | 13 |
| Cancelados (no suman en el total) | 1 | 5 | 6 |

- Cuenta las mismas filas que salen en "Participantes", con sus filtros. PASES EXTRA es la suma de `pases_asignados` y
  PASES TOTALES, invitados + pases extra. Son números fijos, no fórmulas.
- Sin `estado` salen siempre las cinco filas, con ceros donde no hay nadie. Con `estado`, solo la fila de ese estado
  (sin "Total"; la de cancelados se llama "Cancelados").
- Con `incompletos=1` o `search`, la primera línea de la hoja avisa que es parcial y el encabezado pasa a la segunda:
  "Balance parcial: solo participantes con datos faltantes; filtrado por búsqueda «soto»."
- "Participantes" no cambia y sigue siendo la primera hoja y la activa: el archivo se puede volver a importar (la
  importación lee solo la hoja activa).

### Importación desde Excel

- Columnas reconocidas por nombre, sin importar el orden ni las tildes: DNI, NOMBRE(S), APELLIDO PATERNO,
  APELLIDO MATERNO (opcional), CORREO, TELEFONO o CELULAR, PASES EXTRA o PASES ADICIONALES (opcional). Sirven tanto la exportación como el formato de
  `Formatos/Formato lista de invitados.xlsx`.
- PASES EXTRA (`pases_asignados`): entero de 0 a 19; vacío o sin columna = 0. `PASES` a secas no se reconoce (podría
  ser el total). No cambia los pases de un participante ya registrado y `modo=completar` la ignora.
- CORREO y TELEFONO son columnas obligatorias, y cada fila necesita los dos (si no, va a `errores`). Con
  `modo=completar`, ninguna lo es.
- Las filas válidas se registran al momento. La respuesta resume `importados`, `omitidos` (DNI ya registrado: no se
  duplica ni se sobrescribe) y `errores` (fila, datos y error por campo).
- El panel muestra solo las filas con error en una tabla editable y las reenvía como `{filas: [...]}`.
- Límites: 5 MB y 2000 filas.

## Mensajes

### Mensajes: correo primero (29/12/2026)

Pedido del dueño: todo mensaje al invitado sale por correo. WhatsApp por la API de Meta queda para el código de respaldo.

| Mensaje | Cómo sale |
|---|---|
| Invitación (individual y masiva), pedir datos, avisos, cancelación, confirmación | Solo correo |
| Código para entrar a la invitación | Correo; WhatsApp de respaldo ("Pedir el código") |
| Código y enlaces de acceso al panel | Correo (los usuarios del panel no tienen celular registrado) |
| Invitación desde el WhatsApp de quien opera el panel | A mano, sin API ni costo ("Invitar a mano") |
| Chat | Apagado (`CHAT_ACTIVO`) |

**`canal`** en pedir datos, avisar datos, cancelar, eliminar e inscribir: `auto` o `correo`, y se puede omitir. Otro valor →
400 `{error, motivo, canal: "<texto>"}` sin hacer nada, con `motivo` `canal_no_disponible` (`whatsapp`) o `canal_no_valido`.
En `/inscribir/` el texto va en `errores.canal`. En las respuestas, `canal` es siempre `correo`.

**Contacto obligatorio.** Correo y celular son obligatorios al crear, editar e importar, y no se configuran
(`correo_obligatorio` y `telefono_obligatorio` son de solo lectura, siempre `true`).

- `POST /api/invitados/`: 400 `{correo: […], telefono: […]}` con lo que falte, junto con los demás errores.
- `PATCH`: solo se revisa si llega `correo` o `telefono`; entonces los dos deben quedar con valor. Un `PATCH` sin ellos,
  también `{}`, no lo revisa.
- `contacto_faltante` en cada invitado: lista con `correo` y/o `telefono`. Es solo una señal para los registrados antes de
  la regla: no bloquea la invitación ni entra en `datos_faltantes` ni en `?incompletos=1`.
- Sin correo, un envío masivo lo cuenta en `omitidos_sin_dato`.

**Invitado idéntico.** `POST /api/invitados/` responde 409 `{error, motivo: "posible_duplicado", duplicados: [{id, nombre}]}`
si ya hay uno en el mismo quinceaños con los mismos nombres, apellidos, correo y celular (sin mirar mayúsculas ni espacios
de más; cuentan los cancelados, no los eliminados ni los anonimizados). Con `confirmar_duplicado: true` se crea igual. Editar no avisa. La
importación no cambia: omite a quien ya está (por DNI, o por nombre, apellido paterno y correo **o** celular) y pone como
error la fila repetida dentro del archivo.

**Invitar a mano** (`/api/invitados/<id>/invitacion-manual/`, permiso `invitar_manual`; el rol `cliente` recibe 403):

- `GET` → `{telefono: "51987654321", texto, enlace, url: "https://wa.me/51987654321?text=…"}`. No registra nada.
- `POST` sin cuerpo → 200 con el invitado. Deja la marca; repetirlo agrega otra y no se puede deshacer.
- 409 `invitado_anonimizado`, `cancelado` (también anulada), `enlace_no_disponible`, `datos_incompletos` (con `datos_faltantes`) o
  `sin_telefono`, en los dos.
- Cada invitado trae `invitacion_manual: {registrada_en, registrada_por, total} | null` (la última; `registrada_por` es el
  nombre, o null si fue una aplicación). El sistema no sabe si el mensaje llegó a salir.
- No es un envío: no aparece en `/envios/` ni en las estadísticas, y `omitir_enviados` no lo cuenta.

**Invitar por correo a uno** (`POST /api/invitados/<id>/enviar-correo/`): 200 `{success: true, envio_id, message_id, sandbox,
message}`. No usa 502 (ese es solo del código de la invitación pública).

- 409 `{motivo, error}`: `invitado_anonimizado`, `cancelado`, `enlace_no_disponible`, `datos_incompletos` (con `datos_faltantes`) o
  `sin_correo`. No se intentó.
- 400 `{success: false, error, code, envio_id}`, sin `motivo`: no salió y quedó como fallido en el historial, o `dudoso: true` si no se sabe
  (ver "Dudoso").

**Por qué no salió un correo.** `error` es el texto y `code`, uno de estos valores. El mismo valor se guarda en `error_codigo`
del historial.

| `code` | Significa | Dónde puede salir |
|---|---|---|
| `CONFIG_MISSING` | Faltan las credenciales de Mailtrap | todos |
| `INVALID_EMAIL` | El correo guardado no es válido | todos |
| `NETWORK_ERROR` | No se pudo contactar a Mailtrap o no respondió en 15 s (10 en un envío a varios). Con `dudoso: true` si pudo salir | todos |
| Un número como texto (`"401"`, `"429"`, `"500"`…) | El status HTTP con el que Mailtrap no lo aceptó | todos |
| `EVENTO_ELIMINADO` | Eliminaron el quinceaños justo antes de enviar. No queda en el historial ni trae `envio_id` | todos |
| `ENLACE_NO_DISPONIBLE` | Retiraron la tarjeta del quinceaños justo antes de enviar. No queda en el historial ni trae `envio_id` | los que llevan a la invitación |
| `ERROR_INTERNO` | Fallo imprevisto del servidor al preparar un envío a varios; el detalle queda en su log | envíos a varios |
| Sin `code` (`null` en `confirmacion`) | Fallo imprevisto del servidor; el detalle queda en su log | avisos y confirmación |

El número lo decide Mailtrap: tratar cualquier otro valor como un fallo genérico.

| Envío | Dónde viene |
|---|---|
| Individual (`enviar-correo/`) | `code` del 400 |
| Masivo, pedir datos y avisos | `detalles[].resultado.code` |
| Confirmación de `/inscribir/` | `confirmacion.code`. La respuesta pública (`/respuestas/`) no lo trae |
| Historial (`/envios/`) y `ultimo_envio_correo` del invitado | `error_codigo`, vacío si no falló; y `dudoso`. Solo la invitación, individual o masiva: lo demás no deja historial |

**Envíos a varios, por tandas.** Invitación masiva, pedir datos, avisar datos y el aviso al eliminar varios abren un lote
(`lotes_service.py`, migración `0040_envios_por_tandas`). Cada petición envía unos 15 s (peor caso, unos 30), responde, y el
panel pide la siguiente hasta `terminado: true`. No hay cola: si nadie la pide, el lote queda abierto.

- Empezar: las rutas de siempre, con `omitir_enviados?` (true por defecto en las tres primeras, también con `invitado_ids`) y
  `clave?`. En `eliminar/` todos se eliminan en la primera petición y lo del lote va dentro de `aviso`.
- Seguir: `POST /api/envios/lotes/<id>/continuar/`, sin cuerpo → 200 con la forma de la respuesta que lo inició (en eliminar,
  la de `aviso`). Si ya terminó, 200 sin enviar nada. 404 si es ajeno.
- A medias: `GET /api/envios/lotes/` → `[{id, tipo, creado_en, pendientes, en_curso, acumulado}]`, los del evento de las últimas 24 h
  con alguien pendiente (máximo 20). Como toda lista del panel, usa `?evento=`. 403 `sin_permiso` a quien no puede enviar.

| Clave de la respuesta | Qué es |
|---|---|
| `lote`, `tipo` | Su id, y `invitacion`, `pedir_datos`, `avisar_datos` o `cancelacion` |
| `terminado`, `pendientes`, `retomado` | Si no queda nadie; cuántos faltan, incluidos los `en_curso`; si el lote ya existía |
| `en_curso` | De los `pendientes`, a cuántos les está enviando otra petición ahora mismo. Con `pendientes` = `en_curso`, esperar y volver a pedir: `terminado` es false y `detenido`, null |
| `acumulado` | `{enviados, fallidos, dudosos}` de todo el lote. Total para el avance: su suma + `pendientes`, sin los omitidos |
| `detenido` | null, o `{motivo, error, reintentar_en}`: la tanda paró y los que faltan siguen pendientes |
| `total_procesados`, `enviados_exitosos`, `fallidos`, `dudosos`, `detalles` | Solo de esta tanda |
| `omitidos_*` | De todo el lote, recalculados en cada respuesta: no se suman. `omitidos_ya_enviados` y `omitidos_dudosos` están siempre |

`detenido.motivo`: `limite_proveedor` (429; `reintentar_en` sale de `Retry-After` o es 60), `proveedor_no_responde` (sin
conexión, sin respuesta o 5xx; 60), y con `reintentar_en` null `credenciales_rechazadas` (401 o 403), `correo_sin_configurar`,
`evento_eliminado` y `enlace_no_disponible`.

**Nadie recibe dos veces lo mismo:**

- Lanzar otra vez lo mismo (mismo evento, tipo y selección) retoma el lote abierto de las últimas 24 h. Dos `continuar` a la
  vez, o uno mientras trabaja la petición que lo abrió, se reparten a los pendientes: las dos reciben un 200 normal.
- `clave`: texto de hasta 64 caracteres que genera el panel al pulsar el botón. Repetirla devuelve el mismo lote aunque ya
  haya terminado (se perdió la respuesta). 409 `clave_usada` si era de otro envío; 400 `errores.clave`.
- `omitir_enviados` salta a quien ya recibió una invitación por correo (a mano no cuenta), a quien ya se le pidieron esos
  mismos datos en ese correo y a quien ya recibió el aviso con los datos que tiene ahora. `false` repite a propósito.
- Un fallido no se reintenta dentro de su lote; al lanzar lo mismo cuando terminó, sí.

**En curso:** reservado por una petición hace menos de 60 s (`SEGUNDOS_EN_CURSO`, el corte de gunicorn). No es dudoso en
ninguna parte. Pasado ese plazo sin resultado, el proceso murió: cuenta como dudoso y el `continuar` siguiente cierra el lote.

**Dudoso:** el correo salió hacia Mailtrap sin respuesta (o con un 5xx que no es 503), o el proceso murió a mitad. No se sabe si
llegó: ningún envío a varios lo repite, salvo con `omitir_enviados: false`. Su `estado` es `en_cola`, sin valores nuevos.
`dudoso` (bool, siempre presente) lo dice en `/envios/`, `ultimo_envio`, `ultimo_envio_correo` y `confirmacion` de `/inscribir/`. En
`detalles[].resultado` y en el 400 de `enviar-correo/` solo viene cuando es `true`. En `cancelar/` cuenta en `fallidos`.

**Un panel sin actualizar** no falla: envía la primera tanda y muestra ese resumen sin decir que faltan. Lanzarlo otra vez
sigue donde quedó. Reenviar a seleccionados ya invitados le da 0 procesados.

**Rutas retiradas:** `/invitados/<id>/enviar-waba/` y `/invitados/enviar-masivo-waba/` → 410 `canal_retirado`;
`/invitados/token/<token>/` (`GET` y `POST`, la página `/i/<token>` del panel) → 410 `ruta_retirada`.

**Chat apagado** (`CHAT_ACTIVO=False`, por defecto). `GET/POST /invitados/<id>/mensajes/` y `POST …/simular-respuesta/`
responden 409 `chat_desactivado`; `chat_activo` (en `/api/cuenta/`) y `permisos.chat` son false, y el asistente no sugiere
nada del chat. El historial se conserva. El webhook tiene su propio interruptor (`META_WEBHOOK_ACTIVO`): encendido, guarda lo que llega, y
nada lo muestra ni lo responde.

> **Antes de encender el chat:** el botón del panel que envía la plantilla usa `/enviar-waba/`, que ahora da 410. WhatsApp
> solo deja escribir libremente dentro de las 24 h desde el último mensaje del invitado; hay que decidir con qué se
> inicia la conversación.

**Despliegue:** backend y, enseguida, el panel nuevo. Mientras siga el panel anterior, su envío por WhatsApp y su página
`/i/<token>` dan 410, no muestra los campos nuevos y un envío a muchos se queda en la primera tanda. La invitación pública, ver "Qué se rompe para la landing antigua".

### Plantillas de WhatsApp

Ninguna de estas se envía hoy. No se tocó nada en Meta y el comando sirve para administrarlas. La única en uso es la del
código, `codigo_verificacion` (`ConfiguracionWABA.plantilla_otp`), que se creó en WhatsApp Manager.

Plantillas definidas en `plantilla_waba`:

| Plantilla | Formato | Uso |
|---|---|---|
| `invitacion_xv_oficial` | `oficial` | Invitación (la última activa) |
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
| `OTP_*`, `PERMISO_INVITACION_MINUTOS` | Vigencia y límites del código (`OTP_MAX_WHATSAPP_HORA`: 2) y vigencia del permiso |
| `CHAT_ACTIVO` | Chat por WhatsApp del panel; apagado por defecto |
| `INVITACION_BASE_URL` | Dominio de los enlaces (`https://www.xvals.net`) |
| `WHATSAPP_API_URL/KEY/INSTANCE` | API de WhatsApp de Prime Code (sin uso) |
| `MAILTRAP_*` | Correo (si el panel no tiene credenciales) |
| `CATERING_CORREO` | Recibe las alergias de quienes confirman |
| `EVENTOS_POR_PLANNER` | Quinceaños que puede tener un planner, activos o finalizados (5) |
| `CORS_*`, `THROTTLE_*` | Orígenes permitidos y límites por IP (`THROTTLE_SOPORTE`, por usuario) |
| `LOG_LEVEL` | Nivel del registro a consola: `DEBUG`, `INFO` (por defecto), `WARNING`, `ERROR`, `CRITICAL` |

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
$env:USE_SQLITE='True'; python manage.py test api common messaging security invitations   # tests (las 5 apps)
python manage.py makemigrations api -n <nombre>
$env:DATABASE_URL='postgresql://…qa…'; python manage.py migrate   # migrar QA desde local
python manage.py cliente_api crear <nombre> --acceso invitacion
```

**Despliegue en Railway.** Al construir, `collectstatic`; antes de arrancar, `migrate` (pre-deploy); después
gunicorn, con healthcheck en `/api/salud/`. Esos cuatro valores se configuran **en la interfaz de Railway, por
servicio**: build command, pre-deploy `/app/.venv/bin/python manage.py migrate --noinput`, start command y
healthcheck `/api/salud/` (60 s). `railway.json` sigue en el repositorio, pero Railway lo declaró obsoleto (deja de
funcionar el 01/01/2027) y no hay que dar por hecho que es lo que manda.

- El 08/12/2026 producción desplegó el código de la migración 0030 sin que corriera `migrate`: la invitación
  pública respondió 500 hasta que se aplicó a mano. La causa no se encontró. (Ya había pasado en QA con la 0012.)
- Medido ese día en QA (commit `65f6efc`, con los cuatro valores en la interfaz): Railway sí lee `railway.json`
  (el plan del build mostró su start command), pero el proceso que corrió fue el de la interfaz. El pre-deploy
  corrió (`Applying api.0031_inscripcion_panel... OK`) y el healthcheck pasó; no se sabe si el `migrate` lo lanzó
  el campo de la interfaz o el archivo.
- Si un deploy no migra, `/api/salud/` responde 503 y el deploy falla (ver "Salud"). Para migrar a mano: revisar
  con `showmigrations` y correr `migrate` con la `DATABASE_URL` de ese entorno.
- El start command no lleva `--access-logfile -` (se quitó de `railway.json` el 08/12/2026): el registro de accesos
  de gunicorn escribe la ruta de cada petición, con el token del invitado.

**Registro (logs).** Todo sale por consola (stderr), que es lo que recoge Railway, con fecha, nivel y origen:
`2026-12-08 20:49:41,898 ERROR django.request: Internal Server Error: /api/…`. Un error 500 sale con su traza;
antes del 08/12/2026 no dejaba rastro. Los avisos del proyecto (bloqueos de login, inscripción manual, envíos
fallidos) salen desde el nivel de `LOG_LEVEL`. Antes de escribir cada línea se recorta lo que no debe quedar en
un log:

| Qué | Cómo queda |
|---|---|
| Token del invitado o enlace de un solo uso en una ruta | `/api/invitacion/AbCd***/` (los 4 primeros caracteres) |
| Valores que cita PostgreSQL en un error | `Key (documento)=(***)`, `Failing row contains (***)` |
| Correos electrónicos | `ma*********@correo.com` |
| Lo que alguien tecleó en el login sin tener cuenta | No se escribe: sale una huella corta (`huella 1a2b3c4d`) |

Los números sueltos (ids de invitado, de proveedor) no se tocan: hacen falta para depurar.

**Textos por defecto en tuteo (31/12/2026).** Los mensajes de validación que pone Django o DRF y que venían en "usted"
(URL, correo, número entero, largo, mínimo y máximo, fecha y hora, sin permiso y nombre de usuario) se
corrigen en un solo sitio: `core/locale/es/LC_MESSAGES/django.po`. Un mensaje propio de un campo (`error_messages`)
sigue ganando. Tras editarlo hay que compilarlo con `python core/locale/compilar.py` y subir también el `.mo`; un test
falla si no coinciden. Los frontends no deben decidir nada por estos textos, solo mostrarlos.

**Tests.** Corren en SQLite (`USE_SQLITE=True`); sin esa variable crearían una base de pruebas en el servidor del
`.env`. Ninguno sale a la red: una llamada real a Meta o Mailtrap hace fallar la corrida. Desde el 08/12/2026 el
resultado no depende del `.env` de cada máquina: el runner fija los ajustes que los tests dan por hechos (dos pasos
apagado, límites por IP, minutos del permiso…). Antes, con `AUTH_2FA_ACTIVO=True` en el `.env` fallaban más de
cien.

El detalle de estos tres puntos está en `CLAUDE.md`.

## Documentos relacionados

Los contratos escritos para los frontends están en el repositorio `xvals-frontend`, carpeta `docs/` (la carpeta
`.agents/skills/cambios-backend/` que nombraba este documento no existe):

- `xvals-frontend/docs/RESPUESTA-BACKEND.md`: contrato de la invitación pública.
- `xvals-frontend/docs/RESPUESTA-PEDIDOS-INVITACION.md`: datos registrados, canal de confirmación y canal preferido.
- `xvals-frontend/docs/CAMBIOS-IMPLEMENTADOS.md`: autenticación y clientes de la API.
- `docs/SOLICITUD-PANEL-ENVIO-MASIVO-FILTROS.md` (este repositorio): filtros del envío masivo.
- `CLAUDE.md` (este repositorio): referencia completa y vigente para trabajar en el código.
