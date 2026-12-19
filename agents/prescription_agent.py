import os
import json
import re
from dotenv import load_dotenv
from google import genai
from google.genai import types

load_dotenv()

PROMPT = r"""
آپ طبی نسخے سے معلومات نکالنے والے معاون ہیں۔ نسخے میں جو بات واضح طور پر لکھی ہے صرف وہی نکالیں۔
کسی دوا، خوراک، طاقت، وقت، تشخیص یا ہدایت کا اندازہ ہرگز نہ لگائیں۔
غائب یا غیر واضح معلومات کے لیے null لکھیں۔ غیر واضح حصے unclear_information میں درج کریں۔
جواب valid JSON ہو، وضاحت JSON کے باہر نہ ہو۔ JSON keys انگریزی میں رکھیں۔
جہاں ممکن ہو urdu_summary اور patient_facing_instructions اردو میں لکھیں۔
روزانہ کتنی بار دوا ہے اس سے گھڑی کا وقت خود نہ بنائیں۔ timing صرف تب لکھیں جب نسخے میں واضح ہو۔
یہ ساخت استعمال کریں:
{
 "patient":{"name":null,"age":null,"gender":null,"patient_id":null},
 "doctor":{"name":null,"qualification":null,"registration_number":null},
 "facility":{"name":null,"address":null,"phone":null},
 "prescription":{"date":null,"diagnosis":null,"symptoms":null,"notes":null},
 "medicines":[{
   "medicine_name":null,"strength":null,"dosage":null,"dosage_form":null,
   "route":null,"frequency":null,"duration":null,"timing":null,
   "instructions":null,"quantity":null,"refills":null
 }],
 "allergies":null,
 "follow_up":{"date":null,"instructions":null},
 "unclear_information":[],
 "urdu_summary":null,
 "patient_facing_instructions":null
}
اگر دوا موجود نہ ہو تو medicines خالی فہرست ہو۔
"""

def _client():
    key = os.getenv("GEMINI_API_KEY")
    if not key:
        raise ValueError("GEMINI_API_KEY .env file میں موجود نہیں۔")
    return genai.Client(api_key=key)

def _parse(text):
    raw = (text or "").strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.I)
    if not raw:
        raise ValueError("Gemini نے خالی جواب دیا۔")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        start, end = raw.find("{"), raw.rfind("}")
        if start >= 0 and end > start:
            try:
                data = json.loads(raw[start:end+1])
            except json.JSONDecodeError:
                raise ValueError("AI کا جواب درست JSON نہیں تھا۔ دوبارہ کوشش کریں۔") from exc
        else:
            raise ValueError("AI کا جواب درست JSON نہیں تھا۔") from exc
    if not isinstance(data, dict):
        raise ValueError("AI کے جواب کی ساخت درست نہیں۔")
    data.setdefault("patient", {})
    data.setdefault("doctor", {})
    data.setdefault("facility", {})
    data.setdefault("prescription", {})
    data.setdefault("medicines", [])
    data.setdefault("unclear_information", [])
    return data

def analyze_prescription(image_bytes, mime_type):
    client = _client()
    part = types.Part.from_bytes(data=image_bytes, mime_type=mime_type)
    response = client.models.generate_content(
        model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash"),
        contents=[PROMPT, part]
    )
    return _parse(response.text)

def analyze_prescription_text(text):
    client = _client()
    response = client.models.generate_content(
        model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash"),
        contents=[PROMPT, "Prescription text (may contain OCR errors):\n" + text]
    )
    return _parse(response.text)

def analyze_prescription_pages(page_images):
    """Analyze rendered PDF pages using Gemini vision; no local Tesseract install required."""
    client = _client()
    contents = [PROMPT, "یہ ایک PDF نسخے کے صفحات ہیں۔ تمام صفحات کو ملا کر ایک ہی JSON جواب دیں۔"]
    for page in page_images:
        contents.append(types.Part.from_bytes(data=page, mime_type="image/png"))
    response = client.models.generate_content(
        model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash"),
        contents=contents
    )
    return _parse(response.text)
