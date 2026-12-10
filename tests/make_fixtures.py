"""Builds small sample files of every supported type into tests/fixtures/."""
from pathlib import Path
import csv, io
import pymupdf
from PIL import Image, ImageDraw, ImageFont

OUT = Path(__file__).with_name("fixtures")
OUT.mkdir(exist_ok=True)

def passbook_image() -> Image.Image:
    img = Image.new("RGB", (1200, 800), "white")
    d = ImageDraw.Draw(img)
    try:
        f = ImageFont.truetype("arial.ttf", 34)
    except OSError:
        f = ImageFont.load_default()
    y = 40
    for t in ["STATE BANK OF EXAMPLE", "Savings Account Passbook", "Name: Ravi Kumar",
              "Account No: 30251948776", "IFSC: SBEX0001234", "Branch: MG Road, Pune"]:
        d.text((60, y), t, fill="black", font=f); y += 70
    return img

def main():
    img = passbook_image()
    img.save(OUT / "passbook.png"); img.save(OUT / "passbook.jpg", quality=92)
    img.save(OUT / "multi.tiff", save_all=True, append_images=[img.rotate(0)])

    # digital PDF, 3 pages + 1 scanned (image-only) page
    doc = pymupdf.open()
    for i in range(3):
        p = doc.new_page()
        p.insert_text((72, 80), f"Chapter {i+1}: Annual Results", fontsize=22)
        p.insert_text((72, 130), f"Revenue for the year was Rs. {1000 + i*250} crore.", fontsize=11)
        p.insert_text((72, 150), "• Net profit rose by 12% year on year", fontsize=11)
        p.insert_text((72, 170), f"Loan account number LN-{55500+i} was closed on 31 March 2026.", fontsize=11)
    p = doc.new_page()
    buf = io.BytesIO(); img.save(buf, "PNG")
    p.insert_image(p.rect, stream=buf.getvalue())
    doc.save(OUT / "report.pdf")

    png = io.BytesIO(); img.save(png, "PNG"); png = png.getvalue()

    # scan + scanner's hidden OCR layer with wrong characters (what PyMuPDF would return)
    doc = pymupdf.open(); p = doc.new_page()
    p.insert_image(p.rect, stream=png)
    y = 80
    for t in ["STATE BANK OF EXAMPIE", "Savings Accourt Passbook", "Name: Ravi Kurnar",
              "Accourt N0: 3O25I948776", "IFSC: SBEX0OO1234", "Branch: MG Road, Pune"] * 3:
        p.insert_text((60, y), t, fontsize=11, render_mode=3); y += 30
    doc.save(OUT / "scan_hidden_layer.pdf")

    # digital page with a picture that contains text, between two paragraphs
    doc = pymupdf.open(); p = doc.new_page()
    p.insert_text((72, 80), "Customer onboarding note", fontsize=20)
    p.insert_text((72, 120), "The customer's passbook copy is attached below.", fontsize=11)
    p.insert_image(pymupdf.Rect(72, 140, 520, 440), stream=png)
    p.insert_text((72, 480), "Verified by branch staff on 3 April 2026.", fontsize=11)
    doc.save(OUT / "digital_with_picture.pdf")

    # same small logo on every page: decoration, must not be OCR'd
    doc = pymupdf.open()
    for i in range(4):
        p = doc.new_page()
        p.insert_image(pymupdf.Rect(400, 20, 560, 120), stream=png)
        p.insert_text((72, 200), f"Page {i+1} body text of the circular.", fontsize=11)
    doc.save(OUT / "repeated_logo.pdf")

    import docx
    d = docx.Document()
    d.add_heading("Loan Agreement", 0)
    d.add_heading("1. Parties", 1)
    d.add_paragraph("This agreement is made between ABC Bank and Ravi Kumar.")
    d.add_paragraph("Interest rate is 9.5% per annum", style="List Bullet")
    t = d.add_table(rows=3, cols=2)
    for r, (a, b) in enumerate([("Item", "Value"), ("Principal", "500000"), ("Tenure", "60 months")]):
        t.cell(r, 0).text = a; t.cell(r, 1).text = b
    d.add_page_break()
    d.add_heading("2. Repayment", 1)
    d.add_paragraph("EMI is payable on the 5th of every month.")
    buf = io.BytesIO(); img.save(buf, "PNG"); buf.seek(0)
    d.add_picture(buf)
    d.save(OUT / "agreement.docx")

    from pptx import Presentation
    from pptx.util import Inches
    prs = Presentation()
    s = prs.slides.add_slide(prs.slide_layouts[1])
    s.shapes.title.text = "Q2 Highlights"
    s.placeholders[1].text = "Revenue up 18%\nMargins stable at 22%"
    s.notes_slide.notes_text_frame.text = "Mention the new branch openings."
    s2 = prs.slides.add_slide(prs.slide_layouts[5])
    s2.shapes.title.text = "Branch table"
    tb = s2.shapes.add_table(3, 2, Inches(1), Inches(2), Inches(6), Inches(2)).table
    for r, (a, b) in enumerate([("City", "Branches"), ("Pune", "12"), ("Mumbai", "30")]):
        tb.cell(r, 0).text = a; tb.cell(r, 1).text = b
    prs.save(OUT / "deck.pptx")

    import openpyxl
    wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Txns"
    ws.append(["Date", "Narration", "Debit", "Credit"])
    ws.append(["2026-01-05", "ATM withdrawal", 2000, None])
    ws.append(["2026-01-07", "Salary", None, 85000.5])
    wb.create_sheet("Summary").append(["Closing balance", 123456.75])
    wb.save(OUT / "statement.xlsx")

    with open(OUT / "data.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh); w.writerow(["id", "name", "city"]); w.writerow([1, "Asha", "Delhi"]); w.writerow([2, "राहुल", "मुंबई"])

if __name__ == "__main__":
    main()
