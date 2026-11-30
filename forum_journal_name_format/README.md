# FORUM - Formato obligatorio del numero de asiento

## El problema

En Odoo 17 los asientos contables **no usan `ir.sequence`**. El numero sale del
`sequence.mixin` (`account/models/sequence_mixin.py`), que lo deduce del **ultimo
asiento del mismo diario**:

> changing the prefix might not be convenient during a period, and would only work
> when the numbering makes a new start
> — docstring de `_get_last_sequence`

Consecuencia: si alguien crea un asiento manual y escribe cualquier cosa en el
campo *Numero*, todos los asientos que se creen despues en ese diario heredan ese
texto como numeracion.

En el diario de Punto de Venta de FORUM (`POSS`, id 16) eso paso **10 veces**
entre el 13/10 y el 13/11 de 2026. Los cierres de sesion quedaron numerados:

| Prefijo heredado | Asientos |
|---|---|
| `POSS/2026/10/` | 13.591 |
| `B-3719922-214765780014 (B …` | 15.221 |
| `A<numero>` | 7.943 |
| `AJUSTE POR REDONDEO` | 4.414 |

Y no se arregla solo al cambiar de mes ni de año: `AJUSTE POR REDONDEO` no tiene
año ni mes, asi que `_deduce_sequence_number_reset` lo clasifica como reinicio
`'never'` y la ventana de busqueda queda sin limite de fecha.

## Que hace este modulo

Agrega al diario tres campos (Configuracion avanzada > Formato del numero de asiento):

| Campo | Para que |
|---|---|
| `forum_move_name_regex` | Expresion regular que debe cumplir el numero. Vacio = no valida nada |
| `forum_move_name_date_from` | Solo valida asientos con fecha >= a esta. Deja la historia sucia intacta |
| `forum_move_name_example` | Ejemplo que se muestra en el mensaje de error. Opcional |

Y un `@api.constrains` en `account.move` que rechaza los numeros fuera de formato,
**tambien en borrador**: el dominio que usa Odoo para deducir el proximo numero
(`_get_last_sequence_domain`) filtra por `name != '/'` pero no por estado, asi que
un asiento en borrador con el numero tipeado ya secuestra la numeracion.

## Por que no `sequence_override_regex`

El core trae `account.journal.sequence_override_regex`, que parece hacer lo mismo.
Probado sobre el diario 16 el 27/11/2026: bloquea **todo**, incluidos los cierres
legitimos, con `'NoneType' object has no attribute 'start'`, porque los 41.179
nombres viejos no matchean el regex y `_compute_split_sequence` revienta. Es
inaplicable sobre un diario con historia.

Este modulo valida aparte, ignorando `/` y lo anterior a la fecha de corte.

## Como se usa

1. **Ordenar el diario primero.** Elegir la fecha de corte (ej. 01/12/2026) y
   renombrar a mano el primer asiento del diario con esa fecha al formato bueno
   (`POSS/2026/12/00001`). Si ya esta posteado, Odoo abre el wizard de
   resecuenciacion. A partir de ahi Odoo sigue solo: `00002`, `00003`, y reinicia
   `POSS/2027/01/00001`.
2. **Configurar el diario**: regex `^POSS/\d{4}/\d{2}/\d{5}$`, fecha desde
   `01/12/2026`, ejemplo `POSS/2026/12/00001`.
3. Al guardar, si quedan asientos en infraccion desde esa fecha, el modulo avisa
   (sin bloquear) cual es el mas reciente.

El orden importa: si se configura el formato **antes** de renombrar el primer
asiento del periodo, el proximo cierre va a intentar heredar el numero viejo y la
validacion lo va a rechazar.

## Lo que este modulo NO hace

- No cambia la numeracion: el numero lo sigue asignando el `sequence.mixin`.
- No arregla los asientos historicos.
- No impide crear asientos manuales en el diario, solo numerarlos mal.
