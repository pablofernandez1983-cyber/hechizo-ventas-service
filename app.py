"""
Hechizo Bijou - Servicio de Ventas v3
- GET /ventas     → rápido: devuelve hoy/ayer con una consulta liviana a Tiendanube y,
                     en background, upsertea los últimos días a Supabase
                     (tabla 'ventas'/'ventas_detalle'). Sin pendientes_mes (ver /ventas/mes).
- GET /ventas/mes → lento (~2 s): trae todo el mes de Tiendanube y devuelve pendientes_mes
                     y las ventas del mes (pagados/autorizados, como hoy/ayer).
- GET /ventas/empaquetar → ~1 s: cuántos pedidos hay por empaquetar.
                     Pensado para llamarse en paralelo con /ventas, sin bloquearlo.
- GET /pedido/<numero> → un pedido por su número (pantalla "Pedido devuelto" de la app)
- GET /ping    → health check

El upsert a Supabase usa la misma tabla/esquema que hechizo-reporte-nuevo (que la
llena vía su reporte completo). Es una escritura idempotente (ON CONFLICT DO UPDATE
por orden_id) tomada siempre de TiendaNube en vivo, así que no compite con el reporte
completo — el que corrió más reciente gana, y ambos reflejan la misma verdad. Existe
para que "ayer" no dependa de que alguien corra el reporte completo después de la
última venta del día.
"""

from flask import Flask, jsonify, request
import hmac
import time
from flask_cors import CORS
import requests
import os
import re
import threading
from datetime import datetime, timedelta, timezone

app = Flask(__name__)
CORS(app)


# /ventas y /ventas/mes exigen la misma clave que el reporte (header X-Web-Key = WEB_PASSWORD).
# /ping queda abierta (despierta el servidor).
@app.before_request
def _auth():
    if request.method == "OPTIONS" or request.endpoint == "ping":
        return None
    password = os.environ.get("WEB_PASSWORD", "")
    if not password:
        return jsonify({"ok": False, "error": "WEB_PASSWORD no configurada"}), 503
    key = request.headers.get("X-Web-Key", "")
    if not hmac.compare_digest(key.encode(), password.encode()):
        time.sleep(0.5)
        return jsonify({"ok": False, "error": "Clave incorrecta"}), 401
    return None

STORE_ID     = os.environ.get("TIENDANUBE_STORE_ID")
ACCESS_TOKEN = os.environ.get("TIENDANUBE_ACCESS_TOKEN")
BASE_URL     = f"https://api.tiendanube.com/v1/{STORE_ID}"
TN_HEADERS   = {
    "Authentication": f"bearer {ACCESS_TOKEN}",
    "User-Agent": "HechizoBijou/1.0 (hechizobijou@gmail.com)"
}

TZ_AR        = timezone(timedelta(hours=-3))
DATABASE_URL = os.environ.get("DATABASE_URL", "")

def dia_ar(dt_utc_str):
    """Retorna YYYY-MM-DD en hora Argentina"""
    if not dt_utc_str:
        return ""
    try:
        dt = datetime.fromisoformat(dt_utc_str.replace("Z", "+00:00")).astimezone(TZ_AR)
        return dt.strftime("%Y-%m-%d")
    except:
        return ""

def safe_float(v):
    if v is None or v == "":
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    is_neg = s.startswith('-')
    s = re.sub(r'[A-Za-z\$\s]', '', s)
    if is_neg and not s.startswith('-'):
        s = '-' + s
    s = s.replace('.', '').replace(',', '.') if s.count(',') == 1 and s.rfind(',') > s.rfind('.') else s.replace(',', '')
    try:
        return float(s)
    except:
        return 0.0


# Mayoristas: hasta 2025 entraban con cupón MAYORISTA*. Desde 2026 la tienda usa
# una "tabla de precios" de TN (25% off, mín. $200k y 15 u.) que la API no expone:
# el pedido llega sin cupón y con cada línea por debajo de compare_at_price.
# Se detecta por eso; el umbral de fecha evita confundir liquidaciones viejas
# (2022-24 tenían precios tachados en casi todo el catálogo).
MAY_TABLA_DESDE = "2026-01-01"

def es_mayorista(o):
    coupons = o.get("coupon") or []
    if any("mayo" in (c.get("code", "") or "").lower() for c in coupons if isinstance(c, dict)):
        return True
    if (o.get("created_at") or "") < MAY_TABLA_DESDE:
        return False
    prods = o.get("products") or []
    unidades = rebajadas = 0
    for p in prods:
        q = int(safe_float(p.get("quantity", 0)))
        unidades += q
        if safe_float(p.get("compare_at_price")) > safe_float(p.get("price")) + 0.5:
            rebajadas += q
    return unidades >= 15 and safe_float(o.get("subtotal")) >= 200000 and rebajadas >= 0.9 * unidades

def es_moto(medio_env):
    m = (medio_env or "").lower()
    return any(x in m for x in (
        "mot", "mensajer", "mile",
        "entrega rapida", "entrega rápida", "epick", "e-pick",
        # oct-2026: TN lo renombró a "Envio Nube - Entrega a domicilio" (sigue siendo Epick)
        "entrega a domicilio",
    ))

def carrier_de(tracking, medio_env):
    """Transportista de un pedido (misma regla que hechizo-reporte-nuevo)."""
    t = str(tracking or "").strip()
    if t.startswith("36000"): return "andreani"
    if t.startswith("1978"):  return "correo"
    if es_moto(medio_env):    return "moto"
    return "otro"

def guardar_ventas_supabase(orders):
    """Upsertea a Supabase (tablas 'ventas'/'ventas_detalle'), mismo esquema y mismas reglas
    que guardar_ventas_db / guardar_ventas_detalle_db de hechizo-reporte-nuevo (si se cambia
    una, cambiar la otra). Escritura idempotente — no rompe nada si se llama seguido
    ni si corre en paralelo con el reporte completo (mismos datos, misma clave)."""
    if not DATABASE_URL or not orders:
        return
    try:
        import psycopg2
        import psycopg2.extras
    except Exception as e:
        print(f"[WARN] psycopg2 no disponible: {e}")
        return

    rows_ventas, detalle, excluidas = [], {}, []
    for o in orders:
        orden_id = o.get("id")
        if not orden_id: continue
        # canceladas / sin pagar: no deben quedar en ventas aunque antes estuvieran pagas
        if o.get("status") == "cancelled" or o.get("payment_status") not in ("paid", "authorized"):
            excluidas.append(int(orden_id))
            continue
        try:
            dt = datetime.fromisoformat(
                o.get("created_at", "").replace("Z", "+00:00")
            ).astimezone(TZ_AR)
        except:
            continue

        shipping_cust = safe_float(o.get("shipping_cost_customer", 0))
        carrier = carrier_de(o.get("shipping_tracking_number"), o.get("shipping_option"))
        is_may = es_mayorista(o)
        customer = o.get("customer") or {}
        rows_ventas.append((
            orden_id, dt.date(), dt.year, dt.month,
            customer.get("name", ""), customer.get("email", ""),
            safe_float(o.get("subtotal", 0)), safe_float(o.get("discount", 0)),
            shipping_cust, safe_float(o.get("total", 0)),
            "mayorista" if is_may else "minorista", carrier,
            o.get("payment_status", ""), o.get("shipping_status", ""),
            str(o.get("gateway_name", "") or o.get("gateway", "")),
            str(o.get("shipping_tracking_number", "") or ""),
            dt,
        ))

        for p in (o.get("products") or []):
            variante_id = p.get("variant_id") or p.get("id")
            if not variante_id: continue
            variant_values  = p.get("variant_values") or []
            variante_nombre = " / ".join(
                str(v.get("es") or v.get("en") or v.get("pt") or (list(v.values())[0] if v else ""))
                for v in variant_values if isinstance(v, dict)
            )
            cantidad = int(p.get("quantity") or 0)
            clave = (orden_id, variante_id)
            if clave in detalle:          # dos líneas de la misma variante: se suman
                detalle[clave][9] += cantidad
                continue
            detalle[clave] = [
                orden_id, dt.date(), dt.year, dt.month,
                p.get("product_id"), variante_id,
                p.get("name", "") or "", variante_nombre,
                p.get("sku", "") or "", cantidad,
                float(p.get("price") or 0),
            ]

    rows_detalle = [tuple(f) for f in detalle.values()]
    ids_pagas = [int(r[0]) for r in rows_ventas]
    if not rows_ventas and not excluidas:
        return

    conn = None
    try:
        conn = psycopg2.connect(DATABASE_URL, connect_timeout=10)
        with conn.cursor() as cur:
            psycopg2.extras.execute_batch(cur, """
                INSERT INTO ventas
                    (orden_id, fecha, anio, mes, cliente, email,
                     subtotal, descuento, envio_cobrado, total,
                     tipo, carrier, estado_pago, estado_envio, medio_pago, tracking, creada)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (orden_id) DO UPDATE SET
                    subtotal=EXCLUDED.subtotal, descuento=EXCLUDED.descuento,
                    envio_cobrado=EXCLUDED.envio_cobrado, total=EXCLUDED.total,
                    tipo=EXCLUDED.tipo, carrier=EXCLUDED.carrier,
                    estado_pago=EXCLUDED.estado_pago, estado_envio=EXCLUDED.estado_envio,
                    tracking=EXCLUDED.tracking, creada=EXCLUDED.creada
            """, rows_ventas, page_size=200)
            # El detalle se reemplaza entero por orden: si el pedido se editó quedan las
            # cantidades e ítems actuales. Las canceladas/impagas se borran.
            cur.execute("DELETE FROM ventas_detalle WHERE orden_id = ANY(%s)", (ids_pagas + excluidas,))
            if excluidas:
                cur.execute("DELETE FROM ventas WHERE orden_id = ANY(%s)", (excluidas,))
            if rows_detalle:
                psycopg2.extras.execute_batch(cur, """
                    INSERT INTO ventas_detalle
                        (orden_id, fecha, anio, mes, producto_id, variante_id,
                         producto_nombre, variante_nombre, sku, cantidad, precio_unitario)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """, rows_detalle, page_size=200)
        conn.commit()
        print(f"[INFO] Supabase: {len(rows_ventas)} ventas, {len(rows_detalle)} detalle upserteadas")
    except Exception as e:
        print(f"[WARN] guardar_ventas_supabase: {e}")
        if conn:
            try: conn.rollback()
            except: pass
    finally:
        if conn:
            try: conn.close()
            except: pass

def get_orders_tn(days=8):
    desde = (datetime.now(TZ_AR) - timedelta(days=days)).strftime("%Y-%m-%dT00:00:00-03:00")
    orders, page = [], 1
    tn_error = False
    while True:
        try:
            r = requests.get(f"{BASE_URL}/orders", headers=TN_HEADERS,
                           params={"page": page, "per_page": 200, "updated_at_min": desde}, timeout=20)
            r.raise_for_status()
            batch = r.json()
        except Exception as e:
            print(f"[ERROR] TN página {page}: {e}")
            if page == 1:
                tn_error = True  # Sin datos en absoluto
            break
        if not batch: break
        orders.extend(batch)
        if len(batch) < 200: break
        page += 1
    return orders, tn_error

# Para hoy/ayer alcanza con lo creado desde ayer y estos campos: ~20 KB contra
# ~1,3 MB de los pedidos completos (que traen productos, direcciones, etc.).
CAMPOS_RESUMEN = "id,number,status,payment_status,created_at,total"

def get_orders_resumen_tn(dias=1):
    desde = (datetime.now(TZ_AR) - timedelta(days=dias)).strftime("%Y-%m-%dT00:00:00-03:00")
    orders, page = [], 1
    while True:
        try:
            r = requests.get(f"{BASE_URL}/orders", headers=TN_HEADERS,
                             params={"page": page, "per_page": 200, "created_at_min": desde,
                                     "fields": CAMPOS_RESUMEN}, timeout=20)
            if r.status_code == 404: break   # así responde TN cuando no hay pedidos (ej. día 1 sin ventas)
            r.raise_for_status()
            batch = r.json()
        except Exception as e:
            print(f"[ERROR] TN resumen página {page}: {e}")
            return orders, page == 1
        if not batch: break
        orders.extend(batch)
        if len(batch) < 200: break
        page += 1
    return orders, False

SYNC_MIN_SEG = 300
_sync = {"ultimo": 0.0, "lock": threading.Lock()}

def _sincronizar_tn_background(forzar=True):
    """Baja los pedidos completos de los últimos días y los persiste en Supabase.
    forzar=False (la app al abrirse): no repite si ya se bajó hace menos de 5 minutos.
    forzar=True (botón Actualizar, horario): baja siempre."""
    with _sync["lock"]:   # de a una: dos bajadas a la vez escribirían lo mismo
        if not forzar and time.time() - _sync["ultimo"] < SYNC_MIN_SEG:
            return
        orders_tn, tn_error = get_orders_tn(days=3)
        if not tn_error:
            _persistir_orden_tn(orders_tn)
            _sync["ultimo"] = time.time()

def _persistir_orden_tn(orders_tn):
    """Guarda en Supabase. Corre en background, después de responder /ventas."""
    try:
        guardar_ventas_supabase(orders_tn)
    except Exception as e:
        print(f"[WARN] No se pudo sincronizar Supabase: {e}")

def calcular_pendientes(orders_tn):
    """Calcula órdenes pendientes de pago (pending/unpaid) para hoy, ayer y el mes actual."""
    ahora_ar   = datetime.now(TZ_AR)
    hoy_str    = ahora_ar.strftime("%Y-%m-%d")
    ayer_str   = (ahora_ar - timedelta(days=1)).strftime("%Y-%m-%d")
    mes_prefix = ahora_ar.strftime("%Y-%m")

    pend_hoy  = {"total": 0.0, "cantidad": 0}
    pend_ayer = {"total": 0.0, "cantidad": 0}
    pend_mes  = {"cantidad": 0}

    for o in orders_tn:
        if o.get("status") == "cancelled": continue
        if o.get("payment_status") not in ("pending", "unpaid"): continue
        dia = dia_ar(o.get("created_at", ""))
        if not dia: continue
        try:
            total = float(o.get("total", 0))
        except:
            total = 0.0
        if dia == hoy_str:
            pend_hoy["total"]    += total
            pend_hoy["cantidad"] += 1
        if dia == ayer_str:
            pend_ayer["total"]    += total
            pend_ayer["cantidad"] += 1
        if dia.startswith(mes_prefix):
            pend_mes["cantidad"] += 1

    return pend_hoy, pend_ayer, pend_mes


def calcular_resumen(orders_tn):
    """Calcula hoy/ayer a partir de las órdenes de Tiendanube (fuente de verdad).
    Solo cuenta órdenes con payment_status paid o authorized, igual que el reporte general."""
    ahora_ar = datetime.now(TZ_AR)
    hoy_str  = ahora_ar.strftime("%Y-%m-%d")
    ayer_str = (ahora_ar - timedelta(days=1)).strftime("%Y-%m-%d")
    acum = {hoy_str: {"total": 0.0, "cantidad": 0}, ayer_str: {"total": 0.0, "cantidad": 0}}

    for o in orders_tn:
        if o.get("payment_status") not in ("paid", "authorized"): continue
        dia = dia_ar(o.get("created_at", ""))
        if dia not in acum: continue
        try:
            acum[dia]["total"]    += float(o.get("total", 0))
            acum[dia]["cantidad"] += 1
        except: pass

    return acum, hoy_str, ayer_str


@app.route("/ventas")
def ventas():
    """Rápido: solo hoy/ayer (pedidos creados desde ayer, campos mínimos). Sin pendientes_mes
    — eso requiere traer todo el mes, que es lo lento. Ver /ventas/mes."""
    if not STORE_ID or not ACCESS_TOKEN:
        return jsonify({"ok": False, "error": "Credenciales TN no configuradas"}), 500

    ahora_ar       = datetime.now(TZ_AR)
    actualizado_en = ahora_ar.strftime("%Y-%m-%dT%H:%M:%S-03:00")

    # 1. Traer solo lo creado desde ayer, con los campos mínimos — alcanza para hoy/ayer
    orders_tn, tn_error = get_orders_resumen_tn()
    if tn_error:
        return jsonify({"ok": False, "error": "Error al conectar con TiendaNube"}), 502

    # 2. Bajar los pedidos completos y persistir en Supabase en background. Al abrir la app,
    #    como mucho una vez cada 5 minutos; con ?refrescar=1 (botón Actualizar) siempre.
    forzar = request.args.get("refrescar") == "1"
    threading.Thread(target=_sincronizar_tn_background, kwargs={"forzar": forzar}, daemon=True).start()

    # 3. Calcular resumen hoy/ayer y pendientes de esos mismos días
    acum, hoy_str, ayer_str = calcular_resumen(orders_tn)
    hoy_data  = acum[hoy_str]
    ayer_data = acum[ayer_str]
    pend_hoy, pend_ayer, _ = calcular_pendientes(orders_tn)  # pend_mes acá sería incompleto

    # Ventas del mes = lo guardado hasta ayer + hoy (None si todavía no hay base de hoy)
    mes = None
    if _mes_base["hoy"] == hoy_str:
        mes = {"mes": _mes_base["mes"], "total": round(_mes_base["total"] + hoy_data["total"], 2),
               "cantidad": _mes_base["cantidad"] + hoy_data["cantidad"]}
    if _mes_base["hoy"] != hoy_str or time.time() - _mes_base["ts"] > 600:
        threading.Thread(target=_refrescar_mes_base, daemon=True).start()

    variacion = None
    if ayer_data["total"] > 0:
        variacion = round((hoy_data["total"] - ayer_data["total"]) / ayer_data["total"] * 100, 1)

    return jsonify({
        "ok": True,
        "actualizadoEn": actualizado_en,
        "hoy":  {"fecha": hoy_str,  "total": round(hoy_data["total"], 2),  "cantidad": hoy_data["cantidad"]},
        "ayer": {"fecha": ayer_str, "total": round(ayer_data["total"], 2), "cantidad": ayer_data["cantidad"]},
        "pendientes_hoy":  {"total": round(pend_hoy["total"],  2), "cantidad": pend_hoy["cantidad"]},
        "pendientes_ayer": {"total": round(pend_ayer["total"], 2), "cantidad": pend_ayer["cantidad"]},
        "variacion": variacion,
        "mes": mes,
    })


@app.route("/ventas/mes")
def ventas_mes():
    """pendientes_mes: pedidos creados este mes, solo los campos mínimos (antes bajaba
    los pedidos completos y tardaba 6-11 s). No persiste nada: /ventas ya sincroniza
    a Supabase todo lo que cambió en los últimos 3 días."""
    if not STORE_ID or not ACCESS_TOKEN:
        return jsonify({"ok": False, "error": "Credenciales TN no configuradas"}), 500

    orders_tn, tn_error = get_orders_resumen_tn(dias=datetime.now(TZ_AR).day - 1)
    if tn_error:
        return jsonify({"ok": False, "error": "Error al conectar con TiendaNube"}), 502

    _, _, pend_mes = calcular_pendientes(orders_tn)
    mes = _guardar_mes_base(orders_tn)
    return jsonify({"ok": True, "pendientes_mes": {"cantidad": pend_mes["cantidad"]}, "mes": mes})


# Ventas del mes rápidas: la suma del mes HASTA AYER queda en memoria (la recalcula cada
# /ventas/mes, o /ventas en background si tiene más de 10 min) y /ventas le suma lo de hoy,
# que ya trae. Así "Ventas del mes" llega junto con "Ventas de hoy" (~1 s, no ~2,5 s).
_mes_base = {"hoy": None, "mes": None, "total": 0.0, "cantidad": 0, "ts": 0.0}
_mes_base_lock = threading.Lock()

def _guardar_mes_base(orders_tn):
    """Mes completo (pagados o autorizados, por fecha de creación, mismo criterio que hoy/ayer);
    guarda aparte lo de antes de hoy."""
    ahora = datetime.now(TZ_AR)
    mes_prefix, hoy_str = ahora.strftime("%Y-%m"), ahora.strftime("%Y-%m-%d")
    tot = {"total": 0.0, "cantidad": 0}
    base = {"total": 0.0, "cantidad": 0}
    for o in orders_tn:
        if o.get("payment_status") not in ("paid", "authorized"): continue
        dia = dia_ar(o.get("created_at", "")) or ""
        if not dia.startswith(mes_prefix): continue
        v = safe_float(o.get("total"))
        tot["total"] += v; tot["cantidad"] += 1
        if dia != hoy_str:
            base["total"] += v; base["cantidad"] += 1
    _mes_base.update(hoy=hoy_str, mes=mes_prefix, total=base["total"], cantidad=base["cantidad"], ts=time.time())
    return {"mes": mes_prefix, "total": round(tot["total"], 2), "cantidad": tot["cantidad"]}

def _refrescar_mes_base():
    if not _mes_base_lock.acquire(blocking=False):
        return   # ya hay uno calculando
    try:
        orders_tn, tn_error = get_orders_resumen_tn(dias=datetime.now(TZ_AR).day - 1)
        if not tn_error:
            _guardar_mes_base(orders_tn)
    finally:
        _mes_base_lock.release()


@app.route("/ventas/empaquetar")
def ventas_empaquetar():
    """Cantidad de pedidos por empaquetar, igual que el filtro de Tiendanube: pagados,
    abiertos y sin empaquetar (~1 s). Aparte de /ventas/mes para no esperarlo."""
    if not STORE_ID or not ACCESS_TOKEN:
        return jsonify({"ok": False, "error": "Credenciales TN no configuradas"}), 500
    emp = _tn_ordenes({"payment_status": "paid", "status": "open",
                       "shipping_status": "unpacked", "fields": "id"})
    if emp is None:
        return jsonify({"ok": False, "error": "Error al conectar con TiendaNube"}), 502
    return jsonify({"ok": True, "por_empaquetar": len(emp)})


# ── Pendientes de pago (pantalla para reclamarlos por WhatsApp) ──────────────
# Lo que se descartó o ya se reclamó vive en Supabase (tabla pendientes_pago) para
# que se vea igual desde cualquier celu.

def whatsapp_ar(tel):
    """Teléfono de TN → número para wa.me. Los celulares de Argentina necesitan el 9
    después del 54 (TN suele guardarlos como +54 11 ...)."""
    d = re.sub(r"\D", "", tel or "")
    if not d:
        return ""
    if d.startswith("0"):
        d = d.lstrip("0")
    if not d.startswith("54"):
        d = "54" + d
    if not d.startswith("549"):
        d = "549" + d[2:]
    return d

def medio_pendiente(o):
    nombre = (o.get("gateway_name") or "").strip()
    n = nombre.lower()
    if "transfer" in n:
        tipo = "transferencia"
    elif "efectivo" in n:
        tipo = "efectivo"
    else:
        tipo = "otro"
    return tipo, nombre

def _db():
    import psycopg2
    return psycopg2.connect(DATABASE_URL, connect_timeout=10)

@app.route("/pendientes")
def pendientes():
    """Pedidos abiertos con pago pendiente de los últimos 30 días, con lo necesario para
    escribirles por WhatsApp y el estado guardado (descartado / reclamado_en)."""
    if not STORE_ID or not ACCESS_TOKEN:
        return jsonify({"ok": False, "error": "Credenciales TN no configuradas"}), 500

    desde = (datetime.now(TZ_AR) - timedelta(days=30)).strftime("%Y-%m-%dT00:00:00-03:00")
    orders = _tn_ordenes({"status": "open", "payment_status": "pending", "created_at_min": desde})
    if orders is None:
        return jsonify({"ok": False, "error": "Error al conectar con TiendaNube"}), 502
    estado = _estado_seguimiento(orders)
    lista = [_fila_pendiente(o, estado) for o in orders]
    lista.sort(key=lambda x: x["creado"] or "", reverse=True)
    return jsonify({"ok": True, "pendientes": lista, "feriados": feriados_ar()})

# Feriados nacionales (incluye puentes no laborables) para el plazo de pago en horas
# hábiles. Fuente: ArgentinaDatos; se piden una vez por mes (no hace falta más). Si falla, la app cuenta solo fines de semana.
_feriados = {"hasta": 0, "fechas": []}

def feriados_ar():
    if time.time() < _feriados["hasta"]:
        return _feriados["fechas"]
    anio = datetime.now(TZ_AR).year
    fechas = []
    for a in (anio - 1, anio, anio + 1):
        try:
            # Sin User-Agent propio la API responde 403 a python-requests
            r = requests.get(f"https://api.argentinadatos.com/v1/feriados/{a}", timeout=10,
                             headers={"User-Agent": "HechizoBijou/1.0 (hechizobijou@gmail.com)"})
            r.raise_for_status()
            fechas += [f["fecha"] for f in r.json() if f.get("fecha")]
        except Exception as e:
            print(f"[WARN] feriados {a}: {e}")
    if fechas:
        _feriados.update(hasta=time.time() + 30 * 86400, fechas=sorted(set(fechas)))
    return _feriados["fechas"]

def _tn_ordenes(params):
    """Todas las páginas de /orders con esos filtros; None si TN falla. TN responde 404
    cuando no hay resultados (también en la página 1: nada por empaquetar, sin pendientes)."""
    orders, page = [], 1
    while True:
        try:
            r = requests.get(f"{BASE_URL}/orders", headers=TN_HEADERS,
                             params={**params, "page": page, "per_page": 200}, timeout=30)
            if r.status_code == 404:
                break
            r.raise_for_status()
            batch = r.json()
        except Exception as e:
            print(f"[ERROR] TN órdenes página {page}: {e}")
            return None
        if not batch: break
        orders.extend(batch)
        if len(batch) < 200: break
        page += 1
    return orders

def _estado_seguimiento(orders):
    """{orden_id: (descartado, reclamado_en)} desde la tabla pendientes_pago."""
    estado = {}
    if DATABASE_URL and orders:
        conn = None
        try:
            conn = _db()
            with conn.cursor() as cur:
                cur.execute("SELECT orden_id, descartado, reclamado_en FROM pendientes_pago WHERE orden_id = ANY(%s)",
                            ([int(o["id"]) for o in orders],))
                for oid, desc, recl in cur.fetchall():
                    estado[oid] = (desc, recl.isoformat() if recl else None)
        except Exception as e:
            print(f"[WARN] pendientes_pago: {e}")
        finally:
            if conn: conn.close()
    return estado

def _fila_pendiente(o, estado):
    cliente = o.get("customer") or {}
    tel = o.get("contact_phone") or cliente.get("phone") or ""
    tipo, medio = medio_pendiente(o)
    desc, recl = estado.get(int(o["id"]), (False, None))
    return {
        "id": o["id"],
        "numero": o.get("number"),
        "creado": o.get("created_at"),
        "total": safe_float(o.get("total")),
        "nombre": (o.get("contact_name") or cliente.get("name") or "").strip(),
        "telefono": tel,
        "whatsapp": whatsapp_ar(tel),
        "medio": medio,
        "medio_tipo": tipo,
        # unpacked = sin empaquetar; unshipped = empaquetado (en efectivo: listo para retirar)
        "preparacion": o.get("shipping_status"),
        "productos": [p.get("name") for p in o.get("products") or []],
        "descartado": desc,
        "reclamado_en": recl,
    }

# Fecha en que cada pedido pasó a "listo para retirar". No cambia, así que se guarda en
# memoria y solo se le pide a TN la de los pedidos nuevos.
_listo_desde = {}

def _fecha_listo(orden_id):
    try:
        r = requests.get(f"{BASE_URL}/orders/{orden_id}/fulfillment-orders", headers=TN_HEADERS, timeout=20)
        r.raise_for_status()
        fechas = []
        for fo in r.json() or []:
            for h in fo.get("status_history") or []:
                if h.get("to_status") == "READY_FOR_PICKUP" and h.get("happened_at"):
                    fechas.append(h["happened_at"])
            if not fechas and fo.get("fulfilled_at"):
                fechas.append(fo["fulfilled_at"])
        return max(fechas) if fechas else None
    except Exception as e:
        print(f"[WARN] fulfillment-orders {orden_id}: {e}")
        return None

CAMPOS_RETIRAR = ("id,number,status,payment_status,shipping_status,shipping_pickup_type,created_at,"
                  "updated_at,total,contact_name,contact_phone,gateway_name")  # sin productos: no se muestran

@app.route("/pendientes/retirar")
def pendientes_retirar():
    """Pedidos pagados para retirar por el showroom que están empaquetados y sin retirar
    (últimos 60 días), con la fecha desde la que están listos. Muchos ya se retiraron
    pero nunca se marcaron en TN: por eso la ventana corta."""
    if not STORE_ID or not ACCESS_TOKEN:
        return jsonify({"ok": False, "error": "Credenciales TN no configuradas"}), 500
    desde = (datetime.now(TZ_AR) - timedelta(days=60)).strftime("%Y-%m-%dT00:00:00-03:00")
    # 2 meses son ~500 pedidos: solo los campos que se usan y las páginas en paralelo
    # (de a una y completos tardaba ~20 s)
    from concurrent.futures import ThreadPoolExecutor
    params = {"status": "open", "created_at_min": desde, "fields": CAMPOS_RETIRAR}
    def _pagina(n):
        try:
            r = requests.get(f"{BASE_URL}/orders", headers=TN_HEADERS,
                             params={**params, "page": n, "per_page": 200}, timeout=30)
            if r.status_code == 404:
                return []
            r.raise_for_status()
            return r.json()
        except Exception as e:
            print(f"[ERROR] TN retirar página {n}: {e}")
            return None
    orders, desde_pag = [], 1
    while True:
        with ThreadPoolExecutor(max_workers=4) as ex:
            paginas = list(ex.map(_pagina, range(desde_pag, desde_pag + 4)))
        if any(p is None for p in paginas):
            return jsonify({"ok": False, "error": "Error al conectar con TiendaNube"}), 502
        for p in paginas:
            orders.extend(p)
        if len(paginas[-1]) < 200:
            break
        desde_pag += 4
    # Los que todavía no pagaron (efectivo) ya aparecen arriba, en pendientes de pago
    orders = [o for o in orders if o.get("shipping_pickup_type") == "pickup"
              and o.get("shipping_status") == "unshipped"
              and o.get("payment_status") in ("paid", "authorized")]

    faltan = [o["id"] for o in orders if o["id"] not in _listo_desde]
    if faltan:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=4) as ex:
            for oid, fecha in zip(faltan, ex.map(_fecha_listo, faltan)):
                if fecha:
                    _listo_desde[oid] = fecha

    estado = _estado_seguimiento(orders)
    lista = []
    for o in orders:
        fila = _fila_pendiente(o, estado)
        fila["tipo"] = "retirar"
        fila["listo_desde"] = _listo_desde.get(o["id"]) or o.get("updated_at")
        lista.append(fila)
    return jsonify({"ok": True, "pedidos": lista})

@app.route("/pendientes/<int:orden_id>", methods=["POST"])
def pendiente_accion(orden_id):
    """accion: descartar | restaurar | reclamado | no_reclamado"""
    body = request.get_json(silent=True) or {}
    accion = body.get("accion")
    sets = {
        "descartar": "descartado = true",
        "restaurar": "descartado = false",
        "reclamado": "reclamado_en = now()",
        "no_reclamado": "reclamado_en = null",
    }.get(accion)
    if not sets:
        return jsonify({"ok": False, "error": "accion inválida"}), 400
    if not DATABASE_URL:
        return jsonify({"ok": False, "error": "Sin base de datos"}), 500
    conn = None
    try:
        conn = _db()
        with conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO pendientes_pago (orden_id, numero) VALUES (%s, %s) "
                "ON CONFLICT (orden_id) DO NOTHING", (orden_id, body.get("numero")))
            cur.execute(f"UPDATE pendientes_pago SET {sets}, actualizado = now() WHERE orden_id = %s",
                        (orden_id,))
    except Exception as e:
        print(f"[ERROR] pendientes_pago {orden_id}: {e}")
        return jsonify({"ok": False, "error": "No se pudo guardar"}), 500
    finally:
        if conn: conn.close()
    return jsonify({"ok": True})

@app.route("/pendientes/<int:orden_id>/cancelar", methods=["POST"])
def pendiente_cancelar(orden_id):
    """Cancela en Tiendanube un pedido que sigue abierto y sin pagar (vuelve el stock, sin
    mail a la clienta). La app pide confirmar dos veces antes de llamar acá."""
    if not STORE_ID or not ACCESS_TOKEN:
        return jsonify({"ok": False, "error": "Credenciales TN no configuradas"}), 500
    try:
        r = requests.get(f"{BASE_URL}/orders/{orden_id}", headers=TN_HEADERS, timeout=20)
        r.raise_for_status()
        o = r.json()
    except Exception as e:
        print(f"[ERROR] TN orden {orden_id}: {e}")
        return jsonify({"ok": False, "error": "No se pudo leer el pedido en Tiendanube"}), 502
    # Por seguridad solo se cancela lo que sigue pendiente: si mientras tanto pagó, no se toca
    if o.get("status") != "open" or o.get("payment_status") != "pending":
        return jsonify({"ok": False, "error": f"El pedido ya no está pendiente ({o.get('status')}/{o.get('payment_status')})"}), 409

    r = requests.post(f"{BASE_URL}/orders/{orden_id}/cancel", headers=TN_HEADERS,
                      json={"reason": "customer", "email": False, "restock": True}, timeout=30)
    if r.status_code >= 400:
        print(f"[ERROR] TN cancelar {orden_id}: {r.status_code} {r.text[:300]}")
        if r.status_code in (401, 403):
            return jsonify({"ok": False, "error": "La clave de Tiendanube no tiene permiso para cancelar pedidos"}), 502
        return jsonify({"ok": False, "error": f"Tiendanube rechazó la cancelación ({r.status_code})"}), 502
    print(f"[PENDIENTES] Cancelado pedido #{o.get('number')} ({orden_id})")

    if DATABASE_URL:
        conn = None
        try:
            conn = _db()
            with conn, conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO pendientes_pago (orden_id, numero, cancelado_en) VALUES (%s, %s, now()) "
                    "ON CONFLICT (orden_id) DO UPDATE SET cancelado_en = now(), actualizado = now()",
                    (orden_id, o.get("number")))
        except Exception as e:
            print(f"[WARN] pendientes_pago cancelado {orden_id}: {e}")
        finally:
            if conn: conn.close()
    return jsonify({"ok": True})


@app.route("/pedido/<int:numero>")
def pedido_por_numero(numero):
    """Busca un pedido por su número (#) para escribirle a la clienta, p. ej. cuando el
    correo lo devolvió. TN busca con q= por número, nombre o mail: se filtra el exacto."""
    if not STORE_ID or not ACCESS_TOKEN:
        return jsonify({"ok": False, "error": "Credenciales TN no configuradas"}), 500
    try:
        r = requests.get(f"{BASE_URL}/orders", headers=TN_HEADERS, params={"q": str(numero)}, timeout=30)
        if r.status_code == 404:
            return jsonify({"ok": False, "error": f"No existe el pedido #{numero}"}), 404
        r.raise_for_status()
        o = next((x for x in r.json() if x.get("number") == numero), None)
    except Exception as e:
        print(f"[ERROR] TN pedido #{numero}: {e}")
        return jsonify({"ok": False, "error": "Error al conectar con TiendaNube"}), 502
    if not o:
        return jsonify({"ok": False, "error": f"No existe el pedido #{numero}"}), 404
    fila = _fila_pendiente(o, {})
    # En envíos a sucursal la dirección de envío viene "No informado" y el envío como
    # "Punto de retiro": lo real está en shipping_pickup_details
    retiro = o.get("shipping_pickup_details") or {}
    dire = retiro.get("address") or o.get("shipping_address") or {}
    calle = " ".join(str(dire.get(k) or "").strip() for k in ("address", "number")).strip()
    # Localidad, ciudad y provincia suelen repetirse ("Capital Federal, Capital Federal")
    lugar = ", ".join(dict.fromkeys(x for x in (str(dire.get(k) or "").strip()
                                                for k in ("locality", "city", "province")) if x))
    # Si el envío fue gratis para la clienta, el costo real lo pagó Hechizo
    costo = safe_float(o.get("shipping_cost_customer")) or safe_float(o.get("shipping_cost_owner"))
    fila.update({
        "tipo": "devuelto",
        "destinataria": ((o.get("shipping_address") or {}).get("name") or "").strip() or fila["nombre"],
        "envio": (retiro.get("name") or o.get("shipping_option") or "").strip(),
        "direccion": ", ".join(x for x in (calle, str(dire.get("floor") or "").strip(), lugar) if x),
        "seguimiento": o.get("shipping_tracking_number") or "",
        "seguimiento_url": o.get("shipping_tracking_url") or "",
        "envio_costo": round(costo, 2),
        "despachado": o.get("shipped_at"),
        "contenido": [f'{p.get("name")} ×{p.get("quantity")}' for p in o.get("products") or []],
        "estado": o.get("status"),
        "pago": o.get("payment_status"),
    })
    return jsonify({"ok": True, "pedido": fila})


# ─── Estado de entrega de los pedidos (Resultados → tocar "Ventas del mes") ───
# TN guarda la preparación en shipping_status (unpacked → unshipped → shipped → delivered) y el
# detalle en fulfillments[].status (UNPACKED, PACKED, READY_FOR_PICKUP, DISPATCHED, DELIVERED);
# "con etiqueta" = el fulfillment ya tiene código de seguimiento. Para lo despachado por Correo /
# Andreani se suma lo que leyó la revisión diaria (tabla envios_seguimiento, del reporte).
CAMPOS_ESTADOS = ("id,number,status,payment_status,shipping_status,shipping_pickup_type,shipping_option,"
                  "shipping_tracking_number,created_at,paid_at,shipped_at,total,contact_name,fulfillments")

def _fila_estado(o, seg):
    fs = o.get("fulfillments") or []
    st = (fs[0].get("status") if fs else None) or ""
    trk = str(o.get("shipping_tracking_number") or "") or next(
        ((f.get("tracking_info") or {}).get("code") or "" for f in fs if (f.get("tracking_info") or {}).get("code")), "")
    opcion = str(o.get("shipping_option") or "")
    if "showroom" in opcion.lower() or "devoto" in opcion.lower():
        entrega = "devoto"
    elif o.get("shipping_pickup_type") == "pickup":
        entrega = "sucursal"           # punto de retiro del Correo / Andreani
    else:
        entrega = "domicilio"
    ss = o.get("shipping_status")
    nota = trk if (" " in trk.strip() or (trk and not re.search(r"\d", trk))) else None
    if nota:
        trk = ""
    if ss == "delivered" or st == "DELIVERED" or (nota and re.search(r"entregad|retirad|retir[oó]", nota, re.I)):
        estado = "entregado"
    elif ss == "shipped" or st == "DISPATCHED":
        estado = "enviado"
    elif st == "READY_FOR_PICKUP" or (ss == "unshipped" and entrega == "devoto"):
        estado = "para_retirar"
    elif ss == "unshipped" or st == "PACKED":
        estado = "con_etiqueta" if trk else "sin_etiqueta"
    else:
        estado = "sin_empaquetar"
    s = seg.get(int(o["id"])) or {}
    if estado == "enviado" and s.get("estado") == "retirado":
        estado = "entregado"           # el Correo ya lo entregó aunque TN no se enteró
    return {
        "id": o["id"], "numero": o.get("number"), "nombre": (o.get("contact_name") or "").strip(),
        "total": safe_float(o.get("total")), "creado": o.get("created_at"),
        "pagado": o.get("paid_at") or o.get("created_at"), "enviado_at": o.get("shipped_at"),
        "entrega": entrega, "opcion": opcion, "estado": estado,
        "carrier": "correo" if trk.startswith("1978") else "andreani" if trk.startswith("36000") else (None if not trk else "otro"),
        "tracking": trk or None, "nota": nota,
        "seguimiento": s.get("estado"), "ultimo_evento": s.get("ultimo_evento"),
        "ultimo_evento_at": s.get("ultimo_evento_at"), "limite_retiro": s.get("limite_retiro"),
    }

# Seguimiento del Correo en el momento, para los despachados que la revisión diaria (solo 30 días)
# no tiene: TN a veces nunca pasa a "delivered" aunque el paquete llegó. Cache 6 h por tracking.
CORREO_URL = "https://www.correoargentino.com.ar/sites/all/modules/custom/ca_forms/api/wsFacade.php"
RX_CORREO = re.compile(r'Fecha:">(.*?)</td><td data-title="Planta:">(.*?)</td>'
                       r'<td data-title="Historia:">(.*?)</td><td data-title="Estado:">(.*?)</td>', re.S)
_correo_cache = {}

def _correo_estado(tracking):
    hit = _correo_cache.get(tracking)
    if hit and time.time() - hit[0] < 6 * 3600:
        return hit[1]
    try:
        r = requests.post(CORREO_URL, data={"action": "ecommerce", "id": tracking},
                          headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
        r.raise_for_status()
        filas = RX_CORREO.findall(r.content.decode("utf-8-sig", "replace"))
    except Exception as e:
        print(f"[WARN] Correo {tracking}: {e}")
        return None
    ev = []
    for f, _planta, hist, est in filas:
        try:
            dt = datetime.strptime(f.strip(), "%d-%m-%Y %H:%M").replace(tzinfo=TZ_AR)
        except ValueError:
            continue
        ev.append((dt, hist.strip(), est.strip().upper()))
    ev.sort(key=lambda e: e[0])
    ests = [e[2] for e in ev]
    if any(e in ("ENTREGADO", "ENTREGA EN SUCURSAL") for e in ests):
        estado = "retirado"
    elif any(e.startswith("RETORNAND") or e.startswith("PLAZO VENCIDO") for e in ests):
        estado = "devuelto"
    elif "EN ESPERA EN SUCURSAL" in ests:
        estado = "en_sucursal"
    elif any(e.startswith("DOMICILIO CERRADO") for e in ests):
        estado = "domicilio_cerrado"
    else:
        estado = "en_camino"
    res = {"estado": estado,
           "ultimo_evento": ((ev[-1][2] or ev[-1][1]).capitalize() if ev else None),
           "ultimo_evento_at": ev[-1][0].isoformat() if ev else None, "limite_retiro": None}
    _correo_cache[tracking] = (time.time(), res)
    return res

def _situacion(f):
    return f"{f['estado']}|{f.get('seguimiento') or ''}"

@app.route("/ventas/estados/<int:orden_id>/revisado", methods=["POST"])
def ventas_estado_revisado(orden_id):
    """Marca un caso atípico como revisado (sigue en la lista, en verde) o quitado (sale de la lista),
    o lo desmarca. body: {revisado, accion: revisado|quitado, situacion, numero, nota}"""
    b = request.get_json(silent=True) or {}
    conn = None
    try:
        conn = _db()
        with conn, conn.cursor() as cur:
            if b.get("revisado"):
                sit = str(b.get("situacion") or "")[:80]
                if not sit:
                    return jsonify({"ok": False, "error": "falta situacion"}), 400
                acc = "quitado" if b.get("accion") == "quitado" else "revisado"
                cur.execute("""INSERT INTO pedidos_revisados (orden_id, numero, situacion, nota, revisado_en, accion)
                               VALUES (%s, %s, %s, %s, now(), %s)
                               ON CONFLICT (orden_id) DO UPDATE SET situacion = excluded.situacion,
                                 nota = coalesce(excluded.nota, pedidos_revisados.nota), numero = excluded.numero,
                                 revisado_en = now(), accion = excluded.accion""",
                            (orden_id, b.get("numero"), sit, (str(b.get("nota") or "").strip()[:300] or None), acc))
            else:
                cur.execute("DELETE FROM pedidos_revisados WHERE orden_id = %s", (orden_id,))
    except Exception as e:
        print(f"[ERROR] pedidos_revisados {orden_id}: {e}")
        return jsonify({"ok": False, "error": "No se pudo guardar"}), 500
    finally:
        if conn: conn.close()
    return jsonify({"ok": True})

@app.route("/ventas/estados")
def ventas_estados():
    """Pedidos pagados desde el 1º del mes pedido (?mes=YYYY-MM, por defecto el actual) o de los
    últimos 60 días, lo que sea antes, con su estado de entrega. La app arma el resumen del mes
    y la lista de lo que todavía no se entregó (de cualquier mes de la ventana)."""
    if not STORE_ID or not ACCESS_TOKEN:
        return jsonify({"ok": False, "error": "Credenciales TN no configuradas"}), 500
    ahora = datetime.now(TZ_AR)
    mes = request.args.get("mes") or ahora.strftime("%Y-%m")
    if not re.fullmatch(r"\d{4}-\d{2}", mes):
        return jsonify({"ok": False, "error": "mes inválido"}), 400
    ini_mes = datetime(int(mes[:4]), int(mes[5:]), 1, tzinfo=TZ_AR)
    desde = min(ini_mes, (ahora - timedelta(days=60)).replace(hour=0, minute=0, second=0, microsecond=0))
    from concurrent.futures import ThreadPoolExecutor
    params = {"payment_status": "paid", "created_at_min": desde.strftime("%Y-%m-%dT%H:%M:%S-03:00"),
              "fields": CAMPOS_ESTADOS}
    def _pagina(n):
        try:
            r = requests.get(f"{BASE_URL}/orders", headers=TN_HEADERS,
                             params={**params, "page": n, "per_page": 200}, timeout=30)
            if r.status_code == 404:
                return []
            r.raise_for_status()
            return r.json()
        except Exception as e:
            print(f"[ERROR] TN estados página {n}: {e}")
            return None
    orders, pag = [], 1
    while True:
        with ThreadPoolExecutor(max_workers=4) as ex:
            paginas = list(ex.map(_pagina, range(pag, pag + 4)))
        if any(p is None for p in paginas):
            return jsonify({"ok": False, "error": "Error al conectar con TiendaNube"}), 502
        for p in paginas:
            orders.extend(p)
        if len(paginas[-1]) < 200:
            break
        pag += 4
    orders = [o for o in orders if o.get("status") != "cancelled"]
    seg, revision, revisados = {}, None, {}
    if DATABASE_URL and orders:
        conn = None
        try:
            conn = _db()
            with conn.cursor() as cur:
                cur.execute("""SELECT order_id, estado, ultimo_evento, ultimo_evento_at, limite_retiro
                               FROM envios_seguimiento WHERE order_id = ANY(%s)""", ([int(o["id"]) for o in orders],))
                for oid, est, ev, ev_at, lim in cur.fetchall():
                    seg[oid] = {"estado": est, "ultimo_evento": ev,
                                "ultimo_evento_at": ev_at.isoformat() if ev_at else None,
                                "limite_retiro": lim.isoformat() if lim else None}
                cur.execute("SELECT valor FROM envios_config WHERE clave = 'ultima_revision'")
                fila = cur.fetchone()
                revision = fila[0] if fila else None
                cur.execute("SELECT orden_id, situacion, nota, revisado_en, accion FROM pedidos_revisados WHERE orden_id = ANY(%s)",
                            ([int(o["id"]) for o in orders],))
                for oid, sit, nota, en, acc in cur.fetchall():
                    revisados[oid] = {"situacion": sit, "nota": nota, "en": en.isoformat() if en else None, "accion": acc}
        except Exception as e:
            print(f"[WARN] envios_seguimiento: {e}")
        finally:
            if conn: conn.close()
    # Despachados por Correo que la revisión diaria no conoce: preguntarle al Correo ahora
    faltan = [o for o in orders if int(o["id"]) not in seg and o.get("shipping_status") == "shipped"
              and str(o.get("shipping_tracking_number") or "").startswith("1978")]
    if faltan:
        with ThreadPoolExecutor(max_workers=6) as ex:
            for o, res in zip(faltan, ex.map(lambda o: _correo_estado(str(o["shipping_tracking_number"])), faltan)):
                if res:
                    seg[int(o["id"])] = res
    lista = [_fila_estado(o, seg) for o in orders]
    for f in lista:
        rv = revisados.get(int(f["id"]))
        # Vale mientras el pedido siga igual que cuando se marcó; si cambió, vuelve a aparecer
        f["revisado"] = rv if rv and rv["situacion"] == _situacion(f) else None
    return jsonify({"ok": True, "mes": mes, "desde": desde.strftime("%Y-%m-%d"),
                    "actualizadoEn": ahora.strftime("%Y-%m-%dT%H:%M:%S-03:00"),
                    "ultima_revision_correo": revision, "pedidos": lista})


@app.route("/ventas/estados/<int:orden_id>")
def ventas_estado_detalle(orden_id):
    """Todo lo que se sabe de un pedido para ver qué pasó: fechas de empaquetado / despacho,
    eventos de seguimiento que TN recibe del transporte (Envío Nube, e-pick…), historial del
    Correo si es del Correo, productos, dirección y contacto."""
    try:
        r = requests.get(f"{BASE_URL}/orders/{orden_id}", headers=TN_HEADERS, timeout=30)
        if r.status_code == 404:
            return jsonify({"ok": False, "error": "No existe el pedido"}), 404
        r.raise_for_status()
        o = r.json()
        fos = requests.get(f"{BASE_URL}/orders/{orden_id}/fulfillment-orders", headers=TN_HEADERS, timeout=30)
        fos = fos.json() if fos.ok else []
    except Exception as e:
        print(f"[ERROR] TN detalle {orden_id}: {e}")
        return jsonify({"ok": False, "error": "Error al conectar con TiendaNube"}), 502
    hitos, eventos, links = {}, [], []
    NOMBRE = {"PACKED": "empaquetado", "READY_FOR_PICKUP": "listo_retiro", "DISPATCHED": "despachado", "DELIVERED": "entregado"}
    for fo in fos or []:
        for h in fo.get("status_history") or []:
            k = NOMBRE.get(h.get("to_status"))
            if k and h.get("happened_at"):
                hitos[k] = h["happened_at"]
        ti = fo.get("tracking_info") or {}
        if ti.get("url"):
            links.append(ti["url"])
        try:
            te = requests.get(f"{BASE_URL}/orders/{orden_id}/fulfillment-orders/{fo['id']}/tracking-events",
                              headers=TN_HEADERS, timeout=20)
            for ev in (te.json() if te.ok else []):
                desc = " ".join(str(ev.get("description") or "").split())
                eventos.append({"at": ev.get("happened_at"), "estado": ev.get("status"), "texto": desc})
        except Exception as e:
            print(f"[WARN] tracking-events {orden_id}: {e}")
    trk = str(o.get("shipping_tracking_number") or "")
    correo = []
    if trk.startswith("1978"):
        try:
            rr = requests.post(CORREO_URL, data={"action": "ecommerce", "id": trk},
                               headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
            for f, planta, hist, est in RX_CORREO.findall(rr.content.decode("utf-8-sig", "replace")):
                try:
                    dt = datetime.strptime(f.strip(), "%d-%m-%Y %H:%M").replace(tzinfo=TZ_AR)
                except ValueError:
                    continue
                correo.append({"at": dt.isoformat(), "estado": est.strip().capitalize(), "texto": " · ".join(x for x in (hist.strip(), planta.strip()) if x)})
        except Exception as e:
            print(f"[WARN] Correo detalle {trk}: {e}")
    eventos.sort(key=lambda e: e["at"] or "", reverse=True)
    correo.sort(key=lambda e: e["at"], reverse=True)
    retiro = o.get("shipping_pickup_details") or {}
    dire = retiro.get("address") or o.get("shipping_address") or {}
    calle = " ".join(str(dire.get(k) or "").strip() for k in ("address", "number")).strip()
    lugar = ", ".join(dict.fromkeys(x for x in (str(dire.get(k) or "").strip()
                                                for k in ("locality", "city", "province")) if x))
    cliente = o.get("customer") or {}
    tel = o.get("contact_phone") or cliente.get("phone") or ""
    return jsonify({"ok": True, "pedido": {
        "id": o["id"], "numero": o.get("number"),
        "nombre": (o.get("contact_name") or cliente.get("name") or "").strip(),
        "telefono": tel, "whatsapp": whatsapp_ar(tel), "email": o.get("contact_email") or "",
        "envio": (retiro.get("name") or o.get("shipping_option") or "").strip(),
        "direccion": ", ".join(x for x in (calle, str(dire.get("floor") or "").strip(), lugar) if x),
        "tracking": trk, "tracking_url": o.get("shipping_tracking_url") or (links[0] if links else ""),
        "pagado": o.get("paid_at"), "hitos": hitos,
        "productos": [f'{p.get("name")} ×{p.get("quantity")}' for p in o.get("products") or []],
        "nota_clienta": o.get("note") or "", "nota_interna": o.get("owner_note") or "",
        "eventos": eventos, "correo": correo,
    }})


@app.route("/ping")
def ping():
    return jsonify({"ok": True, "msg": "Hechizo ventas service v3 running"})


# ── Actualizaciones automáticas (hora Argentina) ─────────────────────────────
# Este servicio está siempre prendido, así que hace de reloj para todo Hechizo.
# El reporte (hechizo-reporte-nuevo) se duerme por inactividad: la llamada lo despierta.
REPORTE_URL = os.environ.get("REPORTE_URL", "https://hechizo-reporte-nuevo-production.up.railway.app")
HORARIO = {
    7:  ["envios"],    # paquetes del Correo en sucursal (mails si están activados)
    8:  ["ventas"],
    10: ["resultados"],
    11: ["ventas"],
    13: ["ventas"],
    18: ["ventas"],
    19: ["stock", "resultados"],   # stock primero: tarda ~25 s y de paso despierta al reporte
    22: ["ventas"],
}
VENTANA_MIN = 15  # si el servicio reinicia a las 8:05, igual corre lo de las 8

def _llamar_reporte(metodo, ruta, timeout):
    headers = {"X-Web-Key": os.environ.get("WEB_PASSWORD", "")}
    for intento in range(3):  # el primer intento puede cortarse mientras despierta
        try:
            r = requests.request(metodo, REPORTE_URL + ruta, headers=headers, timeout=timeout)
            print(f"[HORARIO] {metodo} {ruta} -> {r.status_code}")
            if r.status_code < 500:
                return
        except Exception as e:
            print(f"[HORARIO] {metodo} {ruta} intento {intento + 1}: {e}")
        time.sleep(30)

TAREAS = {
    "ventas":     _sincronizar_tn_background,
    "stock":      lambda: _llamar_reporte("GET", "/stock-data?refresh=1", 240),
    "resultados": lambda: _llamar_reporte("POST", "/ejecutar", 120),  # 409 = ya estaba corriendo
    "envios":     lambda: _llamar_reporte("POST", "/envios/revisar", 120),
}

def _horario_loop():
    hechos = set()
    while True:
        ahora = datetime.now(TZ_AR)
        clave = (ahora.date(), ahora.hour)
        if ahora.hour in HORARIO and ahora.minute < VENTANA_MIN and clave not in hechos:
            hechos.add(clave)
            for tarea in HORARIO[ahora.hour]:
                print(f"[HORARIO] {ahora:%d/%m %H:%M} {tarea}")
                try:
                    TAREAS[tarea]()
                except Exception as e:
                    print(f"[HORARIO] {tarea} falló: {e}")
        time.sleep(60)

# Solo en Railway (no al importar app.py para probar local). Gunicorn corre 1 worker.
if os.environ.get("RAILWAY_ENVIRONMENT"):
    threading.Thread(target=_horario_loop, daemon=True).start()
    threading.Thread(target=_refrescar_mes_base, daemon=True).start()  # "Ventas del mes" lista desde el arranque


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
