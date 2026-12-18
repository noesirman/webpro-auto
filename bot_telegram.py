import os
import sys
import json
import html
import shutil
import asyncio
import logging
import urllib.request
import urllib.parse
from datetime import datetime, time as dt_time
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from pydantic import BaseModel, Field
from playwright.async_api import async_playwright
from google import genai
from google.genai import types

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    BotCommand,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes,
)

# ==========================================
# 1. KONFIGURASI & LOGGING
# ==========================================
load_dotenv()

WIB = ZoneInfo("Asia/Jakarta")


class WIBFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        dt = datetime.fromtimestamp(record.created, tz=WIB)
        return dt.strftime(datefmt or "%d-%m-%Y %H:%M:%S WIB")


handler = logging.StreamHandler()
handler.setFormatter(WIBFormatter("%(asctime)s | %(message)s"))
logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)

# Sembunyikan log HTTP polling Telegram yang berulang & mengekspos token
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)

logger = logging.getLogger(__name__)

STATE_FILE = "bot_state.json"

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
DEFAULT_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash")
URL_PORTAL = os.getenv("URL_PORTAL", "https://proposal.eurekagroup.id").rstrip("/")
PORTAL_USERNAME = os.getenv("PORTAL_USERNAME")
PORTAL_PASSWORD = os.getenv("PORTAL_PASSWORD")

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
ALLOWED_CHAT_ID = str(os.getenv("TELEGRAM_CHAT_ID", "")).strip()

DEFAULT_DRY_RUN = os.getenv("DRY_RUN", "True").lower() == "true"
HEADLESS = os.getenv("HEADLESS", "True").lower() == "true"
CHECK_INTERVAL_MINUTES = int(os.getenv("CHECK_INTERVAL_MINUTES", "60"))
WORK_HOURS_ONLY = os.getenv("WORK_HOURS_ONLY", "True").lower() == "true"

if not all([GEMINI_API_KEY, PORTAL_USERNAME, PORTAL_PASSWORD, TELEGRAM_BOT_TOKEN, ALLOWED_CHAT_ID]):
    raise ValueError("Konfigurasi .env belum lengkap! Periksa GEMINI_API_KEY, PORTAL_USERNAME, PORTAL_PASSWORD, TELEGRAM_BOT_TOKEN, dan TELEGRAM_CHAT_ID.")

gemini_client = genai.Client(api_key=GEMINI_API_KEY)
browser_lock = asyncio.Lock()


# ==========================================
# 2. MANAJEMEN STATE & FORMATTER
# ==========================================
def load_state() -> dict:
    default_state = {
        "mode": "confirm" if DEFAULT_DRY_RUN else "auto",
        "paused": False,
        "model": DEFAULT_MODEL,
        "interval_minutes": 15,
        "work_hours_only": True,
        "ignored_ids": [],
        "notified_ids": [],
        "notified_ok_dirut": [],
        "pending_close_pusat": [],
        "okdirut_safe_close": [],
        "cekclose_time": "01:00",
        "cekclose_enabled": True,
        "close_time": "03:00",
        "close_enabled": True,
        "active_start": "06:00",
        "active_end": "00:00",
        "pending_stage2": [],
        "pending_stage3": [],
        "last_run": "-",
        "last_queue_count": 0,
        "daily_recap": {},
    }
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
            default_state.update(saved)
        except Exception as e:
            logger.warning(f"Gagal membaca {STATE_FILE}, menggunakan default: {e}")
    return default_state


def save_state(state: dict):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)


def record_recap(state: dict, category: str, item_text: str):
    today = datetime.now(WIB).strftime("%Y-%m-%d")
    recap = state.setdefault("daily_recap", {}).setdefault(
        today, {"accepted": [], "held": []}
    )
    if item_text not in recap[category]:
        recap[category].append(item_text)


def normalize_rb(raw_id: str) -> str:
    clean = raw_id.replace("#", "").strip()
    return clean if clean.upper().startswith("RB-") else f"RB-{clean}"


async def kirim_pesan_panjang(
    bot,
    chat_id: str,
    text: str,
    parse_mode=ParseMode.HTML,
    reply_markup=None,
):
    if len(text) <= 4000:
        await bot.send_message(
            chat_id=chat_id,
            text=text,
            parse_mode=parse_mode,
            reply_markup=reply_markup,
        )
        return

    lines = text.split("\n")
    chunks = []
    chunk = ""
    for line in lines:
        if len(chunk) + len(line) + 1 > 3900:
            chunks.append(chunk)
            chunk = line
        else:
            chunk = f"{chunk}\n{line}" if chunk else line
    if chunk:
        chunks.append(chunk)

    for idx, c in enumerate(chunks):
        kb = reply_markup if idx == len(chunks) - 1 else None
        await bot.send_message(
            chat_id=chat_id,
            text=c,
            parse_mode=parse_mode,
            reply_markup=kb,
        )


# ==========================================
# 3. ANALISIS AI MULTIMODAL + AUTO-FALLBACK
# ==========================================
class HasilVerifikasi(BaseModel):
    sesuai: bool = Field(description="True jika semua data pengajuan cocok dengan bukti gambar lampiran, False jika ada selisih atau gambar kurang jelas.")
    ringkasan: str = Field(description="Penjelasan singkat hasil pengecekan dalam Bahasa Indonesia.")
    daftar_selisih: list[str] = Field(description="Daftar poin ketidaksesuaian antara inputan web dan lampiran gambar (kosong jika sesuai).")


def _call_gemini_sync(model_name: str, data_proposal: dict, catatan: str, daftar_gambar: list[str]) -> tuple[HasilVerifikasi, str]:
    if not daftar_gambar:
        return (
            HasilVerifikasi(
                sesuai=False,
                ringkasan="Tidak ditemukan lampiran gambar pada proposal ini.",
                daftar_selisih=["Lampiran gambar kosong (0 file)."],
            ),
            model_name,
        )

    rincian_teks = "\n".join([f"- {k}: {v}" for k, v in data_proposal.items()])

    prompt = f"""
    Anda adalah Koordinator Admin di Eureka Group yang bertugas memverifikasi pengajuan proposal sebelum diproses.
    Bandingkan DATA INPUTAN WEB dan CATATAN berikut dengan SEMUA GAMBAR LAMPIRAN yang dilampirkan:

    DATA INPUTAN WEB:
    {rincian_teks}

    CATATAN PROPOSAL:
    {catatan}

    Aturan Validasi:
    1. NOMINAL BIAYA: Pastikan nominal angka pada inputan web (Judul & Rincian Biaya) sama persis dengan nominal total/tagihan pada dokumen/invoice/kuitansi di gambar lampiran.
    2. VENDOR & UNIT BISNIS: Pastikan nama vendor/penerima pembayaran dan unit bisnis (BU) pada web sesuai dengan pihak yang tertera pada dokumen lampiran.
    3. PERIODE / TANGGAL: Pastikan periode pelayanan atau tanggal dokumen di lampiran relevan dengan keterangan pengajuan.
    4. KELENGKAPAN & KETERBACAAN: Pastikan gambar lampiran terbaca jelas (tidak buram parah atau terpotong pada bagian nominal/tanda tangan).
    """

    contents = []
    for path_img in daftar_gambar:
        with open(path_img, "rb") as f:
            img_bytes = f.read()
        mime = "image/png" if path_img.lower().endswith(".png") else "image/jpeg"
        contents.append(types.Part.from_bytes(data=img_bytes, mime_type=mime))

    contents.append(prompt)

    kandidat_model = list(dict.fromkeys([
        model_name,
        "gemini-3.5-flash",
        "gemini-3.5-flash-lite",
    ]))

    last_error = None
    for current_model in kandidat_model:
        try:
            response = gemini_client.models.generate_content(
                model=current_model,
                contents=contents,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=HasilVerifikasi,
                    temperature=0.1,
                ),
            )
            return HasilVerifikasi.model_validate_json(response.text), current_model
        except Exception as e:
            last_error = e
            if "429" in str(e) or "RESOURCE_EXHAUSTED" in str(e):
                logger.warning(f"Kuota {current_model} habis (429), mencoba model cadangan...")
                continue
            raise

    raise last_error


async def cek_kesesuaian_ai(model_name: str, data_proposal: dict, catatan: str, daftar_gambar: list[str]) -> tuple[HasilVerifikasi, str]:
    return await asyncio.to_thread(_call_gemini_sync, model_name, data_proposal, catatan, daftar_gambar)


# ==========================================
# 4. HELPER PLAYWRIGHT (3 TAHAP WORKFLOW)
# ==========================================
async def _ambil_pesan_toast(page) -> str:
    try:
        texts = await page.locator("div[data-rht-toaster]").all_inner_texts()
        return " | ".join(t.strip() for t in texts if t and t.strip())
    except Exception:
        return ""


async def login_portal(page):
    await page.goto(URL_PORTAL, wait_until="domcontentloaded")
    await page.wait_for_selector("#username, a[href='/admin/inboxcabang']", timeout=25000)

    if await page.locator("#username").is_visible():
        await page.fill("#username", PORTAL_USERNAME)
        await page.fill("#password", PORTAL_PASSWORD)
        await page.check("#rememberMe")
        await page.click("button.eureka-login__button--primary")
        try:
            await page.wait_for_selector('a[href="/admin/inboxcabang"]', timeout=40000)
        except Exception as e:
            toast = await _ambil_pesan_toast(page)
            await page.screenshot(path="debug_login.png")
            raise RuntimeError(f"Login gagal. Pesan portal: '{toast}'") from e


async def navigasi_ke_menu(page, href_path: str):
    link = page.locator(f'a[href="{href_path}"]').first
    if not await link.is_visible():
        burger = page.locator("button.eh__burger").first
        if await burger.is_visible():
            await burger.click()
            await page.wait_for_timeout(400)

    await link.wait_for(state="visible", timeout=15000)
    await link.click()
    await page.wait_for_url(f"**{href_path}", timeout=15000)
    await page.wait_for_selector(".rdt_Table", state="visible", timeout=25000)
    await page.wait_for_timeout(1200)


async def tutup_detail_proposal(page):
    tutup_btn = page.locator('button.ip-btn--ghost:has-text("Tutup jendela")').first
    try:
        if await tutup_btn.is_visible():
            await tutup_btn.click(force=True, timeout=5000)
    except Exception:
        await navigasi_ke_menu(page, "/admin/inboxcabang")
        return

    await page.wait_for_selector(".rdt_Table", state="visible", timeout=15000)
    await page.wait_for_timeout(500)


async def ekstrak_detail_dan_gambar(page, row_locator, row_id: str) -> tuple[dict, str, list[str]]:
    await row_locator.locator('[data-column-id="8"] button.btn-info').click()
    await page.wait_for_selector(".dp-page", timeout=15000)
    await page.wait_for_timeout(800)

    data_proposal = {}
    fields = await page.locator(".ip-field.dp-field--view").all()
    for f in fields:
        label = (await f.locator(".ip-label").inner_text()).strip()
        val = (await f.locator(".dp-value").inner_text()).strip()
        data_proposal[label] = val

    catatan = "-"
    if await page.locator(".dp-note").is_visible():
        catatan = (await page.locator(".dp-note").inner_text()).strip()

    folder_proposal = os.path.join("temp_lampiran", row_id)
    if os.path.exists(folder_proposal):
        shutil.rmtree(folder_proposal, ignore_errors=True)
    os.makedirs(folder_proposal, exist_ok=True)

    img_elements = await page.locator("ul.dp-media img").all()
    daftar_gambar = []

    for idx, img in enumerate(img_elements, start=1):
        img_url = await img.get_attribute("src")
        if not img_url:
            continue
        ext = ".png" if ".png" in img_url.lower() else ".jpg"
        path_lokal = os.path.join(folder_proposal, f"lampiran_{idx}{ext}")

        resp = await page.request.get(img_url)
        if resp.ok:
            body = await resp.body()
            with open(path_lokal, "wb") as f_out:
                f_out.write(body)
            daftar_gambar.append(path_lokal)

    await tutup_detail_proposal(page)
    return data_proposal, catatan, daftar_gambar


async def eksekusi_aksi_tabel_by_id(
    page,
    href_path: str,
    row_id: str,
    action_selector: str,
    confirm_selector: str,
) -> bool:
    await navigasi_ke_menu(page, href_path)
    clean_id = row_id.upper().replace("RB-", "").replace("#", "").strip()
    candidates = {clean_id, f"RB-{clean_id}"}

    while True:
        rows = await page.locator("div.rdt_TableBody div.rdt_TableRow").all()
        for r in rows:
            col1 = (await r.locator('[data-column-id="1"]').inner_text()).strip().upper()
            col3 = ""
            if await r.locator('[data-column-id="3"]').count() > 0:
                col3 = (await r.locator('[data-column-id="3"]').inner_text()).strip().upper()

            if col1 in candidates or col3 in candidates:
                action_btn = r.locator(action_selector).first
                await action_btn.scroll_into_view_if_needed()
                await action_btn.wait_for(state="visible", timeout=8000)
                await action_btn.click()

                confirm_btn = page.locator(confirm_selector).first
                await confirm_btn.wait_for(state="visible", timeout=8000)
                await confirm_btn.click()
                await page.wait_for_timeout(1500)
                return True

        next_btn = page.locator("#pagination-next-page")
        if await next_btn.is_visible() and not await next_btn.is_disabled():
            await next_btn.click()
            await page.wait_for_timeout(1000)
        else:
            return False


async def proses_tahap1_inbox_cabang(page, row_id: str) -> bool:
    return await eksekusi_aksi_tabel_by_id(
        page=page,
        href_path="/admin/inboxcabang",
        row_id=row_id,
        action_selector='[data-column-id="6"] button.btn-success, button.btn-success:has(i.fa-arrow-right)',
        confirm_selector='button.cm-btn--confirm:has-text("Ya, Proses")',
    )


async def proses_tahap2_update_status_cabang(page, row_id: str) -> bool:
    return await eksekusi_aksi_tabel_by_id(
        page=page,
        href_path="/admin/updatestatuscabang",
        row_id=row_id,
        action_selector='button.btn-success:has-text("To PST")',
        confirm_selector='button.cm-btn--confirm:has-text("Ya, Kirim")',
    )


async def proses_tahap3_inbox_pusat(page, row_id: str) -> bool:
    return await eksekusi_aksi_tabel_by_id(
        page=page,
        href_path="/admin/inboxpusat",
        row_id=row_id,
        action_selector='button.btn-success:has(i.fa-arrow-right), [data-column-id="6"] button.btn-success',
        confirm_selector='button.cm-btn--confirm:has-text("Ya, Proses")',
    )


# ==========================================
# 5. KEAMANAN & TAMPILAN TELEGRAM
# ==========================================
def is_authorized(update: Update) -> bool:
    chat = update.effective_chat
    return chat is not None and str(chat.id) == ALLOWED_CHAT_ID


def build_proposal_keyboard(row_id: str, total_imgs: int) -> InlineKeyboardMarkup:
    buttons = [
        [
            InlineKeyboardButton("✅ Accept (3 Tahap)", callback_data=f"accept:{row_id}"),
            InlineKeyboardButton("⏭️ Abaikan", callback_data=f"ignore:{row_id}"),
        ]
    ]
    if total_imgs > 1:
        buttons.append(
            [InlineKeyboardButton(f"🖼️ Lihat Semua Lampiran ({total_imgs} file)", callback_data=f"imgs:{row_id}")]
        )
    return InlineKeyboardMarkup(buttons)


async def kirim_laporan_direct(
    bot,
    chat_id: str,
    row_id: str,
    data_proposal: dict,
    status_pipeline: str,
    selesai_penuh: bool,
):
    rb_code = html.escape(normalize_rb(row_id))
    bu = html.escape(data_proposal.get("Nama BU", "-"))
    tgl = html.escape(data_proposal.get("Tanggal", "-"))
    judul = html.escape(data_proposal.get("Judul proposal", "-"))

    teks = (
        f"{status_pipeline}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<b>No. RB:</b> <code>{rb_code}</code>\n"
        f"<b>Unit Bisnis:</b> {bu}\n"
        f"<b>Tanggal:</b> {tgl}\n"
        f"<b>Judul:</b> {judul}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<b>Verifikasi AI:</b> <i>Dilewati (Mode DIRECT)</i>"
    )
    keyboard = None if selesai_penuh else build_proposal_keyboard(row_id, 0)
    await bot.send_message(
        chat_id=chat_id,
        text=teks,
        parse_mode=ParseMode.HTML,
        reply_markup=keyboard,
    )


async def kirim_laporan_proposal(
    bot,
    chat_id: str,
    row_id: str,
    data_proposal: dict,
    hasil: HasilVerifikasi,
    used_model: str,
    daftar_gambar: list[str],
    status_pipeline: str,
    selesai_penuh: bool,
):
    rb_code = html.escape(normalize_rb(row_id))
    no_prop = html.escape(data_proposal.get("Proposal ID", row_id))
    bu = html.escape(data_proposal.get("Nama BU", "-"))
    judul = html.escape(data_proposal.get("Judul proposal", "-"))
    biaya = html.escape(data_proposal.get("Biaya lain-lain", "-"))
    pemohon = html.escape(data_proposal.get("Pemohon", "-"))
    ringkasan = html.escape(hasil.ringkasan)

    selisih_text = ""
    if hasil.daftar_selisih:
        items = "\n".join([f"• {html.escape(s)}" for s in hasil.daftar_selisih])
        selisih_text = f"\n<b>Catatan Selisih:</b>\n{items}\n"

    caption = (
        f"{status_pipeline}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<b>No. RB:</b> <code>{rb_code}</code>\n"
        f"<b>No. Proposal:</b> <code>{no_prop}</code>\n"
        f"<b>Unit Bisnis:</b> {bu}\n"
        f"<b>Pemohon:</b> {pemohon}\n"
        f"<b>Nominal:</b> <b>{biaya}</b>\n"
        f"<b>Judul:</b> {judul}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<b>Analisis AI ({html.escape(used_model)}):</b> {ringkasan}"
        f"{selisih_text}"
    )

    keyboard = None if selesai_penuh else build_proposal_keyboard(row_id, len(daftar_gambar))

    if daftar_gambar and os.path.exists(daftar_gambar[0]):
        with open(daftar_gambar[0], "rb") as photo_file:
            await bot.send_photo(
                chat_id=chat_id,
                photo=photo_file,
                caption=caption[:1024],
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard,
            )
    else:
        await bot.send_message(
            chat_id=chat_id,
            text=caption,
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard,
        )


# ==========================================
# 6. PROSES UTAMA PENGECEKAN 3 TAHAP
# ==========================================
async def proses_pengecekan_antrean(bot, chat_id: str, is_manual: bool = False):
    if browser_lock.locked():
        if is_manual:
            await bot.send_message(chat_id=chat_id, text="⏳ Bot sedang menjalankan pengecekan lain. Tunggu sebentar...")
        return

    async with browser_lock:
        state = load_state()
        current_mode = state["mode"]
        is_auto_mode = current_mode == "auto"
        is_direct_mode = current_mode == "direct"
        model_name = state["model"]
        ignored_ids = set(state.get("ignored_ids", []))
        notified_ids = set(state.get("notified_ids", []))
        pending_s2 = set(state.get("pending_stage2", []))
        pending_s3 = set(state.get("pending_stage3", []))

        if is_manual:
            await bot.send_message(
                chat_id=chat_id,
                text=(
                    f"🔍 Memeriksa <b>Inbox Cabang → Update Status Cabang → Inbox Pusat</b>...\n"
                    f"Mode: <code>{state['mode'].upper()}</code> | Model: <code>{model_name}</code>"
                ),
                parse_mode=ParseMode.HTML,
            )

        os.makedirs("temp_lampiran", exist_ok=True)
        sudah_dicek = set()
        kandidat_laporan = []
        total_diproses = 0
        total_selesai_3tahap = 0
        total_tertahan = 0

        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(
                    headless=HEADLESS,
                    args=["--no-sandbox", "--disable-dev-shm-usage"],
                )
                context = await browser.new_context(viewport={"width": 1366, "height": 768})
                page = await context.new_page()

                await login_portal(page)
                await navigasi_ke_menu(page, "/admin/inboxcabang")

                # --- TAHAP 1: INBOX CABANG (AI VERIFICATION) ---
                while True:
                    rows = await page.locator("div.rdt_TableBody div.rdt_TableRow").all()
                    target_row = None
                    row_id = None

                    for r in rows:
                        cid = (await r.locator('[data-column-id="1"]').inner_text()).strip()
                        if not cid or cid in sudah_dicek:
                            continue
                        if cid in ignored_ids:
                            sudah_dicek.add(cid)
                            continue
                        if not is_manual and cid in notified_ids:
                            sudah_dicek.add(cid)
                            continue

                        target_row = r
                        row_id = cid
                        break

                    if not target_row:
                        next_btn = page.locator("#pagination-next-page")
                        if await next_btn.is_visible() and not await next_btn.is_disabled():
                            await next_btn.click()
                            await page.wait_for_timeout(1000)
                            continue
                        else:
                            break

                    sudah_dicek.add(row_id)
                    total_diproses += 1

                    try:
                        if is_direct_mode:
                            bu_row = (await target_row.locator('[data-column-id="2"]').inner_text()).strip() if await target_row.locator('[data-column-id="2"]').count() > 0 else "-"
                            tgl_row = (await target_row.locator('[data-column-id="3"]').inner_text()).strip() if await target_row.locator('[data-column-id="3"]').count() > 0 else "-"
                            judul_row = (await target_row.locator('[data-column-id="4"]').inner_text()).strip() if await target_row.locator('[data-column-id="4"]').count() > 0 else "-"
                            data_proposal = {
                                "Proposal ID": row_id,
                                "Nama BU": bu_row,
                                "Tanggal": tgl_row,
                                "Judul proposal": judul_row,
                            }
                            logger.info(f"[DIRECT] {normalize_rb(row_id)} -> melewati cek AI, langsung eksekusi Tahap 1...")
                            lolos_s1 = await proses_tahap1_inbox_cabang(page, row_id)
                            if lolos_s1:
                                pending_s2.add(row_id)

                            kandidat_laporan.append({
                                "row_id": row_id,
                                "data_proposal": data_proposal,
                                "hasil": None,
                                "used_model": "DIRECT (Tanpa AI)",
                                "daftar_gambar": [],
                                "lolos_s1": lolos_s1,
                                "is_direct": True,
                            })
                        else:
                            logger.info(f"[PORTAL] Membuka & mengunduh lampiran {normalize_rb(row_id)}...")
                            data_proposal, catatan, daftar_gambar = await ekstrak_detail_dan_gambar(page, target_row, row_id)
                            hasil, used_model = await cek_kesesuaian_ai(model_name, data_proposal, catatan, daftar_gambar)
                            status_ai = "SESUAI" if hasil.sesuai else "TIDAK SESUAI"
                            logger.info(f"[AI] {normalize_rb(row_id)} -> {status_ai} ({used_model})")

                            lolos_s1 = False
                            if hasil.sesuai and is_auto_mode:
                                lolos_s1 = await proses_tahap1_inbox_cabang(page, row_id)
                                if lolos_s1:
                                    pending_s2.add(row_id)

                            kandidat_laporan.append({
                                "row_id": row_id,
                                "data_proposal": data_proposal,
                                "hasil": hasil,
                                "used_model": used_model,
                                "daftar_gambar": daftar_gambar,
                                "lolos_s1": lolos_s1,
                                "is_direct": False,
                            })

                    except Exception as err_item:
                        logger.error(f"Error memproses ID #{row_id}: {err_item}")
                        try:
                            await tutup_detail_proposal(page)
                        except Exception:
                            pass
                        await bot.send_message(
                            chat_id=chat_id,
                            text=f"❌ Gagal memeriksa proposal <code>{html.escape(normalize_rb(row_id))}</code>:\n<code>{html.escape(str(err_item))}</code>",
                            parse_mode=ParseMode.HTML,
                        )

                sisa_rows_cabang = await page.locator("div.rdt_TableBody div.rdt_TableRow").count()

                # --- TAHAP 2: UPDATE STATUS CABANG (To PST -> Ya, Kirim) ---
                selesai_s2 = set()
                for pid in list(pending_s2):
                    try:
                        ok2 = await proses_tahap2_update_status_cabang(page, pid)
                        if ok2:
                            pending_s2.discard(pid)
                            pending_s3.add(pid)
                            selesai_s2.add(pid)
                    except Exception as e2:
                        logger.error(f"Gagal Tahap 2 (Update Status Cabang) ID #{pid}: {e2}")

                # --- TAHAP 3: INBOX PUSAT (Arrow Right -> Ya, Proses) ---
                selesai_s3 = set()
                for pid in list(pending_s3):
                    try:
                        ok3 = await proses_tahap3_inbox_pusat(page, pid)
                        if ok3:
                            pending_s3.discard(pid)
                            selesai_s3.add(pid)
                    except Exception as e3:
                        logger.error(f"Gagal Tahap 3 (Inbox Pusat) ID #{pid}: {e3}")

                # --- TAHAP 4: CEK ULANG UPDATE STATUS CABANG PASCA-TAHAP 3 ---
                logger.info("[TAHAP 4] Mengecek ulang Update Status Cabang setelah Tahap 3...")
                await navigasi_ke_menu(page, "/admin/updatestatuscabang")
                sudah_cek_s4 = set()
                antrean_s4_lanjut = []

                while True:
                    rows_s4 = await page.locator("div.rdt_TableBody div.rdt_TableRow").all()
                    target_row_s4 = None
                    rb_s4 = None

                    for r in rows_s4:
                        col3 = (await r.locator('[data-column-id="3"]').inner_text()).strip() if await r.locator('[data-column-id="3"]').count() > 0 else ""
                        col1 = (await r.locator('[data-column-id="1"]').inner_text()).strip() if await r.locator('[data-column-id="1"]').count() > 0 else ""
                        raw_rb_s4 = col3 if col3 and col3 != "-" else col1
                        if not raw_rb_s4:
                            continue
                        norm_rb_s4 = normalize_rb(raw_rb_s4)
                        if norm_rb_s4 in sudah_cek_s4:
                            continue

                        btn_pst = r.locator('button.btn-success:has-text("To PST")').first
                        if await btn_pst.count() > 0:
                            sudah_cek_s4.add(norm_rb_s4)
                            if is_auto_mode or is_direct_mode:
                                target_row_s4 = r
                                rb_s4 = norm_rb_s4
                                break
                            else:
                                antrean_s4_lanjut.append({
                                    "rb": norm_rb_s4,
                                    "status": "⏳ Menunggu To PST (Mode CONFIRM)",
                                })

                    if target_row_s4 and rb_s4:
                        st_item = {"rb": rb_s4, "cabang": "❌ Gagal", "pusat": "⏳ Belum"}
                        try:
                            btn_pst = target_row_s4.locator('button.btn-success:has-text("To PST")').first
                            await btn_pst.scroll_into_view_if_needed()
                            await btn_pst.click()
                            confirm_btn = page.locator('button.cm-btn--confirm:has-text("Ya, Kirim")').first
                            await confirm_btn.wait_for(state="visible", timeout=8000)
                            await confirm_btn.click()
                            await page.wait_for_timeout(1500)
                            st_item["cabang"] = "✅ To PST"
                            logger.info(f"[TAHAP 4] Update Status Cabang {rb_s4} -> To PST berhasil.")
                        except Exception as e_s4:
                            logger.error(f"[TAHAP 4] Gagal To PST {rb_s4}: {e_s4}")
                        antrean_s4_lanjut.append(st_item)
                        continue

                    next_btn = page.locator("#pagination-next-page")
                    if await next_btn.is_visible() and not await next_btn.is_disabled():
                        await next_btn.click()
                        await page.wait_for_timeout(1000)
                    else:
                        break

                if (is_auto_mode or is_direct_mode) and any(x.get("cabang") == "✅ To PST" for x in antrean_s4_lanjut):
                    for st_item in antrean_s4_lanjut:
                        if st_item.get("cabang") != "✅ To PST":
                            continue
                        rb_target = st_item["rb"]
                        try:
                            ok_p = await proses_tahap3_inbox_pusat(page, rb_target)
                            if ok_p:
                                st_item["pusat"] = "✅ Accept"
                                record_recap(state, "accepted", f"{rb_target} (Susulan Pasca-Tahap 3)")
                                logger.info(f"[TAHAP 4] Inbox Pusat {rb_target} -> Accept berhasil.")
                            else:
                                st_item["pusat"] = "⚠️ Belum muncul di Pusat"
                        except Exception as e_p4:
                            st_item["pusat"] = "❌ Gagal"
                            logger.error(f"[TAHAP 4] Gagal Inbox Pusat {rb_target}: {e_p4}")

                await browser.close()

            # --- KIRIM LAPORAN KE TELEGRAM ---
            rb_summary_lines = []
            for item in kandidat_laporan:
                rid = item["row_id"]
                rb_code = normalize_rb(rid)
                dp = item["data_proposal"]
                hs = item["hasil"]
                is_dir = item.get("is_direct", False)
                no_prop = dp.get("Proposal ID", rid)
                bu = dp.get("Nama BU", "-")
                biaya = dp.get("Biaya lain-lain", "-")

                selesai_penuh = False
                if is_dir:
                    if item["lolos_s1"] and rid in selesai_s3:
                        status_pipeline = "⚡ <b>DIRECT APPROVE — SELESAI 3 TAHAP</b>\n<i>Inbox Cabang ✓ → Update Status Cabang ✓ → Inbox Pusat ✓</i>"
                        st_short = "⚡ Direct: Cabang ✅ | Pusat ✅"
                        selesai_penuh = True
                        total_selesai_3tahap += 1
                        record_recap(state, "accepted", f"{rb_code} - {bu} [Direct]")
                    elif item["lolos_s1"] and rid in selesai_s2:
                        status_pipeline = "🟡 <b>DIRECT — TAHAP 1 & 2 SELESAI (Tertahan di Inbox Pusat)</b>\n<i>Inbox Cabang ✓ → Update Status Cabang ✓ → Inbox Pusat ⏳</i>"
                        st_short = "⚡ Direct: Cabang ✅ | Pusat ⚠️"
                        total_tertahan += 1
                        notified_ids.add(rid)
                    elif item["lolos_s1"]:
                        status_pipeline = "🟡 <b>DIRECT — TAHAP 1 SELESAI (Tertahan di Update Status Cabang)</b>\n<i>Inbox Cabang ✓ → Update Status Cabang ⏳</i>"
                        st_short = "⚡ Direct: Cabang ⚠️ | Pusat ⏳"
                        total_tertahan += 1
                        notified_ids.add(rid)
                    else:
                        status_pipeline = "❌ <b>DIRECT — GAGAL PROSES INBOX CABANG</b>"
                        st_short = "❌ Gagal Tahap 1"
                        total_tertahan += 1
                        notified_ids.add(rid)

                    rb_summary_lines.append(f"• <code>{html.escape(rb_code)}</code> — {st_short}")
                    await kirim_laporan_direct(
                        bot=bot,
                        chat_id=chat_id,
                        row_id=rid,
                        data_proposal=dp,
                        status_pipeline=status_pipeline,
                        selesai_penuh=selesai_penuh,
                    )
                else:
                    if item["lolos_s1"] and rid in selesai_s3:
                        status_pipeline = "✅ <b>SELESAI 3 TAHAP</b>\n<i>Inbox Cabang ✓ → Update Status Cabang ✓ → Inbox Pusat ✓</i>"
                        st_short = "Cabang: ✅ To PST | Pusat: ✅ Accept"
                        selesai_penuh = True
                        total_selesai_3tahap += 1
                        record_recap(state, "accepted", f"{rb_code} ({no_prop}) - {bu} [{biaya}]")
                        shutil.rmtree(os.path.join("temp_lampiran", rid), ignore_errors=True)
                    elif item["lolos_s1"] and rid in selesai_s2:
                        status_pipeline = "🟡 <b>TAHAP 1 & 2 SELESAI (Tertahan di Inbox Pusat)</b>\n<i>Inbox Cabang ✓ → Update Status Cabang ✓ → Inbox Pusat ⏳</i>"
                        st_short = "Cabang: ✅ To PST | Pusat: ⚠️ Tertahan"
                        total_tertahan += 1
                        notified_ids.add(rid)
                    elif item["lolos_s1"]:
                        status_pipeline = "🟡 <b>TAHAP 1 SELESAI (Tertahan di Update Status Cabang)</b>\n<i>Inbox Cabang ✓ → Update Status Cabang ⏳</i>"
                        st_short = "Cabang: ⚠️ Tertahan | Pusat: ⏳ Menunggu"
                        total_tertahan += 1
                        notified_ids.add(rid)
                    elif hs.sesuai:
                        status_pipeline = "🟢 <b>AI: SESUAI (Menunggu Konfirmasi 3 Tahap)</b>"
                        st_short = "⏳ Menunggu Konfirmasi"
                        total_tertahan += 1
                        notified_ids.add(rid)
                        record_recap(state, "held", f"{rb_code} ({no_prop}) - {bu} [{biaya}]")
                    else:
                        status_pipeline = "⚠️ <b>AI: PERLU CEK MANUAL (Selisih/Kurang Jelas)</b>"
                        st_short = "⚠️ Selisih / Cek Manual"
                        total_tertahan += 1
                        notified_ids.add(rid)
                        record_recap(state, "held", f"{rb_code} ({no_prop}) - {bu} [{biaya}]")

                    rb_summary_lines.append(f"• <code>{html.escape(rb_code)}</code> — {st_short}")
                    await kirim_laporan_proposal(
                        bot=bot,
                        chat_id=chat_id,
                        row_id=rid,
                        data_proposal=dp,
                        hasil=hs,
                        used_model=item["used_model"],
                        daftar_gambar=item["daftar_gambar"],
                        status_pipeline=status_pipeline,
                        selesai_penuh=selesai_penuh,
                    )

            state["notified_ids"] = list(notified_ids)
            state["pending_stage2"] = list(pending_s2)
            state["pending_stage3"] = list(pending_s3)
            state["last_run"] = datetime.now(WIB).strftime("%d %b %Y, %H:%M WIB")
            state["last_queue_count"] = sisa_rows_cabang
            save_state(state)

            s4_lines = []
            for x in antrean_s4_lanjut:
                if is_auto_mode or is_direct_mode:
                    s4_lines.append(
                        f"• <code>{html.escape(x['rb'])}</code> | Cabang: {x['cabang']} | Pusat: {x['pusat']}"
                    )
                else:
                    s4_lines.append(
                        f"• <code>{html.escape(x['rb'])}</code> — {x['status']}"
                    )

            if is_manual:
                s4_block = (
                    "\n\n<b>Cek Pasca-Tahap 3 (Update Status Cabang):</b>\n" + "\n".join(s4_lines)
                    if s4_lines
                    else "\n\n<b>Cek Pasca-Tahap 3 (Update Status Cabang):</b>\n• ✅ Bersih (0 antrean To PST tersisa)"
                )
                if total_diproses == 0:
                    await kirim_pesan_panjang(
                        bot,
                        chat_id,
                        f"✨ Tidak ada proposal baru di Inbox Cabang.{s4_block}",
                    )
                else:
                    detail_rb_block = "\n\n<b>Status per Nomor RB:</b>\n" + "\n".join(rb_summary_lines)
                    await kirim_pesan_panjang(
                        bot,
                        chat_id,
                        (
                            f"📊 <b>Selesai Memeriksa Alur 3 Tahap</b>\n"
                            f"• Diperiksa: <b>{total_diproses}</b> proposal\n"
                            f"• Selesai Penuh (s.d. Inbox Pusat): <b>{total_selesai_3tahap}</b>\n"
                            f"• Menunggu / Tertahan: <b>{total_tertahan}</b>"
                            f"{detail_rb_block}"
                            f"{s4_block}"
                        ),
                    )
            elif s4_lines:
                await kirim_pesan_panjang(
                    bot,
                    chat_id,
                    "🔄 <b>Cek Otomatis Update Status Cabang (Pasca-Tahap 3)</b>\n" + "\n".join(s4_lines),
                )

        except Exception as e:
            logger.exception("Error fatal saat pengecekan antrean:")
            if is_manual:
                await bot.send_message(
                    chat_id=chat_id,
                    text=f"🚨 Terjadi kesalahan sistem:\n<code>{html.escape(str(e))}</code>",
                    parse_mode=ParseMode.HTML,
                )


async def _get_cell_text(row, col_id: int) -> str:
    cell = row.locator(f'[data-column-id="{col_id}"]').first
    if await cell.count() == 0:
        return ""
    txt = await cell.inner_text()
    if not txt or not txt.strip():
        txt = await cell.text_content() or ""
    return " ".join(txt.split())


async def cek_status_ok_dirut(
    bot,
    chat_id: str,
    is_manual: bool = False,
    tampilkan_semua: bool = False,
):
    if browser_lock.locked():
        if is_manual:
            await bot.send_message(
                chat_id=chat_id,
                text="⏳ Bot sedang menjalankan pengecekan lain. Tunggu sebentar...",
            )
        return

    async with browser_lock:
        state = load_state()
        notified_ok = set(state.get("notified_ok_dirut", []))
        status_msg = None

        if is_manual:
            status_msg = await bot.send_message(
                chat_id=chat_id,
                text=(
                    "🔎 Memindai <b>Update Status Pusat</b> untuk status <b>OK Dirut</b> "
                    "dan mengecek kesiapan <b>Close</b>..."
                ),
                parse_mode=ParseMode.HTML,
            )

        semua_ok_dirut = []
        aman_close = []
        belum_aman_close = []
        total_dipindai = 0
        seen_keys = set()

        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(
                    headless=HEADLESS,
                    args=["--no-sandbox", "--disable-dev-shm-usage"],
                )
                context = await browser.new_context(viewport={"width": 1440, "height": 900})
                page = await context.new_page()

                await login_portal(page)
                await navigasi_ke_menu(page, "/admin/updatestatuspusat")
                await _tunggu_baris_tabel(page, timeout_ms=25000)
                await _maksimalkan_rows_per_page(page)

                halaman = 1
                while True:
                    row_count = await _tunggu_baris_tabel(page, timeout_ms=15000)
                    logger.info(f"[OK DIRUT] Halaman {halaman}: terbaca {row_count} baris.")

                    for idx in range(row_count):
                        r = page.locator("div.rdt_TableBody div.rdt_TableRow").nth(idx)
                        status_val = await _get_cell_text(r, 9)
                        row_full_text = " ".join(((await r.text_content()) or "").split())

                        if not status_val and not row_full_text:
                            continue

                        total_dipindai += 1
                        is_ok_dirut = (
                            "ok dirut" in status_val.lower()
                            or "ok dirut" in row_full_text.lower()
                        )
                        if not is_ok_dirut:
                            continue

                        reg1 = await _get_cell_text(r, 2)
                        reg2 = await _get_cell_text(r, 3)
                        no_proposal = await _get_cell_text(r, 4) or "-"
                        bu = await _get_cell_text(r, 5) or "-"
                        tanggal = await _get_cell_text(r, 6) or "-"
                        judul = await _get_cell_text(r, 7) or "-"
                        status_final = status_val if status_val else "OK Dirut"

                        raw_rb = reg2 if reg2 and reg2 != "-" else (reg1 if reg1 and reg1 != "-" else "-")
                        no_rb = normalize_rb(raw_rb) if raw_rb != "-" else "-"

                        unique_key = f"{no_rb}|{no_proposal}"
                        if unique_key in seen_keys:
                            continue
                        seen_keys.add(unique_key)

                        close_btn = r.locator(
                            '[data-column-id="12"] button, button:has-text("Close")'
                        ).first

                        is_aman = False
                        ket_dialog = "Tombol Close tidak tersedia"

                        if await close_btn.count() > 0 and not await close_btn.is_disabled():
                            await close_btn.scroll_into_view_if_needed()
                            await close_btn.click()

                            dialog = page.locator("div.cm-dialog").first
                            await dialog.wait_for(state="visible", timeout=8000)

                            title_text = ""
                            if await dialog.locator(".cm-title").count() > 0:
                                title_text = (await dialog.locator(".cm-title").inner_text()).strip()

                            btn_ya_close = dialog.locator('button:has-text("Ya, Close")').first
                            btn_ya_tetap = dialog.locator('button:has-text("Ya, Tetap Close")').first

                            is_aman = (
                                "konfirmasi aksi" in title_text.lower()
                                and await btn_ya_close.count() > 0
                                and await btn_ya_tetap.count() == 0
                            )
                            ket_dialog = title_text if title_text else ("Konfirmasi Aksi" if is_aman else "Peringatan Status")

                            # Selalu tekan Batal pada tahap pengecekan
                            await _tutup_dialog_batal(page, dialog)

                        item_obj = {
                            "short_id": f"od{len(aman_close) + 1}",
                            "unique_key": unique_key,
                            "no_rb": no_rb,
                            "no_proposal": no_proposal,
                            "bu": bu,
                            "tanggal": tanggal,
                            "judul": judul,
                            "status": status_final,
                            "is_aman": is_aman,
                            "ket_dialog": ket_dialog,
                        }
                        semua_ok_dirut.append(item_obj)

                        if is_aman:
                            aman_close.append(item_obj)
                            logger.info(f"[OK DIRUT] {no_rb} ({no_proposal}) -> AMAN DI-CLOSE")
                        else:
                            belum_aman_close.append(item_obj)
                            logger.info(f"[OK DIRUT] {no_rb} ({no_proposal}) -> BELUM AMAN ({ket_dialog})")

                    if status_msg:
                        try:
                            await status_msg.edit_text(
                                f"🔎 Memindai <b>Update Status Pusat</b> (Halaman {halaman})...\n"
                                f"• Dipindai: <b>{total_dipindai}</b> baris | OK Dirut: <b>{len(semua_ok_dirut)}</b> "
                                f"(Aman Close: <b>{len(aman_close)}</b>)",
                                parse_mode=ParseMode.HTML,
                            )
                        except Exception:
                            pass

                    next_btn = page.locator("#pagination-next-page")
                    if await next_btn.is_visible() and not await next_btn.is_disabled():
                        await next_btn.click()
                        await page.wait_for_timeout(1200)
                        halaman += 1
                    else:
                        break

                await browser.close()

            if status_msg:
                try:
                    await status_msg.delete()
                except Exception:
                    pass

            baru_ditemukan = [x for x in semua_ok_dirut if x["unique_key"] not in notified_ok]
            for x in semua_ok_dirut:
                notified_ok.add(x["unique_key"])

            state["notified_ok_dirut"] = sorted(notified_ok)
            state["okdirut_safe_close"] = aman_close
            save_state(state)

            if not is_manual and not baru_ditemukan:
                return

            if not semua_ok_dirut:
                if is_manual:
                    await bot.send_message(
                        chat_id=chat_id,
                        text=(
                            f"✨ Tidak ada proposal berstatus <b>OK Dirut</b> di Update Status Pusat "
                            f"(total dipindai: <b>{total_dipindai}</b> baris)."
                        ),
                        parse_mode=ParseMode.HTML,
                    )
                return

            waktu_wib = datetime.now(WIB).strftime("%d %b %Y, %H:%M WIB")
            summary_lines = [
                f"📌 <b>Hasil Cek Update Status Pusat — OK Dirut</b>",
                f"<i>Waktu Cek: {waktu_wib} | Dipindai: {total_dipindai} baris</i>",
                f"━━━━━━━━━━━━━━━━━━━━",
                f"• Total <b>OK Dirut</b> aktif: <b>{len(semua_ok_dirut)}</b> proposal",
                f"• ✅ <b>Aman untuk di-Close:</b> <b>{len(aman_close)}</b> proposal",
                f"• ⚠️ <b>Belum Aman (Peringatan Status):</b> <b>{len(belum_aman_close)}</b> proposal",
            ]

            if belum_aman_close:
                summary_lines.append("\n<b>Daftar OK Dirut Belum Aman di-Close:</b>")
                for item in belum_aman_close:
                    summary_lines.append(
                        f"• <code>{html.escape(item['no_rb'])}</code> | <b>{html.escape(item['bu'])}</b> — "
                        f"<i>{html.escape(item['ket_dialog'])}</i>"
                    )

            if aman_close:
                summary_lines.append(
                    "\n👇 <i>Pilih <b>Ok Close</b> atau <b>Batal</b> per proposal di bawah, "
                    "atau gunakan <code>/okdirut close all</code> untuk menutup semua yang aman:</i>"
                )

            summary_kb = None
            if len(aman_close) > 1:
                summary_kb = InlineKeyboardMarkup([
                    [
                        InlineKeyboardButton(
                            f"⚡ Close Semua OK Dirut Aman ({len(aman_close)})",
                            callback_data="okclose:all:now",
                        )
                    ]
                ])

            await kirim_pesan_panjang(
                bot,
                chat_id,
                "\n".join(summary_lines),
                reply_markup=summary_kb,
            )

            # Kirim pilihan action "Ok Close" dan "Batal" per proposal yang aman di-Close
            for idx, item in enumerate(aman_close, start=1):
                card_text = (
                    f"✅ <b>OK Dirut Siap Close ({idx}/{len(aman_close)})</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"<b>No. RB:</b> <code>{html.escape(item['no_rb'])}</code>\n"
                    f"<b>No. Proposal:</b> <code>{html.escape(item['no_proposal'])}</code>\n"
                    f"<b>Unit Bisnis:</b> {html.escape(item['bu'])}\n"
                    f"<b>Tanggal:</b> {html.escape(item['tanggal'])}\n"
                    f"<b>Status:</b> <b>{html.escape(item['status'])}</b>\n"
                    f"<b>Judul:</b> {html.escape(item['judul'][:160])}\n"
                    f"<b>Validasi Dialog:</b> <code>{html.escape(item['ket_dialog'])}</code>"
                )
                card_kb = InlineKeyboardMarkup([
                    [
                        InlineKeyboardButton(
                            "✅ Ok Close",
                            callback_data=f"okclose:one:{item['short_id']}",
                        ),
                        InlineKeyboardButton(
                            "❌ Batal",
                            callback_data=f"okclose:cancel:{item['short_id']}",
                        ),
                    ]
                ])
                await bot.send_message(
                    chat_id=chat_id,
                    text=card_text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=card_kb,
                )

        except Exception as e:
            logger.exception("Error saat memeriksa Update Status Pusat (OK Dirut):")
            if is_manual:
                await bot.send_message(
                    chat_id=chat_id,
                    text=f"❌ Gagal memeriksa Update Status Pusat:\n<code>{html.escape(str(e))}</code>",
                    parse_mode=ParseMode.HTML,
                )


async def eksekusi_close_okdirut(
    bot,
    chat_id: str,
    target_short_ids: list[str] | None = None,
    scan_if_empty: bool = True,
):
    if browser_lock.locked():
        await bot.send_message(
            chat_id=chat_id,
            text="⏳ Bot sedang menjalankan proses lain. Tunggu sebentar...",
        )
        return

    async with browser_lock:
        state = load_state()
        saved_safe = state.get("okdirut_safe_close", [])

        if target_short_ids:
            selected_items = [x for x in saved_safe if x.get("short_id") in target_short_ids]
            if not selected_items:
                await bot.send_message(
                    chat_id=chat_id,
                    text="ℹ️ Data proposal tidak ditemukan di antrean. Jalankan <code>/okdirut</code> ulang.",
                    parse_mode=ParseMode.HTML,
                )
                return
        else:
            selected_items = list(saved_safe)

        target_keys = {x["unique_key"] for x in selected_items}
        use_auto_okdirut_scan = (not target_keys) and scan_if_empty

        if not target_keys and not use_auto_okdirut_scan:
            await bot.send_message(
                chat_id=chat_id,
                text="ℹ️ Tidak ada proposal OK Dirut yang siap di-Close. Jalankan <code>/okdirut</code> terlebih dahulu.",
                parse_mode=ParseMode.HTML,
            )
            return

        label_info = (
            f"<b>{len(selected_items)}</b> proposal terpilih"
            if target_keys
            else "semua proposal <b>OK Dirut</b> yang aman"
        )
        await bot.send_message(
            chat_id=chat_id,
            text=f"⚙️ Mengeksekusi <b>Close</b> untuk {label_info} di Update Status Pusat...",
            parse_mode=ParseMode.HTML,
        )

        hasil_logs = []
        closed_keys = set()
        sudah_dicek = set()
        berhasil_count = 0

        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(
                    headless=HEADLESS,
                    args=["--no-sandbox", "--disable-dev-shm-usage"],
                )
                context = await browser.new_context(viewport={"width": 1440, "height": 900})
                page = await context.new_page()

                await login_portal(page)
                await navigasi_ke_menu(page, "/admin/updatestatuspusat")
                await _tunggu_baris_tabel(page, timeout_ms=25000)
                await _maksimalkan_rows_per_page(page)

                while True:
                    rows = await page.locator("div.rdt_TableBody div.rdt_TableRow").all()
                    target_row = None
                    row_info = None

                    for r in rows:
                        status_val = await _get_cell_text(r, 9)
                        row_full_text = " ".join(((await r.text_content()) or "").split())
                        reg1 = await _get_cell_text(r, 2)
                        reg2 = await _get_cell_text(r, 3)
                        no_proposal = await _get_cell_text(r, 4) or "-"
                        raw_rb = reg2 if reg2 and reg2 != "-" else (reg1 if reg1 and reg1 != "-" else "-")
                        no_rb = normalize_rb(raw_rb) if raw_rb != "-" else "-"
                        ukey = f"{no_rb}|{no_proposal}"

                        if ukey in sudah_dicek:
                            continue

                        is_ok_dirut = (
                            "ok dirut" in status_val.lower()
                            or "ok dirut" in row_full_text.lower()
                        )

                        if target_keys:
                            if ukey in target_keys:
                                target_row = r
                                row_info = {"ukey": ukey, "no_rb": no_rb, "no_proposal": no_proposal}
                                break
                        elif use_auto_okdirut_scan and is_ok_dirut:
                            target_row = r
                            row_info = {"ukey": ukey, "no_rb": no_rb, "no_proposal": no_proposal}
                            break

                    if not target_row:
                        next_btn = page.locator("#pagination-next-page")
                        if await next_btn.is_visible() and not await next_btn.is_disabled():
                            await next_btn.click()
                            await page.wait_for_timeout(1200)
                            continue
                        break

                    ukey = row_info["ukey"]
                    no_rb = row_info["no_rb"]
                    sudah_dicek.add(ukey)

                    try:
                        close_btn = target_row.locator(
                            '[data-column-id="12"] button, button:has-text("Close")'
                        ).first
                        if await close_btn.count() == 0 or await close_btn.is_disabled():
                            hasil_logs.append(f"• <code>{html.escape(no_rb)}</code> — ⚠️ Tombol Close tidak aktif")
                            continue

                        await close_btn.scroll_into_view_if_needed()
                        await close_btn.click()

                        dialog = page.locator("div.cm-dialog").first
                        await dialog.wait_for(state="visible", timeout=8000)

                        title_text = ""
                        if await dialog.locator(".cm-title").count() > 0:
                            title_text = (await dialog.locator(".cm-title").inner_text()).strip()

                        btn_ya_close = dialog.locator('button:has-text("Ya, Close")').first
                        btn_ya_tetap = dialog.locator('button:has-text("Ya, Tetap Close")').first

                        if (
                            "konfirmasi aksi" in title_text.lower()
                            and await btn_ya_close.count() > 0
                            and await btn_ya_tetap.count() == 0
                        ):
                            await btn_ya_close.click()
                            await dialog.wait_for(state="hidden", timeout=8000)
                            await page.wait_for_timeout(1200)
                            berhasil_count += 1
                            closed_keys.add(ukey)
                            hasil_logs.append(f"• <code>{html.escape(no_rb)}</code> — ✅ Berhasil di-Close")
                            logger.info(f"[OK DIRUT CLOSE] {no_rb} berhasil di-Close.")
                        else:
                            await _tutup_dialog_batal(page, dialog)
                            hasil_logs.append(
                                f"• <code>{html.escape(no_rb)}</code> — ⚠️ Dilewati (muncul Peringatan Status)"
                            )
                            logger.warning(f"[OK DIRUT CLOSE] {no_rb} dilewati karena muncul Peringatan Status.")

                    except Exception as err_row:
                        hasil_logs.append(
                            f"• <code>{html.escape(no_rb)}</code> — ❌ Error: {html.escape(str(err_row)[:80])}"
                        )
                        logger.error(f"[OK DIRUT CLOSE] Error pada {no_rb}: {err_row}")

                await browser.close()

            if target_keys:
                for ukey in target_keys:
                    if ukey not in sudah_dicek:
                        rb_miss = ukey.split("|", 1)[0]
                        hasil_logs.append(
                            f"• <code>{html.escape(rb_miss)}</code> — ⚠️ Tidak ditemukan lagi di tabel"
                        )

            state["okdirut_safe_close"] = [
                x for x in saved_safe if x.get("unique_key") not in closed_keys
            ]
            save_state(state)

            if not hasil_logs:
                await bot.send_message(
                    chat_id=chat_id,
                    text="✨ Tidak ditemukan proposal berstatus <b>OK Dirut</b> yang dapat di-Close.",
                    parse_mode=ParseMode.HTML,
                )
                return

            laporan = (
                f"✅ <b>Eksekusi Close OK Dirut Selesai</b>\n"
                f"• Berhasil di-Close: <b>{berhasil_count}</b> proposal\n\n"
                f"<b>Detail per Nomor RB:</b>\n" + "\n".join(hasil_logs)
            )
            await kirim_pesan_panjang(bot, chat_id, laporan)

        except Exception as e:
            logger.exception("Error saat eksekusi Close OK Dirut:")
            await bot.send_message(
                chat_id=chat_id,
                text=f"❌ Terjadi error saat eksekusi Close OK Dirut:\n<code>{html.escape(str(e))}</code>",
                parse_mode=ParseMode.HTML,
            )


async def _tunggu_baris_tabel(page, timeout_ms: int = 20000) -> int:
    try:
        await page.wait_for_selector(
            "div.rdt_TableBody div.rdt_TableRow",
            state="visible",
            timeout=timeout_ms,
        )
    except Exception:
        pass
    await page.wait_for_timeout(1000)
    return await page.locator("div.rdt_TableBody div.rdt_TableRow").count()


async def _maksimalkan_rows_per_page(page):
    per_page_select = page.locator('select[aria-label="Rows per page"]').first
    if await per_page_select.count() > 0 and await per_page_select.is_visible():
        options = await per_page_select.locator("option").all_inner_texts()
        numeric_opts = [opt.strip() for opt in options if opt.strip().isdigit()]
        if numeric_opts:
            max_opt = max(numeric_opts, key=int)
            await per_page_select.select_option(max_opt)
            logger.info(f"[TABEL] Rows per page diubah ke {max_opt} baris.")
            await _tunggu_baris_tabel(page, timeout_ms=15000)


async def _tutup_dialog_batal(page, dialog):
    btn_batal = dialog.locator('button:has-text("Batal")').first
    if await btn_batal.count() > 0 and await btn_batal.is_visible():
        await btn_batal.click()
    else:
        btn_x = dialog.locator("button.cm-close").first
        if await btn_x.count() > 0:
            await btn_x.click()
    await dialog.wait_for(state="hidden", timeout=8000)
    await page.wait_for_timeout(250)


async def cek_kandidat_close_pusat(bot, chat_id: str, is_manual: bool = True):
    if browser_lock.locked() and is_manual:
        await bot.send_message(
            chat_id=chat_id,
            text="⏳ Bot sedang menjalankan pengecekan lain. Tunggu sebentar...",
        )
        return

    async with browser_lock:
        status_msg = None
        if is_manual:
            status_msg = await bot.send_message(
                chat_id=chat_id,
                text=(
                    "🔎 Memeriksa proposal di <b>Update Status Pusat</b> yang aman untuk di-Close...\n"
                    "<i>(Mode simulasi: setiap dialog akan ditekan Batal terlebih dahulu sampai Anda konfirmasi)</i>"
                ),
                parse_mode=ParseMode.HTML,
            )

        kandidat_aman = []
        total_dicek = 0
        total_peringatan = 0
        seen_keys = set()

        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(
                    headless=HEADLESS,
                    args=["--no-sandbox", "--disable-dev-shm-usage"],
                )
                context = await browser.new_context(viewport={"width": 1440, "height": 900})
                page = await context.new_page()

                await login_portal(page)
                await navigasi_ke_menu(page, "/admin/updatestatuspusat")
                await _tunggu_baris_tabel(page, timeout_ms=25000)
                await _maksimalkan_rows_per_page(page)

                halaman = 1
                while True:
                    row_count = await _tunggu_baris_tabel(page, timeout_ms=15000)
                    logger.info(f"[CEK CLOSE] Halaman {halaman}: ditemukan {row_count} baris.")

                    for idx in range(row_count):
                        r = page.locator("div.rdt_TableBody div.rdt_TableRow").nth(idx)
                        close_btn = r.locator(
                            '[data-column-id="12"] button, button:has-text("Close")'
                        ).first
                        if await close_btn.count() == 0 or await close_btn.is_disabled():
                            continue

                        reg1 = await _get_cell_text(r, 2)
                        reg2 = await _get_cell_text(r, 3)
                        no_proposal = await _get_cell_text(r, 4) or "-"
                        bu = await _get_cell_text(r, 5) or "-"
                        tanggal = await _get_cell_text(r, 6) or "-"
                        judul = await _get_cell_text(r, 7) or "-"
                        status_val = await _get_cell_text(r, 9) or "-"

                        raw_rb = reg2 if reg2 and reg2 != "-" else (reg1 if reg1 and reg1 != "-" else "-")
                        no_rb = normalize_rb(raw_rb) if raw_rb != "-" else "-"
                        unique_key = f"{no_rb}|{no_proposal}"

                        if unique_key in seen_keys:
                            continue
                        seen_keys.add(unique_key)
                        total_dicek += 1

                        await close_btn.scroll_into_view_if_needed()
                        await close_btn.click()

                        dialog = page.locator("div.cm-dialog").first
                        await dialog.wait_for(state="visible", timeout=8000)

                        title_text = ""
                        if await dialog.locator(".cm-title").count() > 0:
                            title_text = (await dialog.locator(".cm-title").inner_text()).strip()

                        btn_ya_close = dialog.locator('button:has-text("Ya, Close")').first
                        btn_ya_tetap = dialog.locator('button:has-text("Ya, Tetap Close")').first

                        is_aman = (
                            "konfirmasi aksi" in title_text.lower()
                            and await btn_ya_close.count() > 0
                            and await btn_ya_tetap.count() == 0
                        )

                        await _tutup_dialog_batal(page, dialog)

                        if is_aman:
                            kandidat_aman.append({
                                "unique_key": unique_key,
                                "no_rb": no_rb,
                                "no_proposal": no_proposal,
                                "bu": bu,
                                "tanggal": tanggal,
                                "judul": judul,
                                "status": status_val,
                            })
                            logger.info(f"[CEK CLOSE] {no_rb} ({no_proposal}) -> AMAN (Konfirmasi Aksi)")
                        else:
                            total_peringatan += 1

                        if status_msg and total_dicek % 25 == 0:
                            try:
                                await status_msg.edit_text(
                                    f"🔎 Memeriksa <b>Update Status Pusat</b> (Halaman {halaman})...\n"
                                    f"• Diperiksa: <b>{total_dicek}</b> baris\n"
                                    f"• Aman di-Close sementara: <b>{len(kandidat_aman)}</b> proposal",
                                    parse_mode=ParseMode.HTML,
                                )
                            except Exception:
                                pass

                    next_btn = page.locator("#pagination-next-page")
                    if await next_btn.is_visible() and not await next_btn.is_disabled():
                        await next_btn.click()
                        await page.wait_for_timeout(1200)
                        halaman += 1
                    else:
                        break

                await browser.close()

            state = load_state()
            state["pending_close_pusat"] = kandidat_aman
            save_state(state)

            if status_msg:
                try:
                    await status_msg.delete()
                except Exception:
                    pass

            if not kandidat_aman:
                if is_manual:
                    await bot.send_message(
                        chat_id=chat_id,
                        text=(
                            f"ℹ️ <b>Hasil Pengecekan Close — Update Status Pusat</b>\n"
                            f"━━━━━━━━━━━━━━━━━━━━\n"
                            f"• Total baris diperiksa: <b>{total_dicek}</b>\n"
                            f"• Aman untuk di-Close: <b>0</b> proposal\n"
                            f"• Peringatan Status (belum lengkap): <b>{total_peringatan}</b> proposal"
                        ),
                        parse_mode=ParseMode.HTML,
                    )
                else:
                    logger.info(f"[JADWAL CEKCLOSE] Selesai ({total_dicek} baris): 0 proposal aman untuk di-Close.")
                return

            sumber_tag = "" if is_manual else " <i>(Jadwal Otomatis)</i>"
            lines = [
                f"📋 <b>Daftar Proposal Aman untuk di-Close ({len(kandidat_aman)} Proposal)</b>{sumber_tag}",
                f"<i>Diperiksa: {total_dicek} baris | Peringatan Status dilewati: {total_peringatan}</i>",
                "━━━━━━━━━━━━━━━━━━━━",
            ]
            for idx, item in enumerate(kandidat_aman, start=1):
                lines.append(
                    f"{idx}. <code>{html.escape(item['no_rb'])}</code> | <b>{html.escape(item['bu'])}</b> ({html.escape(item['tanggal'])})\n"
                    f"   No: <code>{html.escape(item['no_proposal'])}</code> | Status: <b>{html.escape(item['status'])}</b>\n"
                    f"   <i>{html.escape(item['judul'][:130])}</i>"
                )

            lines.append("\n⚠️ <i>Klik tombol di bawah untuk mengeksekusi Close pada daftar di atas:</i>")

            keyboard = InlineKeyboardMarkup([
                [
                    InlineKeyboardButton(
                        f"✅ Ya, Close Semua ({len(kandidat_aman)} Proposal)",
                        callback_data="close:exec",
                    ),
                    InlineKeyboardButton("❌ Batal", callback_data="close:cancel"),
                ]
            ])

            await kirim_pesan_panjang(
                bot,
                chat_id,
                "\n".join(lines),
                reply_markup=keyboard,
            )

        except Exception as e:
            logger.exception("Error saat simulasi cek Close Update Status Pusat:")
            await bot.send_message(
                chat_id=chat_id,
                text=f"❌ Gagal memeriksa kandidat Close:\n<code>{html.escape(str(e))}</code>",
                parse_mode=ParseMode.HTML,
            )

async def eksekusi_close_pusat(bot, chat_id: str, is_manual: bool = True):
    if browser_lock.locked():
        if is_manual:
            await bot.send_message(
                chat_id=chat_id,
                text="⏳ Bot sedang sibuk, silakan coba konfirmasi Close beberapa detik lagi.",
            )
        else:
            logger.warning("[JADWAL CLOSE] Browser sedang sibuk, eksekusi jadwal /close dilewati.")
        return

    async with browser_lock:
        state = load_state()
        pending_list = state.get("pending_close_pusat", [])
        if not pending_list:
            if is_manual:
                await bot.send_message(
                    chat_id=chat_id,
                    text="ℹ️ Tidak ada daftar proposal menunggu konfirmasi Close. Jalankan /cekclose terlebih dahulu.",
                )
            else:
                logger.info("[JADWAL CLOSE] Tidak ada proposal menunggu Close (antrean kosong).")
            return

        target_map = {item["unique_key"]: item for item in pending_list}
        sumber_tag = "" if is_manual else " <i>(Jadwal Otomatis)</i>"
        await bot.send_message(
            chat_id=chat_id,
            text=f"⚙️ Mengeksekusi <b>Close</b>{sumber_tag} untuk <b>{len(pending_list)}</b> proposal terkonfirmasi...",
            parse_mode=ParseMode.HTML,
        )

        hasil_eksekusi = []
        sudah_diproses = set()
        berhasil_count = 0

        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(
                    headless=HEADLESS,
                    args=["--no-sandbox", "--disable-dev-shm-usage"],
                )
                context = await browser.new_context(viewport={"width": 1440, "height": 900})
                page = await context.new_page()

                await login_portal(page)
                await navigasi_ke_menu(page, "/admin/updatestatuspusat")
                await _tunggu_baris_tabel(page, timeout_ms=25000)
                await _maksimalkan_rows_per_page(page)

                while True:
                    rows = await page.locator("div.rdt_TableBody div.rdt_TableRow").all()
                    target_row = None
                    matched_item = None

                    for r in rows:
                        reg1 = await _get_cell_text(r, 2)
                        reg2 = await _get_cell_text(r, 3)
                        no_proposal = await _get_cell_text(r, 4) or "-"
                        raw_rb = reg2 if reg2 and reg2 != "-" else (reg1 if reg1 and reg1 != "-" else "-")
                        no_rb = normalize_rb(raw_rb) if raw_rb != "-" else "-"
                        ukey = f"{no_rb}|{no_proposal}"

                        if ukey in target_map and ukey not in sudah_diproses:
                            target_row = r
                            matched_item = target_map[ukey]
                            break

                    if not target_row:
                        next_btn = page.locator("#pagination-next-page")
                        if await next_btn.is_visible() and not await next_btn.is_disabled():
                            await next_btn.click()
                            await page.wait_for_timeout(1200)
                            continue
                        break

                    ukey = matched_item["unique_key"]
                    no_rb = matched_item["no_rb"]
                    sudah_diproses.add(ukey)

                    try:
                        close_btn = target_row.locator(
                            '[data-column-id="12"] button:has-text("Close"), button:has-text("Close")'
                        ).first
                        await close_btn.scroll_into_view_if_needed()
                        await close_btn.click()

                        dialog = page.locator("div.cm-dialog").first
                        await dialog.wait_for(state="visible", timeout=8000)

                        title_text = ""
                        if await dialog.locator(".cm-title").count() > 0:
                            title_text = (await dialog.locator(".cm-title").inner_text()).strip()

                        btn_ya_close = dialog.locator('button:has-text("Ya, Close")').first
                        btn_ya_tetap = dialog.locator('button:has-text("Ya, Tetap Close")').first

                        if (
                            "konfirmasi aksi" in title_text.lower()
                            and await btn_ya_close.count() > 0
                            and await btn_ya_tetap.count() == 0
                        ):
                            await btn_ya_close.click()
                            await dialog.wait_for(state="hidden", timeout=8000)
                            await page.wait_for_timeout(1200)
                            berhasil_count += 1
                            hasil_eksekusi.append(f"• <code>{html.escape(no_rb)}</code> — ✅ Berhasil di-Close")
                            logger.info(f"[CLOSE PUSAT] {no_rb} berhasil di-Close.")
                        else:
                            await _tutup_dialog_batal(page, dialog)
                            hasil_eksekusi.append(
                                f"• <code>{html.escape(no_rb)}</code> — ⚠️ Dilewati (muncul Peringatan Status)"
                            )
                            logger.warning(f"[CLOSE PUSAT] {no_rb} dilewati karena muncul Peringatan Status.")

                    except Exception as err_row:
                        hasil_eksekusi.append(f"• <code>{html.escape(no_rb)}</code> — ❌ Error: {html.escape(str(err_row)[:80])}")
                        logger.error(f"[CLOSE PUSAT] Gagal Close {no_rb}: {err_row}")

                await browser.close()

            for ukey, item in target_map.items():
                if ukey not in sudah_diproses:
                    hasil_eksekusi.append(
                        f"• <code>{html.escape(item['no_rb'])}</code> — ⚠️ Tidak ditemukan lagi di tabel"
                    )

            state["pending_close_pusat"] = []
            save_state(state)

            laporan_text = (
                f"✅ <b>Eksekusi Close Update Status Pusat Selesai</b>\n"
                f"• Berhasil di-Close: <b>{berhasil_count}</b> dari <b>{len(pending_list)}</b> proposal\n\n"
                f"<b>Detail per Nomor RB:</b>\n" + "\n".join(hasil_eksekusi)
            )
            await kirim_pesan_panjang(bot, chat_id, laporan_text)

        except Exception as e:
            logger.exception("Error saat eksekusi Close Update Status Pusat:")
            await bot.send_message(
                chat_id=chat_id,
                text=f"❌ Terjadi error saat eksekusi Close:\n<code>{html.escape(str(e))}</code>",
                parse_mode=ParseMode.HTML,
            )


# ==========================================
# 7. HANDLER COMMAND TELEGRAM
# ==========================================
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    teks = (
        "🤖 <b>Bot Verifikasi Proposal Eureka Group (3 Tahap)</b>\n\n"
        "<b>Perintah Pengecekan & Eksekusi:</b>\n"
        "• /cek — Jalankan verifikasi Inbox Cabang → Update Status Cabang → Inbox Pusat\n"
        "• /lanjut — Approve langsung antrean yang sudah ada di Update Status Cabang & Inbox Pusat\n"
        "• /antrean — Lihat daftar proposal pending di Inbox Cabang\n"
        "• /okdirut — Cek status <b>OK Dirut</b> + tombol <b>Ok Close / Batal</b> per proposal (<code>/okdirut close all</code> untuk close semua)\n"
        "• /cekclose — Cek daftar proposal aman di-Close di Update Status Pusat (konfirmasi dulu)\n"
        "• /detail <code>&lt;ID&gt;</code> — Kirim rincian & semua foto lampiran\n\n"
        "<b>Kontrol & Pengaturan:</b>\n"
        "• /mode <code>auto</code> — Otomatis approve 3 tahap jika AI menyatakan sesuai\n"
        "• /mode <code>confirm</code> — AI lapor dulu, klik Accept 3 tahap via tombol\n"
        "• /mode <code>direct</code> — Tanpa cek AI, langsung approve 3 tahap sampai Inbox Pusat\n"
        "• /jadwal <code>&lt;menit&gt;</code> — Ubah interval & jam operasional jadwal\n"
        "• /pause — Jeda pengecekan otomatis terjadwal\n"
        "• /resume — Aktifkan kembali pengecekan terjadwal\n"
        "• /model <code>&lt;nama&gt;</code> — Ganti model Gemini AI\n\n"
        "<b>Monitoring:</b>\n"
        "• /status — Cek status layanan & konfigurasi aktif\n"
        "• /rekap — Ringkasan hasil verifikasi hari ini\n"
        "• /update — Tarik update terbaru dari GitHub & restart bot"
    )
    await update.message.reply_text(teks, parse_mode=ParseMode.HTML)


async def cmd_cek(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    logger.info("[TELEGRAM] Perintah /cek diterima -> memulai pemeriksaan 3 tahap...")
    asyncio.create_task(proses_pengecekan_antrean(context.bot, ALLOWED_CHAT_ID, is_manual=True))


async def cmd_lanjut(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Memproses seluruh antrean yang sudah lolos ke Update Status Cabang & Inbox Pusat per nomor RB."""
    if not is_authorized(update):
        return
    if browser_lock.locked():
        await update.message.reply_text("⏳ Bot sedang sibuk, coba beberapa detik lagi.")
        return

    msg = await update.message.reply_text(
        "⚙️ Menyelesaikan antrean di <b>Update Status Cabang</b> & <b>Inbox Pusat</b>...",
        parse_mode=ParseMode.HTML,
    )

    async with browser_lock:
        state = load_state()
        count_s2 = 0
        count_s3 = 0
        status_per_rb: dict[str, dict[str, str]] = {}
        error_msg = None

        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(
                    headless=HEADLESS,
                    args=["--no-sandbox", "--disable-dev-shm-usage"],
                )
                page = await (await browser.new_context(viewport={"width": 1366, "height": 768})).new_page()
                await login_portal(page)

                # 1. Sapu bersih antrean di Update Status Cabang (To PST -> Ya, Kirim)
                await navigasi_ke_menu(page, "/admin/updatestatuscabang")
                sudah_s2 = set()
                while True:
                    rows = await page.locator("div.rdt_TableBody div.rdt_TableRow").all()
                    target_row = None
                    rb_code = None

                    for r in rows:
                        raw_reg2 = (await r.locator('[data-column-id="3"]').inner_text()).strip()
                        if not raw_reg2:
                            continue
                        norm_rb = normalize_rb(raw_reg2)
                        if norm_rb in sudah_s2:
                            continue
                        btn_pst = r.locator('button.btn-success:has-text("To PST")').first
                        if await btn_pst.count() > 0:
                            target_row = r
                            rb_code = norm_rb
                            break

                    if not target_row:
                        next_btn = page.locator("#pagination-next-page")
                        if await next_btn.is_visible() and not await next_btn.is_disabled():
                            await next_btn.click()
                            await page.wait_for_timeout(1000)
                            continue
                        break

                    sudah_s2.add(rb_code)
                    status_per_rb.setdefault(rb_code, {"cabang": "⏭️ Sudah PST", "pusat": "⏳ Belum diproses"})
                    try:
                        btn_pst = target_row.locator('button.btn-success:has-text("To PST")').first
                        await btn_pst.scroll_into_view_if_needed()
                        await btn_pst.click()
                        confirm_btn = page.locator('button.cm-btn--confirm:has-text("Ya, Kirim")').first
                        await confirm_btn.wait_for(state="visible", timeout=8000)
                        await confirm_btn.click()
                        await page.wait_for_timeout(1500)
                        count_s2 += 1
                        status_per_rb[rb_code]["cabang"] = "✅ To PST"
                        logger.info(f"[/lanjut] Update Status Cabang {rb_code} -> To PST berhasil.")
                    except Exception as e_item:
                        status_per_rb[rb_code]["cabang"] = "❌ Gagal"
                        logger.error(f"[/lanjut] Gagal Update Status Cabang {rb_code}: {e_item}")

                # 2. Sapu bersih antrean di Inbox Pusat (Arrow Right -> Ya, Proses)
                await navigasi_ke_menu(page, "/admin/inboxpusat")
                sudah_s3 = set()
                while True:
                    rows = await page.locator("div.rdt_TableBody div.rdt_TableRow").all()
                    target_row = None
                    rb_code = None

                    for r in rows:
                        raw_id = (await r.locator('[data-column-id="1"]').inner_text()).strip()
                        if not raw_id:
                            continue
                        norm_rb = normalize_rb(raw_id)
                        if norm_rb in sudah_s3:
                            continue
                        btn_proc = r.locator(
                            'button.btn-success:has(i.fa-arrow-right), [data-column-id="6"] button.btn-success'
                        ).first
                        if await btn_proc.count() > 0:
                            target_row = r
                            rb_code = norm_rb
                            break

                    if not target_row:
                        next_btn = page.locator("#pagination-next-page")
                        if await next_btn.is_visible() and not await next_btn.is_disabled():
                            await next_btn.click()
                            await page.wait_for_timeout(1000)
                            continue
                        break

                    sudah_s3.add(rb_code)
                    status_per_rb.setdefault(rb_code, {"cabang": "⏭️ Sudah PST", "pusat": "⏳ Belum diproses"})
                    try:
                        btn_proc = target_row.locator(
                            'button.btn-success:has(i.fa-arrow-right), [data-column-id="6"] button.btn-success'
                        ).first
                        await btn_proc.scroll_into_view_if_needed()
                        await btn_proc.click()
                        confirm_btn = page.locator('button.cm-btn--confirm:has-text("Ya, Proses")').first
                        await confirm_btn.wait_for(state="visible", timeout=8000)
                        await confirm_btn.click()
                        await page.wait_for_timeout(1500)
                        count_s3 += 1
                        status_per_rb[rb_code]["pusat"] = "✅ Accept"
                        record_recap(state, "accepted", f"{rb_code} (Lanjutan Pusat via /lanjut)")
                        logger.info(f"[/lanjut] Inbox Pusat {rb_code} -> Ya, Proses berhasil.")
                    except Exception as e_item:
                        status_per_rb[rb_code]["pusat"] = "❌ Gagal"
                        logger.error(f"[/lanjut] Gagal Inbox Pusat {rb_code}: {e_item}")

                await browser.close()

        except Exception as e:
            error_msg = str(e)
            logger.exception("Error pada /lanjut:")

        state["pending_stage2"] = []
        state["pending_stage3"] = []
        save_state(state)

        detail_lines = [
            f"• <code>{html.escape(rb_code)}</code> | Cabang: {st['cabang']} | Pusat: {st['pusat']}"
            for rb_code, st in status_per_rb.items()
        ]

        rincian_rb_text = (
            "\n\n<b>Detail Status per Nomor RB:</b>\n" + "\n".join(detail_lines)
            if detail_lines
            else "\n\n<i>Tidak ada antrean RB yang perlu diproses.</i>"
        )
        err_footer = (
            f"\n\n⚠️ <b>Catatan Error:</b> <code>{html.escape(error_msg)}</code>"
            if error_msg
            else ""
        )

        hasil_text = (
            f"✅ <b>Proses Lanjutan Selesai</b>\n"
            f"• Update Status Cabang (To PST): <b>{count_s2}</b> proposal\n"
            f"• Inbox Pusat (Accept): <b>{count_s3}</b> proposal"
            f"{rincian_rb_text}"
            f"{err_footer}"
        )

        try:
            await msg.delete()
        except Exception:
            pass
        await kirim_pesan_panjang(context.bot, ALLOWED_CHAT_ID, hasil_text)


async def cmd_antrean(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    if browser_lock.locked():
        await update.message.reply_text("⏳ Bot sedang sibuk memeriksa portal, coba beberapa detik lagi.")
        return

    msg = await update.message.reply_text("📋 Mengambil daftar antrean Inbox Cabang...")
    async with browser_lock:
        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=HEADLESS, args=["--no-sandbox", "--disable-dev-shm-usage"])
                page = await (await browser.new_context(viewport={"width": 1366, "height": 768})).new_page()
                await login_portal(page)
                await navigasi_ke_menu(page, "/admin/inboxcabang")

                rows = await page.locator("div.rdt_TableBody div.rdt_TableRow").all()
                daftar = []
                for r in rows:
                    cid = (await r.locator('[data-column-id="1"]').inner_text()).strip()
                    bu = (await r.locator('[data-column-id="2"]').inner_text()).strip()
                    tgl = (await r.locator('[data-column-id="3"]').inner_text()).strip()
                    judul = (await r.locator('[data-column-id="4"]').inner_text()).strip()
                    daftar.append(f"• <code>{html.escape(normalize_rb(cid))}</code> | <b>{html.escape(bu)}</b> ({html.escape(tgl)})\n  {html.escape(judul[:110])}...")

                await browser.close()

            if not daftar:
                await msg.edit_text("✨ Inbox Cabang kosong (0 proposal pending).")
            else:
                teks = f"📋 <b>Antrean Inbox Cabang ({len(daftar)} proposal):</b>\n\n" + "\n\n".join(daftar)
                await msg.edit_text(teks[:4096], parse_mode=ParseMode.HTML)
        except Exception as e:
            await msg.edit_text(f"❌ Gagal mengambil antrean: <code>{html.escape(str(e))}</code>", parse_mode=ParseMode.HTML)


async def cmd_detail(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    if not context.args:
        await update.message.reply_text("Gunakan format: <code>/detail 14730</code>", parse_mode=ParseMode.HTML)
        return

    target_id = context.args[0].upper().replace("RB-", "").replace("#", "").strip()
    if browser_lock.locked():
        await update.message.reply_text("⏳ Bot sedang sibuk, coba beberapa detik lagi.")
        return

    msg = await update.message.reply_text(f"🔎 Mengambil detail lengkap proposal <code>{html.escape(normalize_rb(target_id))}</code>...", parse_mode=ParseMode.HTML)

    async with browser_lock:
        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=HEADLESS, args=["--no-sandbox", "--disable-dev-shm-usage"])
                page = await (await browser.new_context(viewport={"width": 1366, "height": 768})).new_page()
                await login_portal(page)
                await navigasi_ke_menu(page, "/admin/inboxcabang")

                found_row = None
                while True:
                    rows = await page.locator("div.rdt_TableBody div.rdt_TableRow").all()
                    for r in rows:
                        cid = (await r.locator('[data-column-id="1"]').inner_text()).strip()
                        if cid == target_id:
                            found_row = r
                            break
                    if found_row:
                        break
                    next_btn = page.locator("#pagination-next-page")
                    if await next_btn.is_visible() and not await next_btn.is_disabled():
                        await next_btn.click()
                        await page.wait_for_timeout(1000)
                    else:
                        break

                if not found_row:
                    await browser.close()
                    await msg.edit_text(f"⚠️ Proposal <code>{html.escape(normalize_rb(target_id))}</code> tidak ditemukan di Inbox Cabang.", parse_mode=ParseMode.HTML)
                    return

                data_proposal, catatan, daftar_gambar = await ekstrak_detail_dan_gambar(page, found_row, target_id)
                await browser.close()

            rincian = "\n".join([f"• <b>{html.escape(k)}:</b> {html.escape(v)}" for k, v in data_proposal.items()])
            teks = (
                f"📄 <b>Detail Proposal {html.escape(normalize_rb(target_id))}</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"{rincian}\n\n"
                f"<b>Catatan:</b>\n{html.escape(catatan[:1200])}"
            )
            await msg.edit_text(
                teks[:4096],
                parse_mode=ParseMode.HTML,
                reply_markup=build_proposal_keyboard(target_id, len(daftar_gambar)),
            )

            if daftar_gambar:
                await kirim_album_gambar(context.bot, ALLOWED_CHAT_ID, target_id, daftar_gambar)

        except Exception as e:
            await msg.edit_text(f"❌ Error mengambil detail: <code>{html.escape(str(e))}</code>", parse_mode=ParseMode.HTML)


async def cmd_mode(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    state = load_state()
    alias_map = {
        "auto": "auto",
        "confirm": "confirm",
        "direct": "direct",
        "bypass": "direct",
        "langsung": "direct",
    }
    arg = context.args[0].lower() if context.args else ""
    if arg not in alias_map:
        await update.message.reply_text(
            f"Mode saat ini: <b>{state['mode'].upper()}</b>\n\n"
            f"Pilihan mode:\n"
            f"• <code>/mode confirm</code> — Cek AI dulu, Accept via tombol\n"
            f"• <code>/mode auto</code> — Cek AI dulu, otomatis Accept 3 tahap jika sesuai\n"
            f"• <code>/mode direct</code> — Tanpa cek AI, langsung Accept 3 tahap sampai Inbox Pusat",
            parse_mode=ParseMode.HTML,
        )
        return

    new_mode = alias_map[arg]
    state["mode"] = new_mode
    save_state(state)
    keterangan_mode = {
        "confirm": "AI melapor dulu, klik Accept 3 tahap via tombol.",
        "auto": "AI langsung approve 3 tahap jika sesuai.",
        "direct": "Tanpa cek AI, langsung eksekusi Accept 3 tahap sampai Inbox Pusat.",
    }
    await update.message.reply_text(
        f"✅ Mode diubah ke <b>{new_mode.upper()}</b>.\n{keterangan_mode[new_mode]}",
        parse_mode=ParseMode.HTML,
    )


async def cmd_pause(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    state = load_state()
    state["paused"] = True
    save_state(state)
    await update.message.reply_text("⏸️ Pengecekan otomatis terjadwal <b>DIJEDA</b>. Perintah /cek manual tetap aktif.", parse_mode=ParseMode.HTML)


async def cmd_resume(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    state = load_state()
    state["paused"] = False
    save_state(state)
    await update.message.reply_text("▶️ Pengecekan otomatis terjadwal <b>DIAKTIFKAN KEMBALI</b>.", parse_mode=ParseMode.HTML)


async def cmd_model(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    state = load_state()
    if not context.args:
        await update.message.reply_text(
            f"Model aktif: <code>{html.escape(state['model'])}</code>\nContoh ganti: <code>/model gemini-3.5-flash</code> atau <code>/model gemini-3.5-flash-lite</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    new_model = context.args[0].strip()
    state["model"] = new_model
    save_state(state)
    await update.message.reply_text(f"✅ Model AI diubah ke <code>{html.escape(new_model)}</code>.", parse_mode=ParseMode.HTML)


async def cmd_jadwal(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    state = load_state()
    interval_now = int(state.get("interval_minutes", 15))
    work_only_now = bool(state.get("work_hours_only", True))
    act_start_now = state.get("active_start", "06:00")
    act_end_now = state.get("active_end", "00:00")
    cc_time_now = state.get("cekclose_time", "01:00")
    cc_enabled_now = bool(state.get("cekclose_enabled", True))
    cl_time_now = state.get("close_time", "03:00")
    cl_enabled_now = bool(state.get("close_enabled", True))

    if not context.args:
        status_str = "⏸️ Dijeda (Paused)" if state.get("paused") else "▶️ Aktif"
        jam_str = f"{act_start_now}–{act_end_now} WIB (Setiap Hari)" if work_only_now else "24 Jam (Setiap Hari)"
        cc_str = f"▶️ Setiap hari pukul <b>{cc_time_now} WIB</b>" if cc_enabled_now else "⏸️ Nonaktif"
        cl_str = f"▶️ Setiap hari pukul <b>{cl_time_now} WIB</b>" if cl_enabled_now else "⏸️ Nonaktif"
        await update.message.reply_text(
            f"⏰ <b>Pengaturan Jadwal Otomatis</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"• <b>Status Cek Antrean:</b> {status_str}\n"
            f"• <b>Interval Cek:</b> Tiap <b>{interval_now} menit</b>\n"
            f"• <b>Jam Operasional:</b> {jam_str}\n"
            f"• <b>Jadwal /cekclose Harian:</b> {cc_str}\n"
            f"• <b>Jadwal /close Harian:</b> {cl_str}\n\n"
            f"<b>Cara Ubah Jadwal:</b>\n"
            f"• <code>/jadwal 15</code> — Ubah interval cek (contoh: 15, 30, 60 menit)\n"
            f"• <code>/jadwal jamaktif</code> — Aktifkan mode jam terbatas (<code>{act_start_now}–{act_end_now} WIB</code>)\n"
            f"• <code>/jadwal jam 06:00-00:00</code> — Atur rentang jam operasional cek\n"
            f"• <code>/jadwal 24jam</code> — Aktifkan cek 24 jam penuh\n"
            f"• <code>/jadwal cekclose 01:00</code> / <code>off</code> — Atur jadwal /cekclose\n"
            f"• <code>/jadwal close 03:00</code> / <code>off</code> — Atur jadwal /close",
            parse_mode=ParseMode.HTML,
        )
        return

    arg = context.args[0].strip().lower()

    if arg == "cekclose":
        sub_arg = context.args[1].strip().lower() if len(context.args) > 1 else ""
        if sub_arg == "off":
            state["cekclose_enabled"] = False
            save_state(state)
            await update.message.reply_text("⏸️ Jadwal harian <b>/cekclose</b> dinonaktifkan.", parse_mode=ParseMode.HTML)
            return
        if sub_arg == "on":
            state["cekclose_enabled"] = True
            save_state(state)
            await update.message.reply_text(
                f"▶️ Jadwal harian <b>/cekclose</b> diaktifkan kembali (pukul <b>{cc_time_now} WIB</b>).",
                parse_mode=ParseMode.HTML,
            )
            return
        if ":" in sub_arg:
            parts = sub_arg.split(":", 1)
            if parts[0].isdigit() and parts[1].isdigit():
                hh, mm = int(parts[0]), int(parts[1])
                if 0 <= hh <= 23 and 0 <= mm <= 59:
                    formatted_t = f"{hh:02d}:{mm:02d}"
                    state["cekclose_time"] = formatted_t
                    state["cekclose_enabled"] = True
                    save_state(state)

                    for job in context.job_queue.get_jobs_by_name("daily_cekclose_job"):
                        job.schedule_removal()

                    context.job_queue.run_daily(
                        scheduled_cekclose,
                        time=dt_time(hour=hh, minute=mm, tzinfo=WIB),
                        name="daily_cekclose_job",
                    )
                    await update.message.reply_text(
                        f"✅ Jadwal harian <b>/cekclose</b> diatur setiap hari pukul <b>{formatted_t} WIB</b>.",
                        parse_mode=ParseMode.HTML,
                    )
                    return

        await update.message.reply_text(
            "⚠️ Format waktu tidak valid. Gunakan contoh <code>/jadwal cekclose 01:00</code> atau <code>/jadwal cekclose off</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    if arg == "close":
        sub_arg = context.args[1].strip().lower() if len(context.args) > 1 else ""
        if sub_arg == "off":
            state["close_enabled"] = False
            save_state(state)
            await update.message.reply_text("⏸️ Jadwal harian <b>/close</b> dinonaktifkan.", parse_mode=ParseMode.HTML)
            return
        if sub_arg == "on":
            state["close_enabled"] = True
            save_state(state)
            await update.message.reply_text(
                f"▶️ Jadwal harian <b>/close</b> diaktifkan kembali (pukul <b>{cl_time_now} WIB</b>).",
                parse_mode=ParseMode.HTML,
            )
            return
        if ":" in sub_arg:
            parts = sub_arg.split(":", 1)
            if parts[0].isdigit() and parts[1].isdigit():
                hh, mm = int(parts[0]), int(parts[1])
                if 0 <= hh <= 23 and 0 <= mm <= 59:
                    formatted_t = f"{hh:02d}:{mm:02d}"
                    state["close_time"] = formatted_t
                    state["close_enabled"] = True
                    save_state(state)

                    for job in context.job_queue.get_jobs_by_name("daily_close_job"):
                        job.schedule_removal()

                    context.job_queue.run_daily(
                        scheduled_close,
                        time=dt_time(hour=hh, minute=mm, tzinfo=WIB),
                        name="daily_close_job",
                    )
                    await update.message.reply_text(
                        f"✅ Jadwal harian <b>/close</b> diatur setiap hari pukul <b>{formatted_t} WIB</b>.",
                        parse_mode=ParseMode.HTML,
                    )
                    return

        await update.message.reply_text(
            "⚠️ Format waktu tidak valid. Gunakan contoh <code>/jadwal close 03:00</code> atau <code>/jadwal close off</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    if arg in ("jamaktif", "jamkerja"):
        state["work_hours_only"] = True
        save_state(state)
        await update.message.reply_text(
            f"✅ Mode jam terbatas diaktifkan: cek otomatis berjalan pukul <b>{act_start_now}–{act_end_now} WIB</b> (tiap <b>{interval_now} menit</b>).",
            parse_mode=ParseMode.HTML,
        )
        return

    if arg == "jam":
        raw_range = "".join(context.args[1:]).strip().replace("s/d", "-").replace("sd", "-")
        if "-" in raw_range:
            s_part, e_part = raw_range.split("-", 1)
            if ":" in s_part and ":" in e_part:
                sh_s, sm_s = s_part.split(":", 1)
                eh_s, em_s = e_part.split(":", 1)
                if sh_s.isdigit() and sm_s.isdigit() and eh_s.isdigit() and em_s.isdigit():
                    sh, sm, eh, em = int(sh_s), int(sm_s), int(eh_s), int(em_s)
                    if 0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 23 and 0 <= em <= 59:
                        fmt_start = f"{sh:02d}:{sm:02d}"
                        fmt_end = f"{eh:02d}:{em:02d}"
                        state["active_start"] = fmt_start
                        state["active_end"] = fmt_end
                        state["work_hours_only"] = True
                        save_state(state)
                        await update.message.reply_text(
                            f"✅ Jam operasional cek diatur ke <b>{fmt_start}–{fmt_end} WIB</b> (tiap <b>{interval_now} menit</b>).",
                            parse_mode=ParseMode.HTML,
                        )
                        return

        await update.message.reply_text(
            "⚠️ Format rentang jam tidak valid. Gunakan contoh <code>/jadwal jam 06:00-00:00</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    if arg == "24jam":
        state["work_hours_only"] = False
        save_state(state)
        await update.message.reply_text(
            f"✅ Mode <b>24 Jam</b> diaktifkan: cek otomatis berjalan setiap hari tiap <b>{interval_now} menit</b>.",
            parse_mode=ParseMode.HTML,
        )
        return

    if arg.isdigit():
        menit = int(arg)
        if menit < 1 or menit > 1440:
            await update.message.reply_text("⚠️ Masukkan interval antara <b>1</b> sampai <b>1440</b> menit.", parse_mode=ParseMode.HTML)
            return

        state["interval_minutes"] = menit
        save_state(state)

        for job in context.job_queue.get_jobs_by_name("auto_check_job"):
            job.schedule_removal()

        context.job_queue.run_repeating(
            scheduled_check,
            interval=menit * 60,
            first=15,
            name="auto_check_job",
        )
        mode_jam = f"{act_start_now}–{act_end_now} WIB" if work_only_now else "24 Jam"
        await update.message.reply_text(
            f"✅ Interval cek otomatis diubah menjadi tiap <b>{menit} menit</b> (Jam aktif: <b>{mode_jam}</b>).",
            parse_mode=ParseMode.HTML,
        )
        return

    await update.message.reply_text(
        "⚠️ Perintah tidak dikenali. Kirim <code>/jadwal</code> untuk melihat format pengaturan.",
        parse_mode=ParseMode.HTML,
    )

async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    state = load_state()
    interval_now = int(state.get("interval_minutes", CHECK_INTERVAL_MINUTES))
    work_only_now = bool(state.get("work_hours_only", WORK_HOURS_ONLY))
    status_jadwal = "⏸️ Dijeda (Paused)" if state["paused"] else f"▶️ Aktif (tiap {interval_now} menit)"
    jam_kerja = f"{load_state().get('active_start', '06:00')}–{load_state().get('active_end', '00:00')} WIB" if work_only_now else "24 Jam"
    teks = (
        f"📡 <b>Status Bot Verifikasi Proposal</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"• <b>Alur:</b> Inbox Cabang → Update Status Cabang → Inbox Pusat\n"
        f"• <b>Jadwal Otomatis:</b> {status_jadwal}\n"
        f"• <b>Jam Operasional:</b> {jam_kerja}\n"
        f"• <b>Jadwal /cekclose:</b> {'Setiap hari ' + state.get('cekclose_time', '01:00') + ' WIB' if state.get('cekclose_enabled', True) else 'Nonaktif'}\n"
        f"• <b>Jadwal /close:</b> {'Setiap hari ' + state.get('close_time', '03:00') + ' WIB' if state.get('close_enabled', True) else 'Nonaktif'}\n"
        f"• <b>Mode Eksekusi:</b> <code>{state['mode'].upper()}</code>\n"
        f"• <b>Model Gemini:</b> <code>{html.escape(state['model'])}</code>\n"
        f"• <b>Cek Terakhir:</b> {html.escape(state['last_run'])}\n"
        f"• <b>Sisa Inbox Cabang:</b> {state['last_queue_count']} proposal\n"
        f"• <b>ID Diabaikan:</b> {len(state.get('ignored_ids', []))} item"
    )
    await update.message.reply_text(teks, parse_mode=ParseMode.HTML)


async def cmd_rekap(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    state = load_state()
    today = datetime.now(WIB).strftime("%Y-%m-%d")
    recap = state.get("daily_recap", {}).get(today, {"accepted": [], "held": []})

    acc_list = "\n".join([f"  • {html.escape(x)}" for x in recap["accepted"]]) or "  - Belum ada"
    held_list = "\n".join([f"  • {html.escape(x)}" for x in recap["held"]]) or "  - Tidak ada"

    teks = (
        f"📅 <b>Rekap Verifikasi Hari Ini ({today})</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"✅ <b>Selesai Di-Accept ({len(recap['accepted'])}):</b>\n{acc_list}\n\n"
        f"⚠️ <b>Tertahan / Menunggu ({len(recap['held'])}):</b>\n{held_list}"
    )
    await kirim_pesan_panjang(context.bot, ALLOWED_CHAT_ID, teks)


async def cmd_okdirut(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return

    args_joined = " ".join(context.args).strip().lower() if context.args else ""

    if args_joined in ("close all", "closeall", "close"):
        logger.info("[TELEGRAM] Perintah /okdirut close all diterima -> mengeksekusi Close OK Dirut aman...")
        asyncio.create_task(
            eksekusi_close_okdirut(
                context.bot,
                ALLOWED_CHAT_ID,
                target_short_ids=None,
                scan_if_empty=True,
            )
        )
        return

    tampilkan_semua = args_joined in ("semua", "all")
    logger.info(f"[TELEGRAM] Perintah /okdirut diterima (semua={tampilkan_semua})...")
    asyncio.create_task(
        cek_status_ok_dirut(
            context.bot,
            ALLOWED_CHAT_ID,
            is_manual=True,
            tampilkan_semua=tampilkan_semua,
        )
    )


async def cmd_cekclose(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    logger.info("[TELEGRAM] Perintah /cekclose diterima -> memulai simulasi cek Close...")
    asyncio.create_task(cek_kandidat_close_pusat(context.bot, ALLOWED_CHAT_ID))


async def cmd_close(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return
    logger.info("[TELEGRAM] Perintah /close diterima -> mengeksekusi daftar Close terkonfirmasi...")
    asyncio.create_task(eksekusi_close_pusat(context.bot, ALLOWED_CHAT_ID))


async def _jalankan_perintah_shell(cmd_args: list[str], cwd: str) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd_args,
        cwd=cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    stdout, _ = await proc.communicate()
    output = stdout.decode("utf-8", errors="replace").strip() if stdout else ""
    return proc.returncode, output


async def cmd_update(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_authorized(update):
        return

    force_update = bool(context.args and context.args[0].strip().lower() == "force")
    if browser_lock.locked() and not force_update:
        await update.message.reply_text(
            "⏳ Bot sedang menjalankan proses browser saat ini. Tunggu selesai atau kirim <code>/update force</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    repo_dir = os.path.dirname(os.path.abspath(__file__))
    status_msg = await update.message.reply_text("🔄 Menarik pembaruan terbaru dari GitHub...")

    try:
        # Simpan hash commit sebelum pull untuk deteksi perubahan requirements.txt
        _, old_head = await _jalankan_perintah_shell(["git", "rev-parse", "--short", "HEAD"], repo_dir)

        rc_pull, out_pull = await _jalankan_perintah_shell(
            ["git", "pull", "--ff-only", "origin", "main"],
            repo_dir,
        )
        if rc_pull != 0:
            await status_msg.edit_text(
                f"❌ <b>Gagal melakukan git pull:</b>\n<code>{html.escape(out_pull[:3000])}</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        _, new_head = await _jalankan_perintah_shell(["git", "rev-parse", "--short", "HEAD"], repo_dir)

        # Jika requirements.txt ikut berubah, perbarui dependensi venv otomatis
        req_note = ""
        if old_head and new_head and old_head != new_head:
            _, changed_files = await _jalankan_perintah_shell(
                ["git", "diff", "--name-only", old_head, new_head],
                repo_dir,
            )
            if "requirements.txt" in changed_files.splitlines():
                await status_msg.edit_text("📦 Memperbarui dependensi dari <code>requirements.txt</code>...", parse_mode=ParseMode.HTML)
                rc_pip, out_pip = await _jalankan_perintah_shell(
                    [sys.executable, "-m", "pip", "install", "-r", "requirements.txt"],
                    repo_dir,
                )
                if rc_pip != 0:
                    await status_msg.edit_text(
                        f"❌ <b>Gagal install requirements.txt:</b>\n<code>{html.escape(out_pip[:3000])}</code>",
                        parse_mode=ParseMode.HTML,
                    )
                    return
                req_note = "\n• Dependensi <code>requirements.txt</code> diperbarui."

        # Validasi sintaks sebelum restart agar bot tidak mati jika kode bermasalah
        rc_compile, out_compile = await _jalankan_perintah_shell(
            [sys.executable, "-m", "py_compile", os.path.abspath(__file__)],
            repo_dir,
        )
        if rc_compile != 0:
            await status_msg.edit_text(
                f"🚨 <b>Update dibatalkan (Syntax Error terdeteksi):</b>\n<code>{html.escape(out_compile[:3000])}</code>",
                parse_mode=ParseMode.HTML,
            )
            return

        if "Already up to date." in out_pull and not force_update:
            await status_msg.edit_text(
                f"✅ Kode sudah versi terbaru (<code>{html.escape(new_head)}</code>).\n"
                f"<i>Kirim <code>/update force</code> jika tetap ingin me-restart bot.</i>",
                parse_mode=ParseMode.HTML,
            )
            return

        await status_msg.edit_text(
            f"✅ <b>Update Berhasil!</b>\n"
            f"• Commit: <code>{html.escape(old_head)}</code> → <code>{html.escape(new_head)}</code>{req_note}\n"
            f"• Log Git: <code>{html.escape(out_pull[:600])}</code>\n\n"
            f"♻️ <i>Merestart bot sekarang...</i>",
            parse_mode=ParseMode.HTML,
        )

        logger.info(f"[UPDATE] Berhasil pull ({old_head} -> {new_head}), merestart proses bot...")
        await asyncio.sleep(1.5)
        sys.stdout.flush()
        sys.stderr.flush()
        os.execv(sys.executable, [sys.executable, os.path.abspath(__file__)])

    except Exception as e:
        logger.exception("Error saat menjalankan /update:")
        await status_msg.edit_text(
            f"❌ Terjadi kesalahan saat update:\n<code>{html.escape(str(e))}</code>",
            parse_mode=ParseMode.HTML,
        )


# ==========================================
# 8. HANDLER INLINE BUTTONS (CALLBACK)
# ==========================================
async def kirim_album_gambar(bot, chat_id: str, row_id: str, paths: list[str]):
    valid_paths = [p for p in paths if os.path.exists(p)]
    if not valid_paths:
        return
    rb_code = normalize_rb(row_id)
    if len(valid_paths) == 1:
        with open(valid_paths[0], "rb") as f:
            await bot.send_photo(chat_id=chat_id, photo=f, caption=f"Lampiran {rb_code}")
        return

    for i in range(0, len(valid_paths), 10):
        batch = valid_paths[i : i + 10]
        files = [open(p, "rb") for p in batch]
        try:
            media = [
                InputMediaPhoto(
                    media=f,
                    caption=f"Lampiran {rb_code} ({idx + 1 + i}/{len(valid_paths)})" if idx == 0 else None,
                )
                for idx, f in enumerate(files)
            ]
            await bot.send_media_group(chat_id=chat_id, media=media)
        finally:
            for f in files:
                f.close()


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_authorized(update):
        await query.answer("Akses ditolak.", show_alert=True)
        return

    await query.answer()
    action, row_id = query.data.split(":", 1)

    if action == "close":
        await query.edit_message_reply_markup(reply_markup=None)
        if row_id == "exec":
            asyncio.create_task(eksekusi_close_pusat(context.bot, ALLOWED_CHAT_ID))
        else:
            st = load_state()
            st["pending_close_pusat"] = []
            save_state(st)
            await context.bot.send_message(
                chat_id=ALLOWED_CHAT_ID,
                text="❌ Eksekusi Close dibatalkan. Tidak ada proposal yang di-Close.",
            )
        return

    if action == "okclose":
        parts = row_id.split(":", 1)
        sub_act = parts[0]
        target_sid = parts[1] if len(parts) > 1 else ""

        if sub_act == "cancel":
            st = load_state()
            saved_list = st.get("okdirut_safe_close", [])
            cancelled_item = next((x for x in saved_list if x.get("short_id") == target_sid), None)
            st["okdirut_safe_close"] = [x for x in saved_list if x.get("short_id") != target_sid]
            save_state(st)
            await query.edit_message_reply_markup(reply_markup=None)
            rb_label = cancelled_item["no_rb"] if cancelled_item else target_sid
            await context.bot.send_message(
                chat_id=ALLOWED_CHAT_ID,
                text=f"❌ Batal di-Close untuk <code>{html.escape(rb_label)}</code>.",
                parse_mode=ParseMode.HTML,
            )
            return

        if sub_act == "one":
            await query.edit_message_reply_markup(reply_markup=None)
            asyncio.create_task(
                eksekusi_close_okdirut(
                    context.bot,
                    ALLOWED_CHAT_ID,
                    target_short_ids=[target_sid],
                    scan_if_empty=False,
                )
            )
            return

        if sub_act == "all":
            await query.edit_message_reply_markup(reply_markup=None)
            asyncio.create_task(
                eksekusi_close_okdirut(
                    context.bot,
                    ALLOWED_CHAT_ID,
                    target_short_ids=None,
                    scan_if_empty=True,
                )
            )
            return
    rb_code = normalize_rb(row_id)
    state = load_state()

    if action == "ignore":
        ignored = set(state.get("ignored_ids", []))
        ignored.add(row_id)
        state["ignored_ids"] = list(ignored)
        save_state(state)
        await query.edit_message_reply_markup(reply_markup=None)
        await context.bot.send_message(
            chat_id=ALLOWED_CHAT_ID,
            text=f"⏭️ Proposal <code>{html.escape(rb_code)}</code> dimasukkan ke daftar abaikan.",
            parse_mode=ParseMode.HTML,
        )
        return

    if action == "imgs":
        folder = os.path.join("temp_lampiran", row_id)
        local_imgs = sorted(
            [os.path.join(folder, fn) for fn in os.listdir(folder)]
        ) if os.path.exists(folder) else []

        if local_imgs:
            await kirim_album_gambar(context.bot, ALLOWED_CHAT_ID, row_id, local_imgs)
        else:
            await context.bot.send_message(
                chat_id=ALLOWED_CHAT_ID,
                text=f"Cache gambar lokal kosong. Jalankan <code>/detail {html.escape(row_id)}</code> untuk mengunduh ulang dari portal.",
                parse_mode=ParseMode.HTML,
            )
        return

    if action == "accept":
        if browser_lock.locked():
            await context.bot.send_message(chat_id=ALLOWED_CHAT_ID, text="⏳ Bot sedang sibuk, silakan klik Accept beberapa detik lagi.")
            return

        status_msg = await context.bot.send_message(
            chat_id=ALLOWED_CHAT_ID,
            text=f"⚙️ Mengeksekusi 3 tahap untuk proposal <code>{html.escape(rb_code)}</code>...",
            parse_mode=ParseMode.HTML,
        )

        async with browser_lock:
            try:
                async with async_playwright() as p:
                    browser = await p.chromium.launch(headless=HEADLESS, args=["--no-sandbox", "--disable-dev-shm-usage"])
                    page = await (await browser.new_context(viewport={"width": 1366, "height": 768})).new_page()
                    await login_portal(page)

                    ok1 = await proses_tahap1_inbox_cabang(page, row_id)
                    ok2 = await proses_tahap2_update_status_cabang(page, row_id)
                    ok3 = await proses_tahap3_inbox_pusat(page, row_id)

                    await browser.close()

                s1_str = "✅" if ok1 else "⚠️ (tidak ada/sudah lewat)"
                s2_str = "✅ To PST" if ok2 else "⚠️ (tidak ada/sudah lewat)"
                s3_str = "✅ Accept" if ok3 else "⚠️ (tidak ada/sudah lewat)"

                if ok3 or (ok1 and ok2):
                    record_recap(state, "accepted", f"{rb_code} (Manual 3 Tahap via Telegram)")
                    save_state(state)
                    shutil.rmtree(os.path.join("temp_lampiran", row_id), ignore_errors=True)
                    await query.edit_message_reply_markup(reply_markup=None)

                await status_msg.edit_text(
                    f"📋 <b>Hasil Eksekusi Proposal {html.escape(rb_code)}:</b>\n"
                    f"1. Inbox Cabang (Ya, Proses): {s1_str}\n"
                    f"2. Update Status Cabang: {s2_str}\n"
                    f"3. Inbox Pusat: {s3_str}",
                    parse_mode=ParseMode.HTML,
                )
            except Exception as e:
                await status_msg.edit_text(
                    f"❌ Gagal eksekusi 3 tahap pada <code>{html.escape(rb_code)}</code>:\n<code>{html.escape(str(e))}</code>",
                    parse_mode=ParseMode.HTML,
                )


# ==========================================
# 9. PENJADWAL OTOMATIS & LIFECYCLE BOT
# ==========================================
def _dalam_jam_aktif(now_time: dt_time, start_str: str = "06:00", end_str: str = "00:00") -> bool:
    try:
        sh, sm = map(int, start_str.split(":"))
        eh, em = map(int, end_str.split(":"))
        t_start = dt_time(sh, sm)
        t_end = dt_time(eh, em)
    except Exception:
        t_start = dt_time(6, 0)
        t_end = dt_time(0, 0)

    if t_start == t_end:
        return True
    if t_end == dt_time(0, 0):
        return now_time >= t_start or now_time == dt_time(0, 0)
    if t_start < t_end:
        return t_start <= now_time <= t_end
    return now_time >= t_start or now_time <= t_end


async def scheduled_check(context: ContextTypes.DEFAULT_TYPE):
    state = load_state()
    if state.get("paused", False):
        return

    if state.get("work_hours_only", True):
        now = datetime.now(WIB)
        start_str = state.get("active_start", "06:00")
        end_str = state.get("active_end", "00:00")
        if not _dalam_jam_aktif(now.time(), start_str, end_str):
            return

    await proses_pengecekan_antrean(context.bot, ALLOWED_CHAT_ID, is_manual=False)
    await cek_status_ok_dirut(context.bot, ALLOWED_CHAT_ID, is_manual=False, tampilkan_semua=False)

async def scheduled_cekclose(context: ContextTypes.DEFAULT_TYPE):
    state = load_state()
    if not state.get("cekclose_enabled", True):
        return
    jam_cfg = state.get("cekclose_time", "01:00")
    logger.info(f"[JADWAL CEKCLOSE] Menjalankan pengecekan harian /cekclose ({jam_cfg} WIB)...")
    await cek_kandidat_close_pusat(context.bot, ALLOWED_CHAT_ID, is_manual=False)


async def scheduled_close(context: ContextTypes.DEFAULT_TYPE):
    state = load_state()
    if not state.get("close_enabled", True):
        return
    jam_cfg = state.get("close_time", "03:00")
    logger.info(f"[JADWAL CLOSE] Menjalankan eksekusi harian /close ({jam_cfg} WIB)...")
    await eksekusi_close_pusat(context.bot, ALLOWED_CHAT_ID, is_manual=False)


async def post_init(application: Application):
    await application.bot.set_my_commands(
        [
            BotCommand("cek", "Cek & proses 3 tahap dari Inbox Cabang"),
            BotCommand("lanjut", "Proses antrean Update Status Cabang & Inbox Pusat"),
            BotCommand("antrean", "Lihat daftar proposal pending Inbox Cabang"),
            BotCommand("okdirut", "Cek status OK Dirut di Update Status Pusat"),
            BotCommand("cekclose", "Cek daftar aman di-Close di Update Status Pusat"),
            BotCommand("detail", "Ambil detail & foto lampiran proposal"),
            BotCommand("mode", "Ubah mode (auto / confirm / direct)"),
            BotCommand("status", "Cek status bot & konfigurasi"),
            BotCommand("rekap", "Rekap verifikasi hari ini"),
            BotCommand("update", "Tarik update dari GitHub & restart bot"),
            BotCommand("jadwal", "Atur interval & jam operasional otomatis"),
            BotCommand("pause", "Jeda pengecekan terjadwal"),
            BotCommand("resume", "Aktifkan pengecekan terjadwal"),
            BotCommand("model", "Ganti model Gemini AI"),
        ]
    )

    state = load_state()
    waktu_wib = datetime.now(WIB).strftime("%d %b %Y, %H:%M:%S WIB")
    jadwal_str = "Dijeda (Paused)" if state.get("paused") else f"Tiap {state.get('interval_minutes', CHECK_INTERVAL_MINUTES)} menit"
    try:
        await application.bot.send_message(
            chat_id=ALLOWED_CHAT_ID,
            text=(
                f"🟢 <b>BOT VERIFIKASI PROPOSAL AKTIF</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"• <b>Waktu Mulai:</b> {waktu_wib}\n"
                f"• <b>Mode Aktif:</b> <code>{state['mode'].upper()}</code>\n"
                f"• <b>Model AI:</b> <code>{html.escape(state['model'])}</code>\n"
                f"• <b>Jadwal Cek:</b> {jadwal_str}\n"
                f"• <b>Jadwal /cekclose:</b> {'Setiap hari ' + state.get('cekclose_time', '01:00') + ' WIB' if state.get('cekclose_enabled', True) else 'Nonaktif'}\n"
                f"• <b>Jadwal /close:</b> {'Setiap hari ' + state.get('close_time', '03:00') + ' WIB' if state.get('close_enabled', True) else 'Nonaktif'}"
            ),
            parse_mode=ParseMode.HTML,
        )
    except Exception as e:
        logger.warning(f"Gagal mengirim notifikasi bot aktif ke Telegram: {e}")


async def post_shutdown(application: Application):
    waktu_wib = datetime.now(WIB).strftime("%d %b %Y, %H:%M:%S WIB")
    logger.info("Bot dimatikan, mengirim notifikasi ke Telegram...")
    try:
        await application.bot.send_message(
            chat_id=ALLOWED_CHAT_ID,
            text=(
                f"🔴 <b>BOT VERIFIKASI PROPOSAL DIMATIKAN</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"• <b>Waktu Berhenti:</b> {waktu_wib}\n"
                f"• <b>Keterangan:</b> Script dihentikan (manual / restart layanan)."
            ),
            parse_mode=ParseMode.HTML,
        )
    except Exception as e:
        logger.warning(f"Gagal mengirim notifikasi bot mati ke Telegram: {e}")


def kirim_notif_crash_sync(pesan_error: str):
    waktu_wib = datetime.now(WIB).strftime("%d %b %Y, %H:%M:%S WIB")
    teks = (
        f"🚨 <b>BOT VERIFIKASI PROPOSAL CRASH / ERROR</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"• <b>Waktu:</b> {waktu_wib}\n"
        f"• <b>Penyebab:</b> <code>{html.escape(pesan_error[:500])}</code>"
    )
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    data = urllib.parse.urlencode({
        "chat_id": ALLOWED_CHAT_ID,
        "text": teks,
        "parse_mode": "HTML",
    }).encode("utf-8")
    try:
        urllib.request.urlopen(url, data=data, timeout=10)
    except Exception:
        pass


def main():
    app = (
        Application.builder()
        .token(TELEGRAM_BOT_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    app.add_handler(CommandHandler(["start", "help"], cmd_start))
    app.add_handler(CommandHandler("cek", cmd_cek))
    app.add_handler(CommandHandler("lanjut", cmd_lanjut))
    app.add_handler(CommandHandler("antrean", cmd_antrean))
    app.add_handler(CommandHandler("okdirut", cmd_okdirut))
    app.add_handler(CommandHandler("cekclose", cmd_cekclose))
    app.add_handler(CommandHandler("close", cmd_close))
    app.add_handler(CommandHandler("detail", cmd_detail))
    app.add_handler(CommandHandler("mode", cmd_mode))
    app.add_handler(CommandHandler("jadwal", cmd_jadwal))
    app.add_handler(CommandHandler("pause", cmd_pause))
    app.add_handler(CommandHandler("resume", cmd_resume))
    app.add_handler(CommandHandler("model", cmd_model))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("rekap", cmd_rekap))
    app.add_handler(CommandHandler("update", cmd_update))
    app.add_handler(CallbackQueryHandler(handle_callback))

    init_state = load_state()
    init_interval = int(init_state.get("interval_minutes", 15))
    app.job_queue.run_repeating(
        scheduled_check,
        interval=init_interval * 60,
        first=15,
        name="auto_check_job",
    )

    cekclose_time_str = init_state.get("cekclose_time", "01:00")
    cc_hour, cc_minute = map(int, cekclose_time_str.split(":"))
    app.job_queue.run_daily(
        scheduled_cekclose,
        time=dt_time(hour=cc_hour, minute=cc_minute, tzinfo=WIB),
        name="daily_cekclose_job",
    )

    close_time_str = init_state.get("close_time", "03:00")
    cl_hour, cl_minute = map(int, close_time_str.split(":"))
    app.job_queue.run_daily(
        scheduled_close,
        time=dt_time(hour=cl_hour, minute=cl_minute, tzinfo=WIB),
        name="daily_close_job",
    )

    logger.info("====================================================")
    logger.info("🤖 BOT VERIFIKASI PROPOSAL EUREKA GROUP AKTIF")
    logger.info(f"   Mode Default : {'CONFIRM' if DEFAULT_DRY_RUN else 'AUTO'} | Model: {DEFAULT_MODEL}")
    logger.info(f"   Jadwal Cek   : Tiap {CHECK_INTERVAL_MINUTES} menit ({'Jam Kerja' if WORK_HOURS_ONLY else '24 Jam'})")
    logger.info("   Menunggu perintah dari Telegram...")
    logger.info("====================================================")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as fatal_err:
        logger.exception("Bot berhenti karena error fatal:")
        kirim_notif_crash_sync(str(fatal_err))
        raise
