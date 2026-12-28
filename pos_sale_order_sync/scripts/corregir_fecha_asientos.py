"""3859, parte C: corrige la fecha de los asientos de entregas nocturnas que quedaron un día después.

Los busca por la causa (``asientos_corridos.sql``), no por una lista. Escribe la fecha en el asiento
registrado, sin pasarlo a borrador: así no se rompen las conciliaciones. No toca el movimiento de
stock ni la valuación. Son dos corridas que nunca se mezclan:

    dia   el asiento sólo cambia de día. Conserva el número.
    mes   el asiento cambia de mes. Toma el número siguiente del mes correcto y deja un hueco en el
          mes del que sale.

Además de la fecha, Odoo recalcula el importe en dólares y la cotización de cada línea, y la fecha
máxima de sus conciliaciones. Si cambia cualquier otra columna, la tanda se deshace.

Se corre con ``odoo-bin shell`` y el servicio andando. Una sola orden, con las opciones delante,
escritas literalmente, sin ``export`` ni paréntesis, y las rutas completas. La tienda conviene darla
por id (sale en el informe). Informe de todas las tiendas y las dos corridas:

    FEC_SALIDA=/ruta/csv /ruta/python3 /ruta/odoo-bin shell -c /ruta/odoo.conf -d <base> --no-http
        < /ruta/corregir_fecha_asientos.py

Prueba y commit de una tienda y una corrida:

    FEC_MODO=prueba FEC_CORRIDA=dia FEC_TIENDA=41 FEC_TOPE=50 FEC_SALIDA=/ruta/csv ...
    FEC_MODO=commit FEC_CORRIDA=dia FEC_TIENDA=41 FEC_TOPE=50 FEC_ESPERADOS=37 FEC_MARGEN=0
        FEC_SALIDA=/ruta/csv ...

Vuelta atrás: la misma orden de prueba o de commit, más FEC_VOLVER=/ruta/csv/..._antes.csv

Opciones (una opción desconocida frena):
    FEC_MODO              informe (por defecto; no escribe y lo impide PostgreSQL), prueba (escribe y
                          deshace todo al final) o commit (guarda de a una tanda).
    FEC_CORRIDA           dia o mes. Obligatoria en prueba y commit.
    FEC_TIENDA            nombre completo o id del almacén. Obligatoria en prueba y commit.
    FEC_TOPE              máximo de asientos de la corrida. Obligatorio en prueba y commit.
    FEC_ESPERADOS         cuántos tiene que haber. Obligatorio en commit.
    FEC_MARGEN            diferencia admitida contra el conteo esperado, hasta 10. Obligatorio en commit.
    FEC_TANDA             asientos por tanda, hasta 100 (por defecto 100).
    FEC_SALIDA            carpeta donde dejar los CSV, con la ruta completa. Obligatoria siempre.
    FEC_VOLVER            CSV «antes» de una corrida: devuelve fecha, número e importes en dólares.
                          Lleva los mismos modos, tope y conteo.
    FEC_FUERA_DE_HORARIO  1 = no mira la hora. Sólo en una base neutralizada.

En el CSV de resultado, cada asiento guardado tiene dos anotaciones: «por guardar» y «guardada».
Vale la última. La vuelta atrás usa el CSV «antes» y mira en la base cuáles quedaron corregidos.
"""
import json
import os
import time
from collections import defaultdict
from datetime import datetime

from odoo.tools import float_compare

from odoo.addons.pos_sale_order_sync.scripts import comun
from odoo.addons.pos_sale_order_sync.scripts.comun import Freno

TANDA_MAXIMA = 100
COLUMNAS_PREVIO = [
    "corrida", "asiento_id", "asiento", "tienda", "tienda_id", "operacion", "venta", "empresa_id", "diario_id",
    "importe", "fecha_anterior", "fecha_nueva", "conciliado", "posible_manual", "lineas", "conciliaciones",
]
COLUMNAS_RESULTADO = [
    "corrida", "asiento_id", "asiento_anterior", "asiento_nuevo", "tienda", "fecha_anterior", "fecha_nueva",
    "dolares_antes", "dolares_despues", "resultado", "tanda", "transaccion", "detalle",
]

# Lo único que puede cambiar en cada tabla.
AUTORIA = {"write_date", "write_uid"}
PERMITIDAS = {
    "account_move": {"date"} | AUTORIA,
    "account_move_line": {"date", "amount_secondary", "tipo_cambio"} | AUTORIA,
    "account_partial_reconcile": {"max_date"} | AUTORIA,
}
PERMITIDAS_MES = {
    "account_move": {"name", "sequence_prefix", "sequence_number"},
    "account_move_line": {"move_name"},
}


class Deshecha(Exception):
    """El resultado no es el esperado: se deshace la tanda."""


class Asiento:
    def __init__(self, id, nombre, corrida, tienda, tienda_id, anterior, nueva, extra=None):  # noqa: A002
        self.id, self.nombre, self.corrida = id, nombre, corrida
        self.tienda, self.tienda_id = tienda, tienda_id
        self.anterior, self.nueva = anterior, nueva  # fecha que tiene y fecha que va a tener
        self.extra = extra or {}
        self.motivo = None  # por qué no se toca

    def base(self):
        return {"corrida": self.corrida, "asiento_id": self.id, "asiento_anterior": self.nombre, "tienda": self.tienda,
                "fecha_anterior": self.anterior, "fecha_nueva": self.nueva}


# --- Qué se va a hacer ----------------------------------------------------------------------------

def buscar(env, tienda=None, corrida=None, ids=None):
    consulta, parametros = f"SELECT * FROM ({comun.leer_sql('asientos_corridos.sql')}) c WHERE true", []
    if tienda:
        consulta, parametros = consulta + " AND c.tienda_id = %s", parametros + [tienda.id]
    if corrida:
        consulta, parametros = consulta + " AND c.corrida = %s", parametros + [corrida]
    if ids is not None:
        consulta, parametros = consulta + " AND c.asiento_id = ANY(%s)", parametros + [list(ids)]
    filas = comun.filas_sql(env, consulta + " ORDER BY c.fecha_correcta, c.asiento_id", parametros)
    return [Asiento(f["asiento_id"], f["asiento"], f["corrida"], f["tienda"], f["tienda_id"], f["fecha_actual"],
                    f["fecha_correcta"], f) for f in filas]


def cotizaciones(env, pares):
    """{(empresa, día): cotización} de la moneda secundaria, sólo con la cargada ese mismo día."""
    halladas = {}
    Compania = env["res.company"].sudo()
    if "secondary_currency_id" not in Compania._fields:
        return None
    for empresa_id, dia in pares:
        empresa = Compania.browse(empresa_id)
        if not empresa.secondary_currency_id:
            halladas[empresa_id, dia] = 0.0
            continue
        tasa = env["res.currency.rate"].sudo().search([
            ("currency_id", "=", empresa.secondary_currency_id.id), ("name", "=", dia),
            ("company_id", "in", (empresa.root_id.id, False)),
        ], order="company_id", limit=1)
        if tasa:
            halladas[empresa_id, dia] = tasa.rate
    return halladas


def marcar_los_que_no_se_tocan(env, asientos):
    """Sin cotización del día correcto, con hash o con cambio de año: se listan y no se tocan."""
    tasas = cotizaciones(env, {(a.extra["empresa_id"], a.nueva) for a in asientos})
    for a in asientos:
        if a.corrida == "anio":
            a.motivo = "cambia de año"
        elif a.extra["con_hash"]:
            a.motivo = "está protegido contra cambios (hash)"
        elif tasas is not None and (a.extra["empresa_id"], a.nueva) not in tasas:
            a.motivo = f"no hay cotización cargada del {a.nueva}"
    return tasas


def dolares(env, asientos):
    """Suma del debe en dólares de cada asiento."""
    if "amount_secondary" not in env["account.move.line"]._fields:
        return {}
    env.flush_all()
    env.cr.execute("SELECT move_id, sum(amount_secondary) FROM account_move_line "
                   "WHERE move_id = ANY(%s) AND balance > 0 GROUP BY 1", [[a.id for a in asientos]])
    return {i: float(v or 0) for i, v in env.cr.fetchall()}


def dolares_estimados(env, asientos, tasas):
    """Los dólares que van a quedar, línea por línea con la cotización del día correcto."""
    if tasas is None:
        return {}
    por_id, total = {a.id: a for a in asientos}, defaultdict(float)
    env.cr.execute("SELECT move_id, company_id, balance FROM account_move_line WHERE move_id = ANY(%s) AND balance > 0",
                   [list(por_id)])
    for move_id, empresa_id, balance in env.cr.fetchall():
        moneda = env["res.company"].sudo().browse(empresa_id).secondary_currency_id
        importe = float(balance) * tasas.get((empresa_id, por_id[move_id].nueva), 0.0)
        total[move_id] += moneda.round(importe) if moneda else 0.0
    return total


# --- Foto de la base, antes y después -------------------------------------------------------------

DE_ESTOS_ASIENTOS = "SELECT id FROM account_move_line WHERE move_id = ANY(%(ids)s)"
FOTOS = {
    "account_move": "id = ANY(%(ids)s)",
    "account_move_line": "move_id = ANY(%(ids)s)",
    "account_partial_reconcile": f"debit_move_id IN ({DE_ESTOS_ASIENTOS}) OR credit_move_id IN ({DE_ESTOS_ASIENTOS})",
    "account_full_reconcile": "id IN (SELECT full_reconcile_id FROM account_move_line WHERE move_id = ANY(%(ids)s))",
    "account_analytic_line": f"move_line_id IN ({DE_ESTOS_ASIENTOS})",
    "stock_valuation_layer": "account_move_id = ANY(%(ids)s)",
    "stock_move": "id IN (SELECT stock_move_id FROM stock_valuation_layer WHERE account_move_id = ANY(%(ids)s))",
}


def foto(env, ids):
    env.flush_all()
    filas = {}
    for tabla, donde in FOTOS.items():
        env.cr.execute(f"SELECT id, to_jsonb(t) FROM {tabla} t WHERE {donde}", {"ids": list(ids)})
        filas.update({(tabla, i): fila for i, fila in env.cr.fetchall()})
    return filas


def totales_diarios(env, diarios):
    """Debe y haber por diario y mes de todos los asientos registrados."""
    env.flush_all()
    env.cr.execute("""
        SELECT l.journal_id, date_trunc('month', l.date)::date, sum(l.debit), sum(l.credit), count(DISTINCT l.move_id)
        FROM account_move_line l
        WHERE l.journal_id = ANY(%s) AND l.parent_state = 'posted'
        GROUP BY 1, 2""", [list(diarios)])
    return {(d, m): (debe, haber, n) for d, m, debe, haber, n in env.cr.fetchall()}


def comparar_fotos(antes, despues, corrida):
    """Sólo pueden cambiar las columnas permitidas; ninguna fila aparece ni desaparece."""
    if set(antes) != set(despues):
        raise Deshecha(f"aparecieron o desaparecieron filas: {sorted(set(antes) ^ set(despues))[:3]}")
    for (tabla, i), fila in antes.items():
        permitidas = PERMITIDAS.get(tabla, set()) | (PERMITIDAS_MES.get(tabla, set()) if corrida == "mes" else set())
        otras = sorted(c for c in fila if fila[c] != despues[tabla, i].get(c) and c not in permitidas)
        if otras:
            raise Deshecha(f"cambió {tabla} {i}: {', '.join(otras)}")


def comparar_totales(antes, despues, asientos, corrida):
    """El total del diario es el mismo; por mes sólo se mueve lo que cambia de mes."""
    esperado = {clave: list(valores) for clave, valores in antes.items()}
    if corrida == "mes":
        for a in asientos:
            for dia, signo in ((a.anterior, -1), (a.nueva, 1)):
                fila = esperado.setdefault((a.extra["diario_id"], dia.replace(day=1)), [0, 0, 0])
                fila[0] += signo * a.extra["debe"]
                fila[1] += signo * a.extra["debe"]
                fila[2] += signo
    for clave in set(esperado) | set(despues):
        x, y = esperado.get(clave, (0, 0, 0)), despues.get(clave, (0, 0, 0))
        if any(float_compare(float(p), float(q), precision_digits=2) for p, q in zip(x, y)):
            raise Deshecha(f"no da el total del diario {clave[0]} en {clave[1]:%Y-%m}: {y} y se esperaba {x}")


# --- Escribir -------------------------------------------------------------------------------------

def tomar(env, asientos):
    """Reserva los asientos; los que está usando otro proceso no se esperan."""
    env.cr.execute("SELECT id FROM account_move WHERE id = ANY(%s) ORDER BY id FOR NO KEY UPDATE SKIP LOCKED",
                   [[a.id for a in asientos]])
    tomados = {f[0] for f in env.cr.fetchall()}
    return [a for a in asientos if a.id in tomados], [(a, "lo está usando otro proceso, o ya no existe")
                                                      for a in asientos if a.id not in tomados]


def siguen_igual(env, asientos):
    """Los que siguen corridos y con el mismo número que al armar el plan."""
    ahora = {a.id: a for a in buscar(env, ids=[a.id for a in asientos])}
    quedan, salteados = [], []
    for a in asientos:
        actual = ahora.get(a.id)
        if actual and (actual.nombre, actual.corrida, actual.anterior, actual.nueva) == (a.nombre, a.corrida, a.anterior, a.nueva):
            quedan.append(a)
        else:
            salteados.append((a, "cambió desde que se armó el plan, o ya está corregido"))
    return quedan, salteados


def escribir_fechas(env, asientos, corrida):
    Move = env["account.move"].sudo()
    if corrida == "dia":
        por_fecha = defaultdict(list)
        for a in asientos:
            por_fecha[a.nueva].append(a.id)
        for dia, ids in sorted(por_fecha.items()):
            Move.browse(ids).write({"date": dia})
        return
    for a in asientos:
        # Odoo rechaza la fecha si el número dice otro mes: se libera y toma el siguiente del mes correcto.
        move = Move.browse(a.id)
        move.write({"date": a.nueva, "name": "/"})
        if move.name in (False, "/"):
            move._compute_name()


def controlar_valores(env, asientos, corrida, estimados):
    """Fecha, número y dólares de cada asiento, y fecha máxima de sus conciliaciones."""
    env.invalidate_all()
    reales = dolares(env, asientos)
    for a in asientos:
        move = env["account.move"].sudo().browse(a.id)
        if move.date != a.nueva or set(move.line_ids.mapped("date")) != {a.nueva} or move.state != "posted":
            raise Deshecha(f"{a.nombre} no quedó registrado con fecha {a.nueva}")
        if corrida == "mes" and (move.name in (False, "/", a.nombre) or not move._sequence_matches_date()):
            raise Deshecha(f"{a.nombre} no tomó un número del mes correcto: {move.name}")
        if estimados and float_compare(reales.get(a.id, 0), estimados.get(a.id, 0), precision_digits=2):
            raise Deshecha(f"{a.nombre}: quedaron US$ {reales.get(a.id)} y se esperaban {estimados.get(a.id)}")
        for parcial in move.line_ids.matched_debit_ids | move.line_ids.matched_credit_ids:
            if parcial.max_date != max(parcial.debit_move_id.date, parcial.credit_move_id.date):
                raise Deshecha(f"{a.nombre}: la conciliación {parcial.id} no tomó la fecha")


def debe_por_asiento(env, asientos):
    env.cr.execute("SELECT move_id, sum(debit) FROM account_move_line WHERE move_id = ANY(%s) GROUP BY 1",
                   [[a.id for a in asientos]])
    sumas = dict(env.cr.fetchall())
    for a in asientos:
        a.extra["debe"] = sumas.get(a.id, 0)


def corregir(env, asientos, corrida):
    """Escribe una tanda ya reservada y comprueba el resultado. Devuelve los dólares antes y después."""
    tasas = marcar_los_que_no_se_tocan(env, asientos)
    if any(a.motivo for a in asientos):
        raise Deshecha(next(f"{a.nombre}: {a.motivo}" for a in asientos if a.motivo))
    ids, diarios = [a.id for a in asientos], {a.extra["diario_id"] for a in asientos}
    debe_por_asiento(env, asientos)
    antes, totales, usd = foto(env, ids), totales_diarios(env, diarios), dolares(env, asientos)
    estimados = dolares_estimados(env, asientos, tasas)
    escribir_fechas(env, asientos, corrida)
    comparar_fotos(antes, foto(env, ids), corrida)
    comparar_totales(totales, totales_diarios(env, diarios), asientos, corrida)
    controlar_valores(env, asientos, corrida, estimados)
    return usd, dolares(env, asientos)


# --- Volver atrás ---------------------------------------------------------------------------------

def leer_vuelta(ruta):
    fecha = lambda texto: datetime.strptime(texto, "%Y-%m-%d").date()  # noqa: E731
    asientos = []
    try:
        for f in comun.leer_csv(ruta, COLUMNAS_PREVIO):
            asientos.append(Asiento(int(f["asiento_id"]), f["asiento"], f["corrida"], f["tienda"], int(f["tienda_id"]),
                                    fecha(f["fecha_nueva"]), fecha(f["fecha_anterior"]), {
                                        "lineas": json.loads(f["lineas"]), "conciliaciones": json.loads(f["conciliaciones"]),
                                        "diario_id": int(f["diario_id"]), "empresa_id": int(f["empresa_id"])}))
    except (KeyError, TypeError, ValueError) as error:
        raise Freno(f"{ruta} tiene un valor inválido: {error}") from error
    # Al revés: los últimos números tomados son los primeros en liberarse.
    return asientos[::-1]


def siguen_corregidos(env, asientos):
    """Sólo se devuelve lo que está como lo dejó la corrida y cuyo número viejo sigue libre."""
    quedan, salteados = [], []
    for a in asientos:
        move = env["account.move"].sudo().browse(a.id)
        cambia_numero = a.corrida == "mes"
        if move.date != a.anterior or move.state != "posted" or (move.name == a.nombre) == cambia_numero:
            salteados.append((a, f"no está como lo dejó la corrida: {move.name}, {move.date}"))
        elif cambia_numero and env["account.move"].sudo().search_count(
                [("name", "=", a.nombre), ("journal_id", "=", a.extra["diario_id"]), ("id", "!=", a.id)]):
            salteados.append((a, f"el número {a.nombre} ya lo tomó otro asiento"))
        else:
            quedan.append(a)
    return quedan, salteados


def volver(env, asientos, corrida):
    """Repone fecha y número, y comprueba contra el CSV los dólares y las conciliaciones."""
    ids, diarios = [a.id for a in asientos], {a.extra["diario_id"] for a in asientos}
    debe_por_asiento(env, asientos)
    antes, totales, usd = foto(env, ids), totales_diarios(env, diarios), dolares(env, asientos)
    for a in asientos:
        env["account.move"].sudo().browse(a.id).write(
            {"date": a.nueva, "name": a.nombre} if corrida == "mes" else {"date": a.nueva})
    env.flush_all()
    for a in asientos:
        # Si la cotización guardada en su momento no es la de hoy, se repone la del CSV.
        for dato in a.extra["lineas"]:
            linea = env["account.move.line"].sudo().browse(dato["id"])
            viejos = {c: dato[c] for c in ("amount_secondary", "tipo_cambio") if c in dato}
            if any(float_compare(linea[c], v, precision_digits=6) for c, v in viejos.items()):
                linea.write(viejos)
    despues = foto(env, ids)
    comparar_fotos(antes, despues, corrida)
    comparar_totales(totales, totales_diarios(env, diarios), asientos, corrida)
    for a in asientos:
        fila = despues["account_move", a.id]
        if (fila["date"], fila["name"], fila["state"]) != (str(a.nueva), a.nombre, "posted"):
            raise Deshecha(f"{a.nombre} no volvió a su fecha y número")
        for dato in a.extra["lineas"]:
            quedo = despues["account_move_line", dato["id"]]
            distintas = [c for c in dato if c != "id" and quedo.get(c) != dato[c]]
            if distintas:
                raise Deshecha(f"{a.nombre}, línea {dato['id']}: no volvieron {', '.join(distintas)}")
        for dato in a.extra["conciliaciones"]:
            quedo = despues.get(("account_partial_reconcile", dato["id"]))
            # Si la otra punta también se corrigió y todavía no volvió, la fecha máxima es la de ella.
            if not quedo or (quedo["max_date"] != dato["max_date"] and not punta_pendiente(env, dato["id"], ids)):
                raise Deshecha(f"{a.nombre}: la conciliación {dato['id']} no volvió")
    return usd, dolares(env, asientos)


def punta_pendiente(env, parcial_id, ids):
    parcial = env["account.partial.reconcile"].sudo().browse(parcial_id)
    puntas = parcial.debit_move_id.move_id | parcial.credit_move_id.move_id
    return bool(set(puntas.ids) - set(ids))


# --- Informe y archivos ---------------------------------------------------------------------------

def imprimir_informe(env, asientos, tasas):
    print("== Asientos corridos por tienda")
    print(f"   {'id y tienda':<36} {'corrida':<8} {'asientos':>8} {'conciliados':>12} {'posible manual':>15} {'importe $':>13}")
    grupos = defaultdict(list)
    for a in asientos:
        grupos[f"{a.tienda_id:>4} {a.tienda}", a.corrida].append(a)
    for (tienda, corrida), lista in [*sorted(grupos.items()),
                                     *((("TOTAL", c), [a for a in asientos if a.corrida == c]) for c in ("dia", "mes", "anio"))]:
        print(f"   {tienda:<36} {corrida:<8} {len(lista):>8} {sum(a.extra['conciliado'] for a in lista):>12} "
              f"{sum(a.extra['posible_manual'] for a in lista):>15} {sum(float(a.extra['importe']) for a in lista):>13.2f}")
    no_tocan = [a for a in asientos if a.motivo]
    print(f"== No se tocan: {len(no_tocan)}")
    for a in no_tocan:
        print(f"   {a.nombre}, {a.tienda}, {a.anterior} -> {a.nueva}: {a.motivo}")
    tocan = [a for a in asientos if not a.motivo]
    antes, despues = dolares(env, tocan), dolares_estimados(env, tocan, tasas)
    if tasas is None:
        print("== Sin importes en moneda secundaria en esta base")
        return
    print("== Cuánto cambia el debe en dólares por mes (sólo estos asientos)")
    print(f"   {'corrida':<8} {'mes':<8} {'hoy':>12} {'después':>12} {'diferencia':>12}")
    for corrida in ("dia", "mes"):
        meses = defaultdict(lambda: [0.0, 0.0])
        for a in tocan:
            if a.corrida == corrida:
                meses[f"{a.anterior:%Y-%m}"][0] += antes.get(a.id, 0)
                meses[f"{a.nueva:%Y-%m}"][1] += despues.get(a.id, 0)
        for mes, (hoy, luego) in sorted(meses.items()):
            print(f"   {corrida:<8} {mes:<8} {hoy:>12.2f} {luego:>12.2f} {luego - hoy:>12.2f}")


def escribir_previo(env, ruta, asientos):
    """Lo necesario para volver: fecha y número, y de cada línea y conciliación los valores que cambian."""
    fotos = foto(env, [a.id for a in asientos])
    lineas, parciales = defaultdict(list), defaultdict(list)
    move_de = {}
    for (tabla, i), fila in sorted(fotos.items()):
        if tabla == "account_move_line":
            move_de[i] = fila["move_id"]
            lineas[fila["move_id"]].append({c: fila[c] for c in (
                "id", "debit", "credit", "amount_secondary", "tipo_cambio", "matching_number") if c in fila})
    for (tabla, i), fila in sorted(fotos.items()):
        if tabla == "account_partial_reconcile":
            for move_id in {move_de.get(fila["debit_move_id"]), move_de.get(fila["credit_move_id"])} - {None}:
                parciales[move_id].append({c: fila[c] for c in ("id", "amount", "max_date")})
    archivo = comun.Csv(ruta, COLUMNAS_PREVIO)
    archivo.filas([{
        **{c: a.extra[c] for c in ("operacion", "venta", "empresa_id", "diario_id", "importe")},
        "corrida": a.corrida, "asiento_id": a.id, "asiento": a.nombre, "tienda": a.tienda, "tienda_id": a.tienda_id,
        "fecha_anterior": a.anterior, "fecha_nueva": a.nueva, "conciliado": "si" if a.extra["conciliado"] else "no",
        "posible_manual": "si" if a.extra["posible_manual"] else "no",
        "lineas": json.dumps(lineas[a.id]), "conciliaciones": json.dumps(parciales[a.id]),
    } for a in asientos])
    archivo.cerrar()


# --- Corrida --------------------------------------------------------------------------------------

class Corrida:
    def __init__(self, env, corrida, seleccionar, hacer, tx, horario, candado, resultado, externos, prueba):
        self.env, self.corrida, self.seleccionar, self.hacer = env, corrida, seleccionar, hacer
        self.tx, self.horario, self.candado = tx, horario, candado
        self.resultado, self.externos = resultado, externos
        self.guardado = "probada" if prueba else "guardada"
        self.cuenta, self.hechos, self.tanda, self.en_curso = defaultdict(int), set(), 0, []

    def anotar(self, asientos, resultado, detalle=""):
        self.resultado.filas(self.filas(asientos, resultado, detalle))
        self.contar(asientos, resultado)

    def contar(self, asientos, resultado):
        for a in asientos:
            self.hechos.add(a.id)
            self.cuenta[resultado] += 1

    def filas(self, asientos, resultado, detalle="", antes=None, despues=None, nombres=None):
        return [{
            **a.base(), "resultado": resultado, "tanda": self.tanda or None, "detalle": detalle,
            "asiento_nuevo": (nombres or {}).get(a.id), "dolares_antes": (antes or {}).get(a.id),
            "dolares_despues": (despues or {}).get(a.id)} for a in asientos]

    def procesar(self, asientos):
        """Una tanda en una transacción. Si falla, se deshace y se prueba de a uno."""
        self.candado.exigir()
        self.tanda += 1
        inicio = time.monotonic()
        try:
            self.tx.empezar()
            tomados, usados = tomar(self.env, asientos)
            quedan, cambiados = self.seleccionar(self.env, tomados)
            if quedan:
                comun.exigir_sin_bloqueo(self.env["account.move"].sudo().browse([a.id for a in quedan]).company_id)
                self.externos.marcar()
                configuracion = comun.huella_configuracion(self.env)
                antes, despues = self.hacer(self.env, quedan, self.corrida)
                nombres = {a.id: self.env["account.move"].sudo().browse(a.id).name for a in quedan}
                self.tx.asentar()
                nuevos = self.externos.nuevos()
                if nuevos:
                    raise Deshecha("iba a salir algo hacia afuera: " + "; ".join(nuevos))
                if comun.huella_configuracion(self.env) != configuracion:
                    raise Deshecha("cambió alguna tabla de configuración")
                self.en_curso = quedan
                self.resultado.guardar(self.filas(quedan, self.guardado, "", antes, despues, nombres))
                self.contar(quedan, self.guardado)
            else:
                self.tx.deshacer()  # suelta los asientos reservados
        except Freno:
            self.tx.deshacer()
            raise
        except Exception as error:  # noqa: BLE001 - una falla no pierde lo guardado ni corta el resto
            self.tx.deshacer()
            if self.tx.conexion_perdida():
                self.anotar(asientos, "deshecha", "se perdió la conexión con la base")
                raise Freno("se perdió la conexión con la base") from error
            if self.externos.intentos:
                self.anotar(asientos, "deshecha", str(error)[:300])
                raise Freno("hubo un " + "; ".join(self.externos.nuevos()) + ": la tanda se deshizo") from error
            if len(asientos) == 1:
                self.anotar(asientos, "deshecha", f"{type(error).__name__}: {error}"[:300])
                return
            print(f"   tanda {self.tanda}: se deshizo ({str(error)[:120]}). Se sigue de a uno.", flush=True)
            for a in asientos:
                self.exigir_horario()
                self.procesar([a])
            return
        for a, motivo in usados + cambiados:
            self.anotar([a], "salteada", motivo)
        print(f"   tanda {self.tanda}: {len(quedan)} {self.guardado}(s), {len(usados + cambiados)} salteada(s), "
              f"{time.monotonic() - inicio:.1f} s", flush=True)

    def exigir_horario(self):
        if not self.horario.abierto():
            raise CorteHorario(f"corte por horario a las {self.horario.ahora():%H:%M}")

    def recorrer(self, asientos, tamano):
        corte = None
        try:
            for i in range(0, len(asientos), tamano):
                self.exigir_horario()
                self.procesar(asientos[i:i + tamano])
        except CorteHorario as motivo:
            corte = str(motivo)
        except Freno as freno:
            corte = str(freno)
            raise
        finally:
            try:
                resuelto = self.resultado.resolver()
                if resuelto:
                    self.contar(self.en_curso, resuelto)
                self.tanda = 0
                self.anotar([a for a in asientos if a.id not in self.hechos], "no alcanzada", corte or "la corrida se interrumpió")
            except Freno as freno:
                print(f"   El CSV quedó incompleto: {freno}. Lo «por guardar» hay que mirarlo en la base.")
            print("== Resultado: " + ", ".join(f"{n} {r}" for r, n in self.cuenta.items() if n)
                  + (f". {corte}" if corte else "") + f"\n   Detalle: {self.resultado.ruta}", flush=True)
        return {r: n for r, n in self.cuenta.items() if n}


class CorteHorario(Exception):
    pass


def principal(env, entorno=None, ahora=None, crear_tx=None):
    op = comun.leer_opciones(os.environ if entorno is None else entorno, "FEC",
                             textos=("corrida", "tienda", "salida", "volver"),
                             enteros=("tope", "esperados", "margen", "tanda"))
    modo, corrida = op["modo"], op["corrida"]
    comun.exigir(op, "FEC", ["salida"])
    if modo != "informe":
        comun.exigir(op, "FEC", ["corrida", "tienda", "tope"])
    if modo == "commit":
        comun.exigir(op, "FEC", ["esperados", "margen"])
    if corrida not in ("", "dia", "mes"):
        raise Freno(f"corrida desconocida «{corrida}»: dia o mes")
    tamano = TANDA_MAXIMA if op["tanda"] is None else op["tanda"]
    if not 1 <= tamano <= TANDA_MAXIMA:
        raise Freno(f"FEC_TANDA va de 1 a {TANDA_MAXIMA}")
    horario = comun.Horario(env, op["fuera_de_horario"] == "1", ahora)
    if modo != "informe":
        horario.exigir()
    salida = comun.carpeta_de_salida(op["salida"])
    sello = comun.sello(modo)
    tx = (crear_tx or {"commit": comun.Transaccion}.get(modo, comun.TransaccionPrueba))(env)

    if modo == "informe":
        comun.solo_lectura(env)
    tienda = comun.buscar_tienda(env, op["tienda"]) if op["tienda"] else None
    print(f"== 3859 C, modo {modo}, corrida {corrida or 'dia y mes'}, base {env.cr.dbname}, "
          f"{tienda.name if tienda else 'todas las tiendas'}{', VUELTA ATRÁS de ' + op['volver'] if op['volver'] else ''}",
          flush=True)

    tasas = None
    if op["volver"]:
        asientos = leer_vuelta(op["volver"])
        if corrida and any(a.corrida != corrida for a in asientos):
            raise Freno(f"el CSV no es de la corrida {corrida}")
        if tienda and any(a.tienda_id != tienda.id for a in asientos):
            raise Freno(f"el CSV tiene asientos de otra tienda que {tienda.name}")
        seleccionar, hacer = siguen_corregidos, volver
    else:
        asientos = buscar(env, tienda, corrida)
        tasas = marcar_los_que_no_se_tocan(env, asientos)
        seleccionar, hacer = siguen_igual, corregir
    repetidos = len(asientos) - len({a.id for a in asientos})
    if repetidos:
        raise Freno(f"{repetidos} asientos aparecen con más de una venta: revisarlos a mano")
    print(f"   {len(asientos)} asientos")
    companias = env["account.move"].sudo().browse([a.id for a in asientos]).exists().company_id

    if modo == "informe":
        if op["volver"]:
            quedan, salteados = siguen_corregidos(env, asientos)
            print(f"   {len(quedan)} se pueden volver, {len(salteados)} no")
            for a, motivo in salteados:
                print(f"   {a.nombre}: {motivo}")
        else:
            imprimir_informe(env, asientos, tasas)
            escribir_previo(env, os.path.join(salida, f"3859_C_{sello}_lista.csv"), asientos)
        print(f"== Fechas de bloqueo contable: {'; '.join(comun.fechas_de_bloqueo(companias)) or 'ninguna'}")
        comun.exigir_solo_lectura(env)
        env.cr.rollback() if crear_tx is None else None
        print("== Modo informe: no se escribió nada en la base.", flush=True)
        return {"asientos": len(asientos), "no se tocan": sum(1 for a in asientos if a.motivo)}

    if modo == "commit":
        comun.controlar_conteo("asientos", len(asientos), op["esperados"], op["margen"])
    comun.exigir_sin_bloqueo(companias)
    intocables = [a for a in asientos if a.motivo]
    elegidos = [a for a in asientos if not a.motivo][:op["tope"]]
    print(f"   Tope: {op['tope']}. Se recorren {len(elegidos)}, en tandas de {tamano}. No se tocan {len(intocables)}.")

    with comun.Candado(env) as candado, comun.sin_red() as intentos:
        if not op["volver"]:
            escribir_previo(env, os.path.join(salida, f"3859_C_{sello}_{corrida}_antes.csv"), elegidos)
        resultado = comun.Registro(os.path.join(salida, f"3859_C_{sello}_{corrida}_resultado.csv"), COLUMNAS_RESULTADO, tx,
                                   anticipar=modo == "commit")
        try:
            if crear_tx is None:
                env.cr.rollback()  # cierra la foto con la que se armó el plan
            c = Corrida(env, corrida, seleccionar, hacer, tx, horario, candado, resultado, comun.Externos(env, intentos),
                        modo == "prueba")
            for a in intocables:
                c.anotar([a], "no se toca", a.motivo)
            cuenta = c.recorrer(elegidos, tamano)
        finally:
            tx.terminar()
            resultado.cerrar()
    if modo == "prueba":
        print("== Modo prueba: se deshizo todo.", flush=True)
    return cuenta


if "env" in globals():
    comun.ejecutar(principal, env)  # noqa: F821 - env lo da odoo-bin shell
