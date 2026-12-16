{
    "name": "Bitcoin SV (BSV) Payments",
    "version": "20.0.1.0.0",
    "category": "Accounting/Payment Providers",
    "sequence": 350,
    "summary": "Receive payments directly to your wallet",
    "description": (
        "Once a wallet is set up, the module connects to:\n"
        "\n"
        "- Blockchain services, to find and check payments: WhatsOnChain, BananaBlocks and Bitails."
        " They receive the payment addresses, the transaction IDs and the refund addresses "
        "customers enter.\n"
        "- The BSV Broadcaster of GorillaPool and of the BSV Association, for the double-spend "
        "check on the main network. It receives the payer's transaction.\n"
        "- Price sources, to convert the order amount: CoinGecko, and BananaBlocks if CoinGecko "
        "does not answer. The request carries only the currency code, no order or customer details.\n"
    ),
    "website": "https://github.com/bitcoinsv-data/odoo-payment-bsv",
    "author": "BSV Data",
    "license": "LGPL-3",
    "images": ["static/description/bsv_cover.gif", "static/description/bsv_screenshot.png"],
    "depends": ["account_payment"],
    "external_dependencies": {"python": ["qrcode"]},
    "data": [
        "security/payment_bsv_security.xml",
        "security/ir.access.csv",
        # data/payment_provider_data.xml depends on views/payment_bsv_templates.xml
        "views/payment_bsv_templates.xml",
        "data/payment_provider_data.xml",
        "data/payment_method_data.xml",
        "data/payment_bsv_service_data.xml",
        "data/ir_cron_data.xml",
        "views/payment_provider_views.xml",
        "views/payment_transaction_views.xml",
        "wizards/payment_bsv_export_views.xml",
        "views/payment_bsv_invoice_views.xml",
        "views/payment_bsv_refund_views.xml",
        "wizards/payment_bsv_key_setup_views.xml",
        "wizards/payment_bsv_refund_dialog_views.xml",
        "views/payment_bsv_menus.xml",
    ],
    "post_init_hook": "post_init_hook",
    "uninstall_hook": "uninstall_hook",
    "installable": True,
}
