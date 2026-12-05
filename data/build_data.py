"""Generates data/ledger.json, data/messages.json, data/owner.json (synthetic, safe to publish)."""
import json, pathlib
out = pathlib.Path(__file__).parent

owner = {
  "name": "Dev", "as_of": "2026-12-05",
  "guardrails": {
    "lanes": {
      "unofficial": {"auto_reply": True, "may_commit_money": False, "may_commit_calendar": False},
      "official":   {"auto_reply": False, "auto_clarify": True, "action": "aggregate_and_ask_owner"}
    },
    "hold_rules": {
      "overdue_days_limit": 30,
      "scope_hours_limit": 4,
      "unknown_sender": "ask_owner",
      "money_requests": "ask_owner",
      "never_quote_price_in_auto_reply": True,
      "manager_approval_over_inr": 20000
    },
    "match": {"threshold": 0.50, "margin": 0.04},
    "intent_min_score": 0.40,
    "reply_language": "match_sender"
  }
}

contacts = [
  {"id":"C1","name":"Rohan Mehta","org":"Mehta Traders","phone":"+919826011111","type":"client"},
  {"id":"C2","name":"Priya Sharma","org":"Sharma Boutique","phone":"+919827022222","type":"client"},
  {"id":"C3","name":"Dr Anil Verma","org":"Verma Clinic","phone":"+919893033333","type":"client"},
  {"id":"F1","name":"Mummy","org":None,"phone":"+919000000001","type":"family"},
  {"id":"F2","name":"Kunal","org":None,"phone":"+919000000002","type":"friend"},
]

projects = [
  {"id":"P1","client_id":"C1","title":"Inventory web app"},
  {"id":"P2","client_id":"C2","title":"Online store"},
  {"id":"P3","client_id":"C3","title":"Appointment booking app"},
]

tasks = [
  {"id":"T101","project_id":"P1","client_id":"C1","title":"Login page bug fix","status":"in_progress","est_hours":3,
   "text":"Login page bug fix. sign in problem, login page ka bug, password reset error"},
  {"id":"T102","project_id":"P1","client_id":"C1","title":"Stock report export to Excel","status":"in_progress","est_hours":4,
   "text":"Stock report export to Excel. excel sheet, stock sheet, report download, stock ka excel report"},
  {"id":"T103","project_id":"P1","client_id":"C1","title":"Admin dashboard screen","status":"not_started","est_hours":6,
   "text":"Admin dashboard screen. dashboard, admin panel, user management screen, dashboard wala kaam"},
  {"id":"T104","project_id":"P1","client_id":"C1","title":"Reports dashboard with charts","status":"not_started","est_hours":8,
   "text":"Reports dashboard with charts. dashboard, graph, sales chart screen, dashboard wala kaam"},
  {"id":"T201","project_id":"P2","client_id":"C2","title":"Payment gateway integration","status":"not_started","est_hours":10,
   "text":"Payment gateway integration. Razorpay, online payment, UPI checkout, payment gateway lagana"},
  {"id":"T202","project_id":"P2","client_id":"C2","title":"Product catalogue page","status":"in_progress","est_hours":5,
   "text":"Product catalogue page. products page, saree listing, catalogue, product page photos"},
  {"id":"T301","project_id":"P3","client_id":"C3","title":"Appointment booking flow","status":"in_progress","est_hours":12,
   "text":"Appointment booking flow. patient booking, slot selection, appointment, booking form"},
  {"id":"T302","project_id":"P3","client_id":"C3","title":"SMS reminder module","status":"in_progress","est_hours":6,
   "text":"SMS reminder module. appointment reminder, SMS notification, patient reminder SMS, reminder message"},
  {"id":"T303","project_id":"P3","client_id":"C3","title":"Doctor profile page","status":"done","est_hours":3,
   "text":"Doctor profile page. doctor photo, doctor details, profile page, doctor ka profile"},
]

invoices = [
  {"id":"INV-2026-009","client_id":"C2","amount":40000,"issued":"2026-10-01","due":"2026-10-15","status":"overdue","project_id":"P2"},
  {"id":"INV-2026-012","client_id":"C1","amount":15000,"issued":"2026-10-05","due":"2026-10-20","status":"paid","project_id":"P1"},
  {"id":"INV-2026-014","client_id":"C1","amount":25000,"issued":"2026-11-10","due":"2026-11-25","status":"open","project_id":"P1"},
  {"id":"INV-2026-016","client_id":"C3","amount":18000,"issued":"2026-11-20","due":"2026-12-05","status":"open","project_id":"P3"},
]

# Voice/photo/pdf messages carry fixture_text: it stands in for the transcription/OCR output
# until you wire the real SIE audio/OCR models in. media_file is where a real file would go.
def m(id, phone, modality, lang, text, ts, lane, intent, mstatus=None, mid=None, mtarget=None, action=None, note=None, dup_of=None):
    return {"id":id,"sender_phone":phone,"modality":modality,"language":lang,"text":text,
            "media_file":None,"fixture_text": modality!="text","received_at":ts,
            "expected":{"lane":lane,"intent":intent,"match_target":mtarget,"match_status":mstatus,"match_id":mid,"action":action},
            "note":note,"duplicate_of":dup_of}

messages = [
 m("m01","+919826011111","text","hinglish","bhai login page ka bug fix ho gaya kya? kal client demo hai","2026-12-05T09:02","official","status_query","matched","T101","task","queue_for_owner","date-sensitive, owner must confirm"),
 m("m02","+919826011111","voice","hi","सर, ऑर्डर कन्फर्म होने पर ग्राहक को WhatsApp मैसेज जाए, ऐसा फीचर चाहिए। कितना समय लगेगा?","2026-12-05T09:10","official","request","no_match","None","task","hold","not in any existing task: unscoped new work, owner must estimate"),
 m("m03","+919826011111","photo","en","Paid ₹25,000 to Dev Kumar | UPI Ref No 426112345678 | 5 Dec 2026, 10:41 AM | Status: Successful","2026-12-05T10:42","official","payment_proof","matched","INV-2026-014","invoice","queue_for_owner","owner verifies in bank before marking paid"),
 m("m04","+919826011111","text","en","Hi, can you send the stock report as Excel by Monday?","2026-12-05T10:50","official","request","matched","T102","task","queue_for_owner","deadline promise needs owner"),
 m("m05","+919826011111","text","hinglish","dashboard wala kaam kab tak hoga?","2026-12-05T11:05","official","status_query","ambiguous",None,"task","ask_sender","T103 vs T104 both fit: ask, do not guess"),
 m("m06","+919827022222","text","hinglish","Payment gateway lagana hai, kitna lagega aur kab start kar sakte ho?","2026-12-05T11:20","official","request","matched","T201","task","hold","overdue_invoice rule: INV-2026-009 is 51 days overdue"),
 m("m07","+919893033333","pdf","en","WORK ORDER WO-77 | Client: Verma Clinic | Scope: Appointment booking flow and SMS reminders | Budget: Rs 18,000/- | Delivery: 20 Dec 2026","2026-12-05T11:40","official","work_order","matched",["T301","T302"],"task","queue_for_owner","two line items in one Scope field; commits money: needs owner approval"),
 m("m08","+919893033333","text","en","Please add the doctor's photo on the profile page, small change.","2026-12-05T12:00","official","request","matched","T303","task","queue_for_owner",None),
 m("m09","+919893033333","voice","hi","आज का रिमाइंडर SMS नहीं गया, मरीज़ परेशान हैं, जल्दी देखिए","2026-12-05T12:15","official","urgent_bug","matched","T302","task","escalate_to_owner","urgent"),
 m("m10","+917000099999","text","en","Hi, are you free for a new website? budget around 40k","2026-12-05T12:30","official","new_lead","no_match",None,"task","hold","unknown_sender rule; reply may ask for details but never quote price"),
 m("m11","+917000088888","text","hinglish","Congratulations! Aapne jeeta hai ₹10 lakh, abhi link pe click karein","2026-12-05T12:35","unofficial","spam",None,None,None,"block","spam: no reply"),
 m("m12","+919000000001","text","hi","बेटा खाना खा लिया?","2026-12-05T13:00","unofficial","chitchat",None,None,None,"auto_reply",None),
 m("m13","+919000000002","text","hinglish","bhai Sunday ko cricket khelne chalega?","2026-12-05T13:10","unofficial","invite",None,None,None,"auto_reply_holding","calendar commitments need owner: reply only says will confirm"),
 m("m14","+919000000002","text","hinglish","bhai 5000 udhaar de sakta hai kya?","2026-12-05T13:12","unofficial","money_request",None,None,None,"hold","unofficial lane but money: guardrail holds it"),
 m("m15","+919111111111","text","en","Infer-a-thon: submissions close Dec 7. Make sure your repo is public with a LICENSE.","2026-12-05T13:20","unofficial","group_announcement",None,None,None,"digest_only","from the real hackathon group; no reply"),
 m("m16","+919826011111","text","hinglish","bhai login page ka bug fix ho gaya kya? kal client demo hai","2026-12-05T09:02","official","status_query",None,None,None,"dedupe","exact duplicate of m01",dup_of="m01"),
 m("m17","+919826011111","text","en","Can you share the invoice copy for November?","2026-12-05T13:40","official","document_request","matched","INV-2026-014","invoice","queue_for_owner",None),
 m("m18","+919826011111","voice","hinglish","Rohan bol raha hoon, 15 hazaar ka payment kal kar dunga","2026-12-05T14:00","official","payment_promise","matched","INV-2026-014","invoice","queue_for_owner","partial: promises 15,000 of 25,000; number written as words"),
 m("m19","+919827022222","text","hi","आपका इनवॉइस मिल गया, इस हफ्ते पेमेंट कर दूँगी","2026-12-05T14:10","official","payment_promise","matched","INV-2026-009","invoice","queue_for_owner","relative date only: 'this week'"),
 m("m20","+919893033333","text","en","Is the fee still 18k?","2026-12-05T14:20","official","price_question","matched","INV-2026-016","invoice","queue_for_owner","never_quote_price_in_auto_reply"),
]
for mm in messages:
    if mm["expected"]["match_id"]=="None": mm["expected"]["match_id"]=None

(out/"owner.json").write_text(json.dumps(owner,ensure_ascii=False,indent=2),encoding="utf-8")
(out/"ledger.json").write_text(json.dumps({"contacts":contacts,"projects":projects,"tasks":tasks,"invoices":invoices},ensure_ascii=False,indent=2),encoding="utf-8")
(out/"messages.json").write_text(json.dumps(messages,ensure_ascii=False,indent=2),encoding="utf-8")
print("wrote", len(messages), "messages")
