import io
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.lib.utils import simpleSplit
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas


DEFAULT_ORDER_COMPANY_PROFILE = {
    'company_name': 'CÔNG TY CỔ PHẦN SƠN IHATA VIỆT NAM',
    'company_addresses': [{
        'label': 'Địa chỉ',
        'address': '4 Phan Huy Ích, Phường 15, Gò Vấp, TP. Hồ Chí Minh',
    }],
    'company_bank_account': '',
    'company_phone': '',
    'company_tax_id': '',
}


def build_order_pdf(order, company_profile=None):
    profile = DEFAULT_ORDER_COMPANY_PROFILE.copy()
    profile['company_addresses'] = [
        address.copy() for address in DEFAULT_ORDER_COMPANY_PROFILE['company_addresses']
    ]
    if company_profile:
        profile.update(company_profile)
    stream = io.BytesIO()
    pdf = canvas.Canvas(stream, pagesize=A4)
    font = 'Helvetica'
    try:
        pdfmetrics.registerFont(TTFont('DejaVu', '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'))
        font = 'DejaVu'
    except Exception:
        pass
    width, height = A4
    pdf.setStrokeColorRGB(.25, .25, .25)
    pdf.rect(10*mm, 10*mm, width-20*mm, height-20*mm)
    pdf.setFont(font, 8)
    company_lines = simpleSplit(
        profile['company_name'], font, 8, width-28*mm,
    )
    for address in profile['company_addresses']:
        label = (address.get('label') or 'Địa chỉ').strip()
        value = (address.get('address') or '').strip()
        if value:
            company_lines.extend(simpleSplit(
                f'{label}: {value}', font, 8, width-28*mm,
            ))
    if profile['company_tax_id']:
        company_lines.append(f"Mã số thuế: {profile['company_tax_id']}")
    if profile['company_bank_account']:
        company_lines.append(f"Số tài khoản: {profile['company_bank_account']}")
    if profile['company_phone']:
        company_lines.append(f"Tel: {profile['company_phone']}")
    extra_header_lines = max(0, len(company_lines) - 2)
    for index, line in enumerate(company_lines):
        pdf.drawString(14*mm, height-(16+5*index)*mm, line)
    pdf.setFont(font, 14); pdf.drawCentredString(width/2, height-(34+5*extra_header_lines)*mm, 'ĐƠN ĐẶT HÀNG')
    pdf.setFont(font, 9)
    pdf.drawString(14*mm, height-(44+5*extra_header_lines)*mm, f'Tên khách hàng: {order.customer.name}')
    pdf.drawString(14*mm, height-(50+5*extra_header_lines)*mm, f'Địa chỉ: {order.delivery_address or "-"}')
    pdf.drawString(14*mm, height-(56+5*extra_header_lines)*mm, f'Điện thoại: {order.customer.phone or "-"}')
    pdf.drawString(120*mm, height-(44+5*extra_header_lines)*mm, f'Ngày: {order.created_at:%d/%m/%Y}')
    pdf.drawString(120*mm, height-(50+5*extra_header_lines)*mm, f'Số: {order.code}')
    y = height-(65+5*extra_header_lines)*mm
    columns = [14, 25, 95, 115, 130, 160, 196]
    headers = ['STT', 'Tên hàng', 'ĐVT', 'SL', 'Đơn giá', 'Thành tiền']
    pdf.line(14*mm, y, 196*mm, y)
    for i, header in enumerate(headers): pdf.drawString(columns[i]*mm, y-5*mm, header)
    y -= 9*mm; pdf.line(14*mm, y, 196*mm, y)
    for index, item in enumerate(order.items, 1):
        if y < 55*mm: break
        values = [str(index), item.product_name[:35], item.unit or '', f'{item.quantity:g}', f'{item.unit_price:,.0f}', f'{item.quantity*item.unit_price:,.0f}']
        for i, value in enumerate(values): pdf.drawString(columns[i]*mm, y-5*mm, value)
        y -= 8*mm; pdf.line(14*mm, y, 196*mm, y)
    pdf.setFont(font, 10)
    pdf.drawRightString(196*mm, y-8*mm, f'Chiết khấu: {order.discount_amount:,.0f} đ')
    pdf.drawRightString(196*mm, y-14*mm, f'VAT: {order.vat_amount:,.0f} đ')
    pdf.setFont(font, 11); pdf.drawRightString(196*mm, y-21*mm, f'TỔNG THANH TOÁN: {order.total_amount:,.0f} đ')
    pdf.setFont(font, 9); pdf.drawString(14*mm, 40*mm, 'Người lập'); pdf.drawCentredString(width/2, 40*mm, 'Kế toán trưởng'); pdf.drawRightString(196*mm, 40*mm, 'Khách hàng')
    pdf.save(); stream.seek(0); return stream
