"""UPI payment links and QR codes (SVG, no image libraries needed)."""
from __future__ import annotations

import io
from urllib.parse import quote, urlencode

from .config import PaymentConfig


def upi_uri(cfg: PaymentConfig, amount: float, reference: str, note: str = "") -> str:
    """Standard UPI deep link understood by GPay, PhonePe, Paytm, BHIM, etc."""
    if not cfg.upi_vpa:
        raise ValueError("payment.upi_vpa is not set in config.yaml")
    params = {
        "pa": cfg.upi_vpa,
        "pn": cfg.payee_name,
        "am": f"{amount:.2f}",
        "cu": "INR",
        "tr": reference,
        "tn": note or f"Parking {reference}",
    }
    return "upi://pay?" + urlencode(params, quote_via=quote)


def qr_svg(data: str, scale: int = 10) -> str:
    import qrcode
    import qrcode.image.svg

    img = qrcode.make(data, image_factory=qrcode.image.svg.SvgPathImage, box_size=scale, border=2)
    buf = io.BytesIO()
    img.save(buf)
    return buf.getvalue().decode()
