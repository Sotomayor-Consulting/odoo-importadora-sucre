from datetime import timedelta

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.tests import new_test_user, tagged

from odoo.addons.account.tests.common import AccountTestInvoicingCommon


@tagged('post_install', '-at_install')
class TestCreditLimitControl(AccountTestInvoicingCommon):

    @classmethod
    def get_default_groups(cls):
        # The common test user creates customers with payment terms: only credit authorizers may.
        return super().get_default_groups() | cls.quick_ref('account_overdue_control.group_overdue_control_bypass')

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env.user.group_ids += cls.env.ref('sales_team.group_sale_salesman')
        cls.company = cls.company_data['company']
        cls.company.account_use_credit_limit = True
        # Business rule: every customer without its own limit gets USD 250 (native company default).
        cls.env['ir.default'].sudo().set('res.partner', 'credit_limit', 250.0, company_id=cls.company.id)
        cls.customer = cls.env['res.partner'].create({'name': 'New Customer'})

        user_vals = {'company_id': cls.company.id, 'company_ids': [(6, 0, cls.company.ids)]}
        cls.authorizer = new_test_user(
            cls.env, 'credit_authorizer',
            groups='base.group_partner_manager,account.group_account_invoice,'
                   'sales_team.group_sale_salesman_all_leads,'
                   'account_overdue_control.group_overdue_control_bypass',
            **user_vals,
        )
        cls.accountant = new_test_user(
            cls.env, 'credit_accountant',
            groups='base.group_partner_manager,account.group_account_manager',
            **user_vals,
        )
        cls.seller = new_test_user(
            cls.env, 'credit_seller',
            groups='base.group_partner_manager,account_overdue_control.group_sale_invoice_from_order',
            **user_vals,
        )

    def _set_limit(self, partner, amount):
        partner.sudo().credit_limit = amount

    def _order(self, partner=None):
        # product_a: 1000 + 15% tax = 1150, above the 250 default.
        return self.env['sale.order'].create({
            'partner_id': (partner or self.customer).id,
            'order_line': [(0, 0, {'product_id': self.product_a.id, 'product_uom_qty': 1})],
        })

    def test_native_limit_semantics(self):
        """No own limit -> company default 250; unchecking the partner limit falls back to 250, not unlimited."""
        self.assertEqual(self.customer.credit_limit, 250.0)
        self.assertFalse(self.customer.use_partner_credit_limit)
        self._set_limit(self.customer, 1000.0)
        self.env.invalidate_all()  # use_partner_credit_limit only depends on the company context
        self.assertTrue(self.customer.use_partner_credit_limit)
        self.customer.sudo().use_partner_credit_limit = False
        self.assertEqual(self.customer.credit_limit, 250.0)

    def test_zero_limit_is_unlimited(self):
        self._set_limit(self.customer, 0.0)
        order = self._order()
        self.assertFalse(order.overdue_control_blocked)
        order.action_confirm()
        self.assertEqual(order.state, 'sale')

    def test_sale_order_blocked_when_limit_exceeded(self):
        order = self._order()
        self.assertTrue(order.overdue_control_blocked)
        self.assertIn('credit limit', order.overdue_control_message)
        with self.assertRaises(UserError):
            order.action_confirm()
        self.assertEqual(order.state, 'draft')

    def test_pending_orders_consume_the_limit(self):
        """A confirmed, not yet invoiced order counts against the limit of the next one."""
        self._set_limit(self.customer, 2000.0)
        first = self._order()
        self.assertFalse(first.overdue_control_blocked)
        first.action_confirm()
        self.env.invalidate_all()  # partner credit_to_invoice is cached within the transaction
        second = self._order()
        self.assertTrue(second.overdue_control_blocked)
        with self.assertRaises(UserError):
            second.action_confirm()

    def test_prepayment_allows_confirming_order_over_limit(self):
        """Cash customer: a registered customer payment (outstanding credit) unlocks the order, natively."""
        order = self._order()
        self.assertTrue(order.overdue_control_blocked)
        # force_payment_move mirrors production: incoming method has an outstanding receipts account.
        self.env['account.payment'].with_context(force_payment_move=True).create({
            'payment_type': 'inbound',
            'partner_type': 'customer',
            'partner_id': self.customer.id,
            'amount': order.amount_total,
            'journal_id': self.company_data['default_journal_bank'].id,
        }).action_post()
        self.env.invalidate_all()
        self.assertFalse(order.overdue_control_blocked)
        order.action_confirm()
        self.assertEqual(order.state, 'sale')

    def test_invoice_blocked_when_limit_exceeded(self):
        invoice = self.init_invoice('out_invoice', partner=self.customer, amounts=[1000.0])
        self.assertTrue(invoice.overdue_control_blocked)
        with self.assertRaises(UserError):
            invoice.action_post()
        self.assertEqual(invoice.state, 'draft')

    def test_invoice_from_approved_order_is_not_blocked_twice(self):
        self._set_limit(self.customer, 2000.0)
        order = self._order()
        order.action_confirm()
        invoice = order._create_invoices()
        self.assertFalse(invoice.overdue_control_blocked)
        invoice.action_post()
        self.assertEqual(invoice.state, 'posted')

    def _overdue_invoice(self):
        today = fields.Date.context_today(self.env.user)
        old = self.init_invoice(
            'out_invoice', partner=self.customer, amounts=[100.0], invoice_date=today - timedelta(days=40),
        )
        old.invoice_payment_term_id = self.env['account.payment.term'].create({
            'name': '30 days',
            'line_ids': [(0, 0, {'value': 'percent', 'value_amount': 100, 'nb_days': 30})],
        })
        old.with_context(skip_overdue_control=True).action_post()
        return old

    def test_overdue_and_credit_limit_reasons_in_one_message(self):
        self._overdue_invoice()
        order = self._order()
        self.assertTrue(order.overdue_control_blocked)
        self.assertIn('overdue invoice', order.overdue_control_message)
        self.assertIn('credit limit', order.overdue_control_message)

    def test_bypass_wizard_confirms_order_over_limit(self):
        order = self._order().with_user(self.authorizer)
        with self.assertRaises(UserError):
            order.action_confirm()  # authorizers still need a reason
        action = order.action_open_overdue_bypass_wizard()
        self.env['account.overdue.bypass.wizard'].with_user(self.authorizer).with_context(
            action['context'],
        ).create({'reason': 'Intercompany one-off sale'}).action_confirm_bypass()
        self.assertEqual(order.state, 'sale')
        self.assertEqual(order.overdue_bypass_user_id, self.authorizer)

    def test_only_authorizers_can_change_credit_limit(self):
        self._set_limit(self.customer, 1000.0)
        customer_as_accountant = self.customer.with_user(self.accountant)
        with self.assertRaises(AccessError):
            customer_as_accountant.credit_limit = 5000.0
        with self.assertRaises(AccessError):
            customer_as_accountant.use_partner_credit_limit = False  # would reset the limit to 250

        # Creating customers (default limit) and contacts (synced from parent) keeps working.
        Partner = self.env['res.partner'].with_user(self.accountant)
        Partner.create({'name': 'Another Customer', 'credit_limit': 250.0})
        contact = Partner.create({'name': 'Contact', 'parent_id': self.customer.id})
        self.assertEqual(contact.credit_limit, 1000.0)

        self.customer.with_user(self.authorizer).credit_limit = 3000.0
        self.assertEqual(self.customer.credit_limit, 3000.0)
        self.assertEqual(contact.credit_limit, 3000.0)

    def test_credit_limit_change_is_tracked(self):
        # Records created in the current transaction are not tracked: close the setup's one.
        self.env.flush_all()
        self.env.cr.precommit.run()
        self.customer.with_user(self.authorizer).with_context(
            tracking_disable=False, mail_notrack=False,
        ).credit_limit = 1000.0
        self.env.flush_all()
        self.env.cr.precommit.run()
        tracking = self.customer.sudo().message_ids.tracking_value_ids.filtered(
            lambda t: t.field_id.name == 'credit_limit'
        )
        self.assertEqual((tracking.old_value_float, tracking.new_value_float), (250.0, 1000.0))
        self.assertEqual(tracking.mail_message_id.author_id, self.authorizer.partner_id)

    def test_only_authorizers_can_change_payment_terms(self):
        term_30 = self.env.ref('account.account_payment_term_30days')
        with self.assertRaises(AccessError):
            self.customer.with_user(self.accountant).property_payment_term_id = term_30
        with self.assertRaises(AccessError):
            self.env['res.partner'].with_user(self.seller).create({
                'name': 'Credit Customer', 'property_payment_term_id': term_30.id,
            })
        self.customer.with_user(self.authorizer).property_payment_term_id = term_30
        self.assertEqual(self.customer.property_payment_term_id, term_30)

        order = self._seller_order()
        self.assertEqual(order.payment_term_id, term_30)  # taken from the customer
        order.write({'payment_term_id': term_30.id})  # unchanged value: allowed
        with self.assertRaises(AccessError):
            order.payment_term_id = False
        order.with_user(self.authorizer).payment_term_id = False
        self.assertFalse(order.payment_term_id)

    def _seller_order(self):
        order = self._order()
        order.user_id = self.seller
        return order.with_user(self.seller)

    def _seller_invoice(self):
        self._set_limit(self.customer, 0.0)
        order = self._seller_order()
        order.action_confirm()
        return order._create_invoices().with_user(self.seller)

    def test_seller_posts_invoice_from_sales_order(self):
        invoice = self._seller_invoice()
        self.assertFalse(invoice.can_edit_payment_term)
        invoice.read(['l10n_ec_reimbursement_ids'])  # shown on the invoice form (l10n_ec_edi)
        invoice.action_post_sale_invoice()
        self.assertEqual(invoice.state, 'posted')
        invoice.button_process_edi_web_services()  # "Process now" banner button (SRI in production)

    def test_seller_cannot_post_direct_invoice(self):
        direct = self.init_invoice('out_invoice', partner=self.customer, amounts=[100.0])
        with self.assertRaises(UserError):  # readable (Collections), but not created from an order
            direct.with_user(self.seller).action_post_sale_invoice()
        invoice = self._seller_invoice()
        invoice.sudo().invoice_line_ids = [(0, 0, {'name': 'Extra', 'price_unit': 10.0})]
        with self.assertRaises(UserError):
            invoice.action_post_sale_invoice()
        with self.assertRaises(AccessError):
            invoice.with_user(self.accountant).action_post_sale_invoice()

    def test_invoice_from_order_is_not_blocked_by_overdue(self):
        """The order is the control point: once approved, its invoice is issued despite overdue debt."""
        self._set_limit(self.customer, 0.0)
        self._overdue_invoice()
        order = self._seller_order()
        self.assertTrue(order.overdue_control_blocked)
        self.assertTrue(order.overdue_control_can_view_invoices)  # salespeople read them (Collections)
        action = order.with_user(self.authorizer).action_open_overdue_bypass_wizard()
        self.env['account.overdue.bypass.wizard'].with_user(self.authorizer).with_context(
            action['context'],
        ).create({'reason': 'Approved'}).action_confirm_bypass()
        invoice = order._create_invoices()
        self.assertFalse(invoice.overdue_control_blocked)
        invoice.action_post_sale_invoice()
        self.assertEqual(invoice.state, 'posted')
        # Invoices created from scratch are still controlled.
        direct = self.init_invoice('out_invoice', partner=self.customer, amounts=[100.0])
        self.assertTrue(direct.overdue_control_blocked)
        with self.assertRaises(UserError):
            direct.action_post()

    def test_seller_post_still_applies_credit_control(self):
        invoice = self._seller_invoice()
        self._set_limit(self.customer, 100.0)
        self.env.invalidate_all()  # partner_credit_warning does not depend on the limit
        with self.assertRaises(UserError):
            invoice.action_post_sale_invoice()
        self.assertEqual(invoice.state, 'draft')

    def test_seller_reads_customer_payments_only(self):
        Payment = self.env['account.payment']
        inbound = Payment.create({
            'payment_type': 'inbound', 'partner_type': 'customer', 'partner_id': self.customer.id, 'amount': 10.0,
        })
        outbound = Payment.create({
            'payment_type': 'outbound', 'partner_type': 'supplier', 'partner_id': self.customer.id, 'amount': 10.0,
        })
        visible = Payment.with_user(self.seller).search([('id', 'in', (inbound + outbound).ids)])
        self.assertEqual(visible, inbound)
        with self.assertRaises(AccessError):
            inbound.with_user(self.seller).amount = 20.0
        inbound.action_post()
        # The payment form's stat buttons read bank statement lines the seller cannot access.
        inbound.with_user(self.seller).read(['reconciled_invoices_count', 'reconciled_statement_lines_count'])

    def test_collections_reads_receivables_only(self):
        collector = new_test_user(
            self.env, 'credit_collector',
            groups='sales_team.group_sale_salesman,account_overdue_control.group_credit_collections',
            company_id=self.company.id, company_ids=[(6, 0, self.company.ids)],
        )
        direct = self.init_invoice('out_invoice', partner=self.customer, amounts=[100.0], post=True)
        bill = self.init_invoice('in_invoice', partner=self.customer, amounts=[100.0], post=True)
        Move = self.env['account.move'].with_user(collector)
        self.assertEqual(Move.search([('id', 'in', (direct + bill).ids)]), direct)  # no vendor bills
        customer = self.customer.with_user(collector)
        self.assertEqual(customer.total_all_due, direct.amount_total)
        with self.assertRaises(AccessError):
            Move.create({'move_type': 'out_invoice', 'partner_id': self.customer.id})
        with self.assertRaises(AccessError):
            direct.with_user(collector).ref = 'changed'
        report = self.env.ref('account_reports.partner_ledger_report').with_user(collector)
        report.get_report_information(report.get_options({}))

        # Payment form stat buttons: computed as superuser only for roles without accounting groups.
        payment = self.env['account.payment'].with_context(force_payment_move=True).create({
            'payment_type': 'inbound', 'partner_type': 'customer', 'partner_id': self.customer.id,
            'amount': direct.amount_total,
            'journal_id': self.company_data['default_journal_bank'].id,
        })
        payment.action_post()
        (payment.move_id.line_ids + direct.line_ids).filtered(
            lambda line: line.account_type == 'asset_receivable'
        ).reconcile()
        self.assertEqual(payment.with_user(collector).reconciled_invoices_count, 1)
        self.assertEqual(payment.with_user(self.accountant).reconciled_invoice_ids, direct)

    def _request(self, record, **vals):
        action = record.action_open_credit_request_wizard() if record._name != 'res.partner' else             self.env['account.credit.request.wizard']._get_action(record)
        return self.env['account.credit.request.wizard'].with_user(self.seller).with_context(
            action['context'],
        ).create({'approver_id': self.authorizer.id, 'reason': 'New credit customer', **vals})

    def test_credit_conditions_request_creates_activity(self):
        term_30 = self.env.ref('account.account_payment_term_30days')
        wizard = self._request(self.customer)
        self.assertEqual(wizard.current_credit_limit, 250.0)
        with self.assertRaises(UserError):
            wizard.action_send_request()  # nothing changed
        wizard.write({'credit_limit': 3000.0, 'payment_term_id': term_30.id, 'approver_id': self.seller.id})
        with self.assertRaises(UserError):
            wizard.action_send_request()  # the approver must be a credit authorizer
        wizard.approver_id = self.authorizer
        wizard.action_send_request()
        activity = self.customer.activity_ids
        self.assertEqual(activity.user_id, self.authorizer)
        self.assertIn('3,000.00', activity.note)
        self.assertIn(term_30.name, activity.note)
        self.assertEqual(self.customer.credit_limit, 250.0)  # applied by the authorizer, not the request
        with self.assertRaises(UserError):
            self._request(self.customer)  # one pending request at a time
        activity.action_done()
        self._request(self.customer)  # resolved: a new request is allowed

    def test_unblock_request_on_blocked_order(self):
        order = self._seller_order()
        self.assertTrue(order.overdue_control_blocked)
        self.assertFalse(order.overdue_control_can_view_invoices)  # credit limit only, nothing overdue
        self._request(order).action_send_request()
        self.assertEqual(order.activity_ids.user_id, self.authorizer)
        self.assertIn('credit limit', order.activity_ids.note)
        with self.assertRaises(UserError):
            self._request(order)
        # The authorizer bypasses the block: the request is closed with the confirmation.
        action = order.with_user(self.authorizer).action_open_overdue_bypass_wizard()
        self.env['account.overdue.bypass.wizard'].with_user(self.authorizer).with_context(
            action['context'],
        ).create({'reason': 'Approved'}).action_confirm_bypass()
        self.assertEqual(order.state, 'sale')
        self.assertFalse(order.activity_ids)

    def test_authorizer_list_includes_implied_groups(self):
        role = self.env['res.groups'].create({
            'name': 'Credit Manager',
            'implied_ids': [(4, self.env.ref('account_overdue_control.group_overdue_control_bypass').id)],
        })
        manager = new_test_user(
            self.env, 'credit_manager', groups='base.group_user',
            company_id=self.company.id, company_ids=[(6, 0, self.company.ids)],
        )
        manager.group_ids += role
        Wizard = self.env['account.credit.request.wizard']
        approvers = self.env['res.users'].search(Wizard._fields['approver_id'].domain(Wizard))
        self.assertIn(self.authorizer, approvers)
        self.assertIn(manager, approvers)
        self.assertNotIn(self.seller, approvers)

    def test_credit_conditions_request_closed_when_authorizer_applies_it(self):
        self._request(self.customer, credit_limit=3000.0).action_send_request()
        activity = self.customer.activity_ids
        self.assertTrue(activity)
        self.customer.with_user(self.authorizer).credit_limit = 3000.0
        self.assertFalse(activity.active)  # done activities are archived and logged in the chatter
        self.assertTrue(self.customer.message_ids.filtered(lambda m: 'Credit conditions updated.' in m.body))
        self._request(self.customer, payment_term_id=self.env.ref('account.account_payment_term_30days').id)\
            .action_send_request()
        self.customer.with_user(self.authorizer).property_payment_term_id = self.env.ref(
            'account.account_payment_term_30days')
        self.assertFalse(self.customer.activity_ids)

    def test_unblock_request_closed_when_order_cancelled(self):
        order = self._seller_order()
        self._request(order).action_send_request()
        self.assertTrue(order.activity_ids)
        order.action_cancel()
        self.assertEqual(order.state, 'cancel')
        self.assertFalse(order.activity_ids)
