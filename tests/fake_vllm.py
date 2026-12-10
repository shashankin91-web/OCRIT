"""Stand-in for the internal vLLM server (OpenAI-compatible) so the service can be tested offline.
Vision calls return a fixed passbook transcription; Q&A calls answer by keyword lookup in the context."""
import json, re
from fastapi import FastAPI, Request

app = FastAPI()
PASSBOOK = """# STATE BANK OF EXAMPLE
## Savings Account Passbook
Name: Ravi Kumar
Account No: 30251948776
IFSC: SBEX0001234
Branch: MG Road, Pune

| Date | Particulars | Withdrawal | Deposit | Balance |
|---|---|---|---|---|
| 01-04-2026 | Opening balance | - | - | 12,500.00 |
| 05-04-2026 | ATM CASH | 2,000.00 | - | 10,500.00 |"""

def reply(content):
    return {"choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1}}

@app.get("/v1/models")
def models():
    return {"data": [{"id": "fake-qwen"}]}

@app.post("/v1/chat/completions")
async def chat(req: Request):
    body = await req.json()
    msgs = body["messages"]
    system = msgs[0]["content"] if msgs[0]["role"] == "system" else ""
    user = msgs[-1]["content"]
    if isinstance(user, list):
        if any(p.get("type") == "image_url" for p in user) and "OCR engine" in system:
            return reply(PASSBOOK)
        user = " ".join(p.get("text", "") for p in user if p.get("type") == "text")
    if system.startswith("You read a user's request"):
        req_text = user.lower()
        qs = []
        if "account" in req_text:
            qs.append({"question": "What is the account number?", "search_terms": ["Account No", "A/c"]})
        if "france" in req_text:
            qs.append({"question": "What is the capital of France?", "search_terms": ["France"]})
        if "revenue" in req_text:
            qs.append({"question": "What was revenue in chapter 2?", "search_terms": ["Revenue"]})
        if "ifsc" in req_text:
            qs.append({"question": "What is the IFSC code?", "search_terms": ["IFSC"]})
        return reply(json.dumps({"questions": qs}))
    if system.startswith("You answer a question"):
        q = user.rsplit("Question:", 1)[-1].lower()
        lines = re.findall(r"\[p(\d+) L(\d+)\] (.*)", user)
        def find(pat):
            for p, l, t in lines:
                if re.search(pat, t, re.I):
                    return int(p), int(l), t
        if "france" in q:   # a general-knowledge answer with a made-up citation: must be withheld
            return reply(json.dumps({"found": True, "answer": "Paris", "citations": [{"page": 1, "line_start": 1, "line_end": 1, "quote": "Paris is the capital"}]}))
        if "account" in q:
            hit = find(r"Account No")
            if hit:
                return reply(json.dumps({"found": True, "answer": hit[2].split(":")[-1].strip(),
                    "citations": [{"page": hit[0], "line_start": hit[1], "line_end": hit[1], "quote": hit[2]}]}))
        if "ifsc" in q:   # right quote, wrong line number: must be relocated
            hit = find(r"IFSC")
            if hit:
                return reply(json.dumps({"found": True, "answer": "SBEX0001234",
                    "citations": [{"page": hit[0], "line_start": 1, "line_end": 1, "quote": "IFSC: SBEX0001234"}]}))
        if "revenue" in q:
            hit = find(r"Revenue for the year was Rs\. 1250")
            if hit:
                return reply(json.dumps({"found": True, "answer": "Rs. 1250 crore",
                    "citations": [{"page": hit[0], "line_start": hit[1], "line_end": hit[1], "quote": "Revenue for the year was Rs. 1250 crore"}]}))
        return reply(json.dumps({"found": False, "answer": "Not found in the document.", "citations": []}))
    return reply("{}")
