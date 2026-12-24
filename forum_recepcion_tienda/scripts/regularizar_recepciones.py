"""Regularización de recepciones en tiendas (ticket 3874), una tienda por vez.

Usa la misma lógica que la tarea nocturna (`_forum_autoconfirmar_recepciones`): confirma las
recepciones en Listo con 10 días o más desde el envío del depósito, y escribe un CSV con lo que
hizo en cada una. Se corre con odoo-bin shell, con el servicio andando y fuera de horario:

    echo "PARAMS = {'almacen': 'CANELONES', 'salida': '/tmp/rec_CANELONES.csv'}; \
          exec(open('<ruta>/regularizar_recepciones.py').read())" \
      | venv/bin/python src/odoo-bin shell -c odoo.conf --no-http --max-cron-threads=0 --log-level=warn

PARAMS:
    almacen   nombre del almacén, exacto o como empieza, sin distinguir mayúsculas. Obligatorio.
    salida    ruta del CSV. Obligatorio.
    limite    como máximo esa cantidad de recepciones. Opcional.
    segundos  corta al pasar ese tiempo. Opcional.
    dias      plazo desde el envío; por defecto el parámetro del sistema (10).
    simular   True: hace todo y al final deshace (rollback). Para medir sin cambiar nada.
"""
import csv
import time

PARAMS = globals().get('PARAMS', {})
if not PARAMS.get('almacen') or not PARAMS.get('salida'):
    raise SystemExit("Faltan PARAMS['almacen'] y PARAMS['salida'].")

# Primero el nombre exacto: «CENTRO» también es el comienzo de «CENTRO LOGISTICO».
almacenes = env['stock.warehouse'].search([('name', '=ilike', PARAMS['almacen'])])
if not almacenes:
    almacenes = env['stock.warehouse'].search([('name', '=ilike', PARAMS['almacen'] + '%')])
if len(almacenes) != 1:
    raise SystemExit(f"«{PARAMS['almacen']}» coincide con {len(almacenes)} almacenes: {almacenes.mapped('name')}")

simular = bool(PARAMS.get('simular'))
Picking = env['stock.picking'].sudo()
columnas = ['recepcion', 'almacen', 'envio', 'estado', 'recibidas', 'canceladas', 'pendientes',
            'pendiente_en', 'segundos', 'error']
inicio = time.monotonic()
with open(PARAMS['salida'], 'w', newline='') as archivo:
    escritor = csv.DictWriter(archivo, fieldnames=columnas, extrasaction='ignore')
    escritor.writeheader()

    def anotar(resultado):
        escritor.writerow({**resultado, 'envio': resultado.get('envio') or ''})
        archivo.flush()

    pendientes = len(Picking._forum_recepciones_vencidas(dias=PARAMS.get('dias'), almacen_ids=almacenes.ids))
    print(f'{almacenes.name}: {pendientes} recepciones vencidas{" (SIMULACIÓN)" if simular else ""}', flush=True)
    estado, resultados = Picking._forum_autoconfirmar_recepciones(
        almacen_ids=almacenes.ids, limite=PARAMS.get('limite'), segundos=PARAMS.get('segundos'),
        dias=PARAMS.get('dias'), confirmar=not simular, al_terminar_cada=anotar)

if simular:
    env.cr.rollback()
else:
    env.cr.commit()

por_estado = {}
for r in resultados:
    por_estado[r['estado']] = por_estado.get(r['estado'], 0) + 1
print(f'{almacenes.name}: {estado}, {len(resultados)} revisadas {por_estado}, '
      f'{sum(r["recibidas"] for r in resultados):.0f} u. recibidas, '
      f'{sum(r["canceladas"] for r in resultados):.0f} canceladas, '
      f'{sum(r["pendientes"] for r in resultados):.0f} pendientes, '
      f'{time.monotonic() - inicio:.0f} s{" (deshecho)" if simular else ""}', flush=True)
