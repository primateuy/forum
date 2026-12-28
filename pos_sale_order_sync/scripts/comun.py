"""Defensas comunes de los scripts del ticket 3859.

Los scripts se corren con ``odoo-bin shell``. Acá está lo que no depende de qué se corrige: lectura
de opciones, modos, horario, candado, fechas de bloqueo, archivos CSV y control de que no salga nada
hacia afuera.
"""
import csv
import os
import re
import socket
from contextlib import contextmanager
from datetime import datetime, time
from time import sleep

import psycopg2
import pytz

import odoo
from odoo.tools import file_open

ZONA = pytz.timezone("America/Montevideo")
DESDE, HASTA = time(22, 30), time(23, 20)
CANDADO = 3859001  # pg_try_advisory_xact_lock: compartido por los dos scripts
MODOS = ("informe", "prueba", "commit")
MARGEN_MAXIMO = 10
NUMERO = re.compile(r"[0-9]{1,9}")  # sólo cifras comunes: «²» también es un dígito para Python

# Todo lo que se escribe acá termina, o puede terminar, en un tercero.
TABLAS_EXTERNAS = (
    "mail_mail", "sms_sms", "uy_cfe_envio", "oca_envio", "fenicio_log",
    "wis_envio_log", "wis_sync_queue", "wis_picking_cola", "wms_pedido_evento", "wms_integracion_log",
)

# Los scripts no cambian ninguna configuración. Se compara antes y después de cada operación.
TABLAS_CONFIGURACION = (
    "res_company", "stock_picking_type", "stock_warehouse", "sale_order_type", "account_journal",
    "ir_config_parameter", "ir_sequence", "ir_sequence_date_range", "ir_cron", "ir_mail_server",
    "res_users", "res_groups_users_rel", "res_company_users_rel", "dgi_punto_emision", "pos_config",
)


class Freno(Exception):
    """La corrida no puede empezar, o no puede seguir."""


# --- Opciones -------------------------------------------------------------------------------------

def leer_opciones(entorno, prefijo, textos=(), enteros=()):
    """Lee ``<PREFIJO>_X`` del entorno. Una opción que no existe o un número inválido frenan."""
    validas = {f"{prefijo}_{n.upper()}": n for n in ("modo", "fuera_de_horario", *textos, *enteros)}
    desconocidas = sorted(k for k in entorno if k.startswith(prefijo + "_") and k not in validas)
    if desconocidas:
        raise Freno(f"opciones desconocidas: {', '.join(desconocidas)}. Válidas: {', '.join(sorted(validas))}")
    op = {nombre: (entorno.get(clave) or "").strip() for clave, nombre in validas.items()}
    for nombre in enteros:
        if op[nombre] == "":
            op[nombre] = None
        elif NUMERO.fullmatch(op[nombre]):
            op[nombre] = int(op[nombre])
        else:
            raise Freno(f"{prefijo}_{nombre.upper()} tiene que ser un número entero: «{op[nombre]}»")
    op["modo"] = op["modo"] or "informe"
    if op["modo"] not in MODOS:
        raise Freno(f"modo desconocido «{op['modo']}». Modos: {', '.join(MODOS)}")
    return op


def exigir(op, prefijo, nombres):
    faltan = [f"{prefijo}_{n.upper()}" for n in nombres if op[n] in (None, "")]
    if faltan:
        raise Freno(f"el modo {op['modo']} exige {', '.join(faltan)}")


def controlar_conteo(nombre, encontradas, esperadas, margen):
    if margen > MARGEN_MAXIMO:
        raise Freno(f"el margen es {margen} y el máximo es {MARGEN_MAXIMO}: volver a contar")
    if abs(encontradas - esperadas) > margen:
        raise Freno(f"{nombre}: hay {encontradas} y se esperaban {esperadas}, con margen {margen}")


def buscar_tienda(env, texto):
    """El almacén, por id o por nombre completo. No adivina con nombres parecidos."""
    Almacen = env["stock.warehouse"].sudo().with_context(active_test=False)
    tienda = Almacen.browse(int(texto)).exists() if NUMERO.fullmatch(texto) else Almacen.search([("name", "=ilike", texto)])
    if len(tienda) != 1:
        raise Freno(f"la tienda «{texto}» coincide con {len(tienda)} almacenes: usar el nombre completo o el id")
    return tienda


# --- Horario, bloqueo contable y candado ----------------------------------------------------------

class Horario:
    """De 22:30 a 23:20, hora de Uruguay. Fuera de hora sólo se admite en una base neutralizada."""

    def __init__(self, env, saltear=False, ahora=None):
        self.ahora = ahora or (lambda: datetime.now(ZONA))
        self.saltear = saltear
        if saltear:
            neutralizada = env["ir.config_parameter"].sudo().get_param("database.is_neutralized")
            if str(neutralizada).lower() != "true":
                raise Freno("FUERA_DE_HORARIO sólo se admite en una base de prueba neutralizada")

    def abierto(self):
        return self.saltear or DESDE <= self.ahora().time() < HASTA

    def exigir(self):
        if not self.abierto():
            raise Freno(f"son las {self.ahora():%H:%M} de Uruguay: sólo se escribe de {DESDE:%H:%M} a {HASTA:%H:%M}")


CAMPOS_BLOQUEO = ("fiscalyear_lock_date", "tax_lock_date", "period_lock_date", "hard_lock_date", "sale_lock_date",
                  "purchase_lock_date")


def fechas_de_bloqueo(companias):
    """Fechas de bloqueo cargadas en esas empresas o en sus madres."""
    halladas = []
    while companias:
        for compania in companias:
            for campo in CAMPOS_BLOQUEO:
                if campo in compania._fields and compania[campo]:
                    halladas.append(f"{compania.name}: {campo} = {compania[campo]}")
        companias = companias.parent_id
    return halladas


def exigir_sin_bloqueo(companias):
    companias.sudo().invalidate_recordset()
    halladas = fechas_de_bloqueo(companias.sudo())
    if halladas:
        raise Freno("hay fechas de bloqueo contable: " + "; ".join(halladas))


class Candado:
    """Impide que corran dos scripts a la vez, o un script junto con el cron de validación.

    Vive en una conexión aparte, con la transacción abierta durante toda la corrida. Toma la fila del
    cron igual que Odoo cuando lo ejecuta (solo o con «Ejecutar manualmente»): si el cron está
    corriendo, no se consigue; mientras se tiene, el cron no arranca.
    """

    def __init__(self, env):
        self.dbname = env.cr.dbname
        self.cron_id = env.ref("pos_sale_order_sync.ir_cron_validar_entregas_franquicia").id
        self.cr = None

    def __enter__(self):
        self.cr = odoo.registry(self.dbname)._db.cursor()
        try:
            self.cr.execute("SET LOCAL idle_in_transaction_session_timeout = 0")
            self.cr.execute("SELECT pg_try_advisory_xact_lock(%s)", [CANDADO])
            if not self.cr.fetchone()[0]:
                raise Freno("ya hay otra corrida de los scripts del 3859 en marcha")
            try:
                self.cr.execute("SELECT id FROM ir_cron WHERE id = %s FOR NO KEY UPDATE NOWAIT", [self.cron_id],
                                log_exceptions=False)
            except psycopg2.OperationalError as error:
                raise Freno("el cron de validación de franquicias está corriendo") from error
        except Exception:
            self._soltar()
            raise
        return self

    def exigir(self):
        """Si se cayó la conexión, el candado ya no existe."""
        try:
            self.cr.execute("SELECT 1", log_exceptions=False)
        except psycopg2.Error as error:
            raise Freno("se perdió el candado: se cortó su conexión") from error

    def _soltar(self):
        try:
            self.cr.rollback()
        except psycopg2.Error:
            pass
        self.cr.close()

    def __exit__(self, *args):
        self._soltar()


# --- Transacciones --------------------------------------------------------------------------------

class Transaccion:
    """Modo commit: cada unidad de trabajo es una transacción de la base."""

    def __init__(self, env):
        self.env = env

    def empezar(self):
        self.env.invalidate_all()
        # Que una fila tomada por otro proceso no nos deje esperando más allá del corte.
        self.env.cr.execute("SET LOCAL lock_timeout = '15s'")

    def asentar(self):
        """Baja todo a la base, con las notas de seguimiento, sin guardar todavía."""
        self.env.flush_all()
        self.env.cr.precommit.run()
        self.env.flush_all()

    def identificar(self):
        """Número de la transacción, para preguntar después si quedó guardada."""
        self.env.cr.execute("SELECT txid_current()")
        return self.env.cr.fetchone()[0]

    def guardar(self):
        self.env.cr.commit()

    def quedo_guardada(self, numero):
        """True, False, o None si la base no contesta. Pregunta por otra conexión."""
        try:
            with odoo.registry(self.env.cr.dbname)._db.cursor() as otra:
                for _intento in range(10):
                    otra.execute("SELECT txid_status(%s)", [numero])
                    estado = otra.fetchone()[0]
                    if estado != "in progress":
                        return {"committed": True, "aborted": False}.get(estado)
                    sleep(0.5)
        except psycopg2.Error:
            pass
        return None

    def conexion_perdida(self):
        return bool(self.env.cr._cnx.closed)

    def deshacer(self):
        self.env.clear()
        self._sin_conexion(self.env.cr.rollback)

    def _sin_conexion(self, accion):
        """Sin conexión no hay nada que deshacer: PostgreSQL ya lo hizo."""
        try:
            accion()
        except psycopg2.Error:
            if not self.conexion_perdida():
                raise

    def terminar(self):
        self.deshacer()


class TransaccionPrueba(Transaccion):
    """Modo prueba: escribe de verdad, acumula y al final deshace todo."""

    def empezar(self):
        super().empezar()
        self.env.cr.execute("SAVEPOINT unidad_3859")

    def guardar(self):
        self.asentar()
        self.env.cr.execute("RELEASE SAVEPOINT unidad_3859")

    def deshacer(self):
        self.env.clear()
        self.env.cr.precommit.clear()
        self._sin_conexion(lambda: self.env.cr.execute("ROLLBACK TO SAVEPOINT unidad_3859"))

    def terminar(self):
        self.env.clear()
        self._sin_conexion(self.env.cr.rollback)


def solo_lectura(env):
    """Desde acá y hasta el fin de la transacción, PostgreSQL rechaza cualquier escritura."""
    env.cr.execute("SET TRANSACTION READ ONLY")


def exigir_solo_lectura(env):
    env.cr.execute("SHOW transaction_read_only")
    if env.cr.fetchone()[0] != "on":
        raise Freno("la transacción del informe no quedó en sólo lectura")


# --- Nada hacia afuera ----------------------------------------------------------------------------

@contextmanager
def sin_red():
    """Bloquea y anota todo intento de conexión saliente de este proceso.

    PostgreSQL no se ve afectado: psycopg2 no usa los sockets de Python.
    """
    intentos = []

    def negar(_socket, destino, *args, **kwargs):
        intentos.append(f"{destino[0]}:{destino[1]}" if isinstance(destino, tuple) else str(destino))
        raise OSError("conexión saliente bloqueada por el script del 3859")

    originales = socket.socket.connect, socket.socket.connect_ex
    socket.socket.connect = socket.socket.connect_ex = negar
    try:
        yield intentos
    finally:
        socket.socket.connect, socket.socket.connect_ex = originales


def huella_configuracion(env):
    """Huella de cada tabla de configuración, para comprobar que nadie la tocó."""
    env.flush_all()
    env.cr.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename = ANY(%s)",
                   [list(TABLAS_CONFIGURACION)])
    huella = {}
    for tabla in sorted(f[0] for f in env.cr.fetchall()):
        env.cr.execute(f'SELECT count(*), md5(string_agg(md5(t::text), \'\' ORDER BY md5(t::text))) FROM "{tabla}" t')
        huella[tabla] = env.cr.fetchone()
    return huella


class Externos:
    """Cuenta lo que esta transacción agregó en las tablas que terminan en un tercero.

    Las sesiones ajenas no interfieren: la transacción ve la base como estaba al empezar.
    """

    def __init__(self, env, intentos):
        self.cr = env.cr
        self.intentos = intentos
        self.cr.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename = ANY(%s)",
                        [list(TABLAS_EXTERNAS)])
        self.tablas = sorted(f[0] for f in self.cr.fetchall())
        self.marca = {}

    def marcar(self):
        for tabla in self.tablas:
            self.cr.execute(f'SELECT coalesce(max(id), 0) FROM "{tabla}"')  # nombre de una lista fija
            self.marca[tabla] = self.cr.fetchone()[0]

    def nuevos(self):
        hallados = []
        for tabla, ultimo in self.marca.items():
            self.cr.execute(f'SELECT count(*) FROM "{tabla}" WHERE id > %s', [ultimo])
            cantidad = self.cr.fetchone()[0]
            if cantidad:
                hallados.append(f"{cantidad} en {tabla}")
        if self.intentos:
            hallados.append(f"intento de conexión a {', '.join(sorted(set(self.intentos)))}")
        return hallados


# --- Archivos -------------------------------------------------------------------------------------

def leer_sql(nombre):
    with file_open(f"pos_sale_order_sync/scripts/{nombre}") as archivo:
        return archivo.read()


def filas_sql(env, consulta, parametros=None):
    env.flush_all()
    env.cr.execute(consulta, parametros)
    return env.cr.dictfetchall()


class Csv:
    """CSV que nunca pisa uno anterior y queda en el disco en cada llamada, o frena."""

    def __init__(self, ruta, columnas):
        self.ruta = ruta
        try:
            self.archivo = open(ruta, "x", newline="", encoding="utf-8")
            self.escritor = csv.DictWriter(self.archivo, fieldnames=columnas)
            self.escritor.writeheader()
            self._bajar()
        except OSError as error:
            raise Freno(f"no se puede escribir {ruta}: {error}") from error

    def _bajar(self):
        self.archivo.flush()
        os.fsync(self.archivo.fileno())

    def fila(self, valores):
        self.filas([valores])

    def filas(self, lista):
        try:
            for valores in lista:
                self.escritor.writerow({k: "" if v is None or v is False else v for k, v in valores.items()})
            self._bajar()
        except OSError as error:
            raise Freno(f"no se puede escribir {self.ruta}: {error}") from error

    def cerrar(self):
        try:
            self.archivo.close()
        except OSError:
            pass  # lo que se pudo escribir ya está en el disco


class Registro(Csv):
    """CSV de resultado que nunca contradice a la base.

    Cada unidad se anota completa como «por guardar», se guarda, y se anota de nuevo ya confirmada.
    Si no se puede anotar, no se guarda. Si algo corta en el medio, se le pregunta a la base; si no
    contesta, queda «sin confirmar». De cada unidad vale la última anotación.
    """

    def __init__(self, ruta, columnas, tx, anticipar):
        super().__init__(ruta, columnas)
        self.tx, self.anticipar = tx, anticipar
        self.pendiente = None  # (número de transacción, filas): anotado y sin confirmar

    def guardar(self, filas):
        if not self.anticipar:
            self.tx.guardar()
            self.filas(filas)
            return
        numero = self.tx.identificar()
        self.filas([{**f, "resultado": "por guardar", "transaccion": numero} for f in filas])
        self.pendiente = numero, filas
        try:
            self.tx.guardar()
        except Exception as error:
            self.tx.deshacer()  # si no llegó a guardar, que deje de estar en curso
            if self.tx.quedo_guardada(numero) is False:
                self.pendiente = None
                raise
            raise Freno(f"la base falló al guardar: {error}") from error
        self._confirmar()

    def _confirmar(self, resultado=None, detalle=None):
        numero, filas = self.pendiente
        self.filas([{**f, "transaccion": numero, "resultado": resultado or f["resultado"],
                     "detalle": detalle or f.get("detalle")} for f in filas])
        self.pendiente = None

    def resolver(self):
        """Al terminar: qué pasó con lo que quedó anotado y sin confirmar. Devuelve su resultado."""
        if not self.pendiente:
            return None
        numero, filas = self.pendiente
        self.tx.deshacer()  # si no llegó a guardar, que deje de estar en curso
        resultado, detalle = {
            True: (filas[0]["resultado"], "la base confirma que quedó guardada"),
            False: ("deshecha", "la base confirma que no quedó"),
            None: ("sin confirmar", "la base no contesta: mirar si quedó"),
        }[self.tx.quedo_guardada(numero)]
        self._confirmar(resultado, f"se cortó al guardar; {detalle}")
        return resultado


def leer_csv(ruta, columnas):
    try:
        with open(ruta, newline="", encoding="utf-8") as archivo:
            lector = csv.DictReader(archivo)
            faltan = set(columnas) - set(lector.fieldnames or [])
            if faltan:
                raise Freno(f"a {ruta} le faltan columnas: {', '.join(sorted(faltan))}")
            return list(lector)
    except (OSError, UnicodeDecodeError, csv.Error) as error:
        raise Freno(f"no se puede leer {ruta}: {error}") from error


def sello(modo):
    """Parte del nombre de los CSV: fecha y hora de Uruguay, con milésimas, y modo."""
    return f"{datetime.now(ZONA):%Y%m%d_%H%M%S_%f}"[:-3] + f"_{modo}"


def carpeta_de_salida(texto):
    if not os.path.isabs(texto) or not os.path.isdir(texto):
        raise Freno(f"SALIDA tiene que ser una carpeta que exista, con la ruta completa: «{texto}»")
    if not os.access(texto, os.W_OK | os.X_OK):
        raise Freno(f"no hay permiso para escribir en {texto}")
    return texto


def ejecutar(principal, env):
    """Entrada desde ``odoo-bin shell``: un freno termina con código 2 y sin traza."""
    try:
        principal(env)
        return
    except Freno as freno:
        motivo = str(freno)
    except KeyboardInterrupt:
        motivo = "interrumpida desde el teclado"
    except (psycopg2.OperationalError, psycopg2.InterfaceError) as error:
        motivo = f"falló la conexión con la base: {str(error).strip()}"
    try:
        env.cr.rollback()
    except psycopg2.Error:
        pass
    print(f"FRENO: {motivo}", flush=True)
    raise SystemExit(2)
