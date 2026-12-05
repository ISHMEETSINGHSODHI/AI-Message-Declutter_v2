"""Fixed reply templates in English, Hindi and Hinglish. No amounts, prices or dates in any of them:
the guard enforces that too. Swap in an LLM later by replacing render() only."""

T = {
 "clarify_task": {
  "en": "Quick check so I get this right: which one do you mean: {options}?",
  "hi": "थोड़ा स्पष्ट कर दीजिए, आपका मतलब इनमें से कौन सा है: {options}?",
  "hinglish": "Thoda clear kar dijiye, aapka matlab inme se kaunsa hai: {options}?"},
 "clarify_invoice": {
  "en": "Which invoice is this about: {options}?",
  "hi": "यह किस इनवॉइस के बारे में है: {options}?",
  "hinglish": "Ye kis invoice ke baare mein hai: {options}?"},
 "ack_queued": {
  "en": "Thanks, noted. {owner} will get back to you shortly.",
  "hi": "धन्यवाद, नोट कर लिया। {owner} जल्द ही आपसे संपर्क करेंगे।",
  "hinglish": "Thanks, note kar liya. {owner} jaldi aapse baat karenge."},
 "ack_payment": {
  "en": "Thanks, I've noted the payment details. {owner} will confirm once it reflects.",
  "hi": "धन्यवाद, पेमेंट की जानकारी नोट कर ली है। रकम दिखने पर {owner} पुष्टि करेंगे।",
  "hinglish": "Thanks, payment ki details note kar li hain. Amount reflect hote hi {owner} confirm karenge."},
 "ack_document": {
  "en": "Noted. {owner} will share the document shortly.",
  "hi": "नोट कर लिया। {owner} जल्द ही दस्तावेज़ भेज देंगे।",
  "hinglish": "Note kar liya. {owner} jaldi document bhej denge."},
 "hold_overdue": {
  "en": "Thanks for reaching out. New work can start once invoice {invoice_id} is cleared; {owner} will follow up with you.",
  "hi": "संपर्क करने के लिए धन्यवाद। इनवॉइस {invoice_id} का भुगतान होने के बाद नया काम शुरू हो सकेगा; {owner} आपसे बात करेंगे।",
  "hinglish": "Thanks for reaching out. Invoice {invoice_id} clear hone ke baad naya kaam start ho sakega; {owner} aapse baat karenge."},
 "hold_unscoped": {
  "en": "Thanks for the details. {owner} will review this and come back to you with scope and timeline.",
  "hi": "जानकारी के लिए धन्यवाद। {owner} इसे देखकर आपको काम और समय-सीमा के बारे में बताएँगे।",
  "hinglish": "Details ke liye thanks. {owner} ise dekhkar aapko scope aur timeline batayenge."},
 "ask_details": {
  "en": "Hi, thanks for reaching out. Could you tell me a little about what you need?",
  "hi": "नमस्ते, संपर्क करने के लिए धन्यवाद। कृपया बताइए कि आपको क्या चाहिए?",
  "hinglish": "Hi, reach out karne ke liye thanks. Aapko kya chahiye, thoda bata dijiye?"},
 "urgent_ack": {
  "en": "Understood, this looks urgent. {owner} has been alerted and will look at it right away.",
  "hi": "समझ गया, यह ज़रूरी लग रहा है। {owner} को सूचित कर दिया है, वे तुरंत देखेंगे।",
  "hinglish": "Samajh gaya, ye urgent lag raha hai. {owner} ko alert kar diya hai, wo turant dekhenge."},
 "busy_callback": {
  "en": "I'm a bit busy right now, will talk to you later.",
  "hi": "अभी थोड़ा व्यस्त हूँ, बाद में बात करता हूँ।",
  "hinglish": "Abhi thoda busy hoon, baad mein baat karta hoon."},
 "invite_holding": {
  "en": "Can't confirm right now, will let you know soon.",
  "hi": "अभी पक्का नहीं कह सकता, जल्दी बताता हूँ।",
  "hinglish": "Abhi confirm nahi kar sakta, jaldi batata hoon."},
}

def render(key: str, lang: str, owner: str, **params) -> str:
    lang = lang if lang in ("en", "hi", "hinglish") else "en"
    return T[key][lang].format(owner=owner, **params)
