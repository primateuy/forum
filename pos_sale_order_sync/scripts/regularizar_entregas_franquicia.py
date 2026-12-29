"""3859, parte B: valida las recepciones de cliente y las entregas de franquicia acumuladas.

Toma lo mismo que el cron (``_franquicia_dominio_pendientes``): operaciones de ventas con ticket del
PDV, sin validar; de las recepciones, sólo las que vienen del cliente. Lo que queda afuera se cuenta
y se explica (``pendientes_franquicia.sql``). El asiento va con la fecha de la venta en Uruguay.

Se corre con ``odoo-bin shell`` y el servicio andando. Una sola orden, con las opciones delante,
escritas literalmente, sin ``export`` ni paréntesis, y las rutas completas. La tienda conviene darla
por id (sale en el informe). Informe de todas las tiendas:

    FRA_SALIDA=/ruta/csv /ruta/python3 /ruta/odoo-bin shell -c /ruta/odoo.conf -d <base> --no-http
        < /ruta/regularizar_entregas_franquicia.py

Prueba y commit de una tienda:

    FRA_MODO=prueba FRA_TIENDA=41 FRA_TOPE_ENTREGAS=5 FRA_TOPE_RECEPCIONES=200 FRA_SALIDA=/ruta/csv ...
    FRA_MODO=commit FRA_TIENDA=41 FRA_TOPE_ENTREGAS=5 FRA_TOPE_RECEPCIONES=200
        FRA_ESPERADAS_ENTREGAS=1 FRA_ESPERADAS_RECEPCIONES=115 FRA_MARGEN=2 FRA_SALIDA=/ruta/csv ...

Vuelta atrás: la misma orden de prueba o de commit, más FRA_VOLVER=/ruta/csv/..._commit_resultado.csv

Opciones (una opción desconocida frena):
    FRA_MODO                  informe (por defecto; no escribe y lo impide PostgreSQL), prueba (escribe
                              y deshace, de a una operación) o commit (guarda de a una operación).
    FRA_TIENDA                nombre completo o id del almacén. Obligatoria en prueba y commit.
    FRA_TOPE_ENTREGAS         máximo de entregas de la corrida. Obligatorio en prueba y commit.
    FRA_TOPE_RECEPCIONES      máximo de recepciones de la corrida. Obligatorio en prueba y commit.
    FRA_ESPERADAS_ENTREGAS    cuántas entregas tiene que haber en la tienda. Obligatorio en commit.
    FRA_ESPERADAS_RECEPCIONES cuántas recepciones tiene que haber. Obligatorio en commit.
    FRA_MARGEN                diferencia admitida contra cada conteo esperado: hasta 10, y nunca más del
                              10 % (con menos de 10 esperadas es 0). Obligatorio en commit.
    FRA_SALIDA                carpeta donde dejar los CSV, con la ruta completa. Obligatoria siempre.
    FRA_VOLVER                CSV de resultado de una corrida commit: crea y valida la devolución de
                              cada operación guardada. Lleva los mismos modos, topes y conteos.
    FRA_FUERA_DE_HORARIO      1 = no mira la hora. Sólo en una base neutralizada.

Cuánto puede esperar una caja. Todas las tiendas de FORUM comparten la numeración del diario de
stock: mientras una operación crea sus asientos, cualquier otra venta que cree uno en ese mes espera.
    informe           nada: no toma bloqueos.
    prueba y commit   lo que tarda una operación, por lo general menos de un segundo. El máximo real
                      sale al final y en la columna «retuvo». Si otra sesión tiene el diario o el stock,
                      se espera 2 segundos, se suelta todo, se reintenta 3 veces y, si no, se saltea.

Si una caja abierta de la tienda vendió en los últimos 15 minutos, no empieza. Se mira de nuevo antes de
cada operación: si entra una venta, termina la que está en curso y para, con el CSV al día. Pasar a la
próxima tienda y volver después.

Código de salida: 0 = todo hecho; 2 = freno; 3 = terminó, pero algo quedó salteado, deshecho, con error
o sin alcanzar (dice cuántos y por qué); 4 = la tienda está vendiendo; 1 = error no previsto.

En el CSV de resultado, cada operación guardada tiene dos anotaciones: «por guardar» y «guardada».
Vale la última. Si quedó en «por guardar» o «sin confirmar», la vuelta atrás mira la base.
"""
import os
import time
from collections import defaultdict
from datetime import datetime, timedelta

import pytz

from odoo.tools import float_compare, float_is_zero, html2plaintext

from odoo.addons.pos_sale_order_sync.scripts import comun
from odoo.addons.pos_sale_order_sync.scripts.comun import Freno

MINUTOS_SIN_VENTAS = 15
CLASES = {"outgoing": "entrega", "incoming": "recepcion"}
# Una fila por movimiento. «cantidad» lleva el signo del efecto en el stock de la tienda.
COLUMNAS_PREVIO = [
    "tipo", "operacion_id", "operacion", "tienda", "tienda_id", "empresa", "venta", "fecha_venta_utc",
    "fecha_asiento", "estado", "movimiento_id", "producto_id", "codigo", "cantidad", "desde", "hacia",
    "stock_tienda_antes", "costo_antes", "correccion_estimada", "correccion_ya_facturada", "punto_emision_antes",
]
COLUMNAS_RESULTADO = [
    "tipo", "operacion_id", "operacion", "tienda", "tienda_id", "venta", "fecha_asiento", "estado_antes",
    "movimiento_id", "producto_id", "codigo", "cantidad", "resultado", "asiento", "capas", "correccion_estimada",
    "correccion_real", "correccion_asientos", "correccion_empresa", "correccion_fecha",
    "punto_emision_cambio", "segundos", "retuvo", "transaccion", "detalle",
]


# --- Qué se va a hacer ----------------------------------------------------------------------------

class Linea:
    """Un movimiento por validar, como estaba al armar el plan."""

    def __init__(self, move):
        self.move_id = move.id
        self.product_id = move.product_id.id
        self.codigo = move.product_id.default_code or ""
        self.cantidad = move.product_uom_qty
        self.signo = -1 if move.location_id.usage == "internal" else 1  # efecto en el stock de la tienda
        self.desde, self.hacia = move.location_id.complete_name, move.location_dest_id.complete_name


class Operacion:
    def __init__(self, picking):
        self.id, self.nombre = picking.id, picking.name
        self.clase = CLASES[picking.picking_type_code]
        self.tienda, self.tienda_id = picking.picking_type_id.warehouse_id.name, picking.picking_type_id.warehouse_id.id
        self.empresa, self.empresa_id = picking.company_id.name, picking.company_id.id
        self.venta, self.fecha_venta = picking.sale_id.name, picking.sale_id.date_order
        self.fecha = picking._franquicia_fecha_contable()
        self.estado = picking.state
        self.punto_emision = punto_emision(picking)
        self.lineas = [Linea(m) for m in lineas_pendientes(picking)]
        self.unidades = sum(l.cantidad for l in self.lineas)
        self.correcciones = {}  # product_id -> importe estimado
        self.sin_estimar = set()  # productos cuyo costo no es FIFO ni promedio
        self.ya_facturada = set()  # productos cuya corrección lleva además el asiento de gastos

    def correccion(self):
        return round(sum(self.correcciones.values()), 2)

    def base(self):
        return {"tipo": self.clase, "operacion_id": self.id, "operacion": self.nombre, "tienda": self.tienda,
                "tienda_id": self.tienda_id, "venta": self.venta, "fecha_asiento": self.fecha}

    def filas(self):
        """Una fila de resultado por movimiento."""
        return [{**self.base(), "estado_antes": self.estado, "movimiento_id": l.move_id, "producto_id": l.product_id,
                 "codigo": l.codigo, "cantidad": l.signo * l.cantidad,
                 "correccion_estimada": self.correcciones.get(l.product_id)} for l in self.lineas]


def punto_emision(picking):
    punto = picking.punto_emision_id if "punto_emision_id" in picking._fields else None
    return f"{punto.id} {punto.display_name}" if punto else ""


def lineas_pendientes(picking):
    return picking.move_ids.filtered(lambda m: m.state not in ("done", "cancel")).sorted("id")


def buscar_pendientes(env, tienda=None):
    Picking = env["stock.picking"].sudo()
    dominio = Picking._franquicia_dominio_pendientes()
    if tienda:
        dominio = dominio + [("picking_type_id.warehouse_id", "=", tienda.id)]
    return Picking.search(dominio, order="id")


def contar(operaciones):
    cuenta = {"entrega": 0, "recepcion": 0}
    for o in operaciones:
        cuenta[o.clase] += 1
    return cuenta


def controlar_consulta(env, operaciones, tienda=None):
    """El conteo de la consulta entregada y el del criterio del cron tienen que ser el mismo."""
    filas = comun.filas_sql(env, comun.leer_sql("pendientes_franquicia.sql"))
    if tienda:
        filas = [f for f in filas if f["tienda_id"] == tienda.id]
    consulta, propio = defaultdict(int), defaultdict(int)
    for f in filas:
        if f["situacion"] == "entra":
            consulta[f["tienda_id"], f["clase"]] += f["operaciones"]
    for o in operaciones:
        propio[o.tienda_id, o.clase] += 1
    if consulta != propio:
        raise Freno(f"la consulta y el criterio del cron no dan lo mismo: {dict(consulta)} contra {dict(propio)}")
    return filas


# --- ¿La tienda está vendiendo? --------------------------------------------------------------------

def cajas(env, tienda_id=None):
    """{tienda: (cajas abiertas, última venta, última venta de una caja abierta)}, en hora UTC.

    La tienda de una caja es el almacén de su tipo de pedido, el mismo donde se crea la entrega. De
    cada venta vale lo último entre la hora del ticket y la de llegada al servidor: una venta sin
    conexión llega después.
    """
    env.cr.execute("""
        SELECT t.warehouse_id,
               count(DISTINCT s.id) FILTER (WHERE s.state <> 'closed'),
               max(greatest(po.date_order, po.create_date)),
               max(greatest(po.date_order, po.create_date)) FILTER (WHERE s.state <> 'closed')
        FROM pos_config pc
        JOIN sale_order_type t ON t.id = pc.tipo_pedido_venta_id
        JOIN pos_session s ON s.config_id = pc.id
        LEFT JOIN pos_order po ON po.session_id = s.id
        WHERE t.warehouse_id = coalesce(%s, t.warehouse_id)
        GROUP BY 1""", [tienda_id])
    return {f[0]: f[1:] for f in env.cr.fetchall()}


def hora_uy(momento):
    return f"{pytz.utc.localize(momento).astimezone(comun.ZONA):%d/%m %H:%M}" if momento else "-"


def exigir_sin_ventas(env, tienda, horario):
    """Frena si una caja abierta de la tienda vendió hace poco. Una caja abierta y quieta no frena."""
    _abiertas, _ultima, ultima = cajas(env, tienda.id).get(tienda.id, (0, None, None))
    ahora = horario.ahora().astimezone(pytz.utc).replace(tzinfo=None)
    if ultima and ultima > ahora - timedelta(minutes=MINUTOS_SIN_VENTAS):
        raise comun.Vendiendo(f"{tienda.name} está vendiendo: última venta {hora_uy(ultima)}. Pasar a la próxima tienda "
                              f"y volver cuando lleve {MINUTOS_SIN_VENTAS} minutos sin ventas")


# --- Estimación de los asientos de corrección de costo --------------------------------------------

class Costos:
    """Repite en memoria lo que hace Odoo con el costo al validar, sin escribir.

    Al entrar un producto, Odoo busca salidas valuadas sin stock en TODA la empresa (no en la tienda)
    y, si el costo de la entrada es otro, crea un asiento por la diferencia (``_run_fifo_vacuum``).
    El resultado depende del orden: por eso se simulan las operaciones una atrás de otra.
    """

    def __init__(self, env):
        self.env = env
        self.productos = {}

    def _cargar(self, product_id, empresa_id):
        clave = (product_id, empresa_id)
        if clave in self.productos:
            return self.productos[clave]
        empresa = self.env["res.company"].sudo().browse(empresa_id)
        producto = self.env["product.product"].sudo().with_company(empresa).browse(product_id)
        capas = self.env["stock.valuation.layer"].sudo().search([
            ("product_id", "=", product_id), ("company_id", "=", empresa_id), ("remaining_qty", "!=", 0),
        ], order="create_date, id")
        self.env.cr.execute("SELECT coalesce(sum(quantity), 0), coalesce(sum(value), 0) FROM stock_valuation_layer "
                            "WHERE product_id = %s AND company_id = %s", [product_id, empresa_id])
        cantidad, valor = self.env.cr.fetchone()
        estado = self.productos[clave] = {
            "metodo": producto.cost_method, "moneda": empresa.currency_id, "redondeo": producto.uom_id.rounding,
            "costo": producto.standard_price, "cantidad": float(cantidad), "valor": float(valor),
            "positivas": [{"cant": c.remaining_qty, "valor": c.remaining_value, "nueva": False, "capa": c}
                          for c in capas if c.remaining_qty > 0],
            "negativas": [{"cant": -c.remaining_qty, "costo": c.unit_cost, "capa": c}
                          for c in capas if c.remaining_qty < 0 and c.stock_move_id],
            "valuado": producto.type == "product",
        }
        return estado

    def costo(self, product_id, empresa_id):
        return self._cargar(product_id, empresa_id)["costo"]

    def simular(self, operacion):
        cantidades = defaultdict(float)
        for linea in operacion.lineas:
            move = self.env["stock.move"].sudo().browse(linea.move_id)
            cantidades[linea.product_id] += move.product_uom._compute_quantity(
                linea.cantidad, move.product_id.uom_id, rounding_method="HALF-UP")
        for product_id, cantidad in cantidades.items():
            estado = self._cargar(product_id, operacion.empresa_id)
            if not estado["valuado"] or float_is_zero(cantidad, precision_rounding=estado["redondeo"]):
                continue
            if estado["metodo"] not in ("fifo", "average"):
                operacion.sin_estimar.add(product_id)
                continue
            if operacion.clase == "entrega":
                self._salida(estado, cantidad)
                continue
            # Estas recepciones no tienen precio propio ni movimiento de origen: entran al costo actual.
            importe, facturada = self._entrada(estado, cantidad)
            if importe:
                operacion.correcciones[product_id] = importe
                if facturada:
                    operacion.ya_facturada.add(product_id)

    def _salida(self, e, cantidad):
        redondear, falta, tomado, precio = e["moneda"].round, cantidad, 0.0, 0.0
        habia = bool(e["positivas"])
        for capa in e["positivas"]:
            toma = min(falta, capa["cant"])
            precio = capa["valor"] / capa["cant"]
            valor = redondear(toma * precio)
            capa["cant"] -= toma
            capa["valor"] -= valor
            falta -= toma
            tomado += valor
            if float_is_zero(falta, precision_rounding=e["redondeo"]):
                break
        e["positivas"] = [c for c in e["positivas"] if float_compare(c["cant"], 0, precision_rounding=e["redondeo"]) > 0]
        cubierta = float_is_zero(falta, precision_rounding=e["redondeo"])
        if e["metodo"] == "fifo":
            if e["positivas"]:
                e["costo"] = sum(c["valor"] for c in e["positivas"]) / sum(c["cant"] for c in e["positivas"])
            elif habia and not cubierta:
                e["costo"] = precio
        if not cubierta:
            e["negativas"].append({"cant": falta, "costo": (precio or e["costo"]) if e["metodo"] == "fifo" else e["costo"],
                                   "capa": None})
            tomado += falta * (precio or e["costo"])
        e["cantidad"] -= cantidad
        e["valor"] -= redondear(tomado) if e["metodo"] == "fifo" else redondear(cantidad * e["costo"])

    def _entrada(self, e, cantidad):
        redondear = e["moneda"].round
        entra = {"cant": cantidad, "valor": redondear(cantidad * e["costo"]), "nueva": True, "capa": None}
        e["cantidad"] += cantidad
        e["valor"] += entra["valor"]
        e["positivas"].append(entra)
        if not e["negativas"]:
            return 0.0, False
        total, facturada = 0.0, False
        for negativa in list(e["negativas"]):
            # Sólo cubren las entradas posteriores a esa salida.
            candidatas = [c for c in e["positivas"] if c["nueva"] or (
                negativa["capa"] and (c["capa"].create_date, c["capa"].id)
                > (negativa["capa"].create_date, negativa["capa"].id))]
            if not candidatas:
                break
            falta, cubierto, valor = negativa["cant"], 0.0, 0.0
            for capa in candidatas:
                toma = min(capa["cant"], falta)
                parte = redondear(toma * capa["valor"] / capa["cant"])
                capa["cant"] -= toma
                capa["valor"] -= parte
                falta -= toma
                cubierto += toma
                valor += parte
                if float_is_zero(falta, precision_rounding=e["redondeo"]):
                    break
            e["positivas"] = [c for c in e["positivas"] if float_compare(c["cant"], 0, precision_rounding=e["redondeo"]) > 0]
            diferencia = redondear(negativa["costo"] * cubierto - valor)
            negativa["cant"] = falta
            if float_is_zero(falta, precision_rounding=e["redondeo"]):
                e["negativas"].remove(negativa)
            if diferencia:
                total += diferencia
                e["valor"] += diferencia
                facturada = facturada or self._ya_facturada(negativa["capa"])
        if not float_is_zero(e["cantidad"], precision_rounding=e["redondeo"]):
            e["costo"] = e["valor"] / e["cantidad"]
        return redondear(total), facturada

    @staticmethod
    def _ya_facturada(capa):
        """Con la salida ya facturada, Odoo agrega un segundo asiento contra gastos."""
        if not capa or not capa.company_id.anglo_saxon_accounting:
            return False
        lineas = capa.account_move_id.line_ids
        return bool(set(lineas._reconciled_lines()) - set(lineas.ids))


def armar_plan(env, pickings):
    operaciones = [Operacion(p) for p in pickings]
    costos = Costos(env)
    for operacion in operaciones:
        operacion.costos_antes = {l.product_id: costos.costo(l.product_id, operacion.empresa_id) for l in operacion.lineas}
        costos.simular(operacion)
    return operaciones


def recortar(operaciones, topes):
    """Las primeras de cada clase, hasta su tope, en el orden en que se van a validar."""
    quedan, elegidas = dict(topes), []
    for o in operaciones:
        if quedan[o.clase]:
            quedan[o.clase] -= 1
            elegidas.append(o)
    return elegidas


# --- Informe --------------------------------------------------------------------------------------

def imprimir_informe(env, operaciones, filas):
    print("== Entran en la corrida")
    print(f"   {'id y tienda':<36} {'entregas':>8} {'unid.':>7} {'recepc.':>8} {'unid.':>7} {'de noche':>9}")
    tiendas = defaultdict(lambda: defaultdict(float))
    for o in operaciones:
        t = tiendas[f"{o.tienda_id:>4} {o.tienda}"]
        t[o.clase] += 1
        t[o.clase + "_u"] += o.unidades
        t["noche"] += o.fecha_venta.date() != o.fecha
    tiendas["TOTAL"] = {k: sum(t[k] for t in tiendas.values())
                        for k in ("entrega", "entrega_u", "recepcion", "recepcion_u", "noche")}
    for nombre in [*sorted(n for n in tiendas if n != "TOTAL"), "TOTAL"]:
        t = tiendas[nombre]
        print(f"   {nombre:<36} {t['entrega']:>8.0f} {t['entrega_u']:>7.0f} {t['recepcion']:>8.0f} "
              f"{t['recepcion_u']:>7.0f} {t['noche']:>9.0f}")
    print("== Cajas (con una venta en los últimos 15 minutos, la corrida de esa tienda no empieza)")
    estado = cajas(env)
    for tienda_id, nombre in sorted({(o.tienda_id, o.tienda) for o in operaciones}, key=lambda t: t[1]):
        abiertas, ultima, _u = estado.get(tienda_id, (0, None, None))
        print(f"   {tienda_id:>4} {nombre:<36} cajas abiertas: {abiertas}. Última venta: {hora_uy(ultima)}")
    print("== Quedan afuera")
    afuera = [f for f in filas if f["situacion"] != "entra"]
    for f in afuera:
        print(f"   {f['tienda']:<36} {f['operaciones']:>5} {f['clase']}(s), {f['unidades']:.0f} u., ventas del "
              f"{f['primera_venta'] or '-'} al {f['ultima_venta'] or '-'}: {f['situacion'].removeprefix('afuera: ')}")
    if not afuera:
        print("   ninguna")
    print("== Asientos de corrección de costo que crearía Odoo (es una estimación: puede diferir en centavos)")
    con = [o for o in operaciones if o.correcciones]
    por_producto = defaultdict(lambda: [0, 0.0, False])
    for o in con:
        for linea in o.lineas:
            if linea.product_id in o.correcciones:
                dato = por_producto[o.tienda, linea.codigo or str(linea.product_id), o.empresa]
                dato[0] += linea.cantidad
                dato[1] += o.correcciones[linea.product_id]
                dato[2] |= linea.product_id in o.ya_facturada
    for (tienda, codigo, empresa), (cantidad, importe, facturada) in sorted(por_producto.items()):
        print(f"   {tienda:<36} {codigo:<18} {cantidad:>5.0f} u. {importe:>12.2f}  en {empresa}, con la fecha de la venta"
              f"{'; más otro asiento igual contra gastos' if facturada else ''}")
    print(f"   Total: {len(por_producto)} producto(s), {sum(o.correccion() for o in con):.2f}")
    sin_estimar = [o for o in operaciones if o.sin_estimar]
    if sin_estimar:
        print(f"   ATENCIÓN: {len(sin_estimar)} operación(es) traen productos cuyo costo no es FIFO ni promedio. "
              "Sus correcciones no están estimadas: " + ", ".join(o.nombre for o in sin_estimar[:20]))


def escribir_previo(env, ruta, operaciones):
    archivo = comun.Csv(ruta, COLUMNAS_PREVIO)
    Quant = env["stock.quant"].sudo()
    for o in operaciones:
        for linea in o.lineas:
            move = env["stock.move"].sudo().browse(linea.move_id)
            ubicacion = move.location_id if o.clase == "entrega" else move.location_dest_id
            existencias = Quant.search([("product_id", "=", linea.product_id), ("location_id", "=", ubicacion.id)])
            archivo.fila({
                **o.base(), "empresa": o.empresa, "fecha_venta_utc": o.fecha_venta, "estado": o.estado,
                "movimiento_id": linea.move_id, "producto_id": linea.product_id, "codigo": linea.codigo,
                "cantidad": linea.signo * linea.cantidad, "desde": linea.desde, "hacia": linea.hacia,
                "stock_tienda_antes": sum(existencias.mapped("quantity")),
                "costo_antes": o.costos_antes[linea.product_id],
                "correccion_estimada": o.correcciones.get(linea.product_id),
                "correccion_ya_facturada": "si" if linea.product_id in o.ya_facturada else "",
                "punto_emision_antes": o.punto_emision,
            })
    archivo.cerrar()


# --- Validar --------------------------------------------------------------------------------------

class Salteada(Exception):
    """Alguien la cambió en el medio, o no corresponde tocarla."""


class Deshecha(Exception):
    """Odoo la validó, pero el resultado no es el esperado: se deshace."""


def tomar(env, tabla, registro_id):
    """Reserva la fila; si la está usando otro proceso, no se espera."""
    env.cr.execute(f'SELECT id FROM "{tabla}" WHERE id = %s FOR NO KEY UPDATE SKIP LOCKED', [registro_id])
    if not env.cr.fetchone():
        raise Salteada("no existe o la está usando otro proceso")


def controlar_sin_salida(picking):
    """El e-Remito y el aviso a WIS se disparan al validar: si corresponden, no se valida."""
    if "integracion_wms" in picking.picking_type_id._fields and picking.picking_type_id.integracion_wms:
        raise Salteada("su tipo de operación está integrado a WIS")
    if "codigo_unico" in picking._fields and picking.codigo_unico:
        raise Salteada("tiene código de WIS")


def existencias(env, movimientos):
    """Stock de cada producto en la ubicación interna del movimiento."""
    saldo = {}
    for move in movimientos:
        ubicacion = move.location_id if move.location_id.usage == "internal" else move.location_dest_id
        env.cr.execute("SELECT coalesce(sum(quantity), 0) FROM stock_quant WHERE product_id = %s AND location_id = %s",
                       [move.product_id.id, ubicacion.id])
        saldo[move.product_id.id, ubicacion.id] = float(env.cr.fetchone()[0])
    return saldo


def ultimo(env, tabla):
    env.cr.execute(f'SELECT coalesce(max(id), 0) FROM "{tabla}"')
    return env.cr.fetchone()[0]


def validar_o_anotar(env, picking, fecha):
    """Valida, o deja la misma nota que el cron. Un choque con otra sesión no es una falla: se reintenta."""
    try:
        with env.cr.savepoint():
            # Con la empresa de la operación: en el core viejo, la corrección de gastos sale de la empresa activa.
            picking.with_company(picking.company_id)._franquicia_validar_una({}, fecha)
    except Exception as error:  # noqa: BLE001 - se informa y se sigue con la próxima
        if comun.es_choque(error):
            raise
        picking.message_post(body=f"No se pudo validar automáticamente esta entrega: {error}")
        return True
    return False


def validar_y_controlar(env, picking, fecha, tx, externos):
    """Valida una operación y comprueba el resultado antes de guardar."""
    movimientos = lineas_pendientes(picking)
    esperado = existencias(env, movimientos)
    for move in movimientos:
        sale = move.location_id.usage == "internal"
        ubicacion = move.location_id if sale else move.location_dest_id
        cantidad = move.product_uom._compute_quantity(move.product_uom_qty, move.product_id.uom_id, rounding_method="HALF-UP")
        esperado[move.product_id.id, ubicacion.id] += -cantidad if sale else cantidad
    capa, asiento = ultimo(env, "stock_valuation_layer"), ultimo(env, "account_move")
    externos.marcar()
    configuracion, punto = comun.Configuracion(env), punto_emision(picking)

    # Desde acá se retiene stock y, apenas se crea un asiento, el número siguiente del diario.
    tx.desde = time.monotonic()
    fallida = validar_o_anotar(env, picking, fecha)
    tx.asentar()
    nuevos = externos.nuevos()
    if nuevos:
        raise Deshecha("iba a salir algo hacia afuera: " + "; ".join(nuevos))
    cambiadas = configuracion.cambiadas()
    if cambiadas:
        raise Deshecha(f"cambió configuración: {', '.join(cambiadas)}")
    if fallida:
        return {"resultado": "error", "detalle": html2plaintext(picking.message_ids[:1].body or "")[:300]}

    env.invalidate_all()
    if picking.state != "done":
        raise Deshecha(f"quedó en estado {picking.state}")
    saldo = existencias(env, movimientos)
    for clave, cantidad in esperado.items():
        if float_compare(saldo[clave], cantidad, precision_digits=4):
            raise Deshecha(f"stock del producto {clave[0]}: quedó en {saldo[clave]} y se esperaba {cantidad}")
    asientos = env["account.move"].sudo().search([("id", ">", asiento)])
    otras = asientos.filtered(lambda a: a.date != fecha or a.company_id != picking.company_id or a.state != "posted")
    if otras:
        raise Deshecha(f"asientos con otra fecha, empresa o estado: {otras.mapped('name')}")
    capas = env["stock.valuation.layer"].sudo().search([("id", ">", capa)])
    gastos = asientos - capas.account_move_id  # el segundo asiento, si la salida ya estaba facturada
    productos = {}
    for producto in movimientos.product_id:
        propias = capas.filtered(lambda c: c.product_id == producto)
        correcciones = propias.filtered("stock_valuation_layer_id")
        extra = correcciones.account_move_id | gastos.filtered(lambda a: producto in a.line_ids.product_id)
        productos[producto.id] = {
            "asiento": " ".join((propias - correcciones).account_move_id.mapped("name")),
            "capas": " ".join(str(i) for i in sorted((propias - correcciones).ids)),
            "correccion_real": round(sum(correcciones.mapped("value")), 2) if correcciones else None,
            "correccion_asientos": " ".join(f"{a.name}={a.amount_total:.2f}" for a in extra.sorted("id")),
            "correccion_empresa": ", ".join(extra.company_id.mapped("name")),
            "correccion_fecha": ", ".join(sorted({str(a.date) for a in extra})),
        }
    return {
        "resultado": "guardada", "productos": productos,
        "punto_emision_cambio": f"{punto} -> {punto_emision(picking)}" if punto != punto_emision(picking) else None,
    }


def validar_operacion(env, operacion, tx, externos):
    tomar(env, "stock_picking", operacion.id)
    Picking = env["stock.picking"].sudo()
    picking = Picking.browse(operacion.id)
    if not Picking.search_count(Picking._franquicia_dominio_pendientes() + [("id", "=", operacion.id)]):
        raise Salteada(f"ya no está pendiente: estado {picking.state}")
    ahora = [(m.id, m.product_id.id, m.product_uom_qty) for m in lineas_pendientes(picking)]
    if ahora != [(l.move_id, l.product_id, l.cantidad) for l in operacion.lineas]:
        raise Salteada("cambiaron sus productos o cantidades")
    controlar_sin_salida(picking)
    return validar_y_controlar(env, picking, picking._franquicia_fecha_contable(), tx, externos)


def probar_operacion(env, operacion, tx, externos):
    """En la prueba cada operación parte de la base de hoy, sin las anteriores: el costo se estima igual."""
    operacion.correcciones, operacion.ya_facturada, operacion.sin_estimar = {}, set(), set()
    Costos(env).simular(operacion)
    return validar_operacion(env, operacion, tx, externos)


# --- Volver atrás ---------------------------------------------------------------------------------

class Vuelta:
    """Una operación guardada por una corrida commit, para devolverla."""

    def __init__(self, fila):
        self.id, self.nombre, self.clase = int(fila["operacion_id"]), fila["operacion"], fila["tipo"]
        self.tienda, self.tienda_id, self.venta = fila["tienda"], int(fila["tienda_id"]), fila["venta"]
        self.fecha = datetime.strptime(fila["fecha_asiento"], "%Y-%m-%d").date()
        self.estado, self.lineas, self.dudosa, self.correcciones = "done", [], False, {}

    base = Operacion.base

    def filas(self):
        """Los movimientos originales, con el signo dado vuelta."""
        return [{**self.base(), "estado_antes": self.estado, "movimiento_id": f["movimiento_id"],
                 "producto_id": f["producto_id"], "codigo": f["codigo"], "cantidad": -f["cantidad"]}
                for f in self.lineas]


def leer_vuelta(ruta):
    """Lo guardado, y lo que quedó anotado sin confirmar: de eso se le pregunta a la base."""
    ultimas = {}
    for fila in comun.leer_csv(ruta, COLUMNAS_RESULTADO):
        ultimas[fila["operacion_id"], fila["movimiento_id"]] = fila
    vueltas = {}
    try:
        for fila in ultimas.values():
            if fila["resultado"] in ("guardada", "por guardar", "sin confirmar"):
                vuelta = vueltas.setdefault(fila["operacion_id"], Vuelta(fila))
                vuelta.lineas.append({**fila, "cantidad": float(fila["cantidad"]), "movimiento_id": int(fila["movimiento_id"]),
                                      "producto_id": int(fila["producto_id"])})
                vuelta.dudosa |= fila["resultado"] != "guardada"
    except (KeyError, TypeError, ValueError) as error:
        raise Freno(f"{ruta} tiene un valor inválido: {error}") from error
    # De la última a la primera: es el orden inverso al que entraron.
    return list(vueltas.values())[::-1]


def devolver_operacion(env, vuelta, tx, externos):
    tomar(env, "stock_picking", vuelta.id)
    picking = env["stock.picking"].sudo().browse(vuelta.id)
    if picking.state != "done" or picking.name != vuelta.nombre:
        raise Salteada(f"no está como la dejó la corrida: {picking.name}, estado {picking.state}")
    if picking.move_ids.returned_move_ids.filtered(lambda m: m.state != "cancel"):
        raise Salteada("ya tiene una devolución")
    hechas = sorted((m.id, m.product_id.id, m.quantity) for m in picking.move_ids if m.state == "done")
    if hechas != sorted((f["movimiento_id"], f["producto_id"], abs(f["cantidad"])) for f in vuelta.lineas):
        raise Salteada("sus productos o cantidades no son los del CSV")
    if vuelta.dudosa:
        # Está hecha, pero ¿por esa corrida? Si no quedó, la pudo validar después el cron u otra persona.
        # El número de asiento no sirve: si la corrida se deshizo, la siguiente toma el mismo. El id de la
        # capa de valuación no se repite nunca.
        anotadas = {i for f in vuelta.lineas for i in f["capas"].split()}
        if not anotadas or not anotadas <= {str(i) for i in picking.move_ids.stock_valuation_layer_ids.ids}:
            raise Salteada("quedó sin confirmar y su valuación no es la del CSV: no la guardó esa corrida")
    asistente = env["stock.return.picking"].sudo().with_company(picking.company_id).with_context(
        active_id=picking.id, active_ids=picking.ids, active_model="stock.picking").create({"picking_id": picking.id})
    nueva = env["stock.picking"].sudo().browse(asistente._create_returns()[0])
    controlar_sin_salida(nueva)
    datos = validar_y_controlar(env, nueva, vuelta.fecha, tx, externos)
    if datos["resultado"] == "error":
        raise Deshecha(datos["detalle"])  # sin la devolución a medias
    return {**datos, "detalle": f"devuelta con {nueva.name}"}


# --- Corrida --------------------------------------------------------------------------------------

def filas_resultado(operacion, datos, inicio):
    generales = {c: v for c, v in datos.items() if c != "productos"}
    return [{**f, **generales, **datos.get("productos", {}).get(f["producto_id"], {}),
             "segundos": round(time.monotonic() - inicio, 2)} for f in operacion.filas()]


def recorrer(env, tienda, operaciones, hacer, tx, horario, candado, resultado, externos, prueba):
    cuenta, hechas, corte = defaultdict(int), set(), None
    reintentos, sobrante = comun.Reintentos(tx, horario), comun.Sobrante()
    retuvo, comparadas, distintas = 0.0, 0, 0

    def intentar(operacion, inicio):
        """Una operación en una transacción propia. Devuelve qué pasó, ya anotado."""
        tx.desde = None
        tx.empezar()
        comun.exigir_sin_bloqueo(env["stock.picking"].sudo().browse(operacion.id).exists().company_id)
        datos = hacer(env, operacion, tx, externos)
        if prueba and datos["resultado"] == "guardada":
            datos["resultado"] = "probada"
        datos["retuvo"] = round(time.monotonic() - tx.desde, 2)
        resultado.guardar(filas_resultado(operacion, datos, inicio))
        return datos

    try:
        for operacion in operaciones:
            if not horario.abierto():
                corte = f"corte por horario a las {horario.ahora():%H:%M}"
                break
            candado.exigir()
            exigir_sin_ventas(env, tienda, horario)
            inicio = time.monotonic()
            try:
                datos = reintentos.hacer(lambda: intentar(operacion, inicio))  # noqa: B023 - se usa en el acto
            except Freno:
                tx.deshacer()
                raise
            except Exception as error:  # noqa: BLE001 - una falla no pierde lo guardado ni corta el resto
                tx.deshacer()
                salteada = isinstance(error, (Salteada, comun.Ocupada))
                datos = {"resultado": "salteada" if salteada else "deshecha",
                         "detalle": str(error) if salteada else f"{type(error).__name__}: {error}"[:300]}
                resultado.filas(filas_resultado(operacion, datos, inicio))
            hechas.add(operacion.id)  # lo que sigue ya no puede cambiar lo anotado
            cuenta[datos["resultado"]] += 1
            retuvo = max(retuvo, datos.get("retuvo") or 0)
            for producto, real in datos.get("productos", {}).items():
                estimada, real = operacion.correcciones.get(producto) or 0, real["correccion_real"] or 0
                if isinstance(operacion, Operacion) and (estimada or real):
                    comparadas += 1
                    distintas += abs(estimada - real) > 0.05
            sobrante.anotar(datos["resultado"], datos.get("detalle"))
            if tx.conexion_perdida():
                raise Freno("se perdió la conexión con la base")
            if externos.intentos:
                raise Freno(f"hubo un {'; '.join(externos.nuevos())}: esa operación se deshizo y la corrida para")
    except Freno as freno:
        corte = str(freno)
        raise
    finally:
        try:
            resultado.resolver()
            for operacion_id, como in resultado.resueltas.items():
                if operacion_id not in hechas:  # se cortó antes de contarla
                    hechas.add(operacion_id)
                    cuenta[como] += 1
                    sobrante.anotar(como, "se cortó al guardar")
            faltan = [o for o in operaciones if o.id not in hechas]
            cuenta["no alcanzada"] += len(faltan)
            if faltan:
                sobrante.anotar("no alcanzada", corte or "la corrida se interrumpió", len(faltan))
            resultado.filas([{**f, "resultado": "no alcanzada", "detalle": corte or "la corrida se interrumpió"}
                             for o in faltan for f in o.filas()])
        except Freno as freno:
            print(f"   El CSV quedó incompleto: {freno}. Lo «por guardar» hay que mirarlo en la base.")
        print("== Resultado: " + ", ".join(f"{n} {r}" for r, n in cuenta.items() if n)
              + (f". {corte}" if corte else "") + f"\n   Detalle: {resultado.ruta}", flush=True)
        print(f"   Lo máximo que se retuvo el diario: {retuvo:.1f} s. Reintentos por otra sesión: {reintentos.cantidad}.")
        if comparadas:
            print(f"   Correcciones de costo: {comparadas - distintas} de {comparadas} dieron lo estimado, salvo centavos.")
        sobrante.imprimir()
        choques = sobrante.motivos["salteada", comun.Ocupada.DETALLE]
        if choques:
            print(f"   {choques} quedaron pendientes por choque con otra sesión: repetir el informe y correr lo que quede.")
    return {r: n for r, n in cuenta.items() if n}


def principal(env, entorno=None, ahora=None, crear_tx=None):
    op = comun.leer_opciones(
        os.environ if entorno is None else entorno, "FRA", textos=("tienda", "salida", "volver"),
        enteros=("tope_entregas", "tope_recepciones", "esperadas_entregas", "esperadas_recepciones", "margen"))
    modo = op["modo"]
    comun.exigir(op, "FRA", ["salida"])
    if modo != "informe":
        comun.exigir(op, "FRA", ["tienda", "tope_entregas", "tope_recepciones"])
    if modo == "commit":
        comun.exigir(op, "FRA", ["esperadas_entregas", "esperadas_recepciones", "margen"])
    horario = comun.Horario(env, op["fuera_de_horario"] == "1", ahora)
    if modo != "informe":
        horario.exigir()
    salida = comun.carpeta_de_salida(op["salida"])
    sello = comun.sello(modo)
    tx = (crear_tx or {"commit": comun.Transaccion}.get(modo, comun.TransaccionPrueba))(env)

    if modo == "informe":
        comun.solo_lectura(env)
    tienda = comun.buscar_tienda(env, op["tienda"]) if op["tienda"] else None
    print(f"== 3859 B, modo {modo}, base {env.cr.dbname}, {tienda.name if tienda else 'todas las tiendas'}"
          f"{', VUELTA ATRÁS de ' + op['volver'] if op['volver'] else ''}", flush=True)

    if op["volver"]:
        operaciones = leer_vuelta(op["volver"])
        if tienda and any(o.tienda_id != tienda.id for o in operaciones):
            raise Freno(f"el CSV tiene operaciones de otra tienda que {tienda.name}")
        hacer = devolver_operacion
    else:
        operaciones = armar_plan(env, buscar_pendientes(env, tienda))
        filas = controlar_consulta(env, operaciones, tienda)
        hacer = probar_operacion if modo == "prueba" else validar_operacion
    cuenta = contar(operaciones)
    print(f"   {cuenta['entrega']} entregas y {cuenta['recepcion']} recepciones")
    if op["volver"]:
        print(f"   {sum(o.dudosa for o in operaciones)} quedaron sin confirmar: se devuelven sólo si la base las tiene")
    companias = env["stock.picking"].sudo().browse([o.id for o in operaciones]).exists().company_id

    if modo == "informe":
        if not op["volver"]:
            imprimir_informe(env, operaciones, filas)
            escribir_previo(env, os.path.join(salida, f"3859_B_{sello}_lista.csv"), operaciones)
        bloqueos = comun.fechas_de_bloqueo(companias)
        print(f"== Fechas de bloqueo contable: {'; '.join(bloqueos) or 'ninguna'}")
        comun.exigir_solo_lectura(env)
        env.cr.rollback() if crear_tx is None else None
        print("== Modo informe: no se escribió nada en la base.", flush=True)
        return cuenta

    if modo == "commit":
        for clase, opcion in (("entrega", "entregas"), ("recepcion", "recepciones")):
            comun.controlar_conteo(opcion, cuenta[clase], op[f"esperadas_{opcion}"], op["margen"])
    comun.exigir_sin_bloqueo(companias)
    exigir_sin_ventas(env, tienda, horario)
    topes = {"entrega": op["tope_entregas"], "recepcion": op["tope_recepciones"]}
    elegidas = recortar(operaciones, topes)
    if not op["volver"] and len(elegidas) != len(operaciones):
        # El costo depende de lo que se valida antes: con tope, se vuelve a estimar.
        elegidas = armar_plan(env, env["stock.picking"].sudo().browse([o.id for o in elegidas]))
    print(f"   Topes: {topes['entrega']} entregas y {topes['recepcion']} recepciones. Se recorren {len(elegidas)}.")

    with comun.Candado(env) as candado, comun.sin_red() as intentos:
        if not op["volver"]:
            escribir_previo(env, os.path.join(salida, f"3859_B_{sello}_antes.csv"), elegidas)
            total = sum(o.correccion() for o in elegidas), sum(len(o.correcciones) for o in elegidas)
        resultado = comun.Registro(os.path.join(salida, f"3859_B_{sello}_resultado.csv"), COLUMNAS_RESULTADO, "operacion_id",
                                   tx, anticipar=modo == "commit")
        try:
            if crear_tx is None:
                env.cr.rollback()  # cierra la foto con la que se armó el plan
            externos = comun.Externos(env, intentos)
            cuenta = recorrer(env, tienda, elegidas, hacer, tx, horario, candado, resultado, externos, modo == "prueba")
        finally:
            tx.terminar()
            resultado.cerrar()
    if modo == "prueba":
        print("== Modo prueba: cada operación se probó sola, contra la base de hoy, y se deshizo enseguida.")
        if not op["volver"]:
            print("   No sumar sus correcciones de costo: la de una operación puede depender de las anteriores.\n"
                  f"   El total de la corrida en orden es el del informe: {total[0]:.2f} en {total[1]} línea(s).", flush=True)
    return cuenta


if "env" in globals():
    comun.ejecutar(principal, env)  # noqa: F821 - env lo da odoo-bin shell
