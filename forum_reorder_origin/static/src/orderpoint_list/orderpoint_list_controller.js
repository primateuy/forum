/** @odoo-module **/

/**
 * Dos cosas que el «Ordenar» del core no contempla en Forum.
 *
 * 1. Con «seleccionar todo» manda el DOMINIO de la lista, no los ids. El core pide los ids
 *    seleccionados (`getSelectedResIds`), que con la selección por dominio se cortan en
 *    20.000 y además viajan todos al servidor. Con el dominio, el servidor arma el proceso
 *    en segundo plano con un solo INSERT … SELECT, sea cual sea el tamaño.
 *
 * 2. Si el stock del origen no alcanza, el servidor devuelve el wizard de distribución. El
 *    core abre la acción y acto seguido reemplaza la acción de fondo
 *    (`replaceCurrentAction`), lo que se lleva puesto el diálogo recién abierto. Acá la
 *    lista se recarga recién cuando el diálogo se cierra.
 */

import { patch } from "@web/core/utils/patch";
import { StockOrderpointListController } from "@stock/views/stock_orderpoint_list_controller";

patch(StockOrderpointListController.prototype, {
    async onClickOrder(force_to_max) {
        const recargar = () =>
            this.actionService.doAction("stock.action_replenishment", {
                stackPosition: "replaceCurrentAction",
            });
        let action;
        if (this.model.root.isDomainSelected) {
            action = await this.model.orm.call(
                this.props.resModel, "forum_reponer_dominio", [this.model.root.domain],
                { context: this.props.context, force_to_max }
            );
        } else {
            const resIds = await this.getSelectedResIds();
            action = await this.model.orm.call(
                this.props.resModel, "action_replenish", [resIds],
                { context: this.props.context, force_to_max }
            );
        }
        if (action && action.type === "ir.actions.act_window" && action.target === "new") {
            return this.actionService.doAction(action, { onClose: recargar });
        }
        if (action) {
            await this.actionService.doAction(action);
        }
        return recargar();
    },
});
