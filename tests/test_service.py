import base64, json
from pathlib import Path
import pytest

FX = Path(__file__).with_name("fixtures")

def post(client, name, doc_type, fmt, prompt, as_json=False):
    data = (FX / name).read_bytes()
    if as_json:
        body = {"file_base64": base64.b64encode(data).decode(), "file_name": name, "doc_type": doc_type,
                "output_format": fmt, "prompt": prompt}
        return client.post("/process/sync", json=body)
    return client.post("/process/sync", files={"file": (name, data)},
                       data={"doc_type": doc_type, "output_format": fmt, "prompt": prompt})

def test_passbook_image_ocr_and_answer(client):
    r = post(client, "passbook.jpg", "jpg", "md", "give ocr and find account number")
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["mode"] == "ocr_and_answer"
    assert "Account No: 30251948776" in res["document"]["content"]
    a = res["answers"][0]
    assert a["found"] and a["verified"] and a["answer"] == "30251948776"
    assert a["citations"][0]["page"] == 1 and a["citations"][0]["line_start"] == 4

def test_base64_json_ocr_only(client):
    r = post(client, "passbook.png", "png", "html", "OCR this image", as_json=True)
    res = r.json()
    assert res["mode"] == "ocr_only" and res["answers"] == []
    assert res["document"]["content"].startswith("<!DOCTYPE html>")
    assert "<table>" in res["document"]["content"]
    for fmt in ("md", "html", "txt", "json"):
        d = client.get(res["downloads"][fmt])
        assert d.status_code == 200 and d.content

def test_general_knowledge_is_refused(client):
    r = post(client, "passbook.png", "png", "txt", "what is the capital of France?")
    a = r.json()["answers"][0]
    assert not a["found"] and a["answer"] == "Not found in the document." and a["citations"] == []

def test_wrong_line_number_is_relocated(client):
    a = post(client, "passbook.png", "png", "md", "what is the IFSC?").json()["answers"][0]
    assert a["found"] and a["citations"][0]["line_start"] == 5

def test_pdf_digital_citation_has_box_and_highlight(client):
    r = post(client, "report.pdf", "pdf", "json", "what was the revenue in chapter 2?")
    res = r.json()
    a = res["answers"][0]
    assert a["found"] and a["citations"][0]["page"] == 2 and a["citations"][0]["bbox"]
    # scanned 4th page was OCR'd
    assert res["pages"][3]["status"] == "ocr"
    c = a["citations"][0]
    img = client.get(f"/jobs/{res['job_id']}/pages/2/image", params={"lines": f"{c['line_start']}-{c['line_end']}"})
    assert img.status_code == 200 and img.headers["X-Highlighted-Lines"] == "1"
    doc = json.loads(res["document"]["content"])
    assert doc["page_count"] == 4

@pytest.mark.parametrize("name,dt", [("agreement.docx", "docx"), ("deck.pptx", "pptx"),
                                     ("statement.xlsx", "xlsx"), ("data.csv", "csv"), ("multi.tiff", "tiff")])
def test_formats(client, name, dt):
    r = post(client, name, dt, "md", "parse")
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["document"]["content"].strip()
    assert res["status"] in ("completed", "completed_with_warnings")

def test_async_job_flow(client):
    data = (FX / "data.csv").read_bytes()
    r = client.post("/process", files={"file": ("data.csv", data)},
                    data={"doc_type": "csv", "output_format": "txt", "prompt": "ocr"})
    assert r.status_code == 202
    jid = r.json()["job_id"]
    import time
    for _ in range(50):
        if client.get(f"/jobs/{jid}").json()["status"] not in ("queued", "running"):
            break
        time.sleep(0.1)
    assert client.get(f"/jobs/{jid}/result").json()["document"]["content"]

@pytest.mark.parametrize("payload,err", [
    ({"doc_type": "pdf", "output_format": "md"}, "missing required"),
    ({"doc_type": "doc", "output_format": "md", "prompt": "x"}, "not supported"),
    ({"doc_type": "pdf", "output_format": "docx", "prompt": "x"}, "output_format"),
])
def test_validation(client, payload, err):
    r = client.post("/process/sync", files={"file": ("x.pdf", (FX / "report.pdf").read_bytes())}, data=payload)
    assert r.status_code == 400 and err in r.text

def test_attachment_required(client):
    r = client.post("/process/sync", json={"doc_type": "pdf", "output_format": "md", "prompt": "hi"})
    assert r.status_code == 400 and "attachment is required" in r.text


def test_hidden_scanner_layer_is_replaced_by_ocr(client):
    res = post(client, "scan_hidden_layer.pdf", "pdf", "txt", "ocr").json()
    page = res["pages"][0]
    assert page["status"] == "ocr" and "hidden OCR text layer" in page["note"]
    text = res["document"]["content"]
    assert "Account No: 30251948776" in text and "Accourt" not in text


def test_picture_text_on_digital_page(client):
    res = post(client, "digital_with_picture.pdf", "pdf", "json", "give ocr and find account number").json()
    doc = json.loads(res["document"]["content"])
    lines = [l["text"] for l in doc["pages"][0]["lines"]]
    # digital text kept, picture text inserted between the paragraphs
    i_before = lines.index("The customer's passbook copy is attached below.")
    i_pic = lines.index("Account No: 30251948776")
    i_after = lines.index("Verified by branch staff on 3 April 2026.")
    assert i_before < i_pic < i_after
    assert any(b["type"] == "image_text" for b in doc["pages"][0]["blocks"])
    a = res["answers"][0]
    assert a["found"] and a["answer"] == "30251948776"
    assert a["citations"][0]["bbox"]  # highlight = the picture's area
    assert res["pages"][0]["source"] == "text"


def test_repeated_logo_not_ocrd(client):
    res = post(client, "repeated_logo.pdf", "pdf", "md", "ocr").json()
    assert res["stats"]["pictures_ocr_requested"] == 0
    assert "STATE BANK" not in res["document"]["content"]


def test_dashboard_served_on_same_port(client):
    r = client.get("/")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    assert "/static/app.js" in r.text
    for f in ("app.js", "app.css"):
        assert client.get(f"/static/{f}").status_code == 200
    assert client.get("/health").status_code == 200  # API still answers on the same port
