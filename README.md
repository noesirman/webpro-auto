# 🤖 Bot Verifikasi & Approval Proposal Eureka Group (3 Tahap)

Sistem otomasi berbasis **Python**, **Playwright (Headless Chromium)**, **Google Gemini Multimodal AI**, dan **Bot Telegram** untuk memverifikasi kelengkapan dokumen pengajuan pada portal `https://proposal.eurekagroup.id` serta mengeksekusi alur persetujuan berantai hingga ke tingkat Pusat.

---

## 📋 Daftar Isi
1. [Alur Kerja 3 Tahap Berantai](#1-alur-kerja-3-tahap-berantai)
2. [Struktur Direktori Proyek](#2-struktur-direktori-proyek)
3. [Instalasi & Konfigurasi Awal](#3-instalasi--konfigurasi-awal)
4. [Panduan Penggunaan Perintah Telegram](#4-panduan-penggunaan-perintah-telegram)
5. [Mode Operasional (Manual vs Otomatis 24/7)](#5-mode-operasional-manual-vs-otomatis-247)
6. [Sistem Auto-Fallback Model AI](#6-sistem-auto-fallback-model-ai)
7. [Pemecahan Masalah (Troubleshooting)](#7-pemecahan-masalah-troubleshooting)

---

## 1. Alur Kerja 3 Tahap Berantai

Bot menjalankan tiga tahapan persetujuan secara berurutan dalam satu sesi browser tanpa memboroskan kuota API:

1. **Tahap 1 — Inbox Cabang (`/admin/inboxcabang`)**
   * Membuka detail pengajuan, membaca seluruh inputan web (*No. Proposal, Unit Bisnis, Pemohon, Nominal/Biaya lain-lain, Judul, Catatan*), dan mengunduh seluruh gambar lampiran ke folder sementara.
   * Mengirimkan data web beserta seluruh gambar lampiran ke **Gemini AI** untuk validasi silang (kecocokan nominal, nama vendor/BU, periode/tanggal, dan keterbacaan bukti dokumen).
   * **Mode `AUTO`:** Jika AI menyatakan **SESUAI**, bot otomatis menekan tombol panah hijau (`→`) dan mengonfirmasi **`Ya, Proses`**.
   * **Mode `CONFIRM`:** Bot menahan eksekusi dan mengirimkan laporan analisis beserta foto lampiran ke Telegram dengan tombol aksi **`✅ Accept (3 Tahap)`**, **`⏭️ Abaikan`**, dan **`🖼️ Lihat Semua Lampiran`**.
2. **Tahap 2 — Update Status Cabang (`/admin/updatestatuscabang`)**
   * Proposal yang lolos Tahap 1 otomatis dicari pada kolom `REG 2` (`RB-xxxxx`) **tanpa memanggil Gemini AI lagi**.
   * Bot melakukan *auto-scroll* ke tombol hijau **`To PST`** dan mengonfirmasi **`Ya, Kirim`**.
3. **Tahap 3 — Inbox Pusat (`/admin/inboxpusat`)**
   * Proposal yang lolos Tahap 2 otomatis dicari di **Inbox Pusat**, lalu bot mengklik tombol panah hijau (`→`) dan mengonfirmasi **`Ya, Proses`**.
   * Bot mengirimkan ringkasan status eksekusi per nomor **`RB-xxxxx`** ke Telegram dan menghapus file gambar cache lokal untuk proposal yang sudah tuntas.

---

## 2. Struktur Direktori Proyek

```text
~/webpro-auto/
├── bot_telegram.py      # Script utama bot Telegram, scraper Playwright, & verifikasi Gemini AI
├── requirements.txt     # Daftar library Python yang dibutuhkan
├── .env                 # Konfigurasi kredensial portal, API key, token Telegram, & jadwal
├── bot_state.json       # Penyimpanan status persisten (mode, pause, model aktif, rekap harian)
├── temp_lampiran/       # Cache sementara gambar lampiran (otomatis dibersihkan setelah Accept)
├── .gitignore           # Daftar file sensitif & cache yang diabaikan Git
├── venv/                # Virtual environment Python
└── README.md            # Dokumentasi proyek & panduan penggunaan
```

---

## 3. Instalasi & Konfigurasi Awal

### A. Persiapan Environment di VPS
```bash
cd ~/webpro-auto
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
playwright install chromium
playwright install-deps
```

Isi file `requirements.txt`:
```text
playwright
google-genai
pydantic
pillow
python-dotenv
python-telegram-bot[job-queue]
```

### B. Konfigurasi File `.env`
Buat file `.env` di dalam folder `~/webpro-auto` dengan parameter berikut:

```env
# Konfigurasi Gemini AI
GEMINI_API_KEY='AIzaSy...'
GEMINI_MODEL='gemini-3.5-flash'

# Kredensial Portal Proposal Eureka Group
URL_PORTAL='[https://proposal.eurekagroup.id](https://proposal.eurekagroup.id)'
PORTAL_USERNAME='P2683'
PORTAL_PASSWORD='PasswordSSOAnda'

# Konfigurasi Telegram (Ambil Token dari @BotFather & Chat ID dari @userinfobot)
TELEGRAM_BOT_TOKEN='1234567890:AAFxxxxxxxxxxxxxxxxxxxxxxxxxxxx'
TELEGRAM_CHAT_ID='123456789'

# Pengaturan Operasional
DRY_RUN=True                  # True = Mode CONFIRM (lapor dulu), False = Mode AUTO
HEADLESS=True                 # True = Browser berjalan tanpa tampilan GUI (wajib di VPS)
CHECK_INTERVAL_MINUTES=60     # Interval pengecekan otomatis (60 = tiap 1 jam)
WORK_HOURS_ONLY=True          # True = Otomatis hanya Senin-Jumat pukul 08.00-18.00 WIB
```

> **Catatan Keamanan:** Pastikan Anda sudah menekan **Start** minimal satu kali pada chat bot Telegram Anda agar bot memiliki izin mengirim pesan. Jangan pernah membagikan isi `.env` atau log yang memuat `TELEGRAM_BOT_TOKEN`.

---

## 4. Panduan Penggunaan Perintah Telegram

Hanya akun dengan `TELEGRAM_CHAT_ID` yang terdaftar di `.env` yang dapat mengoperasikan bot ini.

### Perintah Pengecekan & Eksekusi
| Perintah | Fungsi & Cara Pakai |
| :--- | :--- |
| `/cek` | Menjalankan pengecekan antrean **Inbox Cabang → Update Status Cabang → Inbox Pusat** secara langsung saat itu juga. |
| `/lanjut` | Menyapu bersih seluruh antrean yang sudah berada di **Update Status Cabang** (`To PST`) dan **Inbox Pusat** (`Accept`) tanpa melalui pengecekan AI ulang, lengkap dengan laporan status per nomor `RB`. |
| `/antrean` | Menampilkan daftar proposal yang sedang menunggu di **Inbox Cabang** tanpa memanggil Gemini AI. |
| `/detail <ID>` | Mengambil rincian lengkap dan mengirim seluruh file foto lampiran dari portal. Contoh: `/detail 14755` atau `/detail RB-14755`. |

### Perintah Kontrol & Pengaturan
| Perintah | Fungsi & Cara Pakai |
| :--- | :--- |
| `/mode auto` | Mengaktifkan mode otomatis penuh: setiap proposal yang dinyatakan **SESUAI** oleh AI langsung diproses tuntas sampai **Inbox Pusat**. |
| `/mode confirm` | Mengaktifkan mode konfirmasi: AI menganalisis dan melapor ke Telegram terlebih dahulu, lalu menunggu klik tombol **`✅ Accept (3 Tahap)`** dari Anda. |
| `/pause` | Menjeda pengecekan otomatis terjadwal per 1 jam (perintah manual `/cek` dan `/lanjut` tetap berfungsi). |
| `/resume` | Mengaktifkan kembali pengecekan otomatis terjadwal. |
| `/model <nama>` | Mengganti model Gemini AI utama secara langsung tanpa restart script. Contoh: `/model gemini-3.5-flash-lite`. |

### Perintah Monitoring & Tombol Inline
| Perintah / Tombol | Fungsi |
| :--- | :--- |
| `/status` | Menampilkan status jadwal aktif, jam operasional, mode (`AUTO`/`CONFIRM`), model AI yang digunakan, waktu pengecekan terakhir, dan sisa antrean. |
| `/rekap` | Menampilkan daftar proposal yang berhasil di-accept dan yang masih tertahan pada hari berjalan. |
| **`✅ Accept (3 Tahap)`** | Tombol di bawah pesan laporan proposal untuk mengeksekusi **Inbox Cabang + Update Status Cabang + Inbox Pusat** dalam satu kali klik. |
| **`⏭️ Abaikan`** | Memasukkan nomor `RB` ke daftar abaikan (`ignored_ids`) agar tidak dilaporkan berulang kali pada pengecekan otomatis berikutnya. |
| **`🖼️ Lihat Semua Lampiran`** | Mengirimkan sisa gambar lampiran dalam bentuk album foto jika proposal memiliki lebih dari 1 lampiran. |

---

## 5. Mode Operasional (Manual vs Otomatis 24/7)

### Opsi A: Menjalankan Manual di Terminal SSH (Untuk Pengujian)
```bash
cd ~/webpro-auto
python3 -m venv venv
source venv/bin/activate

screen -S webpro-auto

python bot_telegram.py

```
*(Tekan `Ctrl + C` di terminal untuk menghentikan bot).*

### Opsi B: Menjalankan Otomatis 24/7 di Latar Belakang (`systemd`)
Agar bot tetap aktif meskipun sesi SSH ditutup dan otomatis menyala kembali saat VPS *reboot*:

1. **Buat file service `systemd`:**
   ```bash
   cat << 'EOF' > /etc/systemd/system/webpro-bot.service
   [Unit]
   Description=Bot Telegram Verifikasi Proposal Eureka Group
   After=network.target

   [Service]
   Type=simple
   User=root
   WorkingDirectory=/root/webpro-auto
   ExecStart=/root/webpro-auto/venv/bin/python /root/webpro-auto/bot_telegram.py
   Restart=always
   RestartSec=10
   Environment=PYTHONUNBUFFERED=1

   [Install]
   WantedBy=multi-user.target
   EOF
   ```

2. **Aktifkan dan jalankan service:**
   ```bash
   systemctl daemon-reload
   systemctl enable webpro-bot
   systemctl start webpro-bot
   ```

3. **Perintah pengelolaan service harian:**
   * Cek status bot: `systemctl status webpro-bot`
   * Pantau log *real-time*: `journalctl -u webpro-bot -f`
   * Restart setelah mengubah `.env` atau kode: `systemctl restart webpro-bot`
   * Hentikan sementara service: `systemctl stop webpro-bot`

---

## 6. Sistem Auto-Fallback Model AI

Untuk menghindari kegagalan proses saat kuota harian API Free Tier tercapai (`429 RESOURCE_EXHAUSTED`), fungsi verifikasi AI dilengkapi mekanisme cadangan berjenjang secara otomatis:

```text
Model Pilihan Utama (.env / /model)
        │ (Jika terkena limit 429)
        ▼
gemini-3.5-flash
        │ (Jika terkena limit 429)
        ▼
gemini-3.5-flash-lite
```

Nama model yang benar-benar digunakan pada setiap pengecekan ditampilkan pada baris **`Analisis AI (<nama_model>):`** di pesan laporan Telegram.

---

## 7. Pemecahan Masalah (Troubleshooting)

* **Error `429 RESOURCE_EXHAUSTED`:**
  Kuota harian model aktif pada Google AI Studio Free Tier sudah habis. Biarkan mekanisme *auto-fallback* beralih ke `gemini-3.5-flash-lite`, atau kirim `/model gemini-3.5-flash-lite` di Telegram.
* **Bot tidak merespons atau muncul `409 Conflict` di log:**
  Terdapat dua instance `bot_telegram.py` yang berjalan bersamaan menggunakan token bot yang sama. Hentikan proses ganda dengan `pkill -f bot_telegram.py` lalu jalankan satu instance saja.
* **Ingin mereset ulang daftar proposal yang sudah dilaporkan/diabaikan:**
  Hapus file `bot_state.json` (atau edit bagian `ignored_ids` / `notified_ids` di dalamnya), lalu restart bot.
* **Mengubah interval jadwal otomatis:**
  Ubah angka `CHECK_INTERVAL_MINUTES` di file `.env` (misalnya `60` untuk 1 jam atau `30` untuk 30 menit), lalu jalankan ulang bot.