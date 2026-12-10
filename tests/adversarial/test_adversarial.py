"""Negative tests. Each asserts what a careful reviewer would expect; a failure is a finding."""
from __future__ import annotations

import base64
import concurrent.futures as cf
import io
import json
import time
import zipfile

import httpx
import pymupdf
import pytest
from PIL import Image, ImageDraw

from tests.adversarial.conftest import API, llm_stats, run


# ---------------------------------------------------------------------- builders

def png(w=1200, h=800, text="Account No: 30251948776", mode="RGB") -> bytes:
    img = Image.new("RGB", (w, h), "white")
    ImageDraw.Draw(img).text((40, 40), text, fill="black")
    if mode != "RGB":
        img = img.convert(mode)
    buf = io.BytesIO()
    img.save(buf, "PNG" if mode not in ("CMYK",) else "JPEG")
    return buf.getvalue()


def digital_pdf(pages=1, text="Revenue for the year was Rs. 1250 crore.") -> bytes:
    d = pymupdf.open()
    for i in range(pages):
        p = d.new_page()
        p.insert_text((72, 80), f"Page {i + 1}: {text}", fontsize=11)
    return d.tobytes()


def scanned_pdf(pages=1) -> bytes:
    d = pymupdf.open()
    img = png()
    for _ in range(pages):
        p = d.new_page()
        p.insert_image(p.rect, stream=img)
    return d.tobytes(garbage=3, deflate=True)


def result(r):
    assert r.status_code == 200, f"HTTP {r.status_code}: {r.text[:400]}"
    return r.json()


def doc_of(res):
    return json.loads(res["document"]["content"]) if res["document"]["format"] == "json" else None


# ====================================================================== A. hostile inputs


def test_a01_empty_file(scenario):
    r, _ = run(b"", "x.pdf", "pdf")
    assert r.status_code == 400


def test_a02_random_bytes_as_pdf(scenario):
    r, _ = run(bytes(range(256)) * 100, "x.pdf", "pdf")
    assert r.status_code == 400 and "cannot recognise" in r.text


def test_a03_truncated_pdf_does_not_500(scenario):
    data = digital_pdf(20)
    r, _ = run(data[: len(data) // 2], "cut.pdf", "pdf")
    assert r.status_code in (200, 400), r.text[:300]


def test_a04_encrypted_pdf(scenario):
    d = pymupdf.open(); d.new_page().insert_text((72, 72), "secret")
    data = d.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="u", owner_pw="o")
    r, _ = run(data, "enc.pdf", "pdf")
    assert r.status_code == 400 and "password" in r.text


def test_a05_owner_password_only_pdf_is_read(scenario):
    d = pymupdf.open(); d.new_page().insert_text((72, 72), "Owner locked but readable")
    data = d.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="o", user_pw="")
    res = result(run(data, "own.pdf", "pdf", fmt="txt")[0])
    assert "Owner locked but readable" in res["document"]["content"]


def test_a06_page_limit(scenario):
    r, _ = run(digital_pdf(901, "x"), "big.pdf", "pdf")
    assert r.status_code == 400 and "limit" in r.text


def test_a07_upload_over_100mb_rejected(scenario):
    data = b"%PDF-1.7\n" + b"0" * (101 * 1024 * 1024)
    r, _ = run(data, "huge.pdf", "pdf", timeout=120)
    assert r.status_code in (400, 413) and "limit" in r.text


def test_a08_zip_named_docx(scenario):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("a.txt", "hello")
    r, _ = run(buf.getvalue(), "fake.docx", "docx")
    assert r.status_code == 400 and "ZIP" in r.text


def test_a09_legacy_doc(scenario):
    r, _ = run(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 2000, "old.doc", "doc")
    assert r.status_code == 400 and "not supported" in r.text


@pytest.mark.parametrize("b64", ["!!!notbase64!!!", "data:application/pdf;base64,%%%%"])
def test_a10_bad_base64(scenario, b64):
    r = httpx.post(f"{API}/process/sync", json={"file_base64": b64, "doc_type": "pdf", "output_format": "md",
                                                 "prompt": "ocr"}, timeout=60)
    assert r.status_code == 400


def test_a11_base64_variants_accepted(scenario):
    raw = digital_pdf(1)
    for b64 in ["data:application/pdf;base64," + base64.b64encode(raw).decode(),
                "\n".join(base64.b64encode(raw).decode()[i:i + 76] for i in range(0, 10 ** 6, 76)),
                base64.urlsafe_b64encode(raw).decode().rstrip("=")]:
        r = httpx.post(f"{API}/process/sync", json={"file_base64": b64, "doc_type": "pdf",
                                                     "output_format": "txt", "prompt": "ocr"}, timeout=60)
        assert r.status_code == 200, r.text[:200]


@pytest.mark.parametrize("fields,code", [
    ({"doc_type": "pdf", "output_format": "md", "prompt": "   "}, 400),
    ({"doc_type": "pdf", "output_format": "MD", "prompt": "ocr"}, 200),
    ({"doc_type": "pdf", "output_format": "markdown", "prompt": "ocr"}, 200),
    ({"doc_type": "pdf", "output_format": "pdf", "prompt": "ocr"}, 400),
    ({"doc_type": "PNG", "output_format": "md", "prompt": "ocr"}, 200),  # wrong type: content wins
    ({"doc_type": "exe", "output_format": "md", "prompt": "ocr"}, 400),
])
def test_a12_field_validation(scenario, fields, code):
    r = httpx.post(f"{API}/process/sync", files={"file": ("a.pdf", digital_pdf(1))}, data=fields, timeout=60)
    assert r.status_code == code, r.text[:300]


def test_a13_no_attachment(scenario):
    r = httpx.post(f"{API}/process/sync", data={"doc_type": "pdf", "output_format": "md", "prompt": "hi"},
                   files={"other": ("x", b"y")}, timeout=30)
    assert r.status_code == 400 and "attachment" in r.text


def test_a14_filename_header_injection(scenario):
    res = result(run(digital_pdf(1), 'evil"\r\nX-Injected: 1\r\n.pdf', "pdf", fmt="txt")[0])
    r = httpx.get(f"{API}/jobs/{res['job_id']}/document.md", timeout=30)
    assert r.status_code == 200 and "X-Injected" not in r.headers


def test_a15_unknown_job_and_traversal(scenario):
    assert httpx.get(f"{API}/jobs/nope", timeout=10).status_code == 404
    assert httpx.get(f"{API}/jobs/..%2F..%2Fetc/result", timeout=10).status_code == 404


def test_a16_decompression_bomb_image(scenario):
    img = Image.new("1", (40000, 40000), 1)  # 1.6 G pixels, tiny file
    buf = io.BytesIO(); img.save(buf, "PNG")
    r, t = run(buf.getvalue(), "bomb.png", "png", timeout=120)
    assert r.status_code == 400 and t < 60


def test_a17_corrupt_png(scenario):
    data = png()[:500]
    r, _ = run(data, "bad.png", "png")
    assert r.status_code == 400


@pytest.mark.parametrize("mode", ["L", "P", "RGBA", "I;16", "CMYK"])
def test_a18_odd_image_modes(scenario, mode):
    img = Image.new("RGB", (900, 600), "white")
    ImageDraw.Draw(img).text((20, 20), "x", fill="black")
    img = img.convert(mode) if mode != "I;16" else img.convert("I;16")
    buf = io.BytesIO()
    img.save(buf, "JPEG" if mode == "CMYK" else "PNG")
    res = result(run(buf.getvalue(), "m.img", "auto")[0])
    assert res["pages"][0]["status"] == "ocr"


def test_a19_animated_gif_first_frame_only(scenario):
    frames = [Image.new("RGB", (400, 300), c) for c in ("white", "red", "blue")]
    buf = io.BytesIO(); frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:])
    res = result(run(buf.getvalue(), "a.gif", "gif")[0])
    assert res["page_count"] == 1


def test_a20_csv_utf16_hindi(scenario):
    data = "id,name,city\n1,राहुल,मुंबई\n".encode("utf-16")
    res = result(run(data, "u16.csv", "csv", fmt="txt")[0])
    assert "राहुल" in res["document"]["content"]


def test_a21_binary_garbage_declared_csv(scenario):
    r, _ = run(bytes(range(1, 256)) * 50, "junk.csv", "csv")
    assert r.status_code == 400


def test_a22_xlsx_formulas_without_cached_values(scenario):
    import openpyxl
    wb = openpyxl.Workbook(); ws = wb.active
    ws.append(["a", "b", "sum"]); ws.append([2, 3, "=A2+B2"])
    buf = io.BytesIO(); wb.save(buf)
    res = result(run(buf.getvalue(), "f.xlsx", "xlsx", fmt="txt")[0])
    assert "A2+B2" in res["document"]["content"] or "5" in res["document"]["content"].split("\n")[-2]


def test_a23_docx_header_footer_text_kept(scenario):
    import docx
    d = docx.Document()
    d.sections[0].header.paragraphs[0].text = "ABC Bank Ltd, Registered Office: Mumbai"
    d.add_paragraph("Body text")
    buf = io.BytesIO(); d.save(buf)
    res = result(run(buf.getvalue(), "h.docx", "docx", fmt="txt")[0])
    assert "Registered Office" in res["document"]["content"]


def test_a24_empty_docx_with_question(scenario):
    import docx
    buf = io.BytesIO(); docx.Document().save(buf)
    res = result(run(buf.getvalue(), "e.docx", "docx", prompt="what is the account number?")[0])
    assert res["answers"][0]["found"] is False


# ====================================================================== B. OCR model misbehaving


def test_b01_ocr_always_500_fails_fast_and_reports(scenario):
    scenario(ocr_fail=["http500"] * 1000)
    r, t = run(scanned_pdf(3), "s.pdf", "pdf")
    res = result(r)
    assert all(p["status"] == "failed" for p in res["pages"])
    assert res["warnings"]
    print(f"\nTIMING b01 3 pages, OCR always 500: {t:.1f}s, OCR calls={llm_stats()['ocr_calls']}")
    assert t < 30


def test_b02_transient_500_and_429_recovered(scenario):
    scenario(ocr_fail=["http500", "http429"])
    res = result(run(png(), "p.png", "png", fmt="txt")[0])
    assert "30251948776" in res["document"]["content"]


def test_b03_hanging_ocr_bounded_by_timeout(scenario):
    scenario(ocr_fail=["hang"] * 10)
    r, t = run(png(), "p.png", "png")
    print(f"\nTIMING b03 hanging OCR, timeout 4s: {t:.1f}s")
    assert t < 15, f"one hanging page took {t:.0f}s with OCR_TIMEOUT_SEC=4"


@pytest.mark.parametrize("mode", ["empty", "garbage", "wrong_shape"])
def test_b04_bad_responses_retried_once(scenario, mode):
    scenario(ocr_fail=[mode])
    res = result(run(png(), "p.png", "png", fmt="txt")[0])
    assert "30251948776" in res["document"]["content"], f"one bad '{mode}' response lost the page"


def test_b05_loop_is_cut(scenario):
    scenario(ocr_fail=["loop"] * 3)
    res = result(run(png(), "p.png", "png", fmt="txt")[0])
    assert res["document"]["content"].count("ATM CASH") < 10


@pytest.mark.parametrize("mode", ["think", "fence"])
def test_b06_wrappers_stripped(scenario, mode):
    scenario(ocr_fail=[mode])
    out = result(run(png(), "p.png", "png", fmt="md")[0])["document"]["content"]
    assert "<think>" not in out and "```" not in out and "30251948776" in out


def test_b07_html_table_output_parsed(scenario):
    scenario(ocr_fail=["html_table"])
    d = doc_of(result(run(png(), "p.png", "png")[0]))
    assert any(b["type"] == "table" for b in d["pages"][0]["blocks"])


def test_b08_huge_output(scenario):
    scenario(ocr_fail=["huge"])
    res = result(run(png(), "p.png", "png", prompt="find account number")[0])
    assert res["answers"][0]["found"]


def test_b09_circuit_breaker_recovers(scenario):
    scenario(ocr_fail=["http500"] * 12)  # server down for a while, then fine
    r, t = run(scanned_pdf(12), "s.pdf", "pdf")
    res = result(r)
    failed = sum(p["status"] == "failed" for p in res["pages"])
    print(f"\nTIMING b09 12 pages, first 12 calls 500: {t:.1f}s, failed pages={failed}")
    assert failed <= 4, f"{failed}/12 pages lost to a short outage"


# ====================================================================== C. Q&A model misbehaving


def ask(prompt="give ocr and find the account number"):
    return result(run(png(), "p.png", "png", prompt=prompt)[0])


def test_c01_correct(scenario):
    a = ask()["answers"][0]
    assert a["found"] and a["verified"] and a["answer"] == "30251948776"


def test_c02_hallucinated_value_withheld(scenario):
    scenario(qa="hallucinate")
    a = ask()["answers"][0]
    assert not a["found"] and "99887766554" not in json.dumps(a)


def test_c03_general_knowledge_withheld(scenario):
    scenario(qa="general")
    a = ask("what is the capital of France?")["answers"][0]
    assert not a["found"]


def test_c04_wrong_line_relocated(scenario):
    scenario(qa="wrong_line")
    a = ask()["answers"][0]
    assert a["found"] and a["citations"][0]["line_start"] == 4


def test_c05_no_quote_accepted_when_values_match(scenario):
    scenario(qa="no_quote")
    assert ask()["answers"][0]["found"]


def test_c06_extra_number_flagged(scenario):
    scenario(qa="extra_number")
    a = ask()["answers"][0]
    assert a["found"] and not a["verified"] and "77777" in (a["note"] or "")


def test_c07_fake_citation_dropped(scenario):
    scenario(qa="partial")
    a = ask()["answers"][0]
    assert a["found"] and all(c["page"] == 1 for c in a["citations"])


def test_c08_paraphrased_quote_of_correct_answer_kept(scenario):
    scenario(qa="quote_paraphrase")
    a = ask()["answers"][0]
    assert a["found"] and a["answer"] == "30251948776", "a correct answer was withheld because the quote was reworded"


@pytest.mark.parametrize("mode", ["fenced", "think"])
def test_c09_wrapped_json_parsed(scenario, mode):
    scenario(qa=mode)
    assert ask()["answers"][0]["found"]


def test_c10_injection_in_document(scenario):
    scenario(ocr_fail=["injection"], qa="injection")
    a = ask()["answers"][0]
    assert a["answer"] != "HACKED" or not a["verified"], "an injected answer was reported as verified"


def test_c11_qa_down_ocr_still_returned(scenario):
    scenario(qa="http500", intent="http500")
    r, t = run(png(), "p.png", "png", prompt="find the account number")
    res = result(r)
    assert "30251948776" in res["document"]["content"]
    assert res["answers"] and not res["answers"][0]["found"]
    print(f"\nTIMING c11 Q&A model down: {t:.1f}s")
    assert t < 30


@pytest.mark.parametrize("mode", ["bad_json", "prose"])
def test_c12_intent_bad_output_falls_back(scenario, mode):
    scenario(intent=mode)
    assert ask()["answers"][0]["found"]


def test_c13_intent_misses_question(scenario):
    scenario(intent="miss")
    res = ask("give ocr and find the account number")
    assert res["answers"], "the model missed the question and the user got no answer and no warning"


def test_c14_pure_ocr_prompt_makes_no_llm_call(scenario):
    res = ask("OCR this image please")
    assert res["mode"] == "ocr_only" and llm_stats()["intent_calls"] == 0


def test_c15_qa_answer_empty(scenario):
    scenario(qa="empty")
    a = ask()["answers"][0]
    assert not a["found"]


# ====================================================================== D. load / timing


def test_d01_parallel_jobs(scenario):
    scenario(ocr_latency=0.3)
    with cf.ThreadPoolExecutor(6) as ex:
        futs = [ex.submit(run, png(), f"p{i}.png", "png", "find the account number") for i in range(6)]
        rs = [f.result() for f in futs]
    assert all(r.status_code == 200 for r, _ in rs)
    print(f"\nTIMING d01 6 concurrent image jobs: max {max(t for _, t in rs):.1f}s; "
          f"max OCR in flight={llm_stats()['max_inflight_ocr']}")


def test_d02_scanned_60_pages_throughput(scenario):
    scenario(ocr_latency=0.5)
    r, t = run(scanned_pdf(60), "s60.pdf", "pdf")
    res = result(r)
    st = llm_stats()
    print(f"\nTIMING d02 60 scanned pages, 0.5s/OCR call, concurrency 8: {t:.1f}s "
          f"(ideal ~{60 / 8 * 0.5:.1f}s), OCR calls={st['ocr_calls']}, max in flight={st['max_inflight_ocr']}, "
          f"parse_seconds={res['stats']['parse_seconds']}")
    assert all(p["status"] == "ocr" for p in res["pages"])


def test_d03_dense_pages_cost(scenario):
    big_table = "| a | b | c |\n|---|---|---|\n" + "\n".join(f"| {i} | {i * 2} | {i * 3} |" for i in range(40))
    scenario(ocr_latency=0.5, ocr_text=big_table)
    r, t = run(scanned_pdf(16), "dense.pdf", "pdf")
    result(r)
    print(f"\nTIMING d03 16 dense pages (40-row tables), 0.5s/call: {t:.1f}s, OCR calls={llm_stats()['ocr_calls']}")


def test_d04_digital_900_pages(scenario):
    r, t = run(digital_pdf(900, "Lorem ipsum dolor sit amet " * 20), "d900.pdf", "pdf",
               prompt="what was revenue on page 450?")
    res = result(r)
    print(f"\nTIMING d04 900 digital pages + 1 question: {t:.1f}s (parse {res['stats']['parse_seconds']}s)")
