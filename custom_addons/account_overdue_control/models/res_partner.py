from collections import defaultdict
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, ValidationError
from odoo.fields import Domain

from ..const import AUTHORIZER_GROUP, COLLECTION_GROUPS

CREDIT_CONDITION_FIELDS = {'credit_limit', 'property_payment_term_id'}
EXEMPTION_FIELDS = {'overdue_control_exempt', 'overdue_control_exempt_reason'}


class ResPartner(models.Model):
    _inherit = 'res.partner'

    overdue_control_exempt = fields.Boolean(
        string='Exempt from Overdue Control',
        company_dependent=True,
        tracking=True,
        help="If checked, this customer is exempt from the overdue invoices block on "
             "sales orders and customer invoices.",
    )
    overdue_control_exempt_reason = fields.Char(
        string='Exemption Reason',
        company_dependent=True,
        tracking=True,
        help="Reason explaining why this customer is exempt from the overdue invoices block.",
    )
    # Native fields: only add the chatter audit (date, user, old and new value).
    credit_limit = fields.Float(tracking=True)
    property_payment_term_id = fields.Many2one(tracking=True)
    can_edit_credit_limit = fields.Boolean(compute='_compute_can_edit_credit_limit')
    # Amount of the contact's "Due" stat button (follow-up report), for the Collections group too.
    total_all_due = fields.Monetary(groups=COLLECTION_GROUPS)

    @api.model
    def _commercial_fields(self):
        return super()._commercial_fields() + [
            'overdue_control_exempt',
            'overdue_control_exempt_reason',
        ]

    @api.constrains('overdue_control_exempt', 'overdue_control_exempt_reason')
    def _check_overdue_control_exempt_reason(self):
        for partner in self:
            if partner.overdue_control_exempt and not (partner.overdue_control_exempt_reason or '').strip():
                raise ValidationError(_(
                    "Please provide a reason for exempting %(partner)s from the overdue invoices control.",
                    partner=partner.display_name,
                ))

    def _can_manage_overdue_exemption(self):
        return (
            self.env.su
            or self.env.user.has_group(AUTHORIZER_GROUP)
            or self.env.user.has_group('account.group_account_manager')
        )

    def _can_manage_credit_limit(self):
        return self.env.su or self.env.user.has_group(AUTHORIZER_GROUP)

    @api.depends_context('uid')
    def _compute_can_edit_credit_limit(self):
        self.can_edit_credit_limit = self._can_manage_credit_limit()

    @api.model
    def _values_equal(self, fname, current_val, new_val):
        if fname == 'credit_limit':
            return self.env.company.currency_id.is_zero((current_val or 0.0) - (new_val or 0.0))
        if fname == 'overdue_control_exempt':
            return bool(current_val) == bool(new_val)
        cur_id = current_val.id if isinstance(current_val, models.BaseModel) else current_val
        new_id = new_val.id if isinstance(new_val, models.BaseModel) else new_val
        return (cur_id or False) == (new_id or False)

    @api.model
    def _check_protected_fields(self, vals, current, parent):
        """Non-authorized users may only keep the value in force or inherit the parent's value."""
        checks = []
        if not self._can_manage_credit_limit() and (CREDIT_CONDITION_FIELDS & vals.keys()):
            checks.append((CREDIT_CONDITION_FIELDS, _(
                "Only credit authorizers can modify customer credit limits and payment terms."
            )))
        if not self._can_manage_overdue_exemption() and (EXEMPTION_FIELDS & vals.keys()):
            checks.append((EXEMPTION_FIELDS, _(
                "Only accounting managers or users allowed to bypass overdue control "
                "can manage customer overdue exemptions."
            )))
        if not checks:
            return
        sources = [current] + ([parent.sudo().commercial_partner_id] if parent else [])
        for fnames, error in checks:
            for fname in fnames & vals.keys():
                if not any(self._values_equal(fname, source[fname], vals[fname]) for source in sources):
                    raise AccessError(error)

    @api.model_create_multi
    def create(self, vals_list):
        protected = CREDIT_CONDITION_FIELDS | EXEMPTION_FIELDS
        if any(protected & vals.keys() for vals in vals_list) and (
            not self._can_manage_credit_limit() or not self._can_manage_overdue_exemption()
        ):
            fallback = {
                fname: self._fields[fname].get_company_dependent_fallback(self)
                for fname in protected
            }
            for vals in vals_list:
                self._check_protected_fields(vals, fallback, self.browse(vals.get('parent_id')))
        return super().create(vals_list)

    @api.onchange('overdue_control_exempt')
    def _onchange_overdue_control_exempt(self):
        if not self.overdue_control_exempt:
            self.overdue_control_exempt_reason = False

    def write(self, vals):
        if vals.get('overdue_control_exempt') is False and 'overdue_control_exempt_reason' not in vals:
            vals = dict(vals, overdue_control_exempt_reason=False)
        if (CREDIT_CONDITION_FIELDS | EXEMPTION_FIELDS) & vals.keys() and (
            not self._can_manage_credit_limit() or not self._can_manage_overdue_exemption()
        ):
            for partner in self.sudo():
                parent = self.browse(vals['parent_id']) if 'parent_id' in vals else partner.parent_id
                self._check_protected_fields(vals, partner, parent)

        track_conditions = (
            bool(CREDIT_CONDITION_FIELDS & vals.keys())
            and not self.env.su
            and self.env.user.has_group(AUTHORIZER_GROUP)
        )
        before = {
            p.id: (p.credit_limit, p.property_payment_term_id.id)
            for p in self
        } if track_conditions else {}

        res = super().write(vals)

        if track_conditions:
            changed = self.filtered(lambda p: (
                not self._values_equal('credit_limit', before[p.id][0], p.credit_limit)
                or before[p.id][1] != p.property_payment_term_id.id
            ))
            if changed:
                # The authorizer applied new credit conditions: the pending request is answered
                # (the old and new values are in the chatter tracking).
                self.env['account.credit.request.wizard']._close_pending_requests(
                    changed.commercial_partner_id, _("Credit conditions updated."),
                )
        return res

    def _empty_overdue_status(self):
        return {
            'blocked': False,
            'invoices': self.env['account.move'],
            'lines': self.env['account.move.line'],
            'has_entries': False,
            'message': '',
        }

    @api.model
    def _merge_credit_limit_status(self, status, credit_warning):
        """Add a document's native credit limit warning (``partner_credit_warning``) to its overdue status."""
        status = status or self._empty_overdue_status()
        if not credit_warning:
            return status
        message = ' '.join(filter(None, [status['message'], credit_warning.replace('\n', ' ')]))
        return dict(status, blocked=True, message=message)

    @api.model
    def _get_overdue_control_status_batch(self, partner_company_pairs):
        """Evaluate overdue control status in batch for ``(partner, company)`` pairs.

        Overdue balances are computed from open receivable journal items
        (``account.move.line``) of:
        - Posted customer invoices (``out_invoice``, ``payment_state`` in ``not_paid``/``partial``),
          accurately handling both single-due-date and multi-installment payment terms.
        - Optionally (``company.overdue_include_entries``), posted unreconciled debit
          journal entries (``move_type == 'entry'``, e.g. imported opening receivable balances,
          excluding payment and bank statement entries).

        Partner matching is performed on ``account.move.line.partner_id`` so multi-customer
        opening balance entries (where ``move_id.partner_id`` is empty) are evaluated per
        customer accurately. When ``company.overdue_cutoff_date`` is configured, items whose
        due date (or accounting date if no due date is set) is earlier than the cutoff are
        excluded.

        :returns: dict keyed by ``(commercial_partner_id, company_id)`` with values:
                  ``{'blocked': bool, 'invoices': account.move, 'lines': account.move.line,
                     'has_entries': bool, 'message': str}``.
        """
        results = {}
        partners_by_company = defaultdict(set)

        for partner, company in partner_company_pairs:
            if not partner or not company:
                continue
            commercial = partner._origin.commercial_partner_id
            company = company._origin
            if not commercial.id or not company.id:
                continue
            key = (commercial.id, company.id)
            if key in results:
                continue
            results[key] = self._empty_overdue_status()
            company_sudo = company.sudo()
            if not company_sudo.overdue_control_enabled:
                continue
            if commercial.sudo().with_company(company_sudo).overdue_control_exempt:
                continue
            partners_by_company[company_sudo].add(commercial.id)

        if not partners_by_company:
            return results

        today = fields.Date.context_today(self)
        MoveLine = self.env['account.move.line'].sudo()

        for company, partner_ids in partners_by_company.items():
            grace_days = max(company.overdue_grace_days or 0, 0)
            limit_date = today - timedelta(days=grace_days)

            base_domain = Domain([
                ('partner_id.commercial_partner_id', 'in', list(partner_ids)),
                ('company_id', 'child_of', company.root_id.id),
                ('parent_state', '=', 'posted'),
                ('account_type', '=', 'asset_receivable'),
                ('reconciled', '=', False),
                ('amount_residual', '>', 0.0),
            ])

            overdue_date_domain = (
                Domain('date_maturity', '<', limit_date)
                | (Domain('date_maturity', '=', False) & Domain('date', '<', limit_date))
            )

            if company.overdue_cutoff_date:
                cutoff_date = company.overdue_cutoff_date
                overdue_date_domain &= (
                    Domain('date_maturity', '>=', cutoff_date)
                    | (Domain('date_maturity', '=', False) & Domain('date', '>=', cutoff_date))
                )

            invoice_domain = Domain([
                ('move_id.move_type', '=', 'out_invoice'),
                ('move_id.payment_state', 'in', ('not_paid', 'partial')),
            ])
            if company.overdue_include_entries:
                entry_domain = Domain([
                    ('move_id.move_type', '=', 'entry'),
                    ('move_id.origin_payment_id', '=', False),
                    ('move_id.statement_line_id', '=', False),
                ])
                type_domain = invoice_domain | entry_domain
            else:
                type_domain = invoice_domain

            domain = base_domain & overdue_date_domain & type_domain

            overdue_lines = MoveLine.search_fetch(domain, ['move_id', 'partner_id', 'amount_residual'])
            if not overdue_lines:
                continue

            overdue_lines.partner_id.fetch(['commercial_partner_id'])
            overdue_lines.move_id.fetch(['move_type'])

            invoice_moves_by_partner = defaultdict(set)
            entry_lines_by_partner = defaultdict(set)
            all_lines_by_partner = defaultdict(set)
            amount_by_partner = defaultdict(float)

            for line in overdue_lines:
                pid = line.partner_id.commercial_partner_id.id
                all_lines_by_partner[pid].add(line.id)
                amount_by_partner[pid] += line.amount_residual
                if line.move_id.move_type == 'out_invoice':
                    invoice_moves_by_partner[pid].add(line.move_id.id)
                else:
                    entry_lines_by_partner[pid].add(line.id)

            currency = company.currency_id
            tolerance = max(company.overdue_tolerance or 0.0, 0.0)
            # name, not display_name: the order form's show_address context would add address and ID.
            partner_names = {
                p.id: p.name or p.display_name
                for p in self.sudo().browse(list(all_lines_by_partner.keys()))
            }

            for pid, line_ids in all_lines_by_partner.items():
                amount = amount_by_partner[pid]
                if currency.compare_amounts(amount, tolerance) <= 0:
                    continue
                invoice_ids = sorted(invoice_moves_by_partner.get(pid, ()))
                entry_line_ids = entry_lines_by_partner.get(pid, set())
                has_entries = bool(entry_line_ids)
                invoices = self.env['account.move'].browse(invoice_ids)
                lines = self.env['account.move.line'].browse(sorted(line_ids))
                if has_entries:
                    count = len(invoice_ids) + len(entry_line_ids)
                    message = _(
                        "%(partner)s has %(count)s overdue receivable item(s) for a total of %(amount)s.",
                        partner=partner_names[pid],
                        count=count,
                        amount=currency.format(amount),
                    )
                else:
                    message = _(
                        "%(partner)s has %(count)s overdue invoice(s) for a total of %(amount)s.",
                        partner=partner_names[pid],
                        count=len(invoices),
                        amount=currency.format(amount),
                    )
                results[(pid, company.id)] = {
                    'blocked': True,
                    'invoices': invoices,
                    'lines': lines,
                    'has_entries': has_entries,
                    'message': message,
                }

        return results

    def _action_view_overdue_invoices(self, invoices, lines=None, has_entries=False):
        if has_entries and lines:
            return {
                'type': 'ir.actions.act_window',
                'name': _('Overdue Receivable Items'),
                'res_model': 'account.move.line',
                'view_mode': 'list,form',
                'domain': [('id', 'in', lines.ids)],
                'context': {'create': False},
            }
        return {
            'type': 'ir.actions.act_window',
            'name': _('Overdue Invoices'),
            'res_model': 'account.move',
            'view_mode': 'list,form',
            'domain': [('id', 'in', invoices.ids)],
            'context': {'create': False, 'default_move_type': 'out_invoice'},
        }
