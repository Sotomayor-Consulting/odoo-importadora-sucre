from markupsafe import Markup

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import format_date

from ..const import AUTHORIZER_GROUP, CREDIT_REQUEST_ACTIVITY


class AccountCreditRequestWizard(models.TransientModel):
    """Ask a credit authorizer, through a native activity, to change a customer's credit
    conditions (from the contact) or to release a blocked sales order / invoice."""
    _name = 'account.credit.request.wizard'
    _description = 'Credit Request Wizard'

    res_model = fields.Selection(
        selection=[
            ('res.partner', 'Contact'),
            ('sale.order', 'Sales Order'),
            ('account.move', 'Customer Invoice'),
        ],
        string='Document Model',
        required=True,
        readonly=True,
    )
    res_id = fields.Integer(string='Document ID', required=True, readonly=True)
    partner_id = fields.Many2one('res.partner', string='Customer', readonly=True)
    block_message = fields.Char(string='Block Summary', readonly=True)
    currency_id = fields.Many2one('res.currency', default=lambda self: self.env.company.currency_id)
    current_credit_limit = fields.Monetary(string='Current Credit Limit', readonly=True)
    current_payment_term_id = fields.Many2one(
        'account.payment.term', string='Current Payment Terms', readonly=True,
    )
    credit_limit = fields.Monetary(string='Requested Credit Limit', help="0 means no credit limit.")
    payment_term_id = fields.Many2one(
        'account.payment.term', string='Requested Payment Terms',
        help="Leave empty for cash (immediate payment).",
    )
    approver_id = fields.Many2one(
        'res.users',
        string='Credit Authorizer',
        required=True,
        domain=lambda self: [
            ('share', '=', False),
            ('all_group_ids', 'in', self.env.ref(AUTHORIZER_GROUP).ids),
        ],
    )
    reason = fields.Text(string='Reason', required=True)

    @api.model
    def _get_action(self, record):
        return {
            'type': 'ir.actions.act_window',
            'name': _('Request Credit Conditions') if record._name == 'res.partner' else _('Request Unblock'),
            'res_model': self._name,
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_res_model': record._name, 'default_res_id': record.id},
        }

    @api.model
    def _request_summary(self, res_model):
        return _("Credit conditions request") if res_model == 'res.partner' else _("Unblock request")

    @api.model
    def _get_pending_requests(self, records):
        """Open request activities on ``records`` (contacts, or sales orders / invoices of one model)."""
        if not records:
            return self.env['mail.activity']
        request_type = self.env.ref(CREDIT_REQUEST_ACTIVITY, raise_if_not_found=False)
        if not request_type:
            return self.env['mail.activity']
        return self.env['mail.activity'].sudo().search([
            ('res_model', '=', records._name),
            ('res_id', 'in', records.ids),
            ('activity_type_id', '=', request_type.id),
        ])

    @api.model
    def _ensure_request_activity_type(self):
        if not self.env.ref(CREDIT_REQUEST_ACTIVITY, raise_if_not_found=False):
            raise UserError(_(
                "The 'Credit Request' activity type is missing. "
                "Upgrade the 'Overdue Invoice Control' module to recreate it."
            ))

    @api.model
    def _close_pending_requests(self, records, feedback):
        """Mark the open requests on ``records`` as done with ``feedback``. Requesters may only
        read invoices: closing runs as superuser, still credited to the current user."""
        self._get_pending_requests(records).sudo().action_feedback(feedback=feedback)

    @api.model
    def _check_no_pending_request(self, record):
        pending = self._get_pending_requests(record)[:1]
        if pending:
            summary = self._request_summary(record._name)
            raise UserError(_(
                "%(record)s already has a pending %(summary)s assigned to %(user)s (due %(date)s). "
                "Wait for the credit authorizer to resolve it.",
                record=record.display_name, summary=summary.lower(),
                user=pending.user_id.name, date=format_date(self.env, pending.date_deadline),
            ))

    @api.model
    def _check_blocked(self, record):
        if not record.overdue_control_blocked:
            raise UserError(_("This document is not currently blocked by credit control."))
        self._check_no_pending_request(record)

    @api.model
    def default_get(self, fields_list):
        vals = super().default_get(fields_list)
        ctx = self.env.context
        if not vals.get('res_model') and ctx.get('active_model') == 'res.partner':
            # Opened from the contact form's gear menu (bound to the form view only).
            vals.update(res_model='res.partner', res_id=ctx.get('active_id'))
        if not (vals.get('res_model') and vals.get('res_id')):
            return vals
        record = self.env[vals['res_model']].browse(vals['res_id']).exists()
        if not record:
            raise UserError(_("The target document no longer exists."))
        record.check_access('read')
        self._ensure_request_activity_type()
        if vals['res_model'] == 'res.partner':
            self._check_no_pending_request(record.commercial_partner_id)
            partner = record.commercial_partner_id.sudo()
            vals.update(
                partner_id=partner.id,
                current_credit_limit=partner.credit_limit,
                current_payment_term_id=partner.property_payment_term_id.id,
                credit_limit=partner.credit_limit,
                payment_term_id=partner.property_payment_term_id.id,
            )
        else:
            self._check_blocked(record)
            vals.update(
                partner_id=record.partner_id.commercial_partner_id.id,
                block_message=record.overdue_control_message,
            )
        return vals

    def action_send_request(self):
        self.ensure_one()
        record = self.env[self.res_model].browse(self.res_id).exists()
        if not record:
            raise UserError(_("The target document no longer exists."))
        record.check_access('read')
        self._ensure_request_activity_type()
        if not self.approver_id.has_group(AUTHORIZER_GROUP):  # the field domain is only a UI filter
            raise UserError(_("%(user)s is not a credit authorizer.", user=self.approver_id.name))
        reason = (self.reason or '').strip()
        if not reason:
            raise UserError(_("Please enter a valid reason for the credit request."))
        details = []
        if self.res_model == 'res.partner':
            if self.credit_limit < 0:
                raise UserError(_("The requested credit limit cannot be negative."))
            record = record.commercial_partner_id
            self._check_no_pending_request(record)
            partner = record.sudo()
            currency = self.currency_id
            no_term = _("Cash (immediate payment)")
            if currency.compare_amounts(self.credit_limit, partner.credit_limit):
                details.append(_(
                    "Credit limit: %(old)s → %(new)s",
                    old=currency.format(partner.credit_limit),
                    new=currency.format(self.credit_limit),
                ))
            if self.payment_term_id != partner.property_payment_term_id:
                details.append(_(
                    "Payment terms: %(old)s → %(new)s",
                    old=partner.property_payment_term_id.display_name or no_term,
                    new=self.payment_term_id.display_name or no_term,
                ))
            if not details:
                raise UserError(_("Change the credit limit or the payment terms to request."))
        else:
            self._check_blocked(record)
            details.append(_("Block: %(message)s", message=record.overdue_control_message))
        details.append(_("Reason: %(reason)s", reason=reason))
        # Activities need write access on the document; salespeople only read invoices.
        record.sudo().activity_schedule(
            CREDIT_REQUEST_ACTIVITY,
            summary=self._request_summary(self.res_model),
            note=Markup('<br/>').join(details),
            user_id=self.approver_id.id,
        )
        return {'type': 'ir.actions.act_window_close'}
