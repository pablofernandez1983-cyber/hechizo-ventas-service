# Hechizo Ventas Service

API Flask que devuelve las ventas de hoy/ayer de Tiendanube en tiempo real para la app de Hechizo, y sincroniza los pedidos de los últimos días a Supabase.

## Stack

- Flask, Gunicorn (1 worker con `--threads 8`: la app pide /ventas, /ventas/mes y /ventas/empaquetar a la vez). OJO: Railway usa su propio startCommand e ignora el Procfile; las opciones reales están en la variable `GUNICORN_CMD_ARGS` (`--timeout 120 --threads 8`)
- Tiendanube API
- Supabase (Postgres, `DATABASE_URL`)
- Deploy: Railway (proyecto `hechizo-ventas-tn`), **siempre prendido** (`sleepApplication=false`) para que "ventas de hoy" cargue al instante

## Endpoints

| Ruta | Descripción |
|------|-------------|
| `GET /ventas` | Rápido (~1 s): hoy/ayer con una consulta liviana a TN (creados desde ayer, solo 6 campos); en background baja los últimos 3 días completos y los upsertea a Supabase (al abrir la app, como mucho una vez cada 5 min; con `?refrescar=1` — botón Actualizar ventas — siempre). El guardado sigue las mismas reglas que el reporte: borra canceladas/impagas, graba `creada` y reemplaza el detalle de cada orden |
| `GET /ventas/mes` | Lento (~2 s, todo el mes con campos mínimos): devuelve `pendientes_mes` y `mes` {total, cantidad} (pagados/autorizados creados en el mes, mismo criterio que hoy/ayer) para la tarjeta "Ventas del mes" de la app. Se llama en paralelo con `/ventas`, no lo bloquea |
| `GET /ventas` → `mes` | "Ventas del mes" rápida: suma del mes hasta ayer guardada en memoria (`_mes_base`, la recalcula /ventas/mes, o /ventas en background si tiene más de 10 min, y al arrancar) + lo de hoy. `null` si todavía no hay base del día |
| `GET /ventas/empaquetar` | ~1 s: `por_empaquetar` = pedidos `payment_status=paid`, `status=open`, `shipping_status=unpacked` (coincide con el filtro "Por empaquetar" del admin de TN). Tarjeta "Por empaquetar" de la app |
| `GET /pendientes` | Pedidos abiertos con pago pendiente de los últimos 30 días (TN filtra `payment_status=pending`), con teléfono normalizado para wa.me (549…) y el estado de la tabla `pendientes_pago` |
| `POST /pendientes/<orden_id>` | `{accion: descartar\|restaurar\|reclamado\|no_reclamado, numero}` → upsert en `pendientes_pago` (Supabase). Lo usa la pantalla "Pendientes de pago" de la app |
| `GET /pendientes/retirar` | Pedidos pagados para retiro en showroom, empaquetados y sin retirar (últimos 60 días), con `listo_desde` (status_history READY_FOR_PICKUP de `/orders/{id}/fulfillment-orders`, cacheado en memoria). Páginas en paralelo y `fields` reducidos (~5 s; ~11 s la primera vez) |
| `POST /pendientes/<orden_id>/cancelar` | Cancela en TN (`reason=customer`, `restock=true`, sin mail) **solo si sigue open + pending** (si no, 409); guarda `cancelado_en`. La app pide confirmar dos veces |
| `GET /pedido/<numero>` | Busca un pedido por su número (TN `/orders?q=`, filtra el exacto) con contacto, WhatsApp, destinataria, código de seguimiento, contenido, costo del envío y destino real (en envíos a sucursal sale de `shipping_pickup_details`; la `shipping_address` dice "No informado"). Lo usa "Pedido devuelto" en la app para avisarle a la clienta que el correo lo devolvió |
| `GET /ping` | Health check (única ruta abierta; el resto exige header `X-Web-Key` = `WEB_PASSWORD`) |

## Actualizaciones automáticas (`_horario_loop`, hora Argentina)

Como es el único servicio siempre prendido, hace de reloj de todo Hechizo (hilo dentro del proceso, solo en Railway):

| Hora | Qué hace |
|------|----------|
| 8, 11, 13, 18, 22 | Sincroniza los pedidos de TN de los últimos 3 días a Supabase |
| 10 | `POST /ejecutar` en el reporte (resultados completos) |
| 19 | `GET /stock-data?refresh=1` (recalcula y guarda el stock en S3) y después `POST /ejecutar` |

El reporte se duerme por inactividad; la llamada lo despierta (3 intentos con 30 s entre medio). Además, la app pide `/ventas` cada vez que se abre.

## Conexión con el ecosistema Hechizo

- Escribe en Supabase las tablas `ventas`/`ventas_detalle`, igual que `hechizo-reporte-nuevo` (upsert idempotente por `orden_id`).
- Ya no escribe en Google Sheets: la hoja `Ventas_diarias` (auditoría del formato KNIME, con datos personales de clientes) se dejó de llenar el 14/10/2026 porque nada la leía. El `index.html` viejo (dashboard con fallback a esa hoja) también se eliminó.
- `/trigger` y `/trigger/status` (escribían `PENDIENTE` en `Trigger!A1` para KNIME) se eliminaron el 3/10/2026: eran públicos y nadie los usaba

**No se solapa con `hechizo-reporte-nuevo`**: ambos leen Tiendanube directamente, pero para propósitos distintos. Este es dashboard tiempo real, el reporte es contabilidad mensual (minutos).

## Variables de entorno

```
TIENDANUBE_STORE_ID
TIENDANUBE_ACCESS_TOKEN
DATABASE_URL
WEB_PASSWORD
```
