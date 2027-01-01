# A.R.S.Y. (Arsyadiano Responsive System) — Phase 1 Portable MVP

**A.R.S.Y.** adalah asisten AI lokal portable bergaya JARVIS yang dirancang untuk berjalan langsung dari SSD eksternal di Windows tanpa path absolut, dengan arsitektur **multi-otak via Ollama**, **SATU kepribadian terpadu**, **SATU memori SQLite offline-first + FTS5** (siap sinkronisasi hybrid), dan **kebijakan browsing read-only anti prompt-injection**.

---

## Struktur Folder

```text
.
├── run_jarvis.bat                # Launcher portable Windows (deteksi %~dp0 & set OLLAMA_MODELS)
├── .env.example                  # Template konfigurasi environment (tanpa secret)
├── .gitignore                    # Mengabaikan .env, models/, memory/*.db*, backups/, logs/, .venv/
├── requirements.txt              # Dependensi ringan Python
├── config/
│   ├── persona.json              # Identitas A.R.S.Y., gaya bahasa, dan aturan human-in-the-loop
│   ├── routing.json              # Konfigurasi 3 otak (fast, coder, fallback) + keyword & min RAM
│   ├── browser_policy.json       # Allowlist/denylist domain, batas teks, read_only, anti prompt-injection
│   └── prompts/
│       ├── core_system.md        # Satu kepribadian utama untuk semua model
│       └── memory_extract.md     # Prompt ekstraksi fakta ke JSON array ketat
├── app/
│   ├── __init__.py
│   ├── main.py                   # CLI chat interaktif + mode dry-run/offline aman
│   ├── router.py                 # Pemilih otak otomatis + fallback RAM & ketersediaan model
│   ├── memory_manager.py         # SQLite + FTS5 + trigger + upsert versioning + kolom hybrid sync
│   ├── sync_manager.py           # Skeleton sync offline <-> online (local_only=0, LWW + versioning)
│   └── tools/
│       ├── __init__.py
│       └── web_fetch.py          # Read-only URL fetcher aman + pembungkus DATA mentah
├── models/.gitkeep               # Folder penyimpanan bobot model Ollama portable di SSD
├── memory/.gitkeep               # Lokasi database lokal memory/jarvis.db (diabaikan Git)
├── memory/backups/.gitkeep       # Lokasi snapshot/backup lokal (diabaikan Git)
└── logs/.gitkeep                 # Lokasi log runtime lokal (diabaikan Git)
```

---

## 1. Instalasi Cepat (Windows)

1. **Pastikan Python 3.10+ terpasang** di komputer target.
2. **Buat virtual environment di dalam folder SSD** (opsional namun disarankan agar makin portable):
   ```bat
   python -m venv .venv
   .venv\Scripts\pip install -r requirements.txt
   ```
3. **Salin template konfigurasi**:
   ```bat
   copy .env.example .env
   ```
4. **Pasang [Ollama](https://ollama.com)** untuk inferensi lokal (opsional untuk uji coba karena A.R.S.Y. tetap bisa berjalan dalam mode *dry-run / offline*).

---

## 2. Cara Pakai di SSD Portable

Cukup klik dua kali **`run_jarvis.bat`** atau jalankan dari Command Prompt / PowerShell di dalam folder SSD:

```bat
run_jarvis.bat
```

### Mengapa Aman Saat Huruf Drive SSD Berubah (`D:\` → `E:\` → `F:\`)?
- `run_jarvis.bat` mendeteksi lokasi folder secara dinamis dengan `%~dp0` dan otomatis mengatur:
  ```bat
  set "OLLAMA_MODELS=%~dp0models"
  ```
- Seluruh kode Python memakai `pathlib.Path(__file__).resolve().parent.parent` (relative path terhadap root repo), tanpa path absolut seperti `C:\Users\...` atau `D:\...`.
- Setiap operasi SQLite ditutup dengan bersih agar tidak meninggalkan lock file saat SSD dicabut (*safely eject*).

### Mode Uji / Dry-Run (Tanpa Ollama)
```bat
run_jarvis.bat --dry-run
```
Atau pengecekan diagnostik cepat:
```bat
run_jarvis.bat --check
```

---

## 3. Cara Mengunduh & Mengganti Model Ollama

Sebelum menarik model ke SSD portable, arahkan `OLLAMA_MODELS` ke folder `models` di SSD Anda:

```bat
set OLLAMA_MODELS=%CD%\models
ollama serve
```

Di terminal baru (dengan `OLLAMA_MODELS` yang sama), unduh 3 otak default sesuai `config/routing.json`:

```bat
ollama pull llama3.2:3b
ollama pull qwen2.5-coder:7b
ollama pull qwen2.5:1.5b
```

### Mengganti Model
- **Sementara di dalam CLI**:
  - `/model auto` — routing otomatis berdasarkan konteks & RAM
  - `/model fast` / `/model coder` / `/model fallback` — pilih otak tertentu
  - `/model <nama_model_ollama>` — paksa model spesifik
- **Permanen**:
  - Ubah nama model atau ambang `min_ram_gb` di `config/routing.json`, atau set `DEFAULT_MODEL` di `.env`.

---

## 4. Perintah CLI Tersedia

| Perintah | Fungsi |
|---|---|
| `/status` | Menampilkan status Ollama, RAM, DB SQLite, status hybrid sync, dan browser policy |
| `/model [auto\|fast\|coder\|fallback\|<model>]` | Melihat konfigurasi multi-otak atau mengganti model aktif |
| `/memory list` | Menampilkan memori tersimpan |
| `/memory add <key>=<value> [--local]` | Menyimpan/memperbarui memori (upsert + naikkan `version`; `--local` untuk `local_only=1`) |
| `/memory search <query>` | Mencari memori dengan FTS5 |
| `/memory delete <key>` | Menghapus memori berdasarkan `key` |
| `/sync [status\|export\|snapshot]` | Melihat status sync hybrid & export perubahan pending (`local_only = 0` saja) |
| `/fetch <url>` | Membaca URL secara read-only sesuai `config/browser_policy.json` |
| `/help` | Menampilkan daftar perintah |
| `/exit` | Menutup sesi dengan bersih |

---

## 5. Cara Push & Update ke GitHub

File sensitif dan biner besar (`.env`, `models/*`, `memory/*.db*`, `memory/backups/*`, `logs/*`, `.venv/`) sudah dilindungi oleh `.gitignore`.

### Push Pertama Kali
```bash
git status
git remote add origin https://github.com/nassharrasikh28-code/ai.git
git push -u origin main
```
*(Jika remote `origin` sudah terhubung, cukup jalankan `git push -u origin main`.)*

### Update Harian Setelah Perubahan Kode
```bash
git status
git add .
git commit -m "chore: update konfigurasi atau fitur A.R.S.Y."
git push origin main
```
