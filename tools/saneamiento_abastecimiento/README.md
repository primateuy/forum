# Saneamiento del abastecimiento — Fase 0

Scripts de corrección de datos de la **Fase 0** de
`Claude outputs/spec-abastecimiento/SPEC-Abastecimiento-FORUM.md`.
Los controles (0.6 a 0.9) son código y viven en los módulos; acá está sólo lo que es
**arreglo de datos**.

Todos corren en **modo librería** contra una base local, dentro de **una sola transacción**,
y **por defecto no guardan nada**: hay que pasar `--aplicar`. Sin esa opción imprimen el
informe completo y hacen `ROLLBACK`.

```bash
cd forum/tools/saneamiento_abastecimiento
python3 sanear_cantidades_pdv.py  --db o17_forum --config ../../../forum.conf
python3 sanear_cantidades_pdv.py  --db o17_forum --config ../../../forum.conf --aplicar
```

| script | punto | qué hace | escribe |
|---|---|---|---|
| `sanear_cantidades_pdv.py` | 0.1 y 0.2 | corrige las líneas de PDV con un código de barras en la celda de cantidad, el movimiento de stock ya validado y, con eso, los quants; recalcula las reglas de esos productos. Con `--solo-recalculo` hace únicamente lo último | sí |
| `sanear_rutas_sucursal.py` | 0.3 | agrega al producto la ruta de la sucursal de cada regla que no tiene ninguna | sí |
| `listar_pendientes_forum.py` | 0.4 y 0.5 | exporta las variantes sin cluster y las reglas con múltiplo 0 | **no**, sólo CSV |
| `asignar_grupos_reposicion.py` | 0.9 | reparte «Reposición — sucursal» y «Reposición — central» | sí |

## Antes de correr nada

El módulo tiene que estar en **17.0.2.9.0** en esa base:

```bash
python3 _shared/community/odoo-bin -c forum.conf -d o17_forum \
        -u forum_reorder_origin --stop-after-init
```

Sin eso faltan los grupos de 0.9 y el override de la demanda de 0.8.

## Qué se corrió en Forum el 14/12/2026

```bash
python3 sanear_cantidades_pdv.py --db o17_forum --config ../../../forum.conf \
        --umbral 10000 --solo-recalculo --aplicar
python3 sanear_rutas_sucursal.py     --db o17_forum --config ../../../forum.conf --aplicar
python3 asignar_grupos_reposicion.py --db o17_forum --config ../../../forum.conf --aplicar
python3 listar_pendientes_forum.py   --db o17_forum --config ../../../forum.conf \
        --salida "../../../Claude outputs/spec-abastecimiento"
```

Dos cosas de esa corrida que no son obvias:

**El umbral es 10.000, no el 1.000.000 de la spec.** Con 1.000.000 quedan afuera cuatro
líneas de bolsas a precio 0 —636.531, 576.505, 486.501 y 13.685— que son el mismo código de
barras escaneado a medias, y el criterio «0 líneas por encima del tope» no cierra. Entre
10.000 y 1.000.000 no hay ninguna venta legítima: la más alta de toda la base es una «Seña
de producto» de 4.000. Con 10.000 entran 29 líneas y ninguna venta real.

**Se corrió con `--solo-recalculo`: el stock NO se tocó.** Decisión de Diego. Recalcular
alcanza para la reposición —las 21 reglas por encima del tope quedan en 1.200 o menos, la
base en 0 reglas sobre un millón— y no genera una sola capa de valoración. Corregir el stock
sí: publicaría 4 asientos por 36.992.462,64. Queda pendiente para que lo decida Forum; el
mismo script lo hace sin esa opción.

## Lo que estos scripts NO tocan

- **Facturas y CFE.** Las 29 órdenes rotas están facturadas. Como el precio unitario es 0,
  el importe no cambia y lo único mal es la cantidad impresa. Corregir un CFE emitido es
  otra decisión, y es de Forum.
- **Asientos de valoración de inventario.** Dos de las capas tienen costo distinto de cero y
  dejaron asientos publicados por ~37 millones. El script los lista; revertirlos es un
  asiento contable.
- **Los quants que quedan negativos después de la corrección.** Ése es el negativo real de
  la sucursal, anterior al código de barras. El ajuste físico lo decide Forum (está fuera
  del alcance de la Fase 0, punto 3.4 de la spec).
- **El cluster de los productos que no lo tienen.** Lo asigna Forum sobre el CSV de 0.4.

## Dos cosas que conviene tener presentes

**Escribir una plantilla dispara las automatizaciones de rutas.** Hay 6 `base.automation`
sobre `product.template` con disparo `on_create_or_write` y sin campos disparadores, una por
cluster, y cada una agrega **las 40 rutas de sucursal** (operación `add`: nunca quitan). O
sea que `sanear_rutas_sucursal.py`, que escribe `route_ids`, deja a las plantillas **con
cluster** con las 40 rutas, no sólo con la de la regla. Es lo mismo que haría el proceso de
cluster la próxima vez que alguien guardara el producto. El informe lo mide aparte.

**La ruta de AVENTURA ya estaba en las automatizaciones** (ruta 323, en las 6). Las 25.631
reglas sin ruta no son una automatización incompleta: son 831 plantillas que nadie volvió a
guardar desde que esa ruta se agregó.

## Idempotencia

Los cuatro se pueden correr dos veces. El de rutas no encuentra reglas sin ruta en la
segunda corrida; el de grupos usa `(4, id)`, que no duplica; el de cantidades, si corrigió,
no vuelve a encontrar líneas por encima del umbral.

Ojo con una asimetría: corrido con `--solo-recalculo`, el de cantidades **sigue encontrando
las 29 líneas** cada vez que se lo corre, porque no las corrigió. Eso es correcto —el
informe es el recordatorio de lo que quedó pendiente— pero significa que su salida no sirve
para saber si ya se corrió.
