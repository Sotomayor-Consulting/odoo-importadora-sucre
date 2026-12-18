# -*- coding: utf-8 -*-
{
    'name': 'Overdue Invoice Control',
    'summary': 'Credit control on sales orders and customer invoices: overdue invoices and native '
               'credit limit block, credit authorizer approvals, invoicing from sales orders and read-only collections.',
    'version': '19.0.4.5.0',
    'author': 'Sotomayor Consulting International',
    'category': 'Accounting/Accounting',
    'license': 'LGPL-3',
    # account_reports: Collections reads its reports (aged receivable, partner ledger).
    'depends': ['account', 'account_reports', 'account_followup', 'sale', 'l10n_ec_edi'],
    'data': [
        'security/security.xml',
        'security/ir.model.access.csv',
        'data/mail_activity_type_data.xml',
        'views/res_config_settings_views.xml',
        'views/res_partner_views.xml',
        'views/account_move_views.xml',
        'views/sale_order_views.xml',
        'wizard/overdue_bypass_wizard_views.xml',
        'wizard/credit_request_wizard_views.xml',
        'views/credit_collections_menus.xml',
    ],
    'installable': True,
    'application': False,
}
