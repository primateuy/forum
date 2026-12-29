"""Defensas comunes de los scripts del ticket 3859.

Los scripts se corren con ``odoo-bin shell``. Acá está lo que no depende de qué se corrige: lectura
de opciones, modos, horario, candado, fechas de bloqueo, archivos CSV y control de que no salga nada
hacia afuera.
"""
import csv
import hashlib
import io
import json
import os
import re
import socket
from collections import Counter
from contextlib import contextmanager, suppress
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
ESPERA_BLOQUEO = "2s"  # cuánto se espera una fila o un número que tiene otra sesión
REINTENTOS = (1, 2, 4)  # segundos entre un intento y el siguiente
CHOQUES = ("40001", "40P01", "55P03")  # actualización simultánea, bloqueo cruzado y espera agotada
# Con qué termina el proceso: 0 = todo hecho, 1 = error no previsto.
CODIGO_FRENO, CODIGO_INCOMPLETA, CODIGO_VENDIENDO = 2, 3, 4
SIN_HACER = ("salteada", "deshecha", "error", "sin confirmar", "no alcanzada", "no se toca")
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


class Vendiendo(Freno):
    """La tienda está vendiendo: pasar a la próxima y volver después."""


class Ocupada(Exception):
    """Otra sesión tenía tomado el diario o el stock en todos los intentos."""

    DETALLE = "otra sesión tenía tomado el diario o el stock"


def es_choque(error):
    """¿Falló porque otra sesión tenía tomada una fila o un número? Mira también la causa."""
    while error:
        if isinstance(error, psycopg2.Error) and error.pgcode in CHOQUES:
            return True
        error = error.__cause__ or error.__context__
    return False


class Reintentos:
    """Repite lo que choca con otra sesión, soltando todo entre un intento y el siguiente."""

    def __init__(self, tx, horario):
        self.tx, self.horario, self.cantidad = tx, horario, 0

    def hacer(self, accion):
        for espera in (*REINTENTOS, None):
            try:
                return accion()
            except Exception as error:
                if not es_choque(error) or self.tx.conexion_perdida():
                    raise
                self.tx.deshacer()
                if espera is None or not self.horario.abierto():
                    raise Ocupada(Ocupada.DETALLE) from error
                self.cantidad += 1
                sleep(espera)
        return None


class Sobrante:
    """Lo que quedó sin hacer, con cuántos y por qué, para decirlo en pantalla."""

    def __init__(self):
        self.motivos = Counter()

    def anotar(self, resultado, detalle, cantidad=1):
        if resultado in SIN_HACER:
            self.motivos[resultado, detalle or ""] += cantidad

    def imprimir(self):
        if not self.motivos:
            return
        print(f"== ATENCIÓN: {sum(self.motivos.values())} quedaron sin hacer")
        for (resultado, detalle), cantidad in self.motivos.most_common(20):
            print(f"   {cantidad} {resultado}: {detalle[:200]}")
        if len(self.motivos) > 20:
            print("   … y más motivos en el CSV")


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
    # Con un margen fijo, en una tienda chica entraría cualquier conteo.
    margen = min(margen, esperadas // 10)
    if abs(encontradas - esperadas) > margen:
        raise Freno(f"{nombre}: hay {encontradas} y se esperaban {esperadas}, con margen {margen} (hasta el 10 %)")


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
        # Corta a propósito: mientras se espera algo de otra sesión, se retiene lo ya tomado.
        self.env.cr.execute(f"SET LOCAL lock_timeout = '{ESPERA_BLOQUEO}'")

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
        """True, False, o None si la base no contesta o ya no lo recuerda. Pregunta por otra conexión."""
        try:
            with odoo.registry(self.env.cr.dbname)._db.cursor() as otra:
                for _intento in range(10):
                    otra.execute("SELECT txid_status(%s)", [numero], log_exceptions=False)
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
        self.env.cr.precommit.clear()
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
    """Modo prueba: cada unidad escribe de verdad y se deshace enseguida.

    No acumula: con todo en una sola transacción, cualquier otro asiento del mismo diario y mes, de
    cualquier tienda, esperaba el número hasta el final de la prueba.
    """

    def guardar(self):
        self.asentar()
        self.deshacer()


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


def cambios_en_transaccion(env, tablas):
    """{tabla: (filas agregadas, cambiadas, borradas)} por esta transacción.

    Lo lleva PostgreSQL en memoria: no recorre nada, y sirve mientras se tiene el diario tomado.
    """
    env.flush_all()
    env.cr.execute("""
        SELECT tablename, pg_stat_get_xact_tuples_inserted(oid), pg_stat_get_xact_tuples_updated(oid),
               pg_stat_get_xact_tuples_deleted(oid)
        FROM (SELECT tablename, format('%%I.%%I', schemaname, tablename)::regclass::oid AS oid
              FROM pg_tables WHERE schemaname = 'public' AND tablename = ANY(%s)) t""", [list(tablas)])
    return {fila[0]: fila[1:] for fila in env.cr.fetchall()}


class Configuracion:
    """Comprueba que la transacción no cambió ninguna tabla de configuración.

    La huella completa se toma antes de escribir. Después sólo se vuelve a mirar la tabla que tuvo
    escrituras, que normalmente no es ninguna.
    """

    def __init__(self, env):
        self.env = env
        self.huella = huella_configuracion(env)
        self.escrituras = cambios_en_transaccion(env, TABLAS_CONFIGURACION)

    def cambiadas(self):
        ahora = cambios_en_transaccion(self.env, TABLAS_CONFIGURACION)
        tocadas = [t for t, n in ahora.items() if n != self.escrituras.get(t)]
        despues = huella_configuracion(self.env, tocadas) if tocadas else {}
        return sorted(t for t, h in despues.items() if h != self.huella.get(t))


def huella_configuracion(env, tablas=TABLAS_CONFIGURACION):
    """Huella de cada tabla de configuración, para comprobar que nadie la tocó."""
    env.flush_all()
    env.cr.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename = ANY(%s)",
                   [list(tablas)])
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


HUELLA = "huella"  # última columna de los CSV


# --- Archivos -------------------------------------------------------------------------------------

def leer_sql(nombre):
    with file_open(f"pos_sale_order_sync/scripts/{nombre}") as archivo:
        return archivo.read()


def filas_sql(env, consulta, parametros=None):
    env.flush_all()
    env.cr.execute(consulta, parametros)
    return env.cr.dictfetchall()


class Csv:
    """CSV al que sólo se le agrega. Cada bloque entra entero o no entra, y queda en el disco.

    La última columna encadena cada fila con la anterior: al leerlo se nota si falta, sobra o cambió
    alguna. Nunca pisa un archivo anterior.
    """

    def __init__(self, ruta, columnas):
        self.ruta, self.columnas = ruta, list(columnas)
        self.huella, self.largo = "", 0
        try:
            self.descriptor = os.open(ruta, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o644)
        except OSError as error:
            raise Freno(f"no se puede escribir {ruta}: {error}") from error
        self._bloque([[*self.columnas, HUELLA]], "")

    @staticmethod
    def encadenar(huella, valores):
        return hashlib.sha256((huella + json.dumps(valores, ensure_ascii=False)).encode()).hexdigest()[:16]

    def fila(self, valores):
        self.filas([valores])

    def filas(self, lista):
        huella, bloque = self.huella, []
        for valores in lista:
            sobran = set(valores) - set(self.columnas)
            if sobran:
                raise ValueError(f"columnas que no van en {self.ruta}: {sorted(sobran)}")
            fila = ["" if valores.get(c) is None or valores.get(c) is False else str(valores[c]) for c in self.columnas]
            huella = self.encadenar(huella, fila)
            bloque.append([*fila, huella])
        if bloque:
            self._bloque(bloque, huella)

    def _bloque(self, bloque, huella):
        memoria = io.StringIO()
        csv.writer(memoria).writerows(bloque)
        datos = memoria.getvalue().encode("utf-8")
        try:
            pendiente = datos
            while pendiente:
                pendiente = pendiente[self._escribir(pendiente):]
            os.fsync(self.descriptor)
        except BaseException as error:
            with suppress(OSError):
                os.ftruncate(self.descriptor, self.largo)  # sin medias filas
            if isinstance(error, OSError):
                raise Freno(f"no se puede escribir {self.ruta}: {error}") from error
            raise
        self.huella, self.largo = huella, self.largo + len(datos)

    def _escribir(self, datos):
        return os.write(self.descriptor, datos)

    def cerrar(self):
        with suppress(OSError):  # lo que se pudo escribir ya está en el disco
            os.close(self.descriptor)


class Registro(Csv):
    """CSV de resultado que nunca contradice a la base.

    Cada unidad se anota completa como «por guardar», se guarda, y se anota de nuevo ya confirmada.
    Si no se puede anotar, no se guarda. Si algo corta en el medio, se le pregunta a la base; si no
    contesta, queda «sin confirmar». De cada unidad vale la última anotación.
    """

    def __init__(self, ruta, columnas, clave, tx, anticipar):
        super().__init__(ruta, columnas)
        self.clave, self.tx, self.anticipar = clave, tx, anticipar
        self.pendiente = None  # (número de transacción, filas): anotado y sin confirmar
        self.resueltas = {}  # {id: último resultado anotado} de lo que pasó por una transacción

    def guardar(self, filas):
        if not self.anticipar:
            self.tx.guardar()
            self.filas(filas)
            self.resueltas.update({f[self.clave]: f["resultado"] for f in filas})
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
        # En este orden: si algo corta acá, o sigue pendiente o ya figura como resuelta.
        self.resueltas.update({f[self.clave]: resultado or f["resultado"] for f in filas})
        self.pendiente = None

    def resolver(self):
        """Al terminar: qué pasó con lo que quedó anotado y sin confirmar."""
        if not self.pendiente:
            return
        numero, filas = self.pendiente
        self.tx.deshacer()  # si no llegó a guardar, que deje de estar en curso
        resultado, detalle = {
            True: (filas[0]["resultado"], "la base confirma que quedó guardada"),
            False: ("deshecha", "la base confirma que no quedó"),
            None: ("sin confirmar", "la base no contesta: mirar si quedó"),
        }[self.tx.quedo_guardada(numero)]
        self._confirmar(resultado, f"se cortó al guardar; {detalle}")


def leer_csv(ruta, columnas):
    """Las filas, después de comprobar que nadie las cambió.

    Sólo perdona la última si quedó a medio escribir, que es lo que deja un proceso muerto de golpe:
    esa se descarta y vale la anterior. Cualquier otra fila que no cierre frena.
    """
    try:
        with open(ruta, newline="", encoding="utf-8", errors="replace") as archivo:
            texto = archivo.read()
        filas = list(csv.reader(io.StringIO(texto, newline="")))
    except (OSError, csv.Error) as error:
        raise Freno(f"no se puede leer {ruta}: {error}") from error
    if not filas or filas[0] != [*columnas, HUELLA]:
        raise Freno(f"{ruta} no es un CSV de esta versión del script: no tiene sus columnas")
    entero = texto.endswith("\r\n")
    huella, buenas = "", []
    for numero, fila in enumerate(filas[1:], 2):
        huella = Csv.encadenar(huella, fila[:-1])
        if len(fila) != len(columnas) + 1 or fila[-1] != huella:
            if numero == len(filas) and not entero:
                print(f"   La última fila de {ruta} quedó a medio escribir: se descarta y se mira la base.")
                break
            raise Freno(f"{ruta} fue cambiado: no cierra la fila {numero}")
        buenas.append(dict(zip(columnas, fila)))
    return buenas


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
    """Entrada desde ``odoo-bin shell``: termina sin traza y con un código que dice cómo salió."""
    codigo = CODIGO_FRENO
    try:
        cuenta = principal(env)
        if any(cuenta.get(resultado) for resultado in SIN_HACER):
            print(f"== Termina con código {CODIGO_INCOMPLETA}: quedó algo sin hacer.", flush=True)
            raise SystemExit(CODIGO_INCOMPLETA)
        return
    except Freno as freno:
        motivo = str(freno)
        codigo = CODIGO_VENDIENDO if isinstance(freno, Vendiendo) else CODIGO_FRENO
    except KeyboardInterrupt:
        motivo = "interrumpida desde el teclado"
    except (psycopg2.OperationalError, psycopg2.InterfaceError) as error:
        motivo = f"falló la conexión con la base: {str(error).strip()}"
    try:
        env.cr.rollback()
    except psycopg2.Error:
        pass
    print(f"FRENO: {motivo}", flush=True)
    raise SystemExit(codigo)
