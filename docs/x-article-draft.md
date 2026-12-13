# RAG ne GST ka purana rate kyun diya

Draft for X article — not posted. Numbers from `make eval`
(eval/results-baseline-supersede.json, eval/results-baseline-gst.json,
eval/results-graph.json).

---

September 2025 mein GST ke rate badal gaye. 12% aur 28% wale slab khatam,
ab 5%, 18% aur kuch cheezon par 40%.

Lekin ek baat nahi badli: purane documents kahin nahi gaye. Purani price
list, purana blog, purana CA article — sab jagah purana rate ab bhi likha
hai.

To jab koi normal RAG tool se poochhta hai "cheese par GST kitna hai?",
tool documents mein se wo hissa uthata hai jo sawal se sabse zyada milta
hai. Use ye nahi pata kaunsa document purana hai aur kaunsa naya. Jawab
aata hai: 12%. Galat — September 2025 se cheese 5% par hai — lekin pure
confidence ke saath.

Maine isko measure kiya, guess nahi kiya.

## Number pehle, kahani baad mein

Ek public benchmark hai, Supersede-Bench: 9,852 technical documents,
jismein purane aur naye version dono hain, aur sahi jawab pehle se marked
hai. Test set ke 1,511 sawalon par:

| System | Purana version pehle | Sahi (current) version pehle |
|---|---:|---:|
| Hybrid RAG (BM25 + dense) | 69.2% (1,046/1,511) | 23.8% |
| BM25 RAG | 59.6% (901/1,511) | 26.6% |
| Relevance + recency blend (strong baseline) | 33.6% (507/1,511) | 42.7% |
| Supersede graph (RateProof) | **0.0% (0/1,511)** | **86.2% (1,302/1,511)** |

Recency wala strong baseline bhi har teesre sawal par purana version pehle
rakhta hai. Kyunki date se sort karna aur ye jaanna ki kaunsa document
kisko khatam karta hai — do alag cheezein hain.

GST par bhi wahi test kiya. 178 items, asal notifications, aur corpus
mein jaanbujhkar purane blog aur price-list wale documents bhi daale —
asli duniya mein yahi hota hai. 137 sawalon par plain RAG sirf 51.1%
sahi tha, aur 25.6% baar usne purane document wala rate diya. Graph wala
jawab: 140/140 sahi jawab (3 "depends" cases samet), 0 purane rate.

## Graph karta kya hai

Simple hai. Har item ke saath uska rate juda hai. Jab naya notification
aata hai, purana rate graph mein **retire** ho jata hai — delete nahi
hota, kyunki September se pehle ke invoice par purana rate hi sahi hai.

To tool date ke hisaab se jawab deta hai:
- Invoice 10 September 2025 ka hai → cheese 12%, purana rate, sahi.
- Invoice aaj ka hai → cheese 5%, naya rate, saath mein notification ka
  saboot.

Aur jo rate condition par depend karta hai — jaise apparel, jahan
₹2,500 se neeche 5% aur upar 18% hai — wahan tool andaza nahi lagata.
Wo bolta hai: depends, condition batao.

## Imaandari wali baatein

- Supersede-Bench ek hi author ka benchmark hai, peer-reviewed nahi hai,
  aur documents ke sirf title/abstract hain, pura text nahi. Number ke
  saath ye caveat hamesha chalega.
- GST wala test mera apna held-out set hai, official benchmark nahi.
  Slice 178 items ka hai, poori HSN list nahi.
- Bina LLM ke text extraction se rate relations nahi bane — ye bhi
  measure karke report kiya hai, chhupaya nahi. Rate facts notification
  passages ke deterministic parse se aaye (parser precision/recall 1.0
  in taiyaar passages par hai, raw CBIC PDF par nahi — ye farak saaf
  likha hai).
- Ye tool tax advice nahi hai. Billing badalne se pehle current
  notification aur apne CA se verify karo.

Saare number `make eval` chalane se dobara nikalte hain. Demo to koi bhi
de deta hai. Prove karke dikhana tha.

— Aayushi
