-- 3859: cuántos asientos corridos hay por tienda y corrida. Sólo lectura.
-- De acá salen los conteos esperados de corregir_fecha_asientos.py. Mismo criterio que
-- asientos_corridos.sql: si se cambia uno, cambiar el otro (hay un test que los compara).
WITH ventas AS (
  SELECT so.id, so.date_order, so.date_order::date AS dia_utc,
         timezone('America/Montevideo', timezone('UTC', so.date_order))::date AS dia_uy
  FROM sale_order so
  WHERE so.date_order::time < '03:00:00'
    AND so.id IN (SELECT po.sale_order_id FROM pos_order po WHERE po.sale_order_id IS NOT NULL)
), corridos AS (
  SELECT DISTINCT am.id, am.amount_total, am.date AS fecha_actual, v.dia_uy AS fecha_correcta, w.id AS tienda_id,
         w.name AS tienda, timezone('America/Montevideo', timezone('UTC', sp.date_done))::date = am.date AS posible_manual
  FROM ventas v
  JOIN stock_picking sp ON sp.sale_id = v.id AND sp.state = 'done' AND sp.date_done > v.date_order + interval '10 minutes'
  JOIN stock_picking_type pt ON pt.id = sp.picking_type_id AND pt.code = 'outgoing'
  JOIN stock_warehouse w ON w.id = pt.warehouse_id
  JOIN stock_move sm ON sm.picking_id = sp.id
  JOIN stock_valuation_layer svl ON svl.stock_move_id = sm.id AND svl.stock_valuation_layer_id IS NULL
  JOIN account_move am ON am.id = svl.account_move_id AND am.date = v.dia_utc AND am.state = 'posted'
  WHERE v.dia_utc <> v.dia_uy
)
SELECT c.tienda, c.tienda_id,
       CASE
         WHEN date_trunc('month', c.fecha_actual) = date_trunc('month', c.fecha_correcta) THEN 'dia'
         WHEN date_trunc('year', c.fecha_actual) = date_trunc('year', c.fecha_correcta) THEN 'mes'
         ELSE 'anio'
       END AS corrida,
       count(*) AS asientos,
       count(*) FILTER (WHERE EXISTS (SELECT 1 FROM account_move_line l
                                      WHERE l.move_id = c.id AND l.matching_number IS NOT NULL)) AS conciliados,
       count(*) FILTER (WHERE c.posible_manual) AS posible_manual,
       sum(c.amount_total) AS importe
FROM corridos c
GROUP BY 1, 2, 3
ORDER BY 1, 3
