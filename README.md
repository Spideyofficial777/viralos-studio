# ViralOS Studio — Advanced Flask + Tailwind Pro Auto-Uploader

A modular, self-hosted **Flask + Tailwind CSS** automation studio for publishing vertical Shorts & Reels to **YouTube Shorts** and **Instagram Reels** with **Google Drive Auto-Sync** and **MailSetu** email alerts.

## Included Pro Features
1. **5-Tab Dark Tailwind CSS Dashboard (`/`)** — Mobile-friendly UI with live KPI strip (Today's Clips vs. Daily Goal of 6, Total Published, Queued/Scheduled, Success Rate, Integration badges).
2. **Dual-Mode Ingestion**:
   - **Mode A (Secret API Trigger)**: `POST /api/trigger` (Drive ID or URL) and `POST /api/upload-file` (direct MP4) protected by `X-API-Secret`.
   - **Mode B (Google Drive Auto-Pull)**: Background watcher on your `Daily Viral Clips` folder (`1uj6Gpt7Eisa6W7SAoTNlt4Qv10MyAtWo`) + 1-click **Sync Drive Now**.
3. **Future Scheduling**: Schedule any clip for a specific future date/time (`scheduled_for_iso`).
4. **Automatic Retries + 1-Click Manual Retry**: Failed uploads retry automatically with exponential backoff; manual retry & delete buttons in the Queue tab.
5. **FFmpeg Pre-Flight Inspection & Auto-Thumbnails**: Automatically reads clip duration and generates preview thumbnails (`/thumbs/<job_id>.jpg`) for the dashboard.
6. **Creator Caption & Hashtag Templates**: Pre-seeded templates for Shreeman Legend Live, CarryisLive, and General Gaming — add/delete custom templates from the UI.
7. **Live Runtime Settings & Audit Logs**: Update Drive Folder ID, poll interval, max retries, and default privacy without redeploying; inspect real-time audit logs.
8. **MailSetu REST API v1 Integration**: Instant email alerts on upload success (with YouTube Shorts URL & IG Reel ID) or failure, plus 1-click **Daily Summary Digest** (`/api/digest`) and **Test Email** (`/api/test-email`).

## Deploy (Render / Railway / Koyeb)
1. Push this folder to a private GitHub repository.
2. Create a new Web Service from the repo (auto-detects `Dockerfile` with FFmpeg + Gunicorn and `render.yaml`).
3. Set the Environment Variables from `.env.example` and open your deployed HTTPS URL.
