# SPDX-License-Identifier: AGPL-3.0-only
"""Run in the gateway with its tools on PYTHONPATH. Uses only synthetic data."""
from io import BytesIO

import docx
import openpyxl
from PIL import Image, ImageDraw
from reportlab.pdfgen.canvas import Canvas

from cutout import cutout

sheet = openpyxl.Workbook()
sheet.active.append(["sample", 431])
data = BytesIO()
sheet.save(data)
book = openpyxl.load_workbook(data, read_only=True, data_only=True)
assert book.active["B1"].value == 431
book.close()

doc = docx.Document()
doc.add_paragraph("synthetic")
data = BytesIO()
doc.save(data)
assert docx.Document(data).paragraphs[0].text == "synthetic"

data = BytesIO()
pdf = Canvas(data)
pdf.drawString(40, 100, "test")
pdf.save()
assert data.getvalue().startswith(b"%PDF-")

source = Image.new("RGB", (380, 260), "white")
ImageDraw.Draw(source).ellipse((115, 55, 265, 205), fill="red")
result = cutout(source)
assert result.size == source.size
assert result.getpixel((190, 130))[3] > 170
assert result.getpixel((8, 8))[3] < 30
print("Excel, Word, PDF and local cutout checks passed")
