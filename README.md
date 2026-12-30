# Telegram Channel Manager Bot (aiogram v3 — Bot API Only)

A clean, modular Python bot for managing and publishing to a Telegram channel using the **official Telegram Bot API** via `aiogram` v3. No Telethon or userbot session is required.

---

## Project Structure

| File | Purpose |
| --- | --- |
| `config.py` | Loads environment variables (with `.env` support) into an immutable `Config` object with safe defaults. |
| `.env.example` | Template for all required and optional environment variables. |
| `requirements.txt` | Python dependencies (`aiogram>=3.0`, `python-dotenv`). |
| `cleaner.py` | Strips URLs (`http://`, `https://`, `t.me/...`, `telegram.me/...`) and `@mentions`, normalizes whitespace/blank lines, applies optional header/footer templates, and validates button URLs and Telegram length limits. |
| `db.py` | SQLite persistence layer (`channel_bot.db`) managing `settings`, `buttons`, `posts`, and an auxiliary `post_messages` table for media-group lifecycle tracking. |
| `bot.py` | Main `aiogram` v3 bot with admin-only middleware, dynamic button management, template controls, debounced media-group publishing, and post edit/refresh/delete commands. |

---

## 1. Setup via BotFather

1. Open Telegram and start a chat with **@BotFather**.
2. Send `/newbot`, choose a display name and a username ending in `bot`.
3. Copy the generated `BOT_TOKEN` (keep it secret — never commit `.env` to Git).
4. *(Optional)* Use `/setdescription`, `/setabouttext`, and `/setcommands` in BotFather to configure the command menu:
   ```text
   start - القائمة الرئيسية | Main menu
   help - المساعدة | Help
   setchannel - تحديد القناة | Set target channel
   addbtn - إضافة زر رابط | Add inline URL button
   btns - عرض الأزرار | List buttons
   delbtn - حذف زر | Delete button
   template - إعدادات القالب | Header/footer templates
   posts - أحدث المنشورات | List recent tracked posts
   editcaption - تعديل نص/وصف منشور | Edit caption/text
   scanarchive - فحص وتنظيف أرشيف القناة | Scan & clean archive (albums supported)
   editarchive - مرادف لأمر scanarchive | Alias for scanarchive
   refreshbtns - تحديث أزرار منشور | Refresh inline buttons
   delpost - حذف منشور | Delete post
   cancel - إلغاء العملية الحالية | Cancel current action
   ```

## 2. Channel Admin Permissions

Add your bot as an **Administrator** of the target channel with these permissions enabled:
- **Post Messages** (required to publish posts & companion button messages)
- **Edit Messages** (required for `/editcaption` and `/refreshbtns`)
- **Delete Messages** (required for `/delpost`)

To find your numeric `ADMIN_IDS`, message a bot like `@userinfobot` or inspect your own `from_user.id`.  
To find a private channel's numeric ID (`-100...`), forward any message from the channel to `@userinfobot` / `@RawDataBot` or use `@channel_username` for public channels.

---

## 3. Installation & Configuration

### Windows PowerShell
```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
# Edit .env and fill in BOT_TOKEN, ADMIN_IDS, DEFAULT_CHANNEL_ID, etc.
```

### Linux / macOS
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Edit .env and fill in BOT_TOKEN, ADMIN_IDS, DEFAULT_CHANNEL_ID, etc.
```

### Run the Bot
```powershell
python bot.py
```

---

## 4. Bot Commands

| Command | Description |
| --- | --- |
| `/start`, `/help` | Shows help instructions, status summary, and inline control menu. |
| `/setchannel <id>` | Switches active target channel (`@username` or `-100...`) and checks admin permissions. |
| `/addbtn <label \| url> [\| row]` | Adds an inline URL button (`http://`, `https://`, or `t.me/...`, normalized to `https://`). Optional 3rd field sets `row_order` to group buttons side-by-side. |
| `/btns` | Lists all buttons with IDs, row numbers, and quick-delete inline actions. |
| `/delbtn <id>` | Deletes a button by its numeric ID. |
| `/template` | Views header, footer, and companion text templates. Supports `/template header <text>`, `/template footer <text>`, `/template companion <text>`, and `/template clear header\|footer\|all`. |
| `/posts [limit]` | Lists recent tracked posts (`post_key`, `message_id`, preview snippet). |
| `/editcaption <key> <new_text>` | Cleans the new text with templates, checks Telegram length limits, and updates the channel post. |
| `/scanarchive` *(alias `/editarchive`)* | Two-phase FSM workflow backed by SQLite `archive_items` & `archive_jobs` (supports 2,000+ posts up to 10,000 with chunked checkpoints & **Resume**): treats photos, videos, and captioned album items as first-class editable candidates (keeping `album_member` only for captionless items whose no-op `edit_message_reply_markup` probe is explicitly rejected). On **"بدء التعديل"**, tries `edit_message_caption` first and falls back to `edit_message_reply_markup` on `MESSAGE_NOT_MODIFIED` or empty caption, reporting `edited`, `markup_only_edited`, `unchanged`, `missing`, and `unsupported` (with sample IDs & exact error reasons). |
| `/refreshbtns <key>` | Applies current DB buttons to an existing post (or to its companion message for media groups). |
| `/delpost <key>` | Deletes the post (all album items + companion message if applicable) from the channel and DB. |
| `/cancel` | Cancels an active interactive command (such as `/editarchive`). |

### Publishing from Private Chat
Send any of the following directly to the bot in a private chat (from an `ADMIN_IDS` account):
- Plain text message
- Single photo, video, document, or audio (with optional caption)
- **Media group / Album (`media_group_id`)** — buffered briefly (`MEDIA_GROUP_DEBOUNCE_SECONDS`, default `1.2s`), sorted by `message_id`, cleaned, and published as a single album.

---

## 5. Known Telegram Bot API Limitations

1. **No inline buttons on media groups (`sendMediaGroup`):** Telegram's Bot API does not allow `reply_markup` on albums. When buttons exist in the database, this bot sends a **companion message** right below the album (linked via reply when allowed) containing your configured inline buttons and tracks it for `/refreshbtns` and `/delpost`.
2. **Media group mixing rules:** Photos and videos can be combined in one album (up to 10 items), while documents and audio files cannot be mixed with photos/videos.
3. **Character limits:** Plain text messages allow up to **4,096 characters**; media captions allow up to **1,024 characters**.
4. **Tracked posts only:** Bots cannot browse full channel history; `/posts`, `/editcaption`, `/refreshbtns`, and `/delpost` operate on posts published and recorded by this bot.
5. **Edit window:** Older messages or messages sent outside the bot may be rejected by Telegram with *"message can't be edited"*.
6. **File sizes:** Forwarding/republishing uses Telegram `file_id`, avoiding re-uploading. Direct uploads via Bot API are capped by Telegram's standard limits (20 MB download / 50 MB upload unless using a local Bot API server).

---

## 6. Verification & Smoke Test

Compile-check all Python modules:
```powershell
python -m py_compile config.py cleaner.py db.py bot.py
```

Run a quick offline smoke test (does not require a real `BOT_TOKEN` or network):
```powershell
python -c "from config import load_config; from cleaner import clean_text, validate_button_url; from db import Database; cfg = load_config({'ADMIN_IDS': '123,456', 'DEFAULT_CHANNEL_ID': '@test'}, load_env_file=False); assert cfg.is_admin(123) and not cfg.is_admin(999); assert clean_text('Hello @spam https://example.com t.me/foo\n\n\nworld', footer='Footer') == 'Hello\n\nworld\n\nFooter'; assert validate_button_url('t.me/mychannel') == 'https://t.me/mychannel'; db = Database(':memory:'); db.init_db(default_channel_id='@test', default_sub_text='Sub', default_sub_url='t.me/test'); assert len(db.list_buttons()) == 1; p = db.record_post(channel_id='@test', message_id=10, is_media=False, caption='hi'); assert db.get_post(p.post_key).message_id == 10; db.close(); print('SMOKE TEST PASSED')"
```
