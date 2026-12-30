"""Un pago cargado a mano no se confirma sin proveedor o cliente.

Lo que más importa no es el freno sino lo que NO tiene que frenar: el cierre de
caja crea pagos sin contacto a propósito, y si el control los tomara, una tienda no
podría cerrar. Por eso esos casos abren la caja, venden y cierran de verdad, con el
usuario de una cajera, en vez de crear el pago a mano.
"""

from datetime import timedelta
from unittest.mock import patch

from odoo import Command, fields
from odoo.exceptions import AccessError, UserError
from odoo.tests import TransactionCase, new_test_user, tagged

INTERRUPTOR = "forum_allow_payment_without_partner"


@tagged("post_install", "-at_install")
class TestPagoSinContacto(TransactionCase):
    """Se arma sobre el plan de cuentas real de la base, no sobre el de
    `AccountTestInvoicingCommon`: esa clase reconfigura la moneda de la compañía y
    falla en cuanto hay apuntes contables."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.empresa = cls.env.company
        cls.empresas = cls.env["res.company"].search([("chart_template", "!=", False)])
        cls.empresas |= cls.empresa
        cls.hoy = fields.Date.context_today(cls.env.user)
        cls.contable = cls._usuario(
            "contable_3781",
            "account.group_account_manager,hr_expense.group_hr_expense_manager,hr.group_hr_user",
        )
        cls.facturacion = cls._usuario("facturacion_3781", "account.group_account_invoice")
        cls.cajera = cls._usuario("cajera_3781", "point_of_sale.group_pos_user")
        cls.proveedor = cls.env["res.partner"].create({"name": "Proveedor de prueba"})
        cls.cliente = cls.env["res.partner"].create({"name": "Cliente de prueba", "vat": "12345672"})
        cls.banco = cls._diario("bank", "Banco de prueba", "TB81")
        cls.otro_banco = cls._diario("bank", "Otro banco de prueba", "TC81")
        cls.producto = cls.env["product.product"].create({
            "name": "Producto de prueba", "type": "consu", "available_in_pos": True,
            "list_price": 1000, "taxes_id": [Command.clear()],
        })

    # === Ayudas ===========================================================

    @classmethod
    def _usuario(cls, login, grupos):
        return new_test_user(
            cls.env, login=login, groups="base.group_user," + grupos,
            email=login + "@example.invalid",
            company_id=cls.empresa.id, company_ids=[Command.set(cls.empresas.ids)],
        )

    @classmethod
    def _diario(cls, tipo, nombre, codigo, empresa=None):
        empresa = empresa or cls.empresa
        return cls.env["account.journal"].with_company(empresa).create({
            "name": nombre, "type": tipo, "code": codigo, "company_id": empresa.id,
        })

    def _pago(self, contacto=None, tipo="outbound", diario=None, usuario=None, **extra):
        diario = diario or self.banco
        return self.env["account.payment"].with_user(usuario or self.contable).with_company(
            diario.company_id
        ).create({
            "payment_type": tipo,
            "partner_type": "supplier" if tipo == "outbound" else "customer",
            "partner_id": contacto and contacto.id,
            "journal_id": diario.id, "amount": 350, "date": self.hoy, "ref": "Memo de prueba",
            **extra,
        })

    def _asiento(self, usuario=None):
        """Un asiento común, que no es de ningún pago y tampoco tiene contacto."""
        cuentas = self.env["account.account"].search([
            ("company_id", "=", self.empresa.id), ("account_type", "=", "expense"),
            ("deprecated", "=", False)], limit=2)
        diario = self.env["account.journal"].search([
            ("company_id", "=", self.empresa.id), ("type", "=", "general")], limit=1)
        return self.env["account.move"].with_user(usuario or self.contable).create({
            "journal_id": diario.id, "date": self.hoy, "line_ids": [
                Command.create({"account_id": cuentas[0].id, "debit": 10}),
                Command.create({"account_id": cuentas[-1].id, "credit": 10})],
        })

    def _validar_asientos(self, asientos):
        """El asistente «Validar asientos», directo a `_post` y sin pasar por la cola."""
        asientos._post(soft=False)

    # --- Caja ---

    def _caja(self, empresa=None):
        """Una caja con efectivo, tarjeta y tarjeta con diferencia, sin terminal."""
        empresa = empresa or self.empresa
        Metodo = self.env["pos.payment.method"].with_company(empresa)
        efectivo = Metodo.create({
            "name": "Efectivo de prueba", "company_id": empresa.id,
            "journal_id": self._diario("cash", "Caja de prueba", "TE%s" % empresa.id, empresa).id})
        tarjetas = Metodo.browse()
        for n in (1, 2):
            tarjetas |= Metodo.create({
                "name": "Tarjeta de prueba %s" % n, "company_id": empresa.id,
                "journal_id": self._diario(
                    "bank", "Tarjeta de prueba %s" % n, "T%s%s" % (n, empresa.id), empresa).id})
        config = self.env["pos.config"].with_company(empresa).create({
            "name": "Caja de prueba", "company_id": empresa.id,
            "payment_method_ids": [Command.set((efectivo | tarjetas).ids)]})
        return config, efectivo, tarjetas[0], tarjetas[1]

    def _abrir(self, config, usuario=None):
        usuario = usuario or self.cajera
        sesion = self.env["pos.session"].with_user(usuario).with_company(config.company_id).create({
            "config_id": config.id, "user_id": usuario.id})
        if sesion.state == "opening_control":
            sesion.action_pos_session_open()
        return sesion

    def _vender(self, sesion, metodo, importe, n):
        """Venta sin cliente, por el mismo método que usa la caja. Negativo es devolución."""
        uid = "37810-%03d-%04d" % (sesion.id % 1000, n)
        ahora = fields.Datetime.to_string(fields.Datetime.now())
        sesion.env["pos.order"].create_from_ui([{"id": uid, "to_invoice": False, "data": {
            "name": "Orden " + uid, "uid": uid, "sequence_number": n, "date_order": ahora,
            "creation_date": ahora, "pos_session_id": sesion.id, "user_id": sesion.env.uid,
            "partner_id": False, "pricelist_id": sesion.config_id.pricelist_id.id,
            "fiscal_position_id": False, "to_invoice": False, "amount_paid": importe,
            "amount_total": importe, "amount_tax": 0, "amount_return": 0,
            "lines": [[0, 0, {
                "product_id": self.producto.id, "qty": 1 if importe > 0 else -1,
                "price_unit": abs(importe), "discount": 0, "price_subtotal": importe,
                "price_subtotal_incl": importe, "tax_ids": [[6, 0, []]]}]],
            "statement_ids": [[0, 0, {
                "payment_method_id": metodo.id, "amount": importe, "name": ahora}]],
        }}])

    def _cerrar(self, sesion, contado, diferencias=()):
        """Los tres pasos de la pantalla de cierre."""
        self.assertTrue(sesion.post_closing_cash_details(contado)["successful"])
        sesion.update_closing_control_state_session("")
        self.assertTrue(sesion.close_session_from_ui([list(d) for d in diferencias])["successful"])
        self.assertEqual(sesion.sudo().state, "closed")

    def _pagos_del_cierre(self, metodos):
        return self.env["account.payment"].search([("pos_payment_method_id", "in", metodos.ids)])

    # === El control: casos 1 a 8 ==========================================

    def test_01_el_borrador_sin_contacto_se_guarda(self):
        pago = self._pago()
        self.assertEqual(pago.state, "draft")
        self.assertFalse(pago.partner_id)

    def test_02_confirmarlo_da_error_y_no_gasta_numero(self):
        pago = self._pago()
        nombre = pago.name
        Secuencia = type(self.env["ir.sequence"])
        with patch.object(Secuencia, "next_by_code") as tomar_numero, \
                self.assertRaises(UserError) as error:
            pago.action_post()
        tomar_numero.assert_not_called()
        mensaje = str(error.exception)
        self.assertIn("falta el proveedor", mensaje)
        self.assertIn("campo Proveedor", mensaje)
        for dato in ("Banco de prueba", "350", "Memo de prueba", str(self.hoy.year)):
            self.assertIn(dato, mensaje)
        self.assertEqual(pago.state, "draft")
        self.assertEqual(pago.name, nombre)

    def test_03_al_completar_el_proveedor_se_confirma(self):
        pago = self._pago()
        with self.assertRaises(UserError):
            pago.action_post()
        pago.partner_id = self.proveedor
        pago.action_post()
        self.assertEqual(pago.state, "posted")

    def test_04_un_cobro_pide_el_cliente(self):
        pago = self._pago(tipo="inbound")
        with self.assertRaisesRegex(UserError, "falta el cliente"):
            pago.action_post()
        pago.partner_id = self.cliente
        pago.action_post()
        self.assertEqual(pago.state, "posted")

    def test_05_en_lote_nombra_a_cada_uno_y_no_confirma_ninguno(self):
        bueno = self._pago(self.proveedor, ref="Este esta bien")
        malo = self._pago(ref="Falta uno")
        otro = self._pago(tipo="inbound", ref="Falta otro")
        with self.assertRaises(UserError) as error:
            (bueno | malo | otro).action_post()
        lineas = str(error.exception).splitlines()
        self.assertIn("No se confirmó ningún pago", lineas[0])
        self.assertEqual(len([li for li in lineas if li.startswith("- ")]), 2)
        self.assertIn("Falta uno", str(error.exception))
        self.assertIn("Falta otro", str(error.exception))
        self.assertNotIn("Este esta bien", str(error.exception))
        self.assertEqual(set((bueno | malo | otro).mapped("state")), {"draft"})

    def test_06_validar_asientos_tambien_lo_frena(self):
        """Este camino va directo a `_post`: un control en `action_post` no lo vería."""
        pago = self._pago()
        asistente = self.env["validate.account.move"].with_user(self.contable).with_context(
            active_model="account.move", active_ids=pago.move_id.ids).create({"force_post": True})
        with self.assertRaisesRegex(UserError, "falta el proveedor"):
            asistente.validate_move()
        self.assertEqual(pago.state, "draft")

    def test_06b_confirmar_desde_el_asiento_tambien_lo_frena(self):
        pago = self._pago()
        with self.assertRaisesRegex(UserError, "falta el proveedor"):
            pago.move_id.action_post()

    def _factura_de_proveedor(self):
        cuenta = self.env["account.account"].search([
            ("company_id", "=", self.empresa.id), ("account_type", "=", "expense"),
            ("deprecated", "=", False)], limit=1)
        diario = self.env["account.journal"].search([
            ("company_id", "=", self.empresa.id), ("type", "=", "purchase")], limit=1)
        factura = self.env["account.move"].with_user(self.contable).create({
            "move_type": "in_invoice", "partner_id": self.proveedor.id, "journal_id": diario.id,
            "invoice_date": self.hoy, "invoice_line_ids": [Command.create({
                "name": "Gasto", "account_id": cuenta.id, "quantity": 1, "price_unit": 650,
                "tax_ids": [Command.clear()]})]})
        if factura.l10n_latam_use_documents:
            factura.l10n_latam_document_number = "A0003781"
        factura.action_post()
        return factura

    def test_07_registrar_pago_desde_una_factura_anda_igual(self):
        factura = self._factura_de_proveedor()
        pago = self.env["account.payment.register"].with_user(self.contable).with_context(
            active_model="account.move", active_ids=factura.ids,
        ).create({"journal_id": self.banco.id})._create_payments()
        self.assertEqual(pago.state, "posted")
        self.assertEqual(pago.partner_id, self.proveedor)

    def test_08_registrar_pago_desde_un_apunte_sin_contacto(self):
        por_pagar, gasto = (self.env["account.account"].search([
            ("company_id", "=", self.empresa.id), ("account_type", "=", tipo),
            ("deprecated", "=", False), ("currency_id", "=", False)], limit=1)
            for tipo in ("liability_payable", "expense"))
        asiento = self.env["account.move"].with_user(self.contable).create({
            "journal_id": self._asiento().journal_id.id, "date": self.hoy, "line_ids": [
                Command.create({"account_id": gasto.id, "debit": 90}),
                Command.create({"account_id": por_pagar.id, "credit": 90})]})
        asiento.action_post()
        apunte = asiento.line_ids.filtered(lambda li: li.account_id == por_pagar)
        asistente = self.env["account.payment.register"].with_user(self.contable).with_context(
            active_model="account.move.line", active_ids=apunte.ids,
        ).create({"journal_id": self.banco.id})
        with self.assertRaisesRegex(UserError, "falta el proveedor"):
            asistente._create_payments()

    # === El cierre de caja: casos 9, 10, 11 y 15 ==========================

    def test_09_cierre_con_tarjeta_sin_cliente(self):
        """En todas las empresas, con diferencia de tarjeta, de caja y salida de efectivo."""
        for empresa in self.empresas:
            with self.subTest(empresa=empresa.id):
                config, efectivo, tarjeta, otra = self._caja(empresa)
                sesion = self._abrir(config)
                self._vender(sesion, tarjeta, 1500, 1)
                self._vender(sesion, otra, 400, 2)
                self._vender(sesion, efectivo, 600, 3)
                sesion.try_cash_in_out(
                    "out", 100, "gasto", {"translatedType": "salida", "formattedAmount": "100"})
                self._cerrar(sesion, 480, [(otra.id, -30)])
                pagos = self._pagos_del_cierre(tarjeta | otra)
                self.assertEqual(sorted(pagos.mapped("amount")), [370, 1500])
                self.assertEqual(set(pagos.mapped("state")), {"posted"})
                self.assertFalse(pagos.partner_id)
                self.assertEqual(pagos.company_id, empresa)

    def test_09b_el_cierre_tambien_anda_para_un_encargado_contable(self):
        """Odoo intenta el cierre con los permisos de quien cierra, y éste los tiene."""
        encargado = self._usuario(
            "encargado_3781", "account.group_account_manager,point_of_sale.group_pos_manager")
        config, _efectivo, tarjeta, _otra = self._caja()
        sesion = self._abrir(config, encargado)
        self._vender(sesion, tarjeta, 700, 1)
        self._cerrar(sesion, 0)
        self.assertEqual(self._pagos_del_cierre(tarjeta).state, "posted")

    def test_10_cierre_con_devolucion_por_tarjeta(self):
        config, _efectivo, tarjeta, otra = self._caja()
        sesion = self._abrir(config)
        self._vender(sesion, tarjeta, 200, 1)
        self._vender(sesion, tarjeta, -900, 2)
        self._vender(sesion, otra, -350, 3)
        self._cerrar(sesion, 0)
        pagos = self._pagos_del_cierre(tarjeta | otra)
        self.assertEqual(set(pagos.mapped("payment_type")), {"outbound"})
        self.assertEqual(sorted(pagos.mapped("amount")), [350, 700])
        self.assertEqual(set(pagos.mapped("state")), {"posted"})

    def test_11_la_salida_de_efectivo_no_es_un_pago(self):
        config, efectivo, _tarjeta, _otra = self._caja()
        sesion = self._abrir(config)
        antes = self.env["account.payment"].search_count([])
        sesion.try_cash_in_out(
            "out", 100, "gasto", {"translatedType": "salida", "formattedAmount": "100"})
        linea = self.env["account.bank.statement.line"].search([
            ("journal_id", "=", efectivo.journal_id.id)])
        self.assertEqual(linea.move_id.state, "posted")
        self.assertFalse(linea.partner_id)
        self.assertEqual(self.env["account.payment"].search_count([]), antes)

    def _pago_de_un_cierre(self):
        config, _efectivo, tarjeta, _otra = self._caja()
        sesion = self._abrir(config)
        self._vender(sesion, tarjeta, 810, 1)
        self._cerrar(sesion, 0)
        return self._pagos_del_cierre(tarjeta).with_user(self.contable)

    def test_15_un_pago_del_cierre_vuelve_a_borrador_y_se_confirma(self):
        pago = self._pago_de_un_cierre()
        pago.action_draft()
        pago.action_post()
        self.assertEqual(pago.state, "posted")
        self.assertFalse(pago.partner_id)

    def test_15b_el_duplicado_de_un_pago_del_cierre_no_hereda_la_excepcion(self):
        copia = self._pago_de_un_cierre().copy()
        self.assertFalse(copia.pos_payment_method_id)
        with self.assertRaises(UserError):
            copia.action_post()

    # === Las otras excepciones: casos 12 y 13 =============================

    def test_12_transferencia_interna(self):
        pago = self._pago(is_internal_transfer=True, partner_id=self.empresa.partner_id.id,
                          destination_journal_id=self.otro_banco.id)
        pago.action_post()
        par = pago.paired_internal_transfer_payment_id
        self.assertEqual((pago.state, par.state), ("posted", "posted"))

    def test_12b_transferencia_interna_que_quedo_sin_contacto(self):
        """Odoo pone la propia empresa; si por lo que sea falta, tampoco se frena."""
        pago = self._pago(is_internal_transfer=True, partner_id=self.empresa.partner_id.id,
                          destination_journal_id=self.otro_banco.id)
        pago.flush_recordset()
        self.env.cr.execute("UPDATE account_payment SET partner_id = NULL WHERE id = %s", [pago.id])
        pago.invalidate_recordset(["partner_id"])
        self.assertTrue(pago.is_internal_transfer)
        self.assertFalse(pago.partner_id)
        pago.move_id._post(soft=False)
        self.assertEqual(pago.state, "posted")

    def test_12c_transferencia_de_cheques(self):
        if "l10n_latam.payment.mass.transfer" not in self.env:
            self.skipTest("Sin l10n_latam_check no hay cheques de terceros")
        diarios = self.env["account.journal"].search([
            ("company_id", "=", self.empresa.id), ("type", "=", "cash"), ("currency_id", "=", False),
        ]).filtered(lambda d: "new_third_party_checks" in d.inbound_payment_method_line_ids.mapped("code"))
        if len(diarios) < 2:
            self.skipTest("Hacen falta dos diarios de cheques de terceros")
        linea = diarios[0].inbound_payment_method_line_ids.filtered(
            lambda li: li.code == "new_third_party_checks")[:1]
        cheque = self._pago(self.cliente, "inbound", diarios[0],
                            payment_method_line_id=linea.id, check_number="778899")
        cheque.action_post()
        pase = self.env["l10n_latam.payment.mass.transfer"].with_user(self.contable).with_context(
            active_model="account.payment", active_ids=cheque.ids).create({
                "payment_date": self.hoy, "destination_journal_id": diarios[1].id})._create_payments()
        self.assertEqual(
            (pase.state, pase.paired_internal_transfer_payment_id.state), ("posted", "posted"))

    def test_13_gasto_de_empleado_pagado_por_la_empresa(self):
        empleado = self.env["hr.employee"].create({
            "name": "Empleado de prueba", "company_id": self.empresa.id,
            "work_email": "empleado_3781@example.invalid"})
        producto = self.env["product.product"].create({
            "name": "Gasto de prueba", "can_be_expensed": True, "type": "service",
            "standard_price": 0, "supplier_taxes_id": [Command.clear()]})
        gasto = self.env["hr.expense"].with_user(self.contable).create({
            "name": "Gasto de prueba", "employee_id": empleado.id, "product_id": producto.id,
            "total_amount_currency": 480, "payment_mode": "company_account", "date": self.hoy})
        hoja = self.env["hr.expense.sheet"].with_user(self.contable).create({
            "name": "Hoja de prueba", "employee_id": empleado.id,
            "expense_line_ids": [Command.set(gasto.ids)]})
        hoja.action_submit_sheet()
        hoja.action_approve_expense_sheets()
        hoja.action_sheet_move_create()
        pago = hoja.account_move_ids.payment_ids
        self.assertEqual(pago.state, "posted")
        self.assertFalse(pago.partner_id, "Odoo nunca le pone contacto: es lo que se exceptúa")

    # === El interruptor del diario: caso 14 y permisos ====================

    def test_14_el_interruptor_vale_solo_para_su_diario(self):
        self.banco.with_user(self.contable)[INTERRUPTOR] = True
        pago = self._pago()
        pago.action_post()
        self.assertEqual(pago.state, "posted")
        with self.assertRaises(UserError):
            self._pago(diario=self.otro_banco).action_post()

    def test_14b_apagado_de_fabrica_y_no_se_copia(self):
        self.assertFalse(self.banco[INTERRUPTOR])
        self.banco[INTERRUPTOR] = True
        self.assertFalse(self.banco.copy()[INTERRUPTOR])

    def test_14c_solo_un_administrador_de_contabilidad_lo_cambia(self):
        """El administrador de inventario también puede escribir diarios."""
        deposito = self._usuario("deposito_3781", "stock.group_stock_manager")
        for usuario in (deposito, self.facturacion):
            with self.assertRaises(AccessError):
                self.banco.with_user(usuario).write({INTERRUPTOR: True})
        self.assertFalse(self.banco[INTERRUPTOR])
        # Lo que ya podía hacer, lo sigue haciendo.
        self.banco.with_user(deposito).check_access_rights("write")
        self.banco.with_user(deposito).check_access_rule("write")
        self.banco.with_user(deposito).write({"name": "Banco renombrado"})

    def test_14d_crear_e_importar_diarios_anda_igual(self):
        Diario = self.env["account.journal"].with_user(self.contable)
        creado = Diario.create({"name": "Creado", "type": "bank", "code": "TX81"})
        prendido = Diario.create({"name": "Prendido", "type": "bank", "code": "TY81", INTERRUPTOR: True})
        self.assertEqual((creado[INTERRUPTOR], prendido[INTERRUPTOR]), (False, True))
        res = Diario.load(["name", "type", "code"], [["Importado", "Cash", "TZ81"]])
        self.assertTrue(res["ids"], res["messages"])

    # === Lo que no se toca y los procesos automáticos =====================

    def test_un_asiento_que_no_es_de_un_pago_no_se_frena(self):
        asiento = self._asiento()
        asiento.action_post()
        self.assertEqual(asiento.state, "posted")

    def test_16_un_pago_viejo_a_mano_pide_el_contacto_al_reconfirmar(self):
        self.banco[INTERRUPTOR] = True
        viejo = self._pago()
        viejo.action_post()
        self.banco[INTERRUPTOR] = False
        viejo.action_draft()
        with self.assertRaisesRegex(UserError, "falta el proveedor"):
            viejo.action_post()
        viejo.partner_id = self.proveedor
        viejo.action_post()
        self.assertEqual(viejo.state, "posted")

    def _malo_bueno_y_asiento(self):
        return self._pago(), self._pago(self.proveedor), self._asiento()

    def test_la_publicacion_automatica_marca_uno_y_sigue_con_los_demas(self):
        malo, bueno, asiento = self._malo_bueno_y_asiento()
        moves = (malo.move_id | bueno.move_id | asiento).sudo()
        self.env["account.move"].search([
            ("auto_post", "!=", "no"), ("state", "=", "draft")]).write({"auto_post": "no"})
        moves.write({"auto_post": "at_date"})
        self.env["account.move"]._autopost_draft_entries()
        self.assertEqual((malo.state, bueno.state, asiento.state), ("draft", "posted", "posted"))
        self.assertTrue(malo.move_id.to_check)
        self.assertIn("falta el proveedor", str(malo.move_id.message_ids.mapped("body")))

    def test_un_pago_con_fecha_futura_avisa_al_programarlo(self):
        """No espera a la fecha: el aviso lo ve quien lo está confirmando."""
        manana = self.hoy + timedelta(days=3)
        malo, bueno = self._pago(date=manana), self._pago(self.proveedor, date=manana)
        with self.assertRaises(UserError):
            malo.move_id._post(soft=True)
        self.assertEqual(malo.move_id.auto_post, "no")
        bueno.move_id._post(soft=True)
        self.assertEqual((bueno.state, bueno.move_id.auto_post), ("draft", "at_date"))

    def test_la_cola_de_forum_marca_uno_y_sigue_con_los_demas(self):
        if "forum_post_queue_state" not in self.env["account.move"]._fields:
            self.skipTest("Sin forum_account_post_queue no hay cola")
        malo, bueno, asiento = self._malo_bueno_y_asiento()
        moves = malo.move_id | bueno.move_id | asiento
        self.env["account.move"].search([
            ("forum_post_queue_state", "=", "queued")]).write({"forum_post_queue_state": False})
        moves._forum_enqueue_post()
        self.env["account.move"]._forum_cron_post_queued()
        self.assertEqual((malo.state, bueno.state, asiento.state), ("draft", "posted", "posted"))
        self.assertEqual(malo.move_id.forum_post_queue_state, "error")
        self.assertIn("falta el proveedor", malo.move_id.forum_post_queue_error)

    def test_vale_en_todas_las_empresas_y_no_mezcla_diarios(self):
        for n, empresa in enumerate(self.empresas):
            with self.subTest(empresa=empresa.id):
                diario = self._diario("bank", "Banco %s" % n, "TM%s" % n, empresa)
                usuario = new_test_user(
                    self.env, login="solo_%s" % n, email="solo_%s@example.invalid" % n,
                    groups="base.group_user,account.group_account_invoice",
                    company_id=empresa.id, company_ids=[Command.set(empresa.ids)])
                with self.assertRaisesRegex(UserError, "Banco %s" % n):
                    self._pago(diario=diario, usuario=usuario).action_post()
                pago = self._pago(self.proveedor, diario=diario, usuario=usuario)
                pago.action_post()
                self.assertEqual((pago.state, pago.company_id), ("posted", empresa))
