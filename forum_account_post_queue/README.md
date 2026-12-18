# FORUM - Cola de registro de facturas

## El problema

Seleccionar muchas facturas en la lista y usar **Acciones → Registrar asientos**
termina en `RecursionError`. Es un bug del core de Odoo 17: el campo
`discount_allocation_dirty` no está almacenado y su `compute` dispara una
escritura que vuelve a leerlo, así que la recursión crece con la cantidad de
líneas de la tanda y se pasa del límite de Python.

Medido en la base de FORUM, con facturas en el tope de 199 líneas del punto de
emisión:

| Facturas en la tanda | Apuntes | Resultado |
|---|---|---|
| 1 | 203 | registra |
| 2 | 405 | registra |
| 3 | 608 | `RecursionError` |

Y aun sin el error, registrar 119 facturas tarda unas dos horas: ~66 segundos
por factura. No es algo que se pueda esperar con el navegador abierto.

### El bug no es del posteo, es de cualquier escritura

Lo que recursiona es `_sync_dynamic_lines`, que corre en **cada `write` sobre una
factura en borrador** para reconstruir sus líneas de impuestos, descuentos y
plazos de pago. Registrar en lote es solo una de las formas de dispararlo:
marcar un campo propio en 119 borradores con un único `write` rompe igual.

Por eso todos los campos de la cola se escriben con `_forum_write_cola()`, que
pasa `skip_invoice_sync=True` — la misma llave que usa el core en
`_sync_dynamic_lines`. Los campos de la cola no participan de ninguna línea
dinámica, así que saltear el recálculo es exacto, no un atajo.

## Qué hace este módulo

No registra en el momento: deja las facturas **en cola** y un cron las va
registrando **de a una**, commiteando cada una.

1. El usuario selecciona las facturas y usa **Registrar asientos**, como siempre.
2. En vez del error aparece un aviso: *"N facturas quedaron en cola"*.
3. Las facturas quedan en borrador marcadas **En cola**.
4. El cron registra una, commitea, y recién ahí decide si le da el tiempo para
   la siguiente. Lo que salió, salió.
5. Si una factura falla, queda marcada **Error al registrar** con el motivo en
   el chatter, y la cola sigue con las demás.

**Confirmar una factura sola desde su formulario no cambia en nada** y la saca
de la cola automáticamente. Quien necesita ver una registrarse en el momento,
entra y la confirma.

## El presupuesto de tiempo

Un comprobante no termina cuando se postea: la emisión del CFE se dispara en el
**postcommit** de ese mismo commit (ver `_uy_programar_emision_cfe` en
`l10n_uy_einvoice_base`), y en una factura de franquicia de casi 200 líneas eso
tarda 3 a 4 minutos. Ese tiempo es tiempo del cron.

El servidor le pone a la pasada de crons un límite de tiempo real
(`limit_time_real_cron`, o `limit_time_real`; en producción, 10 minutos) y
cuando se cumple **mata el proceso**: no hay excepción que atrapar ni rollback
de lo ya commiteado. El 15-12-2026 eso dejó 4 facturas registradas con el CFE a
medio armar y con su número provisorio `CFE-PROV/…`: entraban dos completas por
vuelta y la tercera se cortaba siempre en el mismo punto.

Lo que hace el módulo con eso:

- **Una factura por commit.** Es la unidad más chica que puede quedar a medias,
  y la única que entra con holgura en la ventana del servidor.
- **Decide antes de arrancar, no después.** Si lo transcurrido más lo que se
  estima que cuesta la siguiente se pasa del presupuesto, corta la corrida y
  auto-dispara el cron, que vuelve a arrancar en segundos (por el
  `NOTIFY cron_trigger`, no espera los 10 minutos del intervalo).
- **El presupuesto es el 70 % del límite del servidor.** El resto es margen: el
  reloj no es solo nuestro, corre para todos los crons de la pasada.
- **El estimado lo mide la propia corrida.** Se guarda lo peor que tardó, por
  separado para las que emiten CFE y para las que no, porque entre unas y otras
  hay dos órdenes de magnitud. Mientras no haya medición propia valen los
  parámetros. Con 300 s de estimado y 420 s de presupuesto, una factura con CFE
  por corrida; 400 facturas de proveedor sin CFE pasan todas juntas, porque la
  primera mide un segundo.
- **La primera siempre corre**, entre o no entre en el presupuesto. Si no, una
  cola cuyo comprobante más caro no entre nunca no avanzaría jamás.

### Lo que el presupuesto no puede evitar

Si el servidor corta igual mientras corre el postcommit, el comprobante queda
registrado con el CFE sin emitir y ya fuera de la cola. Para que eso no sea
invisible, el cron marca en cada vuelta los comprobantes que **registró la cola**
en los últimos días y quedaron con el CFE pendiente: quedan con una nota en el
chatter y aparecen en el filtro **Registradas por la cola con CFE pendiente** de
la lista de facturas.

**El módulo no reemite nada.** Emitir es irreversible y el reintento automático
ya existe en la localización: el cron *Emitir CFE pendientes (reintento)* de
`l10n_uy_einvoice_base`, que viene apagado a propósito y se prende a mano desde
Ajustes técnicos → Acciones planificadas.

## Parámetros

| Clave (`ir.config_parameter`) | Default | Qué controla |
|---|---|---|
| `forum.post_queue_min_moves` | 2 | A partir de cuántas facturas seleccionadas se encola. Con 2, seleccionar una sola sigue registrando al instante. |
| `forum.post_queue_max_seconds_per_run` | 0 | Segundos por corrida del cron. En 0 se calcula solo: 70 % del límite del servidor, o 420 s si no tiene límite. |
| `forum.post_queue_secs_per_move_cfe` | 300 | Cuánto se supone que cuesta un comprobante que emite CFE, hasta que la corrida mida uno de verdad. |
| `forum.post_queue_secs_per_move` | 30 | Lo mismo para los que no emiten CFE. |
| `forum.post_queue_cfe_check_days` | 7 | Días hacia atrás del barrido de CFE pendientes. |

Desde la 17.0.1.1.0 ya no se usan `forum.post_queue_max_lines` ni
`forum.post_queue_max_lines_per_run`: el reparto por líneas se fue cuando la
tanda pasó a ser una sola factura. Las dos claves quedan en la base (son
`noupdate`), no las lee nadie y se pueden borrar a mano.

## Decisiones de diseño

**No se toca `_post` del core.** El módulo no cambia cómo se registra una
factura, solo *cuándo*. Registrar de a una se comporta exactamente igual que sin
el módulo instalado.

**Se commitea cada factura.** Es lo que permite que una que falle no voltee las
que ya se registraron. También es lo que hace que corra el hook de postcommit
que emite el CFE: sin commit, el CFE no se emitiría nunca.

**El orden es por fecha.** La numeración y la secuencia de CFE se asignan al
registrar, así que registrar desordenado dejaría los números desordenados
respecto de las fechas.

**Cada factura se registra con la compañía y el usuario que la encolaron**, no
como superusuario, para que las reglas de acceso y el chatter queden igual que
si lo hubiera hecho la persona a mano.

**Las facturas de fecha futura salen de la cola.** Sin forzar, Odoo no las
registra: las deja con `auto_post` para que las tome el cron del core el día que
corresponde. Si las dejáramos marcadas, esta cola las volvería a tomar cada 10
minutos para siempre.

**La localización no está en `depends`.** Saber si un comprobante emite CFE y si
le quedó pendiente se resuelve en runtime (`_uy_debe_emitir_cfe`,
`uy_cfe_pendiente`): sin `l10n_uy_einvoice_base` instalado el módulo funciona
igual, sin esa parte.

## Alcance

Cubre la acción **Registrar asientos** de la lista de facturas, que es la única
vía de registro masivo de Odoo 17 (la lista no tiene botón propio; el formulario
registra de a una).

Otros flujos que registran en lote desde código — por ejemplo confirmar muchos
pedidos y facturarlos de una — siguen como están y podrían chocar con el mismo
bug del core. Se pueden enganchar a esta misma cola si hace falta.

## Lo que queda afuera a propósito

El asistente de `pos_sale_order_sync_autoinvoice` genera las facturas en
borrador y no las registra, y **no se le va a agregar** un check que las encole
en el mismo paso: se ofreció el 18-11-2026 y se descartó en firme. El paso de
seleccionarlas en la lista y pedir *Registrar asientos* es deliberado — es donde
el usuario decide qué se publica.

Por qué armar el CFE de una factura de 200 líneas tarda 3 a 4 minutos es un tema
aparte, sin analizar. Mientras tanto el presupuesto se ajusta solo a lo que
tarde.
