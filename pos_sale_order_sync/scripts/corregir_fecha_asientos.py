"""3859, parte C: corrige la fecha de los asientos de entregas nocturnas que quedaron un día después.

Los busca por la causa (``asientos_corridos.sql``), no por una lista. Escribe la fecha en el asiento
registrado, sin pasarlo a borrador: así no se rompen las conciliaciones. No toca el movimiento de
stock ni la valuación. Las recepciones de cliente que tengan el mismo corrimiento no se corrigen: el
informe las cuenta aparte. Son dos corridas que nunca se mezclan:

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
                          deshace, de a una tanda) o commit (guarda de a una tanda).
    FEC_CORRIDA           dia o mes. Obligatoria en prueba y commit.
    FEC_TIENDA            nombre completo o id del almacén. Obligatoria en prueba y commit.
    FEC_TOPE              máximo de asientos de la corrida. Obligatorio en prueba y commit.
    FEC_ESPERADOS         cuántos se van a corregir, incluidos los de la lista. Obligatorio en commit.
    FEC_INCLUIR           ids de asientos, separados por coma, marcados como posible validación a mano. Sin
                          estar acá, esos quedan afuera. Exige tienda y corrida. Frena si alguno no es un
                          asiento corrido y marcado, de esa tienda y esa corrida.
    FEC_MARGEN            diferencia admitida contra el conteo esperado: hasta 10, y nunca más del 10 %
                          (con menos de 10 esperados es 0). Obligatorio en commit.
    FEC_TANDA             máximo de asientos por tanda, hasta 100 (por defecto 100). Empieza en 10 (3 en la
                          de mes) y se ajusta sola: cada transacción apunta a segundo y medio.
    FEC_SALIDA            carpeta donde dejar los CSV, con la ruta completa. Obligatoria siempre.
    FEC_VOLVER            CSV «antes» o «resultado» de una corrida commit: devuelve fecha, número e importes en
                          dólares de lo que guardó esa corrida. Tienen que estar los dos archivos, juntos y
                          con sus nombres. Lleva los mismos modos, tope y conteo.
    FEC_FUERA_DE_HORARIO  1 = no mira la hora. Sólo en una base neutralizada.

Cuánto puede esperar una caja:
    informe           nada: no toma bloqueos.
    corrida de día    nada por la numeración, que no cambia. Sólo espera quien concilie o cambie esos mismos
                      asientos, lo que dura una tanda.
    corrida de mes    quien cree un asiento en el mes al que pasan espera lo que dura una tanda, uno o
                      dos segundos. Las ventas del día van a otro mes y no esperan.
El máximo real sale al final. Si otra sesión tiene algo tomado, se espera 2 segundos, se suelta todo, se
reintenta 3 veces y, si no, se saltea.

Un asiento con la fecha del día en que se validó pudo validarlo una persona. No se toca: queda afuera y
listado, salvo que su id esté en FEC_INCLUIR. Quedar afuera por esto no cambia el código de salida.

Código de salida: 0 = todo hecho; 2 = freno; 3 = terminó, pero algo quedó salteado, deshecho, sin tocar o
sin alcanzar (dice cuántos y por qué); 1 = error no previsto.

Si se volvieron varias tiendas o corridas de mes, volver primero la última que se hizo: los números que
liberó una los puede tener otra.

En el CSV de resultado, cada asiento guardado tiene dos anotaciones: «por guardar» y «guardada».
Vale la última. La vuelta atrás toma del «resultado» lo que guardó esa corrida; de lo que quedó sin confirmar
le pregunta a la base por su transacción y, si ya no la recuerda, no lo vuelve y lo lista.

Al final se suma el diario entero y se compara con el del principio, sin contar lo que se registró en el
medio. Si no da, termina con código 2 aunque lo guardado quede guardado.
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
# Tomar un número es lo más lento: Odoo busca el último del mes por cada asiento.
TANDA_INICIAL = {"dia": 10, "mes": 3}
SEGUNDOS_TANDA = 1.5  # a lo que apunta cada transacción
COLUMNAS_PREVIO = [
    "corrida", "asiento_id", "asiento", "tienda", "tienda_id", "operacion", "venta", "empresa_id", "diario_id",
    "importe", "fecha_anterior", "fecha_nueva", "conciliado", "posible_manual", "incluido_por_lista",
    "motivo", "lineas", "conciliaciones",
]
COLUMNAS_RESULTADO = [
    "corrida", "asiento_id", "incluido_por_lista", "asiento_anterior", "asiento_nuevo", "tienda", "fecha_anterior", "fecha_nueva",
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
        self.afuera = False  # posible validación a mano que no está en la lista
        self.incluido = False  # lo es, y está en la lista

    def base(self):
        return {"corrida": self.corrida, "asiento_id": self.id, "incluido_por_lista": "si" if self.incluido else "",
                "asiento_anterior": self.nombre, "tienda": self.tienda, "fecha_anterior": self.anterior, "fecha_nueva": self.nueva}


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


def leer_lista(texto):
    """Los ids de FEC_INCLUIR, separados por coma."""
    ids = [parte.strip() for parte in texto.split(",")] if texto else []
    malos = [i for i in ids if not comun.NUMERO.fullmatch(i)]
    if malos:
        raise Freno(f"FEC_INCLUIR lleva ids separados por coma: «{malos[0]}» no es un id")
    repetidos = sorted({i for i in ids if ids.count(i) > 1}, key=int)
    if repetidos:
        raise Freno(f"FEC_INCLUIR tiene ids repetidos: {', '.join(repetidos)}")
    return [int(i) for i in ids]


def apartar_posibles_manuales(env, asientos, lista, tienda, corrida):
    """Lo que pudo validar una persona queda afuera, salvo que su id esté en la lista."""
    propios = {a.id: a for a in asientos}
    ajenos = [i for i in lista if i not in propios]
    if ajenos:
        otros = {a.id: a for a in buscar(env, ids=ajenos)}
        raise Freno("FEC_INCLUIR: " + "; ".join(
            f"{i} es de {otros[i].tienda}, corrida {otros[i].corrida}, y no de {tienda.name}, corrida {corrida}"
            if i in otros else f"{i} no es un asiento corrido" for i in ajenos))
    comunes = [i for i in lista if not propios[i].extra["posible_manual"]]
    if comunes:
        raise Freno(f"FEC_INCLUIR: {', '.join(map(str, comunes))} no están marcados como posible validación a mano, "
                    "y ya entran sin la lista")
    for a in asientos:
        a.incluido = a.id in lista
        if a.extra["posible_manual"] and not a.incluido:
            a.afuera, a.motivo = True, "posible validación a mano: sólo se corrige si su id está en FEC_INCLUIR"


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


TABLAS_SIN_ALTAS = ("account_move", "account_move_line", "account_partial_reconcile", "account_full_reconcile")


def altas_y_bajas(env):
    """Filas contables agregadas y borradas por esta transacción, en toda la base."""
    return {t: (n[0], n[2]) for t, n in comun.cambios_en_transaccion(env, TABLAS_SIN_ALTAS).items()}


def punto_de_partida(env):
    """(último id, ids anteriores que todavía no se ven).

    Una venta en curso ya tiene reservado el id de su asiento, menor que el último, y se va a ver
    recién cuando guarde: no existía al empezar.
    """
    env.cr.execute("SELECT coalesce(max(id), 0) FROM account_move")
    hasta = env.cr.fetchone()[0]
    env.cr.execute("SELECT i FROM generate_series(%s, %s) i WHERE NOT EXISTS (SELECT 1 FROM account_move m WHERE m.id = i)",
                   [max(1, hasta - 20000), hasta])
    return hasta, [f[0] for f in env.cr.fetchall()]


def totales_diarios(env, diarios, partida):
    """Debe, haber y líneas por diario y mes de los asientos registrados que ya existían en ``partida``.

    Recorre el diario entero: se hace una vez antes y una después de la corrida, nunca con asientos
    tomados. Dentro de cada tanda controlan ``comparar_fotos`` y ``altas_y_bajas``.
    """
    hasta, ausentes = partida
    env.cr.execute("SELECT id FROM account_move WHERE id = ANY(%s)", [ausentes])
    aparecidos = [f[0] for f in env.cr.fetchall()]
    env.cr.execute("""
        SELECT journal_id, date_trunc('month', date)::date, sum(debit), sum(credit), count(*)
        FROM account_move_line
        WHERE journal_id = ANY(%s) AND parent_state = 'posted' AND move_id <= %s AND move_id <> ALL(%s)
        GROUP BY 1, 2""", [list(diarios), hasta, aparecidos])
    return {f[:2]: f[2:] for f in env.cr.fetchall()}


def comparar_fotos(antes, despues, corrida):
    """Sólo pueden cambiar las columnas permitidas; ninguna fila aparece ni desaparece."""
    if set(antes) != set(despues):
        raise Deshecha(f"aparecieron o desaparecieron filas: {sorted(set(antes) ^ set(despues))[:3]}")
    for (tabla, i), fila in antes.items():
        permitidas = PERMITIDAS.get(tabla, set()) | (PERMITIDAS_MES.get(tabla, set()) if corrida == "mes" else set())
        otras = sorted(c for c in fila if fila[c] != despues[tabla, i].get(c) and c not in permitidas)
        if otras:
            raise Deshecha(f"cambió {tabla} {i}: {', '.join(otras)}")


def diferencias_totales(antes, despues, movidos):
    """El total del diario es el mismo, y por mes sólo se movió lo que guardó la corrida."""
    esperado = {clave: list(valores) for clave, valores in antes.items()}
    for a in movidos:
        for dia, signo in ((a.anterior, -1), (a.nueva, 1)):
            fila = esperado.setdefault((a.extra["diario_id"], dia.replace(day=1)), [0, 0, 0])
            fila[0] += signo * a.extra["debe"]
            fila[1] += signo * a.extra["debe"]
            fila[2] += signo * a.extra["renglones"]
    distintas = []
    for clave in sorted(set(esperado) | set(despues)):
        x = [float(v) for v in esperado.get(clave, (0, 0, 0))]
        y = [float(v) for v in despues.get(clave, (0, 0, 0))]
        if any(float_compare(p, q, precision_digits=2) for p, q in zip(x, y)):
            distintas.append(f"{clave[1]:%Y-%m}: debe {y[0] - x[0]:+.2f}, haber {y[1] - x[1]:+.2f}, líneas {y[2] - x[2]:+.0f}")
    return distintas


# --- Escribir -------------------------------------------------------------------------------------

def tomar(env, asientos):
    """Reserva los asientos; los que está usando otro proceso no se esperan."""
    env.cr.execute("SELECT id FROM account_move WHERE id = ANY(%s) ORDER BY id FOR NO KEY UPDATE SKIP LOCKED",
                   [[a.id for a in asientos]])
    tomados = {f[0] for f in env.cr.fetchall()}
    return [a for a in asientos if a.id in tomados], [(a, "lo está usando otro proceso, o ya no existe")
                                                      for a in asientos if a.id not in tomados]


def siguen_igual(env, asientos):
    """Los que siguen corridos y con el mismo número que al armar el plan.

    Mira sólo estos asientos y la venta de cada uno: repetir la búsqueda entera en cada tanda sería
    recorrer todas las ventas con los asientos ya reservados.
    """
    env.cr.execute("""
        SELECT am.id, am.name, am.date, am.state,
               timezone('America/Montevideo', timezone('UTC', so.date_order))::date
        FROM unnest(%s, %s) AS plan (asiento_id, operacion_id)
        JOIN account_move am ON am.id = plan.asiento_id
        JOIN stock_picking sp ON sp.id = plan.operacion_id
        JOIN sale_order so ON so.id = sp.sale_id""",
                   [[a.id for a in asientos], [a.extra["operacion_id"] for a in asientos]])
    ahora = {f[0]: f[1:] for f in env.cr.fetchall()}
    quedan, salteados = [], []
    for a in asientos:
        if ahora.get(a.id) == (a.nombre, a.anterior, "posted", a.nueva):
            quedan.append(a)
        else:
            salteados.append((a, "cambió desde que se armó el plan, o ya está corregido"))
    return quedan, salteados


def escribir_fechas(env, asientos, corrida):
    Move = env["account.move"].sudo()
    por_fecha = defaultdict(list)
    for a in asientos:
        por_fecha[a.nueva].append(a.id)
    for dia, ids in sorted(por_fecha.items()):
        # Odoo rechaza la fecha si el número dice otro mes: se libera y después toma el siguiente del correcto.
        Move.browse(ids).write({"date": dia, "name": "/"} if corrida == "mes" else {"date": dia})
    env.flush_all()
    if corrida == "mes":
        # Recién acá se retiene la numeración del mes: lo más tarde posible.
        Move.browse([a.id for a in asientos])._compute_name()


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
    env.cr.execute("SELECT move_id, sum(debit), count(*) FROM account_move_line WHERE move_id = ANY(%s) GROUP BY 1",
                   [[a.id for a in asientos]])
    sumas = {f[0]: f[1:] for f in env.cr.fetchall()}
    for a in asientos:
        a.extra["debe"], a.extra["renglones"] = sumas.get(a.id, (0, 0))


def corregir(env, asientos, corrida, tx):
    """Escribe una tanda ya reservada y comprueba el resultado. Devuelve los dólares antes y después."""
    tasas = marcar_los_que_no_se_tocan(env, asientos)
    if any(a.motivo for a in asientos):
        raise Deshecha(next(f"{a.nombre}: {a.motivo}" for a in asientos if a.motivo))
    ids = [a.id for a in asientos]
    debe_por_asiento(env, asientos)
    antes, usd, altas = foto(env, ids), dolares(env, asientos), altas_y_bajas(env)
    estimados = dolares_estimados(env, asientos, tasas)
    tx.desde = time.monotonic()
    escribir_fechas(env, asientos, corrida)
    comparar_fotos(antes, foto(env, ids), corrida)
    if altas_y_bajas(env) != altas:
        raise Deshecha("se agregaron o borraron asientos, líneas o conciliaciones")
    controlar_valores(env, asientos, corrida, estimados)
    return usd, dolares(env, asientos)


# --- Volver atrás ---------------------------------------------------------------------------------

def archivos_de_vuelta(ruta):
    """Los dos CSV de una corrida: «antes» y «resultado». Alcanza con dar uno; tienen que estar los dos."""
    for fin in ("_antes.csv", "_resultado.csv"):
        if ruta.endswith(fin):
            raiz = ruta[:-len(fin)]
            for otro in ("_antes.csv", "_resultado.csv"):
                if not os.path.isfile(raiz + otro):
                    raise Freno(f"la vuelta atrás necesita los dos CSV de la corrida, y falta {raiz + otro}")
            return raiz + "_antes.csv", raiz + "_resultado.csv"
    raise Freno(f"FEC_VOLVER es el CSV «antes» o «resultado» de una corrida commit: «{ruta}»")


def lo_que_guardo(ruta, tx):
    """(ids guardados por esa corrida, {id: por qué no se vuelve}) según su CSV y, en lo dudoso, la base."""
    ultimas = {}
    for fila in comun.leer_csv(ruta, COLUMNAS_RESULTADO):
        ultimas[int(fila["asiento_id"])] = fila
    guardados, dudosos, estados = set(), {}, {}
    for asiento_id, fila in ultimas.items():
        if fila["resultado"] == "guardada":
            guardados.add(asiento_id)
        elif fila["resultado"] in ("por guardar", "sin confirmar"):
            numero = int(fila["transaccion"])
            if numero not in estados:
                estados[numero] = tx.quedo_guardada(numero)
            if estados[numero]:
                guardados.add(asiento_id)
            elif estados[numero] is False:
                dudosos[asiento_id] = "no lo guardó esa corrida: se cortó antes"
            else:
                dudosos[asiento_id] = "quedó sin confirmar y la base ya no recuerda esa transacción: mirarlo a mano"
    return guardados, dudosos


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
    """Lo que está como lo dejó la corrida y cuyo número viejo está libre, o lo libera esta misma vuelta."""
    Move = env["account.move"].sudo()
    quedan, salteados = [], []
    for a in asientos:
        move = Move.browse(a.id)
        if move.date != a.anterior or move.state != "posted" or (move.name == a.nombre) == (a.corrida == "mes"):
            salteados.append((a, f"no está como lo dejó la corrida: {move.name}, {move.date}"))
        else:
            quedan.append(a)
    # El número de uno lo puede tener otro que también vuelve: al sacar uno, el que lo esperaba tampoco puede.
    while True:
        ids, trabados = {a.id for a in quedan}, []
        for a in quedan:
            if a.corrida == "mes":
                tiene = Move.search([("name", "=", a.nombre), ("journal_id", "=", a.extra["diario_id"])], limit=1)
                if tiene and tiene.id not in ids:
                    trabados.append((a, f"el número {a.nombre} ya lo tomó otro asiento, id {tiene.id}. Si es de otra tienda "
                                        "de esta corrección, volver primero esa corrida y repetir"))
        if not trabados:
            return quedan, salteados
        salteados += trabados
        quedan = [a for a in quedan if a.id not in {t.id for t, _m in trabados}]


def volver(env, asientos, corrida, tx):
    """Repone fecha y número, y comprueba contra el CSV los dólares y las conciliaciones."""
    ids = [a.id for a in asientos]
    debe_por_asiento(env, asientos)
    antes, usd, altas = foto(env, ids), dolares(env, asientos), altas_y_bajas(env)
    tx.desde = time.monotonic()
    por_fecha = defaultdict(list)
    for a in asientos:
        por_fecha[a.nueva].append(a.id)
    for dia, de_ese_dia in por_fecha.items():
        env["account.move"].sudo().browse(de_ese_dia).write(
            {"date": dia, "name": "/"} if corrida == "mes" else {"date": dia})
    env.flush_all()
    if corrida == "mes":
        # Primero se liberan todos: el número viejo de uno lo puede tener otro de esta misma tanda.
        for a in asientos:
            env["account.move"].sudo().browse(a.id).name = a.nombre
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
    if altas_y_bajas(env) != altas:
        raise Deshecha("se agregaron o borraron asientos, líneas o conciliaciones")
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

def imprimir_informe(env, asientos, tasas, tienda_id=None):
    print("== Asientos corridos por tienda")
    print(f"   {'':<45} {'se corrigen':>31}   {'afuera, posible a mano':>24}   {'no se pueden':>12}")
    print(f"   {'id y tienda':<36} {'corrida':<8} {'asientos':>8} {'concil.':>8} {'importe $':>13}   "
          f"{'asientos':>10} {'importe $':>13}   {'asientos':>12}")
    grupos = defaultdict(list)
    for a in asientos:
        grupos[f"{a.tienda_id:>4} {a.tienda}", a.corrida].append(a)
    for (tienda, corrida), lista in [*sorted(grupos.items()),
                                     *((("TOTAL", c), [a for a in asientos if a.corrida == c]) for c in ("dia", "mes", "anio"))]:
        si, afuera = [a for a in lista if not a.motivo], [a for a in lista if a.afuera]
        print(f"   {tienda:<36} {corrida:<8} {len(si):>8} {sum(a.extra['conciliado'] for a in si):>8} "
              f"{sum(float(a.extra['importe']) for a in si):>13.2f}   {len(afuera):>10} "
              f"{sum(float(a.extra['importe']) for a in afuera):>13.2f}   {len(lista) - len(si) - len(afuera):>12}")
    no_tocan = [a for a in asientos if a.motivo]
    print(f"== No se tocan: {len(no_tocan)}")
    for a in no_tocan:
        print(f"   id {a.id}, {a.nombre}, {a.tienda}, {a.corrida}, {a.anterior} -> {a.nueva}: {a.motivo}")
    recepciones = [f for f in comun.filas_sql(env, comun.leer_sql("asientos_corridos_conteo.sql"))
                   if f["corrida"] == "recepciones" and (not tienda_id or f["tienda_id"] == tienda_id)]
    print(f"== Recepciones de cliente con el asiento corrido: {sum(f['asientos'] for f in recepciones)}. "
          "No se corrigen y no entran en ningún conteo de arriba")
    for f in recepciones:
        print(f"   {f['tienda_id']:>4} {f['tienda']:<36} {f['asientos']:>5} {f['importe_afuera']:>13.2f}")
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
        "posible_manual": "si" if a.extra["posible_manual"] else "no", "incluido_por_lista": "si" if a.incluido else "",
        "motivo": a.motivo,
        "lineas": json.dumps(lineas[a.id]), "conciliaciones": json.dumps(parciales[a.id]),
    } for a in asientos])
    archivo.cerrar()


# --- Corrida --------------------------------------------------------------------------------------

class Corrida:
    def __init__(self, env, corrida, seleccionar, hacer, tx, horario, candado, resultado, externos, prueba):
        self.guardados = []
        self.env, self.corrida, self.seleccionar, self.hacer = env, corrida, seleccionar, hacer
        self.tx, self.horario, self.candado = tx, horario, candado
        self.resultado, self.externos = resultado, externos
        self.guardado = "probada" if prueba else "guardada"
        self.cuenta, self.hechos, self.tanda = defaultdict(int), set(), 0
        self.reintentos, self.sobrante = comun.Reintentos(tx, horario), comun.Sobrante()
        self.retuvo, self.duro, self.duro_ultima = 0.0, 0.0, 0.0

    def anotar(self, asientos, resultado, detalle=""):
        self.resultado.filas(self.filas(asientos, resultado, detalle))
        self.contar(asientos, resultado, detalle)

    def contar(self, asientos, resultado, detalle=""):
        if asientos:
            self.sobrante.anotar(resultado, detalle, len(asientos))
        if resultado == "guardada":
            self.guardados += asientos
        for a in asientos:
            self.hechos.add(a.id)
            self.cuenta[resultado] += 1

    def filas(self, asientos, resultado, detalle="", antes=None, despues=None, nombres=None):
        return [{
            **a.base(), "resultado": resultado, "tanda": self.tanda or None, "detalle": detalle,
            "asiento_nuevo": (nombres or {}).get(a.id), "dolares_antes": (antes or {}).get(a.id),
            "dolares_despues": (despues or {}).get(a.id)} for a in asientos]

    def intentar(self, asientos):
        """Una tanda en una transacción propia. Devuelve (hechos, salteados con su motivo)."""
        inicio, self.tx.desde = time.monotonic(), None
        self.tx.empezar()
        tomados, usados = tomar(self.env, asientos)
        quedan, cambiados = self.seleccionar(self.env, tomados)
        if not quedan:
            self.tx.deshacer()  # suelta los asientos reservados
            return quedan, usados + cambiados
        comun.exigir_sin_bloqueo(self.env["account.move"].sudo().browse([a.id for a in quedan]).company_id)
        self.externos.marcar()
        configuracion = comun.Configuracion(self.env)
        antes, despues = self.hacer(self.env, quedan, self.corrida, self.tx)
        nombres = {a.id: self.env["account.move"].sudo().browse(a.id).name for a in quedan}
        self.tx.asentar()
        nuevos = self.externos.nuevos()
        if nuevos:
            raise Deshecha("iba a salir algo hacia afuera: " + "; ".join(nuevos))
        if configuracion.cambiadas():
            raise Deshecha("cambió alguna tabla de configuración")
        self.resultado.guardar(self.filas(quedan, self.guardado, "", antes, despues, nombres))
        self.duro_ultima = time.monotonic() - inicio
        self.duro = max(self.duro, self.duro_ultima)
        self.retuvo = max(self.retuvo, time.monotonic() - self.tx.desde)
        self.contar(quedan, self.guardado)
        return quedan, usados + cambiados

    def procesar(self, asientos):
        """Si la tanda falla, se deshace y se prueba de a uno."""
        self.candado.exigir()
        self.tanda += 1
        try:
            quedan, salteados = self.reintentos.hacer(lambda: self.intentar(asientos))
        except Freno:
            self.tx.deshacer()
            raise
        except comun.Ocupada as motivo:
            self.anotar(asientos, "salteada", str(motivo))
            return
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
        for a, motivo in salteados:
            self.anotar([a], "salteada", motivo)
        print(f"   tanda {self.tanda}: {len(quedan)} {self.guardado}(s), {len(salteados)} salteada(s), "
              f"{self.duro_ultima if quedan else 0:.1f} s", flush=True)

    def exigir_horario(self):
        if not self.horario.abierto():
            raise CorteHorario(f"corte por horario a las {self.horario.ahora():%H:%M}")

    def recorrer(self, asientos, maximo):
        """Empieza con tandas chicas y las ajusta a lo que tarda la transacción entera, que apunta a segundo y medio."""
        corte, i, tamano = None, 0, min(TANDA_INICIAL[self.corrida], maximo)
        try:
            while i < len(asientos):
                self.exigir_horario()
                self.duro_ultima = 0.0
                self.procesar(asientos[i:i + tamano])
                i += tamano
                if self.duro_ultima:
                    entran = int(SEGUNDOS_TANDA / (self.duro_ultima / tamano))
                    tamano = max(1, min(entran, tamano * 2, maximo))
        except CorteHorario as motivo:
            corte = str(motivo)
        except Freno as freno:
            corte = str(freno)
            raise
        finally:
            try:
                self.resultado.resolver()
                for a in asientos:
                    if a.id in self.resultado.resueltas and a.id not in self.hechos:  # se cortó antes de contarlo
                        self.contar([a], self.resultado.resueltas[a.id], "se cortó al guardar")
                self.tanda = 0
                self.anotar([a for a in asientos if a.id not in self.hechos], "no alcanzada", corte or "la corrida se interrumpió")
            except Freno as freno:
                print(f"   El CSV quedó incompleto: {freno}. Lo «por guardar» hay que mirarlo en la base.")
            print("== Resultado: " + ", ".join(f"{n} {r}" for r, n in self.cuenta.items() if n)
                  + (f". {corte}" if corte else "") + f"\n   Detalle: {self.resultado.ruta}", flush=True)
            if self.cuenta["afuera"]:
                print(f"   {self.cuenta['afuera']} quedaron afuera por posible validación a mano: sus ids están en el CSV.")
            print(f"   La transacción más larga duró {self.duro:.1f} s y retuvo asientos {self.retuvo:.1f} s. "
                  f"Reintentos por otra sesión: {self.reintentos.cantidad}.")
            self.sobrante.imprimir()
        return {r: n for r, n in self.cuenta.items() if n}


class CorteHorario(Exception):
    pass


def principal(env, entorno=None, ahora=None, crear_tx=None):
    op = comun.leer_opciones(os.environ if entorno is None else entorno, "FEC",
                             textos=("corrida", "tienda", "salida", "volver", "incluir"),
                             enteros=("tope", "esperados", "margen", "tanda"))
    modo, corrida = op["modo"], op["corrida"]
    comun.exigir(op, "FEC", ["salida"])
    if modo != "informe":
        comun.exigir(op, "FEC", ["corrida", "tienda", "tope"])
    if modo == "commit":
        comun.exigir(op, "FEC", ["esperados", "margen"])
    if corrida not in ("", "dia", "mes"):
        raise Freno(f"corrida desconocida «{corrida}»: dia o mes")
    lista = leer_lista(op["incluir"])
    if lista and op["volver"]:
        raise Freno("la vuelta atrás no lleva FEC_INCLUIR: vuelve lo que corrigió esa corrida")
    if lista and not (op["tienda"] and corrida):
        raise Freno("FEC_INCLUIR exige FEC_TIENDA y FEC_CORRIDA")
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
        antes, resultado_previo = archivos_de_vuelta(op["volver"])
        asientos = leer_vuelta(antes)
        try:
            guardados, dudosos = lo_que_guardo(resultado_previo, tx)
        except ValueError as error:
            raise Freno(f"{resultado_previo} tiene un valor inválido: {error}") from error
        asientos = [a for a in asientos if a.id in guardados or a.id in dudosos]
        for a in asientos:
            a.motivo = dudosos.get(a.id)
        if corrida and any(a.corrida != corrida for a in asientos):
            raise Freno(f"el CSV no es de la corrida {corrida}")
        if tienda and any(a.tienda_id != tienda.id for a in asientos):
            raise Freno(f"el CSV tiene asientos de otra tienda que {tienda.name}")
        seleccionar, hacer = siguen_corregidos, volver
    else:
        asientos = buscar(env, tienda, corrida)
        tasas = marcar_los_que_no_se_tocan(env, asientos)
        apartar_posibles_manuales(env, asientos, lista, tienda, corrida)
        seleccionar, hacer = siguen_igual, corregir
    repetidos = len(asientos) - len({a.id for a in asientos})
    if repetidos:
        raise Freno(f"{repetidos} asientos aparecen con más de una venta: revisarlos a mano")
    a_corregir, afuera = [a for a in asientos if not a.motivo], [a for a in asientos if a.afuera]
    if op["volver"]:
        print(f"   {len(a_corregir)} asientos que guardó esa corrida, {len(asientos) - len(a_corregir)} dudosos que no se vuelven")
    else:
        print(f"   {len(asientos)} asientos corridos: {len(a_corregir)} a corregir, {len(afuera)} afuera por posible "
              f"validación a mano, {len(asientos) - len(a_corregir) - len(afuera)} que no se pueden tocar")
        if lista:
            print(f"   Incluidos por lista: {len(lista)} ({', '.join(map(str, lista))})")
    companias = env["account.move"].sudo().browse([a.id for a in asientos]).exists().company_id

    if modo == "informe":
        if op["volver"]:
            quedan, salteados = siguen_corregidos(env, a_corregir)
            salteados += [(a, a.motivo) for a in asientos if a.motivo]
            print(f"   {len(quedan)} se pueden volver, {len(salteados)} no")
            for a, motivo in salteados:
                print(f"   {a.nombre}: {motivo}")
        else:
            imprimir_informe(env, asientos, tasas, tienda.id if tienda else None)
            escribir_previo(env, os.path.join(salida, f"3859_C_{sello}_lista.csv"), asientos)
        print(f"== Fechas de bloqueo contable: {'; '.join(comun.fechas_de_bloqueo(companias)) or 'ninguna'}")
        comun.exigir_solo_lectura(env)
        env.cr.rollback() if crear_tx is None else None
        print("== Modo informe: no se escribió nada en la base.", flush=True)
        return {"asientos": len(asientos), "no se tocan": sum(1 for a in asientos if a.motivo)}

    if modo == "commit":
        comun.controlar_conteo("asientos a corregir", len(a_corregir), op["esperados"], op["margen"])
    comun.exigir_sin_bloqueo(companias)
    intocables = [a for a in asientos if a.motivo]
    elegidos = a_corregir[:op["tope"]]
    print(f"   Tope: {op['tope']}. Se recorren {len(elegidos)}, en tandas de hasta {tamano}.")

    with comun.Candado(env) as candado, comun.sin_red() as intentos:
        if not op["volver"]:
            escribir_previo(env, os.path.join(salida, f"3859_C_{sello}_{corrida}_antes.csv"), elegidos)
        resultado = comun.Registro(os.path.join(salida, f"3859_C_{sello}_{corrida}_resultado.csv"), COLUMNAS_RESULTADO, "asiento_id",
                                   tx, anticipar=modo == "commit")
        try:
            diarios = {a.extra["diario_id"] for a in elegidos}
            partida = punto_de_partida(env)
            totales = totales_diarios(env, diarios, partida)
            if crear_tx is None:
                env.cr.rollback()  # cierra la foto con la que se armó el plan
            c = Corrida(env, corrida, seleccionar, hacer, tx, horario, candado, resultado, comun.Externos(env, intentos),
                        modo == "prueba")
            for a in intocables:
                c.anotar([a], "afuera" if a.afuera else "no se toca", a.motivo)
            cuenta = c.recorrer(elegidos, tamano)
            env.flush_all()
            distintas = diferencias_totales(totales, totales_diarios(env, diarios, partida), c.guardados)
            if distintas:
                raise Freno("el total del diario no da. Lo anotado como guardado ya está guardado. Pudo cambiarlo otra "
                            "persona mientras corría: mirarlo antes de seguir con otra tienda. " + "; ".join(distintas))
            print("   El total del diario es el mismo, y por mes sólo se movió lo guardado.", flush=True)
        finally:
            tx.terminar()
            resultado.cerrar()
    if modo == "prueba":
        print("== Modo prueba: cada tanda se probó sola y se deshizo enseguida. En la corrida de mes, los números nuevos "
              "se repiten entre tandas: en el commit van a ser otros.", flush=True)
    return cuenta


if "env" in globals():
    comun.ejecutar(principal, env)  # noqa: F821 - env lo da odoo-bin shell
