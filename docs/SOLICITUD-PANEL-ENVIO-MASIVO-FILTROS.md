# Solicitud al panel (`xvals-frontend-admin`): filtros en el envío masivo

**De:** backend · **Para:** equipo del panel de administración · **Módulo:** `src/modules/deliveries` (página `/envios`, tarjeta "Envío masivo")

## Qué se necesita

Hoy el envío masivo (WhatsApp y correo) solo puede mandar la invitación a **quienes aún no la recibieron** por el canal elegido. Se necesita poder elegir:

1. **A quién enviar:**
   - **Todos:** todos los invitados activos, hayan aceptado, rechazado o no respondido.
   - **Solo pendientes:** solo los invitados con estado `pendiente` (aún no aceptan ni rechazan).
2. **Si se reenvía o no:** una casilla "Omitir a quienes ya la recibieron por este canal", **marcada por defecto**. Si se desmarca, también se envía a quienes ya la recibieron. Esto sirve, por ejemplo, para mandar un recordatorio a los pendientes.

El backend ya lo soporta (ver contrato abajo). Solo falta la interfaz.

## Contrato de la API (ya disponible)

`POST /api/invitados/enviar-masivo-waba/` y `POST /api/invitados/enviar-masivo-correo/` aceptan dos campos nuevos en el cuerpo, ambos opcionales:

| Campo | Valores | Por defecto | Efecto |
|---|---|---|---|
| `destinatarios` | `"todos"` \| `"pendientes"` | `"todos"` | `pendientes` = solo `estado=pendiente` |
| `omitir_enviados` | `true` \| `false` | `true` | `true` salta a quien ya tiene un envío exitoso por ese canal; `false` reenvía |

Los campos actuales siguen igual (`base_url`, `use_text_fallback` en WhatsApp, `invitado_ids`).

Ejemplo, recordatorio por correo a los pendientes, incluso si ya lo recibieron:

```json
{ "destinatarios": "pendientes", "omitir_enviados": false, "base_url": "https://console.xvals.net" }
```

**Respuesta:** la misma de siempre (`total_procesados`, `enviados_exitosos`, `fallidos`, `detalles`) más un campo nuevo, `filtros`, con lo que se aplicó:

```json
{ "total_procesados": 12, "enviados_exitosos": 12, "fallidos": 0,
  "filtros": { "destinatarios": "pendientes", "omitir_enviados": false },
  "detalles": [ … ] }
```

**Error:** un `destinatarios` distinto de `todos`/`pendientes` responde `400 {"destinatarios": "Valor no válido. Usa: todos, pendientes."}`.

**Reglas fijas del backend** (el panel no tiene que filtrar nada por su cuenta):
- Nunca se incluyen invitaciones anuladas (`activa=false`) ni invitados `cancelado`, en ninguna opción.
- Por correo se omiten los invitados sin correo. Por WhatsApp, los que no tienen teléfono aparecen como fallidos en `detalles`, como hasta ahora.
- Si se envía `invitado_ids`, se manda solo a esos y se ignoran `destinatarios` y `omitir_enviados`.

## Cambios sugeridos en el panel

1. **`types/deliveries.schemas.ts`:**
   - un enum `massSendAudienceSchema = z.enum(['todos', 'pendientes'])`;
   - en `massSendFormSchema`, los campos `audience` y `skipAlreadySent: z.boolean()`;
   - opcional: `filtros` (nullish) en `massSendResultSchema`.
2. **`services/deliveries.service.ts`:** enviar `destinatarios: audience` y `omitir_enviados: skipAlreadySent` en el cuerpo de `massSend`.
3. **`MassSendCard.tsx`:**
   - Debajo del selector de canal, un segundo `RadioGroup` "Destinatarios" con dos opciones:
     - **Todos** ("Invitados activos, hayan respondido o no").
     - **Solo pendientes** ("Quienes aún no aceptan ni rechazan la invitación").
     Puede reutilizar los estilos `channelGroup`/`channelOption`.
   - Una casilla "Omitir a quienes ya la recibieron por este canal", marcada por defecto, con la ayuda "Desmárcalo para reenviarla, por ejemplo como recordatorio a los pendientes". Puede reutilizar el estilo `fallback`.
   - Valores por defecto: `audience: 'todos'`, `skipAlreadySent: true`. Así, sin tocar nada, se comporta como hoy.
   - El botón debe decir a quién va: "Enviar por WhatsApp a todos" / "Enviar por Correo a pendientes".
   - El diálogo de confirmación debe reflejar la elección. Por ejemplo:
     - "¿Enviar la invitación por WhatsApp a todos los participantes que aún no la recibieron?"
     - "¿Enviar la invitación por Correo solo a los pendientes (sin respuesta) entre los participantes con correo, incluso a quienes ya la recibieron?"
   - Actualizar la descripción de la tarjeta (hoy dice "Se envía solo a quienes aún no tienen un envío exitoso…"). Cambiar también el mensaje de resultado vacío ("No había participantes pendientes…") por algo como "No había participantes que cumplan los filtros para este canal".
4. **`constants/deliveries.constants.ts`:** textos de las dos opciones de destinatarios. El texto de confirmación fijo (`confirm`) de cada canal pasa a armarse según la elección.
5. **README del módulo:** mencionar los dos filtros nuevos.

## Criterios de aceptación

- Con los valores por defecto, el envío se comporta igual que hoy: va a todos los que aún no la recibieron por ese canal.
- Con "Solo pendientes", solo reciben la invitación los invitados con estado `pendiente`.
- Con la casilla desmarcada, también se reenvía a quienes ya la recibieron.
- El botón y el diálogo de confirmación indican claramente canal, destinatarios y si se reenvía.
- Tests (Vitest + MSW):
  - actualizar el test actual del envío masivo, porque el nombre del botón cambia a "Enviar por WhatsApp a todos";
  - añadir uno que elija "Solo pendientes", desmarque la casilla y compruebe el texto del diálogo.
- `npm run lint`, `npm run build` y `npm run test:run` sin errores.

## Despliegue

Desplegar el panel **después** del backend con este cambio (o a la vez). Con un backend anterior, los campos nuevos se ignoran: el envío iría a todos los que aún no la recibieron, aunque se haya elegido "Solo pendientes".
