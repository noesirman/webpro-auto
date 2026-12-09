import os
import shutil
from dotenv import load_dotenv
from pydantic import BaseModel, Field
from playwright.sync_api import sync_playwright
from google import genai
from google.genai import types

# ==========================================
# 1. MUAT KONFIGURASI DARI .ENV
# ==========================================
load_dotenv()

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
URL_PORTAL = os.getenv("URL_PORTAL", "https://proposal.eurekagroup.id").rstrip("/")
PORTAL_USERNAME = os.getenv("PORTAL_USERNAME")
PORTAL_PASSWORD = os.getenv("PORTAL_PASSWORD")

DRY_RUN = os.getenv("DRY_RUN", "True").lower() == "true"
HEADLESS = os.getenv("HEADLESS", "True").lower() == "true"

if not all([GEMINI_API_KEY, URL_PORTAL, PORTAL_USERNAME, PORTAL_PASSWORD]):
    raise ValueError("Konfigurasi .env belum lengkap! Pastikan GEMINI_API_KEY, URL_PORTAL, PORTAL_USERNAME, dan PORTAL_PASSWORD terisi.")

client = genai.Client(api_key=GEMINI_API_KEY)


class HasilVerifikasi(BaseModel):
    sesuai: bool = Field(description="True jika semua data pengajuan cocok dengan bukti gambar lampiran, False jika ada selisih atau bukti kurang jelas.")
    ringkasan: str = Field(description="Penjelasan singkat hasil pengecekan dalam Bahasa Indonesia.")
    daftar_selisih: list[str] = Field(description="Daftar poin ketidaksesuaian antara inputan web dan lampiran gambar (kosong jika sesuai).")


# ==========================================
# 2. FUNGSI PENGECEKAN AI (MULTI-GAMBAR)
# ==========================================
def cek_kesesuaian_ai(data_proposal: dict, catatan: str, daftar_gambar: list[str]) -> HasilVerifikasi:
    if not daftar_gambar:
        return HasilVerifikasi(
            sesuai=False,
            ringkasan="Tidak ditemukan lampiran gambar pada proposal ini.",
            daftar_selisih=["Lampiran gambar kosong (0 file)."]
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

    response = client.models.generate_content(
        model=os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"),
        contents=contents,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=HasilVerifikasi,
            temperature=0.1,
        ),
    )

    return HasilVerifikasi.model_validate_json(response.text)


# ==========================================
# 3. ALUR OTOMATISASI PORTAL EUREKA
# ==========================================
def jalankan_bot():
    os.makedirs("temp_lampiran", exist_ok=True)

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=HEADLESS,
            slow_mo=250 if not HEADLESS else 0,
            args=["--no-sandbox", "--disable-dev-shm-usage"]
        )
        context = browser.new_context(viewport={"width": 1366, "height": 768})
        page = context.new_page()

        print(f"Membuka portal: {URL_PORTAL} (DRY_RUN={DRY_RUN}, HEADLESS={HEADLESS})...")
        page.goto(URL_PORTAL, wait_until="domcontentloaded")
        page.wait_for_selector("#username, a[href='/admin/inboxcabang']", timeout=20000)

        # --- LANGKAH 1: LOGIN ---
        if page.locator("#username").is_visible():
            print(f"Login sebagai {PORTAL_USERNAME}...")
            page.fill("#username", PORTAL_USERNAME)
            page.fill("#password", PORTAL_PASSWORD)
            page.check("#rememberMe")
            page.click("button.eureka-login__button--primary")

            # Tunggu menu sidebar muncul sebagai bukti auth SPA berhasil
            try:
                page.wait_for_selector('a[href="/admin/inboxcabang"]', timeout=20000)
            except Exception as e:
                pesan_toast = page.locator("div[data-rht-toaster]").inner_text().strip()
                page.screenshot(path="debug_login.png")
                raise RuntimeError(f"Login gagal atau timeout. Pesan portal: '{pesan_toast}'. Lihat debug_login.png") from e

        # --- LANGKAH 2: BUKA INBOX CABANG VIA KLIK SIDEBAR ---
        print("Login berhasil. Membuka halaman Inbox Cabang...")
        page.click('a[href="/admin/inboxcabang"]')
        try:
            page.wait_for_selector(".rdt_Table", timeout=20000)
        except Exception as e:
            page.screenshot(path="debug_inbox.png")
            raise RuntimeError(f"Tabel Inbox Cabang gagal dimuat di {page.url}. Lihat debug_inbox.png") from e

        page.wait_for_timeout(1200)
        sudah_dicek = set()

        while True:
            rows = page.locator("div.rdt_TableBody div.rdt_TableRow").all()
            target_row = None
            row_id = None

            for r in rows:
                current_id = r.locator('[data-column-id="1"]').inner_text().strip()
                if current_id and current_id not in sudah_dicek:
                    target_row = r
                    row_id = current_id
                    break

            if not target_row:
                next_btn = page.locator("#pagination-next-page")
                if next_btn.is_visible() and not next_btn.is_disabled():
                    next_btn.click()
                    page.wait_for_timeout(1000)
                    continue
                else:
                    print("\nSemua antrean di Inbox Cabang selesai diperiksa.")
                    break

            sudah_dicek.add(row_id)
            bu_tabel = target_row.locator('[data-column-id="2"]').inner_text().strip()
            print(f"\n==========================================")
            print(f"Memeriksa Proposal ID #{row_id} ({bu_tabel})...")

            try:
                # --- LANGKAH 3: BUKA DETAIL PROPOSAL (KLIK IKON MATA / VIEW) ---
                target_row.locator('[data-column-id="8"] button.btn-info').click()
                page.wait_for_selector(".dp-page", timeout=15000)
                page.wait_for_timeout(800)

                data_proposal = {}
                fields = page.locator(".ip-field.dp-field--view").all()
                for f in fields:
                    label = f.locator(".ip-label").inner_text().strip()
                    val = f.locator(".dp-value").inner_text().strip()
                    data_proposal[label] = val

                no_proposal = data_proposal.get("Proposal ID", row_id)
                catatan = page.locator(".dp-note").inner_text().strip() if page.locator(".dp-note").is_visible() else "-"

                # --- LANGKAH 4: UNDUH SEMUA GAMBAR LAMPIRAN ---
                folder_proposal = os.path.join("temp_lampiran", row_id)
                os.makedirs(folder_proposal, exist_ok=True)

                img_elements = page.locator("ul.dp-media img").all()
                daftar_gambar = []
                print(f"Ditemukan {len(img_elements)} file lampiran gambar pada {no_proposal}.")

                for idx, img in enumerate(img_elements, start=1):
                    img_url = img.get_attribute("src")
                    if not img_url:
                        continue
                    ext = ".png" if ".png" in img_url.lower() else ".jpg"
                    path_lokal = os.path.join(folder_proposal, f"lampiran_{idx}{ext}")

                    resp = page.request.get(img_url)
                    if resp.ok:
                        with open(path_lokal, "wb") as f_out:
                            f_out.write(resp.body())
                        daftar_gambar.append(path_lokal)
                    else:
                        print(f"   [Warning] Gagal mengunduh gambar {idx} (HTTP {resp.status})")

                # Tutup jendela detail untuk kembali ke tabel Inbox Cabang
                page.locator('button.ip-btn--ghost:has-text("Tutup jendela")').click()
                page.wait_for_selector(".rdt_Table", timeout=15000)
                page.wait_for_timeout(500)

                # --- LANGKAH 5: VERIFIKASI DENGAN GEMINI AI ---
                hasil = cek_kesesuaian_ai(data_proposal, catatan, daftar_gambar)

                if hasil.sesuai:
                    print(f"[SESUAI] {no_proposal}: {hasil.ringkasan}")
                    if not DRY_RUN:
                        baris_eksekusi = page.locator("div.rdt_TableBody div.rdt_TableRow").filter(
                            has=page.locator(f'[data-column-id="1"]:has-text("{row_id}")')
                        ).first

                        baris_eksekusi.locator('[data-column-id="6"] button.btn-success').click()
                        confirm_btn = page.locator('button.cm-btn--confirm:has-text("Ya, Proses")')
                        confirm_btn.wait_for(state="visible", timeout=5000)
                        confirm_btn.click()

                        page.wait_for_timeout(1500)
                        print(f"   --> BERHASIL DI-ACCEPT ({no_proposal}).")
                    else:
                        print(f"   --> [DRY RUN] Simulasi klik tombol hijau PROCESS -> 'Ya, Proses'.")

                    shutil.rmtree(folder_proposal, ignore_errors=True)
                else:
                    print(f"[TIDAK SESUAI] {no_proposal} dilewati untuk pengecekan manual:")
                    for selisih in hasil.daftar_selisih:
                        print(f"   - {selisih}")

            except Exception as e:
                print(f"[ERROR] Terjadi kendala saat memproses ID #{row_id}: {e}")
                tutup_btn = page.locator('button.ip-btn--ghost:has-text("Tutup jendela")')
                if tutup_btn.is_visible():
                    tutup_btn.click()
                    page.wait_for_timeout(500)

        browser.close()


if __name__ == "__main__":
    jalankan_bot()