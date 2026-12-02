# Pendientes

## Plantilla de WhatsApp "Completa tus datos"

**Estado:** pendiente (decisión del 2026-12-02: por ahora no se crean plantillas nuevas).

**Hoy:** "Pedir datos faltantes" (`POST /api/invitados/pedir-datos/`, `pedir_datos_service`) envía por correo un
mensaje propio (`emails/datos_faltantes.*`), pero por WhatsApp **reenvía la plantilla de invitación** aprobada con
el botón hacia `/i/<token>/datos` (`sufijo="/datos"`).

**Problema:** el texto de la invitación dice "Toca *Confirmar asistencia* para que reservemos tu lugar…", lo que
confunde a quien ya confirmó. Además, cada pedido queda registrado como un `Envio` de invitación.

**Propuesta:**

1. Agregar `plantilla_waba crear --formato datos` (con la imagen de ejemplo, como las demás).
2. Que `pedir_datos_service` use esa plantilla cuando esté aprobada (p. ej. `datos_faltantes_xv`) y, mientras
   tanto, siga reenviando la invitación como hoy.

**Requisitos para que Meta la apruebe:**

- No mencionar el DNI ni pedir datos en el chat: la política de WhatsApp Business no permite solicitar documentos
  de identidad por mensaje. Texto genérico ("completa algunos datos") y que la página los pida.
- No mencionar ningún "código" de verificación (Meta la reclasifica como AUTHENTICATION → `INCORRECT_CATEGORY`).
- Categoría UTILITY (aviso sobre una invitación existente); Meta podría reclasificarla como MARKETING.
- Botón URL `https://www.xvals.net/i/{{1}}` con `{{1}} = "<token>/datos"` (Meta solo admite la variable al final,
  el mismo truco que `/confirmar`).

**Borrador del cuerpo:**

```
👑 XV de {{1}} — Completa tus datos 👑

Hola, {{2}} ✨

Para organizar los XV de {{3}} necesitamos que completes algunos datos de tu invitación. Solo toma un minuto y tu respuesta no cambia. 🌸

Toca el botón de abajo para completarlos.

_Este enlace es personal: por favor, no lo compartas._
[Botón: Completar mis datos → https://www.xvals.net/i/{{1}}]
```

Parámetros: `{{1}}` quinceañera, `{{2}}` saludo del invitado, `{{3}}` quinceañera.

**Alternativa sin plantilla:** enviarlo como texto libre por la API de Prime Code (la del OTP). No requiere
aprobación de Meta, pero hasta ahora se prefiere que los mensajes al invitado (salvo el OTP) salgan por la API
oficial.

## Aviso de pases en la confirmación por WhatsApp

**Estado:** pendiente (decisión del 2026-12-01: por ahora no se edita la plantilla).

Desde que `pases_asignados` cuenta solo los pases **extra** (migración 0014), el correo de confirmación dice
"Tu invitación incluye tu pase y N pase(s) adicional(es)…" cuando el invitado tiene extras. La plantilla
aprobada `confirmacion_si_xv` lleva fijo "Tu invitación es personal y válida solo para ti: no incluye pases
adicionales ni acompañantes." (Meta no admite líneas condicionales), así que **un invitado con pases extra recibe
ese aviso por WhatsApp aunque tenga acompañantes**.

**Propuesta:** una plantilla hermana de `confirmacion_si_xv` sin esa línea (o con el aviso como parámetro) y que
`enviar_confirmacion_waba` la elija cuando `pases_asignados > 0`.
