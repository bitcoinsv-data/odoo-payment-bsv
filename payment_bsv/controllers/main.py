"""Public pages: the payment page, its status answer and the refund claim page."""

from werkzeug.exceptions import NotFound

from odoo import http
from odoo.addons.payment import utils as payment_utils
from odoo.exceptions import UserError
from odoo.http import request

from ..models.payment_bsv_page import RETURN_ROUTE

NO_STORE = {
    "Cache-Control": "no-store",
    "X-Robots-Tag": "noindex",
    "Referrer-Policy": "no-referrer",
}


def _hardened(response):
    """The access token is in the address, so nothing is cached, indexed or passed on."""
    for name, value in NO_STORE.items():
        response.headers[name] = value
    return response


class BsvPaymentController(http.Controller):

    def _bsv_invoice(self, tx_id, access_token):
        """The payment record of a transaction when the token matches, else 404."""
        tx = request.env["payment.transaction"].sudo().browse(tx_id).exists()
        if not tx or tx.provider_code != "bsv" or not access_token:
            raise NotFound()
        if not payment_utils.check_access_token(access_token, tx.reference, tx.id):
            raise NotFound()
        invoice = tx._bsv_invoice()
        if not invoice:
            raise NotFound()
        return invoice

    @http.route(
        "/payment/bsv/pay/<int:tx_id>", type="http", auth="public", website=True,
        sitemap=False, methods=["GET"],
    )
    def bsv_pay(self, tx_id, access_token=None, **kwargs):
        """The payment page: amount, address, QR code and live status."""
        invoice = self._bsv_invoice(tx_id, access_token)
        values = invoice._bsv_page_values()
        values.update({"page": invoice._bsv_page_data(), "access_token": access_token})
        return _hardened(request.render("payment_bsv.pay_page", values))

    @http.route(
        "/payment/bsv/status/<int:tx_id>", type="http", auth="public", website=True,
        sitemap=False, methods=["GET"],
    )
    def bsv_status(self, tx_id, access_token=None, v=None, **kwargs):
        """The poll of an open page: the stored status.

        A payment that is still watched is made due for the scheduled check at once, and the
        check is woken, at most once every 10 seconds for each network. The poll never runs the
        check. A payment the check finds shows on the next poll.
        """
        invoice = self._bsv_invoice(tx_id, access_token)
        invoice._bsv_poll()
        version = invoice._bsv_page_version()
        answer = {
            "v": version,
            "status": invoice.status,
            "exception": invoice.exception,
            "poll": invoice._bsv_poll_seconds(),
        }
        if v != version:
            answer.update(invoice._bsv_render_fragments(invoice._bsv_page_values()))
        return _hardened(request.make_json_response(answer))

    @http.route(
        RETURN_ROUTE, type="http", auth="public", methods=["GET"], csrf=False, save_session=False,
    )
    def bsv_return(self, **kwargs):
        """The customer comes back from the payment page: on to Odoo's own status page.

        Odoo's status page processes the transaction at once and sends the customer on to its
        landing page.
        """
        return request.redirect("/payment/status")

    def _bsv_claim(self, claim_id, access_token):
        """A refund claim when the token matches, else 404."""
        claim = request.env["payment.bsv.refund"].sudo().browse(claim_id).exists()
        if not claim or not access_token:
            raise NotFound()
        if not payment_utils.check_access_token(access_token, claim.name, claim.id):
            raise NotFound()
        return claim

    @http.route(
        "/payment/bsv/refund/<int:claim_id>", type="http", auth="public", website=True,
        sitemap=False, methods=["GET", "POST"],
    )
    def bsv_refund_claim(self, claim_id, access_token=None, address=None, **kwargs):
        """The claim page: the customer enters the address that receives the refund.

        After a successful claim the customer comes back to the page and sees one message.
        A second submit goes to the page.
        """
        claim = self._bsv_claim(claim_id, access_token)
        key = "bsv_claim_message_%s" % claim.id
        if request.httprequest.method == "POST":
            if claim.state != "waiting_address":
                return self._bsv_claim_redirect(claim_id, access_token)
            try:
                claim._bsv_submit_address(address)
            except UserError as error:
                claim.invalidate_recordset()
                if claim.sudo().state != "waiting_address":
                    return self._bsv_claim_redirect(claim_id, access_token)
                return self._bsv_claim_page(claim, error=str(error.args[0]), entered=address)
            claim.invalidate_recordset()
            request.session[key] = claim.sudo()._bsv_submitted_message()
            return self._bsv_claim_redirect(claim_id, access_token)
        return self._bsv_claim_page(claim, message=request.session.pop(key, False))

    def _bsv_claim_redirect(self, claim_id, access_token):
        url = "/payment/bsv/refund/%s?access_token=%s" % (claim_id, access_token)
        return _hardened(request.redirect(url, code=303))

    def _bsv_claim_page(self, claim, **values):
        claim = claim.sudo()
        claim.invalidate_recordset()
        page = claim._bsv_page_values(**values)
        return _hardened(request.render("payment_bsv.claim_page", page))
