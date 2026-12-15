# payment_bsv: Bitcoin SV payments for Odoo

Version 20.0.1.0.0, by BSV Data. Licence LGPL-3.

## What it is

`payment_bsv` is an Odoo payment provider. Customers pay website orders, sale orders, invoices and point of sale online payments in Bitcoin SV.

- The money goes straight into your own wallet, and the module never holds it.
- Customers pay by scanning the QR code or copying the address and amount.
- You enter an extended public key only. Every payment gets a new address derived from it. No private key is stored.
- The customer sees one page: a QR code, the amount, the address, two copy buttons, a "Pay in wallet" button, a countdown in the last 5 minutes and a live status.
- Once a wallet is set up, the module connects to WhatsOnChain, BananaBlocks, Bitails, the BSV Broadcaster of GorillaPool and of the BSV Association, and CoinGecko. See "Outside services and your data".

## Requirements

- Odoo 20.0 with the Invoicing app (`account_payment`). Website, Sales and Point of Sale are used when they are installed.
- Odoo cron workers must run: the scheduled check finds the payments. An open payment page shows the stored status. While the payment is watched, the page makes it due for the scheduled check at once and wakes the check, at most once every 10 seconds for each network, and shows what it found at the next status update. The page never runs the check itself. A payment is timed when the scheduled check reads the address history that first lists it. The check also looks at a New payment one minute before expiry and at expiry, when a cron worker next wakes, about once a minute. So a payment made in the last minute before expiry while the payment page is closed or hidden, or while cron workers stay busy, can turn into Expired, Paid late. The module does not work on Odoo Online, where third-party modules with Python files cannot run.
- The Python package `qrcode`, which comes with Odoo 20.
- A wallet that shows an extended public key: an `xpub` for the main network, a `tpub` for the test network.

## Install

1. Copy the `payment_bsv` folder into your Odoo addons path, or unzip the release zip `payment_bsv-20.0.1.0.0.zip` into your Odoo addons path.
2. Restart Odoo, update the apps list and install "Bitcoin SV (BSV) Payments".

## Setup

1. Open Invoicing > Configuration > Online Payments (or Website > Configuration > eCommerce > Payments, or Sales > Configuration > Payments) and open Bitcoin SV.
2. In the Credentials section, click "Set up a wallet", paste the extended public key and click Continue. Any key depth is accepted. A private key is refused on save with "Please provide your extended public key".
3. Check the 10 addresses under "Please check that your wallet is generating the same addresses as below." (columns "Key path" and "Address", 0/0 to 0/9) and click Confirm. Nothing is sent to outside services during setup. Confirm shows "Wallet settings for BSV have been updated." and starts the scheduled check at once. A main network key sets Live and publishes the provider. A test network key sets Test mode and leaves the provider unpublished: internal users still see it at checkout, so you can test it. A test network key works only in Test mode and a main network key only in Live mode.
4. Click "Test Connection". Each click asks WhatsOnChain, and BananaBlocks in Live mode, for their latest block, and Bitails too unless it answered in the last 10 minutes. The click then reads the block headers that are not stored yet. With no headers stored, or headers too far behind, this is the first sync: 4,032 headers from BananaBlocks in Live mode; in Test mode, 50 headers from Bitails, one call per header. After that, new headers come from BananaBlocks in Live mode (at most the next 10 from Bitails, one call per header, when BananaBlocks does not answer) and from Bitails in Test mode, one call per header. When the next header does not link to the stored ones, the click reads the last 20 stored headers again in Test mode (144 in Live mode), and the whole stored window when the fork is deeper: from BananaBlocks in Live mode, and from Bitails in Test mode, one call per header. While another check holds the block headers (the scheduled check or another click), no service is asked and the answers of the last 15 minutes decide. Then the click checks everything a payment needs. You get a notification with "Connection Test Successful!" or a red notification "Connection test failed: <reason>". The result stays on the form under "Connection Status". The reasons, in the order they are checked:
   - "The wallet key is for the other network.": the provider is in Test mode with a main network key.
   - "Connection failed": fewer than two of WhatsOnChain, BananaBlocks and Bitails answered in the last 15 minutes. In Test mode, WhatsOnChain test and Bitails test must both answer.
   - "BSV is not fully synched": the block headers are not up to date, or they failed the header checks (see Troubleshooting).
   - "The payment check is not running.": the scheduled action "Bitcoin SV: check payments" is not active, or it has not finished a run for the network in the last 10 minutes.
   - "Currency rate unavailable.": no price source gives a rate for the currency of the company.
5. Test with a normal order.

## Settings

All settings are on the provider form. In the Credentials section:

- Wallet: shows "Key <end of the fingerprint> <network>" once a key is saved. "Set up a wallet" opens the key setup. Once a key is set, the button reads "Replace wallet" and first asks "The current wallet will be replaced once you finish the setup of the new wallet. If you cancel the setup, the current wallet will stay active." "Disconnect" asks "The store won't be able to receive BSV onchain payments until a new wallet is set up.", clears the key and the Connection Status, turns Live and Published off and shows "On-Chain payment for BSV has been removed." "Test Connection" runs the checks of Setup step 4.
- A muted note under the key names the outside services (see "Outside services and your data").

| Setting | Default | Meaning |
|---|---|---|
| Consider the invoice settled when the payment transaction … | Has at least 1 confirmation | Choose Is unconfirmed, 1, 2 or 6 confirmations. Is unconfirmed can lead to double-spending and is strongly discouraged. With Is unconfirmed, an unconfirmed payment settles when the double-spend check accepts it. When the check cannot run (in Test mode, or when no broadcaster answers after 3 tries), no double spend is assumed. A payer transaction too large for the check waits for 1 confirmation. |
| Invoice expires if the full amount has not been paid after … minutes | 15 | 1 to 34,560. The price is fixed for this time. |
| Payment invalid if transactions fails to confirm … minutes after invoice expiration | 1,440 | 10 to 34,560. The monitoring period. |
| Consider the invoice paid even if the paid amount is … % less than expected | 0 | 0 to 100. |
| How much to refund? | The invoice currency, at the rate when the refund will be sent. | Default option of a full refund. |

The first four values in force when an address is handed out are copied onto the payment, so a later change never alters an open payment. "How much to refund?" is read when the refund is made.

## Statuses

| Status | In plain words | Odoo transaction |
|---|---|---|
| New | Waiting for money. | Draft |
| New, Paid partial | Some money arrived, less than the price. The page asks for the rest. If the rest arrives before expiry, the payment moves on to Processing by itself. | Draft |
| Processing | Enough money was seen. Waiting for the chosen confirmations. | Pending |
| Processing, Paid over | As Processing, and more than the price was sent. | Pending |
| Settled | The settle condition is met. More money that arrives later is added to Received and is returned from the Refund button with Custom amount. | Done |
| Settled, Paid over | Settled with more money than expected. Odoo books the order amount, the transaction is Done, and the transaction shows "Bitcoin SV: This is an overpayment of the initial amount." The extra money is returned from the Refund button. | Done |
| Settled, point of sale order posted | Odoo refuses payments on a posted or invoiced point of sale order. The transaction stays Pending with the message "You cannot edit a payment for a posted order." Refund it from the Refund button. | Pending |
| Expired | Nothing counted before expiry. | Cancelled |
| Expired, Paid partial | Part of the price arrived before expiry. The transaction shows "Bitcoin SV: Invoice expired with partial payments". Refund it from the Refund button. | Cancelled |
| Expired, Paid late | The full amount arrived after expiry. The transaction shows "Bitcoin SV: Invoice was paid after expiration". It waits for your decision with Mark as settled. | Cancelled |
| Invalid | The payment did not confirm in the monitoring period. | Error |
| Marked | You used Mark as settled or Mark as invalid. It shows as Marked in the Unusual filter. | Done after Mark as settled. Error after Mark as invalid, except on a payment already marked settled: Odoo does not move a Done transaction to Error, so it stays Done. Refund it from the Refund button. |

Processing, Settled with Paid over or Marked, the held point of sale case, Expired and Invalid write a message on the Odoo transaction, starting with "Bitcoin SV: ". New and a plain Settled write none. Mark as invalid on a payment already marked settled writes no message there, because Odoo keeps that transaction Done. Return the money with Odoo's Refund button. A settled payment never moves back by itself. The "On-Chain Payments" list (Invoicing, Customers, On-Chain Payments) has an Unusual filter for payments that are Invalid or have an exception. A transaction that is dropped (replaced or lost) leaves the received total and the payment is New again. The buttons Mark as settled and Mark as invalid act at once, with no dialog.

## Refunds

- Odoo's Refund button opens Odoo's own wizard, unchanged. A full refund pays what the "How much to refund?" setting says. A smaller amount is a custom amount in the order currency. When a refund is already active, the button opens it instead of making a second one.
- When the refund is created, the refund transaction is pending with "Bitcoin SV: Refund successfully created! The customer needs to enter their address and claim the refund." The read-only field "Share Link" on Odoo's transaction form holds the link. Send it to the customer. The module does not send it.
- When a refund cannot be created, Odoo shows its red notice and the refund transaction goes to Error with the reason.
- Money Odoo never booked (an expired partial payment, a late payment that was not marked settled, an invalid payment, a held payment, or only the overpaid part) is refunded from the Refund button on the BSV payment. Its dialog has the options "Overpaid amount", "The crypto currency price, at the rate the invoice got paid.", "The crypto currency price, at the current rate.", "The invoice currency, at the rate when the refund will be sent." and "Custom amount" with a currency, and the optional "Deduction (%)". The button shows once the payment is no longer New or Processing and its money meets the settle condition of the first setting (for example 1 confirmation).
- The customer opens the claim link, sees the available claim, enters a destination and clicks "Claim Funds". The page then shows a Claims table with the destination, the method, the amount requested and the status.
- The steps are No claim made yet, Awaiting Approval, Awaiting Payment, In Progress, Completed and Cancelled. From Awaiting Approval on, each step is written on the refund transaction as "Bitcoin SV: <step>", except the message for a payment from an outside wallet described below.
- A claim in BSV made from the Refund button on the BSV payment is approved by the address. Every claim from Odoo's Refund button, and a claim in the order currency or another currency, waits for "Approve". For a claim in the order currency or another currency, Approve fixes the BSV amount at that moment's rate. A claim under "The crypto currency price, at the rate the invoice got paid." or "The crypto currency price, at the current rate." keeps the BSV amount set when the refund was created.
- After approval the scheduled check watches the destination. A payment of exactly the amount, mined after the approval, is found by itself. A payment that spends outputs the module recorded for the shop's own payments moves the refund to In Progress by itself. Any other payment waits with "Bitcoin SV: A payment that was made to an approved payout by an external wallet is waiting for your confirmation." Click "Mark as already paid" to move it to In Progress. The button is offered on every refund that awaits payment. When the check found no payment, it completes the refund at once. One confirmation completes the refund that is In Progress. Odoo then posts the outbound payment for a refund it booked. A transaction that pays a refund destination exactly the amount, or pays it and spends outputs the module recorded for the shop's own payments, is not added to Received, also when its change goes back to a payment address. A payment of an order from the shop's own wallet is counted.
- The "BSV Refunds" list shows Date, Source, Destination, Amount, State and Transaction. "Cancel" works before the refund is In Progress. On a refund that is In Progress, "Mark as awaiting payment" sends it back to Awaiting Payment: use it when the payment was replaced or lost. The check then looks for the payment again.
- Billing users can refund and decide on payments. Setup stays with administrators.

## Test mode

Test mode uses the Bitcoin SV test network and needs a `tpub` key. WhatsOnChain test and Bitails test serve the test network. This has three effects:

- There is no test broadcaster, so the double-spend check is skipped (see Is unconfirmed under Settings).
- The extra checks on block headers that run on the main network are off.
- BananaBlocks has no test network service in this module.

When you neutralize a copy of the database, Odoo's own step puts providers in test mode, and this module also clears the wallet key and the Connection Status and unpublishes the provider.

## Outside services and your data

The module sends no telemetry. Until you set up a wallet key, it contacts no outside service on its own. After that, it connects to:

- Blockchain services, to find and check payments: WhatsOnChain, BananaBlocks and Bitails. They receive the payment addresses, the transaction IDs and the refund addresses customers enter. Before a new address is shown, it is checked for earlier use, the next 20 addresses in one call: WhatsOnChain first, then BananaBlocks, then Bitails (one address at a time). Any transaction a service lists, confirmed or not, means the address was used. An address that no service can answer for is shown, and a payment already in a block below the block height recorded when its address was shown is never counted. A payment that is still unconfirmed, or in the block at that height or a later one, is counted. Calls stay within each service's free limit, such as 1 per second for WhatsOnChain.
- The BSV Broadcaster of GorillaPool and of the BSV Association, for the double-spend check on the main network. It receives the payer's transaction.
- Price sources, to convert the order amount: CoinGecko, and BananaBlocks if CoinGecko does not answer. The request carries only the currency code, no order or customer details.

## Gap limit

Wallets limit the number of addresses without balance that they track, typically 20. The module makes a new address for every payment. After 20 consecutive unpaid payments, an external wallet stops fetching the transactions, assuming no new transactions occurred, and later payments do not show in it. Increase the gap limit in your existing (external) wallet.

## Key safety

The module only requires an extended public key. No private key is stored. If Odoo is hosted by a third party, use a newly generated extended public key.

## Is there address re-use for companies using the same key?

No. Providers that share a key share its address counter, so an address is never used twice. This has to be done in the same database.

## Tested on

- Odoo 20.0 with PostgreSQL 18. The automated tests run on a database with Invoicing, Sales, Website, Point of Sale and the online payment for Point of Sale, and on a database with Invoicing only.
- The pure Python core in `payment_bsv/bsv_core` runs on Python 3.10 to 3.14.

## Troubleshooting

### Your payment has not been processed yet.

Start Odoo with cron workers and check that the scheduled action "Bitcoin SV: check payments" is active.

### Bitcoin SV is not offered for a currency

No price source quotes that currency.

### Bitcoin SV: Technical error. Please try again later.

The customer sees this when Pay is clicked and the payment cannot start. Click "Test Connection" on the provider to see the reason (see Setup, step 4). The server log has a line "Bitcoin SV payment <reference> could not be created: <reason>". Besides the reasons of Test Connection, the reason can be:

- "Bitcoin SV has no wallet key yet. Set up a wallet key on the Bitcoin SV payment provider."
- "no exchange rate.": no price source gave a rate for the order currency.
- "no unused address was found.": the next 1,000 addresses of the key are all used already. Use a newly generated extended public key.

Any other error is logged as "Bitcoin SV address hand-out failed for <reference>." with its details.

### Header check failed. Update the module.

This line in the server log means the block headers sent by the blockchain services failed the header checks. Test Connection then shows "BSV is not fully synched" and payments cannot start until later headers pass the checks. Install the latest release of the module.

## Support

Questions and bug reports: GitHub issues in the bitcoinsv-data/odoo-payment-bsv repository. For security reports see `SECURITY.md`.

## Changelog

### 20.0.1.0.0

First release.

- Bitcoin SV payment provider for Odoo 20.0: website orders, sale orders, invoices and point of sale online payments.
- Extended public key setup with an address check. Every payment gets a new address. No private key is stored.
- Customer payment page with QR code, copy buttons, "Pay in wallet" button, countdown and live status.
- Payment statuses, settings and refund options.
- Merchant list "On-Chain Payments" with Unusual filter, Mark as settled and Mark as invalid buttons, CSV export.
- Refunds by claim link, from Odoo's refund wizard and from the Refund button.
- Test mode on the test network and a Test Connection button.
- Translations of the payment page in French, German, Spanish, Italian, Dutch and Portuguese. "Powered by CoinGecko", the notice shown when JavaScript is off, the refund claim page and all other texts show in English unless Odoo 20 itself translates the identical string.

## Third-party code

- `payment_bsv/bsv_core/_vendor/ripemd160.py` and `payment_bsv/bsv_core/_vendor/secp256k1.py` are copied byte for byte from Bitcoin Core (`test/functional/test_framework/crypto/`, master commit f81190c0bed3). Bitcoin Core is released under the MIT licence. Its `COPYING` file is saved as `payment_bsv/bsv_core/_vendor/COPYING`. The module uses `secp256k1.py` for public child derivation only: only public keys and values computed from them pass through it, and no private key is ever handled.
- The helpers `_assert_equal` and `_assert_not_equal` in `payment_bsv/bsv_core/_vendor/__init__.py` are adapted from `assert_equal` and `assert_not_equal` in Bitcoin Core's `test/functional/test_framework/util.py` (same commit, MIT licence).
- The module copies English texts and the `fr`, `de`, `es`, `it`, `nl` and `pt` checkout translations from BTCPay Server (github.com/btcpayserver/btcpayserver, tag v2.4.7 and master commit 4698f55). The English texts come from its checkout page, store settings, wallet setup, invoice and refund pages, pull payment page, notifications and on-chain payment listener (among them `UIInvoiceController.UI.cs`, `_RefundModal.cshtml`, `ViewPullPayment.cshtml`, `GeneralSettings.cshtml`, `UIStoreOnChainWalletsController.cs`, `InvoiceEventNotification.cs`, `NBXplorerListener.cs`, `GeneralSettingsViewModel.cs`, `Invoice.cshtml`, `Components/InvoiceStatus/Default.cshtml`, `ViewBitcoinLikePaymentData.cshtml`, `Dashboard.cshtml`, `ImportWallet/File.cshtml`, `ImportWallet/ConfirmAddresses.cshtml`, `Payouts.cshtml`, `UIStorePullPaymentsController.PullPayments.cs`, `UIPullPaymentController.cs`, `PullPaymentHostedService.cs`, `BitcoinLikePayoutHandler.cs`, `ExternalPayoutTransactionNotification.cs`, `UIServerController.cs`, `UIMultisigSetupController.cs` and `Bitcoin/BitcoinLikeMethodCheckout.cshtml`), and from its `README.md`, `docs/users/README.md` and `docs/users/invoices.md`. The CSV column names and status names come from its reports (`PaymentsReportProvider.cs`, `InvoicesReportProvider.cs` and `OnChainWalletReportProvider.cs`). The translations are those of its checkout page. The rounding of the exchange rate on the customer page is adapted from `RoundToSignificant` in `BTCPayServer.Rating/Extensions.cs` and `Currency` in `BTCPayServer/Services/DisplayFormatter.cs` (tag v2.4.7). This module has no other translations: every other text shows in English unless Odoo 20 itself translates the identical string. BTCPay Server is released under the MIT licence:

> MIT License
>
> Copyright (c) 2017-2023 btcpayserver
>
> Permission is hereby granted, free of charge, to any person obtaining a copy
> of this software and associated documentation files (the "Software"), to deal
> in the Software without restriction, including without limitation the rights
> to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
> copies of the Software, and to permit persons to whom the Software is
> furnished to do so, subject to the following conditions:
>
> The above copyright notice and this permission notice shall be included in all
> copies or substantial portions of the Software.
>
> THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
> IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
> FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
> AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
> LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
> OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
> SOFTWARE.

The same notice ships inside the module as `payment_bsv/LICENSE-BTCPAY.txt`.

- The sections "Gap limit", "Key safety" and "Is there address re-use for companies using the same key?" of this README, and the same texts in `payment_bsv/static/description/index.html`, are adapted from the BTCPay Server documentation (github.com/btcpayserver/btcpayserver-doc, master commit 30a3f3f4386, files `docs/Wallet.md` and `docs/FAQ/Wallet.md`). The module summary is copied from the same documentation (master commit 016889a, file `docs/Deployment/ThirdPartyHosting.md`). The BTCPay Server documentation is released under the MIT licence:

> MIT License
>
> Copyright (c) 2017-2019 BTCPayServer
>
> Permission is hereby granted, free of charge, to any person obtaining a copy
> of this software and associated documentation files (the "Software"), to deal
> in the Software without restriction, including without limitation the rights
> to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
> copies of the Software, and to permit persons to whom the Software is
> furnished to do so, subject to the following conditions:
>
> The above copyright notice and this permission notice shall be included in all
> copies or substantial portions of the Software.
>
> THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
> IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
> FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
> AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
> LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
> OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
> SOFTWARE.

The same notice ships inside the module as `payment_bsv/LICENSE-BTCPAY-DOC.txt`.

The test vectors in `payment_bsv/tests/vectors` are released under CC0-1.0, and values taken from BIP 32 keep BIP 32's notice (see the README in that folder).

## Licence

LGPL-3. The full text is in `LICENSE`. It is the GNU Lesser General Public License, version 3, copied from the LICENSE file of the Odoo 20.0 source, which includes that text.
