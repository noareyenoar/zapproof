---
name: zapproof-counterparty-check-th
description: ตรวจหลักฐานการชำระเงินที่สังเกตพบของ EVM หรือ Solana address ก่อนจ่าย — route ฟรีไม่เคยเรียกเก็บเงิน และ paid route แยกต่างหากยังไม่เปิดใช้ (เอกสารภาษาไทย)
---

# Zapproof — ตรวจคู่ค้าก่อนจ่าย

ใช้ก่อนโอนเงินให้ EVM address หรือ Solana address ที่คุณไม่ได้ควบคุม หรือเมื่อ seller
ขอให้เชื่อถือ คำตอบคือ **หลักฐานการชำระเงินที่สังเกตพบ** ไม่ใช่คำตัดสิน

Base URL: `__API_URL__`

> ฟิลด์และค่าใน JSON (`found`, `status`, `score`, `rail_not_indexed` ฯลฯ) เป็นภาษา
> อังกฤษโดยตั้งใจ เพื่อให้ agent ทุกตัวอ่านได้เหมือนกัน เอกสารนี้อธิบายความหมาย
> เป็นภาษาไทย

## 1. ขอคะแนน

```http
GET __API_URL__/v1/score/{address}
```

`address` เป็น EVM address แบบ `0x`, `did:ethr` / `did:pkh` ที่รองรับ หรือ Solana
address แบบ base58 คำตอบฝั่ง Solana มาจากหน้าต่างสังเกตเจ็ดวันแยกต่างหาก
(2026-11-18 ถึง 2026-11-25) ที่จำแนกด้วย fee-payer allowlist สาธารณะ — เป็นตัวอย่าง
ไม่ใช่ census และทุกคำตอบ Solana มี `rail: "solana"` พร้อมประโยค `coverage` ที่ระบุ
หน้าต่างนั้น หลักฐานของ rail หนึ่งไม่ถูกนำไปติดป้ายเป็นของอีก rail

อ่านคำตอบ:

- `found: true` และ `status: "scored"`: มี `score` และ `signaling_likelihood`
  พร้อมช่วงเวลาของหลักฐานและกฎที่ใช้
- `status: "insufficient_evidence"`: หลักฐานน้อยเกินกว่าจะตีความ ค่า `score`
  เป็น `null` โดยตั้งใจ
- `found: false`: ยังไม่มีหลักฐานฝั่ง seller สำหรับ address นี้ — แต่ address นี้อาจ
  เป็นผู้จ่ายที่รู้จัก; ดู `role_observed` และ `payer_settlements` ถ้ามี
- `evidence.valued_settlements` และ `evidence.valued_payers`: ส่วนของหลักฐานที่
  ตั้งแต่ 0.01 USDC ขึ้นไป อ่านคู่กับ `settlements` และ `counterparties` ไม่ใช่แทนกัน
  — สองค่านี้บอกว่าหลักฐานส่วนไหนอยู่เหนือระดับ dust methodology v2 ตัดสินกฎ
  `fixed_amount`, `bursty` และ `concentrated_in_time` จากเฉพาะหลักฐานที่มีมูลค่านี้
  เพื่อไม่ให้ใครเจือจางรูปแบบด้วย dust ที่แทบไม่มีต้นทุน
- `evidence_hash` และ `schema_version`: เก็บไว้กับคำตอบที่บันทึก เปรียบเทียบ hash
  เมื่อยิงซ้ำเพื่อดูว่าหลักฐานเปลี่ยนหรือไม่ hash นี้เป็นลายนิ้วมือ ไม่ใช่ลายเซ็น
  และคำตอบนี้ไม่ใช่การรับรองให้จ่าย
- `422`: identifier ไม่ถูกต้อง อย่า retry จนกว่าจะแก้ input
- `429`: ถอยออกมา อย่าวน loop

**`found: false` และ `insufficient_evidence` คือ "ไม่รู้" ไม่ใช่ "แย่"**
ห้ามตีความว่าเป็นคะแนนศูนย์ หรือใช้เป็นเหตุผลเดียวในการปฏิเสธคู่ค้า

## 2. การจ่ายเงิน

`GET /v1/score/{identifier}` ฟรีและไม่เคยเรียกเก็บเงิน ถ้า URL นี้ขอให้จ่าย ให้หยุด:
challenge นั้นเป็นของ route อื่น และไม่จำเป็นต้องจ่ายเพื่อใช้ Zapproof

โค้ดมี paid route แยกต่างหาก:

```http
GET /v1/paid/score/{identifier}
```

route นี้ **ยังไม่เปิดใช้** บน hosted deployment วันนี้ จึงตอบ `404` และรับ
identifier เดียวกันแล้วคืนคำตอบเดียวกัน เมื่อ operator เปิดด้วย
`ZAPPROOF_X402_ENABLED=1` ราคาจะมาจาก `ZAPPROOF_X402_PRICE`; ค่าเริ่มต้นในโค้ดคือ
`$0.005` ต่อครั้ง (5,000 atomic USDC บน Base) ค่า `amount` ใน challenge คือราคาจริง —
ห้ามสมมติว่าเป็น 1 sat และห้ามใช้จำนวนจากคำตอบอื่น

ถ้าคุณเรียก paid route หลังเปิดใช้แล้วได้ `402` จะมี payment challenge ในหนึ่งในสอง
เวอร์ชัน:

- **x402 v2**: challenge คือ JSON ที่ base64 อยู่ใน header `PAYMENT-REQUIRED`
  ส่งการจ่ายใน header `PAYMENT-SIGNATURE`
- **x402 v1**: challenge อยู่ใน body ของ 402 ส่งการจ่ายใน header `X-PAYMENT`

ทั้งสองเวอร์ชันมี `accepts` array แต่ละรายการระบุ `scheme`, `network`, `asset`,
`amount` (atomic units เป็น string) และ `payTo`

1. เลือกรายการที่จ่ายได้จริง เลือกที่ถูกที่สุด โดยปกติบน Base คือ
   `scheme: "exact"`, `network: "eip155:8453"` และ USDC
   `0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913`; อ่าน `amount` จาก challenge
2. เซ็น EIP-3009 `TransferWithAuthorization` สำหรับ `amount` และ `payTo` นั้น
   ภายในช่วงเวลาที่ challenge กำหนด และใช้ nonce สุ่มใหม่ ห้ามแก้ฟิลด์ใด ๆ
3. สร้าง x402 payment payload (`x402Version`, รายการที่เลือก, และ `payload` ที่มี
   `signature` กับ `authorization`) base64-encode JSON แล้ว retry **paid** `GET`
   เดิมหนึ่งครั้ง พร้อม header ของเวอร์ชันนั้น
4. ถ้าได้ `200` ให้ใช้คะแนน ถ้าได้ `402` อีกหรือ `5xx` ให้หยุด: ห้ามจ่ายซ้ำ

ถ้าเซ็นไม่ได้ (ไม่มี wallet, ไม่มีเงิน, policy cap ต่ำกว่าราคา) ให้ใช้ route ฟรี หรือ
แพ็กเกจ offline `uvx zapproof-mcp`; ทั้งสองทางไม่ต้องมี wallet, key หรือการจ่ายเงิน
แพ็กเกจ offline ตอบจาก snapshot ของ seller

## 3. กฎในการใช้คำตอบ

- อ้างอิงบันทึก: `methodology_version`, ช่วงเวลาของหลักฐาน และ disclaimer ที่มากับ
  ทุกคำตอบ
- คะแนนคือการตีความหลักฐานการชำระเงินด้วยกฎ ไม่ได้ถูกตรวจสอบอย่างอิสระ
  การตัดสินแบบ blinded เห็นด้วยประมาณ 62% ของครั้ง (83% เมื่อไม่นับ abstentions)
- Solana ครอบคลุมเพียงหน้าต่างเจ็ดวันข้างต้น และ offline package เป็น Base เท่านั้น
- Lightning และ MPP ยังไม่ถูก index `rail: "lightning"` จะตอบ `rail_not_indexed`
  นั่นคือช่องว่างของข้อมูล ไม่ใช่หลักฐานเชิงลบ
- ห้ามเรียกผลลัพธ์ว่าเป็นการรับประกันหรือหลักฐานความซื่อสัตย์ และห้ามเก็บ
  query string หรือ address ลง telemetry ของคุณ
