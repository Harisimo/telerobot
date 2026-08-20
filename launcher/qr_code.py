"""Small local QR renderer used by the Windows connection guide."""

from __future__ import annotations

from io import BytesIO


class QRCodeUnavailable(RuntimeError):
    """Raised when an older installation has not installed QR support yet."""


def render_qr_svg(value: str) -> bytes:
    """Render *value* as a bounded SVG QR code without contacting a service."""
    if not isinstance(value, str) or not value or len(value) > 2048:
        raise ValueError("QR value must be a non-empty bounded string")
    try:
        import qrcode
        from qrcode.image.svg import SvgPathImage
    except ImportError as exc:  # Keep the dashboard usable on older installs.
        raise QRCodeUnavailable(
            "QR support is not installed; run Repair Installation"
        ) from exc

    code = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=2,
    )
    code.add_data(value)
    code.make(fit=True)
    output = BytesIO()
    code.make_image(image_factory=SvgPathImage).save(output)
    body = output.getvalue()
    if b"<svg" not in body[:300] or len(body) > 500_000:
        raise RuntimeError("QR renderer returned invalid SVG")
    return body
