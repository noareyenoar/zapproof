# Telegram daily brief and outage alerts

**สถานะ (2026-12-02):** เปลี่ยนตัวกระตุ้นเป็น **Cloud Scheduler → Cloud Run Job** แล้ว
(OPS-1/16) โค้ดและสคริปต์ deploy พร้อม; การ deploy จริงจะทำหลังเจ้าของสร้าง secrets
ใน Secret Manager (ดู [`deploy/telegram/README.md`](../deploy/telegram/README.md))

ระบบส่งข้อความเข้า Telegram สองแบบ:

- **daily** — สรุปสถานะโปรเจกต์วันละครั้ง เวลา 10:30 (Asia/Bangkok)
- **health** — ตรวจ surface สาธารณะทุกชั่วโมง และส่งเตือนเมื่อล้ม

## ทำไมไม่ใช้ GitHub schedule หรือ Apps Script อีก

GitHub Actions `schedule` เป็น best-effort: ระหว่าง 2026-11-25 ถึง 2026-11-26 มี
scheduled run เพียง **2 ครั้งใน ~21 ช่องรายชั่วโมง** และ daily brief ไม่เคยถูกสร้างเลย
แม้ `cron` จะถูกต้อง ต่อมาจึงย้ายไป Google Apps Script แต่ trigger ไม่เคยถูกสร้างจริง
ผลคือไม่มีข้อความถึงเจ้าของเลยทั้งสองทาง

Cloud Scheduler เป็น trigger ที่ถูกจัดการโดย Google: ถ้ารัน จะมี log; ถ้าไม่รัน จะมี
error ให้เห็น — ไม่มี workflow ที่ถูก disable, ไม่มี token ที่หมดอายุ, ไม่มี browser
session ที่หลุด login

```
Cloud Scheduler (Asia/Bangkok 10:30 / UTC :17 ทุกชั่วโมง)
  └─ OAuth ─→ Run Admin API :run
        └─→ Cloud Run Job zapproof-brief-daily | zapproof-brief-health
              └─→ python /app/scripts/telegram_brief.py <mode>
                    ├─ เรียก API/site สาธารณะ (read-only)
                    ├─ ส่ง Telegram ด้วย token จาก Secret Manager
                    └─ health: เก็บ state ที่ /state/health.json (GCS mount)
```

Container ไม่มี repository และไม่มี git history — ข้อความจะบอกว่า
"อ่านประวัติคอมมิตไม่ได้ในรันไทม์นี้" แทนการอ้างว่า "ไม่มีคอมมิตใหม่"

## สิ่งที่ระบบทำ

| โหมด | เวลา | เนื้อหา |
|---|---|---|
| `daily` | **10:30 เวลาไทย** ทุกวัน | สถานะ 4 surface, ตัวเลขผู้เรียกภายนอก, คอมมิต (ถ้าอ่านได้), สรุปภาษาไทยโดย LLM (ไม่เกิน ~700 ตัวอักษร) |
| `health` | **:17 UTC ทุกชั่วโมง** | ตรวจ 4 surface; ล้ม → ส่งทันที; ล้มเหมือนเดิม → เตือนซ้ำทุก 6 ชม.; หาย → ส่ง "กลับมาปกติ" |

Surface ที่ตรวจ:

1. `GET /v1/health` — ต้อง 200, `sellers_indexed` และ `as_of_block` ต้องเป็นจำนวนเต็มบวก
   (endpoint นี้เปิดฐานข้อมูลจริง จึงพิสูจน์ว่า index ยังใช้งานได้)
2. `POST /mcp` initialize — ต้อง 200
3. `GET https://zapproof.web.app/` — ต้อง 200 และมีคำว่า Zapproof
4. `GET https://zapproof.web.app/agents/` — ต้อง 200

**ไม่ probe `/v1/score`** โดยตั้งใจ: metrics นับ score call เป็น external demand และ
ตัวเฝ้าระวังต้องไม่ทำให้ตัวเลขที่ตัวเองรายงานสูงขึ้น การตรวจ `/v1/health` ครอบคลุม
การเปิดฐานข้อมูลและ index ที่ไม่ว่างอยู่แล้ว

state ของ health เก็บใน Cloud Storage bucket `zapproof-brief-state`
(`health.json`) จึงไม่ส่งเตือนซ้ำเมื่อ container ถูกสร้างใหม่

## Secrets — เจ้าของสร้างเองเท่านั้น

| Secret | จำเป็น | ที่มา |
|---|---|---|
| `zapproof-telegram-bot-token` | ใช่ | @BotFather |
| `zapproof-telegram-chat-id` | ใช่ | แชตของเจ้าของกับ bot (`getUpdates`) |
| `zapproof-gemini-api-key` | ไม่ | <https://aistudio.google.com/apikey>; ถ้าไม่มีจะใช้ template |

คำสั่งสร้างอยู่ใน [`deploy/telegram/README.md`](../deploy/telegram/README.md) —
`deploy.sh` จะหยุดถ้า secret ที่จำเป็นยังไม่มี และจะไม่สร้างค่าปลอมให้

> **ห้ามใส่ token หรือ API key ลงในไฟล์ใน repo ทุกกรณี** ถ้าหลุดเข้า git history
> ต้อง revoke ทันที (BotFather `/revoke`; AI Studio ลบ key)

## Deploy

```bash
bash deploy/telegram/deploy.sh                # สร้าง jobs + schedules
RUN_DAILY=1 bash deploy/telegram/deploy.sh    # ส่ง brief จริงหนึ่งครั้งเพื่อยืนยัน
```

สคริปต์สร้าง Cloud Run Job สองตัว, Cloud Scheduler สองตัว, service account
`zapproof-brief@` (secretAccessor เฉพาะ secrets ที่ใช้ + objectAdmin เฉพาะ bucket state)
และ `zapproof-scheduler@` (run.invoker เฉพาะสอง job) — ไม่มี Editor

## ทดสอบในเครื่อง

```bash
uv run python scripts/telegram_brief.py daily --dry-run
uv run python scripts/telegram_brief.py health --dry-run
```

ถ้าจะส่งจริงจากเครื่อง: ตั้ง `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` และ
(ถ้าต้องการ LLM) `GEMINI_API_KEY` ใน environment แล้วรันโดยไม่ใส่ `--dry-run` —
ห้าม commit ค่าเหล่านี้

## หมุนเวียน/เพิกถอน

- Bot token รั่ว: BotFather → `/revoke` → `gcloud secrets versions add ...` เวอร์ชันใหม่
  (job ใช้ `:latest` จึงไม่ต้อง redeploy)
- Gemini key: ลบใน AI Studio แล้วสร้างใหม่ → เพิ่ม secret version ใหม่
- หยุดส่งทั้งหมดชั่วคราว: `gcloud scheduler jobs pause zapproof-brief-daily` และ
  `... zapproof-brief-health` (คำสั่งเต็มใน `deploy/telegram/README.md`)
- ข้อความทุกข้อความถูก redact ค่า secret ก่อนพิมพ์หรือส่ง และ HTTP error รายงานเฉพาะ
  status code ไม่รายงาน URL ที่มี token

## สิ่งที่ระบบนี้ *ไม่* ครอบคลุม

- อันดับ Glama, ความสดของข้อมูล ingestion, การเปลี่ยนแปลงของ settlement หรือ
  security incident ภายใน GCP — เพิ่มได้โดยแก้ `run_checks()` ในสคริปต์
- Cloud Scheduler อาจช้าไปไม่กี่วินาที — ไม่ใช่ real-time pager
- daily brief ไม่มี commit history ใน container; ถ้าต้องการ commits ต้องใช้ GitHub API
  หรือเพิ่มขั้นตอน checkout (ยังไม่ทำ เพราะเพิ่ม token และ surface โดยไม่จำเป็น)
- ตัวเลข usage มาจาก `reports/usage_metrics.json` ที่ bake เข้า image ตอน build —
  เป็น snapshot ไม่ใช่ real-time
